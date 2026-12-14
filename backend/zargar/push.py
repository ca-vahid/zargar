"""Web Push for phones (docs/MOBILE-PLAN.md Phase 7).

Subscriptions and the VAPID key pair live in the settings table (single user,
one app) so nothing new needs a migration. Sending happens off the event loop
(pywebpush is synchronous). Dead subscriptions (404/410) are pruned.

What gets pushed (subscribed off the bus, so the armer stays decoupled):
  technique.alert            critical/warning plan alerts (failed exit, loss halt, stale...)
  technique.armed events     fired · position_open · exit_fill · entry_rejected · exit_failed
  proposals (pending)        a proposal waiting for approval
  system.halt                kill switch engaged

Two transports share the one settings list (`mobile.push_subscriptions`):
  web   `{endpoint, keys, label}` (no `kind`)            -> pywebpush / VAPID
  expo  `{kind: "expo", token, endpoint: token, label}`  -> Expo's push service (the native Android app)
Either works without the other: Expo tokens are sent with zero web subscriptions and without pywebpush.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import re
import time
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import bus as topics

log = logging.getLogger("zargar.push")

try:  # optional dependency — the app runs without push
    from pywebpush import WebPushException, webpush
    from py_vapid import Vapid
    HAVE_PUSH = True
except Exception:  # pragma: no cover
    webpush = None  # type: ignore
    WebPushException = Exception  # type: ignore
    Vapid = None  # type: ignore
    HAVE_PUSH = False

# --- Expo (native app) ------------------------------------------------------
EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
EXPO_TIMEOUT_S = 10.0          # a slow push service must never hold a bus tap for long
EXPO_BATCH = 100               # Expo accepts at most 100 messages per request
_EXPO_TOKEN = re.compile(r"^Expo(nent)?PushToken\[[^\[\]\s]{1,200}\]$")

# The Android notification channels the app creates - exactly these four.
CHANNELS = ("approvals", "trades", "alerts", "critical")


def valid_expo_token(token: str) -> bool:
    return bool(_EXPO_TOKEN.match(token or ""))


def channel_for(tag: str | None, level: str = "info") -> str:
    """Android channel for one push, derived from what every caller already passes.

      approvals  proposal-<id> (a proposal waits) · card-<id> (a Tips card needs a human)
      trades     armed-<runId> (fired, position open, exit filled, entry rejected, exit FAILED)
      critical   halt · host-memory · incident* · anything else at level critical/error
                 (plan/position alerts, IBKR link lost, intake stall page, clock skew)
      alerts     everything else (warning/info technique alerts, the morning report, the test push)

    The tag wins over the level, so a failed exit stays in `trades` and a card in `approvals`."""
    t = (tag or "").lower()
    if t.startswith(("proposal-", "card-")):
        return "approvals"
    if t.startswith("armed-"):
        return "trades"
    if t in ("halt", "host-memory") or t.startswith("incident"):
        return "critical"
    if (level or "").lower() in ("critical", "error"):
        return "critical"
    return "alerts"


# --- what is worth a buzz (2026-12-06, user: "too noisy - only items that require my attention (live stuff),
# not practice things") --------------------------------------------------------------------------------------
# `mobile.push_scope`:
#   "attention" (default)  the phone hears only (1) something waiting for the user's own action - a question, a
#                          plan to arm or a card to approve on a real or paper account; (2) what happened to REAL
#                          money - fills, exits, refusals and failures on a `live` book; (3) the few system events
#                          that stop trading - kill switch, memory, clock, the IBKR link in market hours.
#                          Practice and research books, the morning report, feed notices, desk-health pages and
#                          book-less technique alerts below critical stay in the app (Alerts) and make no sound.
#   "all"                  every push, as before.
# Every decision is counted in `PushService.stats` (GET /api/push/policy) so a wrongly silenced kind can be seen.
ET = ZoneInfo("America/New_York")
SYSTEM_TAGS = ("halt", "host-memory", "clock-skew", "test")
QUIET_TAGS = ("desk-morning", "cartel-prep-disabled", "tip-intake-stall")
DEDUPE_SECONDS = 600


def push_verdict(scope: str, *, tag: str | None, level: str, book_kind: str | None, action: bool,
                 now_et: dt.datetime | None = None) -> tuple[bool, str]:
    """Pure: should this notification reach the phone? Returns (send, reason)."""
    if scope == "all":
        return True, "scope-all"
    t = (tag or "").lower()
    lvl = (level or "").lower()
    if t.startswith("question-"):
        return True, "question"
    if book_kind in ("sim", "shadow"):
        return False, "practice-book"
    if action:
        # an action on no book at all is still the user's (nothing else can take it)
        return True, "needs-you"
    if book_kind == "live":
        return True, "real-money"
    if book_kind == "paper":
        return False, "paper-book"
    if t in SYSTEM_TAGS or t.startswith("incident"):
        return True, "system"
    if t == "ibkr-link":
        now_et = now_et or dt.datetime.now(ET)
        hours = now_et.weekday() < 5 and 4 <= now_et.hour < 20
        # the gateway's nightly reset and weekend drops are routine; a link lost while markets trade is not
        return (True, "ibkr-link") if lvl == "critical" and hours else (False, "ibkr-link-routine")
    if t in QUIET_TAGS:
        return False, "desk-report"
    if lvl in ("critical", "error"):
        return True, "critical"
    return False, "info"


ARMED_EVENTS = {
    "fired": ("⚡ {symbol} fired", "{text}"),
    "position_open": ("● {symbol} position open", "{text}"),
    "exit_fill": ("✓ {symbol} exit filled", "{text}"),
    "entry_rejected": ("✗ {symbol} entry rejected", "{text}"),
    "exit_failed": ("‼ {symbol} exit FAILED", "{text}"),
}


class PushService:
    def __init__(self, engine) -> None:
        self.engine = engine
        self._tasks: list[asyncio.Task] = []
        self.stats: dict[str, int] = {}                 # reason -> count since start (sent and silenced)
        self._recent: dict[tuple[str, str], float] = {}  # (title, body) -> when it last went out

    # ------------------------------------------------------------------ keys
    @property
    def available(self) -> bool:
        return HAVE_PUSH

    def _vapid(self) -> dict:
        s = self.engine.settings
        cur = s.get("mobile.vapid", {}) or {}
        if cur.get("private") and cur.get("public"):
            return cur
        if not HAVE_PUSH:
            return {}
        v = Vapid()
        v.generate_keys()
        import base64
        from cryptography.hazmat.primitives import serialization
        priv = v.private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        raw = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        pub = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        cur = {"private": priv, "public": pub}
        asyncio.get_event_loop().create_task(s.set("mobile.vapid", cur, journal=False))
        return cur

    def public_key(self) -> str | None:
        return (self._vapid() or {}).get("public")

    # ------------------------------------------------------------ subscriptions
    def _entries(self) -> list[dict]:
        """Every stored entry, both transports."""
        subs = self.engine.settings.get("mobile.push_subscriptions", []) or []
        return [x for x in subs if isinstance(x, dict) and x.get("endpoint")]

    async def _store(self, entries: list[dict]) -> None:
        await self.engine.settings.set("mobile.push_subscriptions", entries, journal=False)

    def subscriptions(self) -> list[dict]:
        """Web Push subscriptions (an entry without `kind` is a web one)."""
        return [x for x in self._entries() if x.get("kind") != "expo"]

    def expo_subscriptions(self) -> list[dict]:
        return [x for x in self._entries() if x.get("kind") == "expo" and x.get("token")]

    async def subscribe(self, sub: dict, label: str = "") -> int:
        subs = [x for x in self._entries() if x.get("endpoint") != sub.get("endpoint")]
        subs.append({**sub, "label": label})
        await self._store(subs)
        return len(self.subscriptions())

    async def unsubscribe(self, endpoint: str) -> int:
        await self._store([x for x in self._entries() if x.get("endpoint") != endpoint])
        return len(self.subscriptions())

    async def subscribe_expo(self, token: str, label: str = "") -> int:
        """Register (or re-label) one Expo push token. Raises ValueError on a malformed token."""
        token = (token or "").strip()
        if not valid_expo_token(token):
            raise ValueError("not an Expo push token (expected ExponentPushToken[...] or ExpoPushToken[...])")
        subs = [x for x in self._entries() if x.get("endpoint") != token]
        subs.append({"kind": "expo", "token": token, "endpoint": token, "label": label or ""})
        await self._store(subs)
        return len(self.expo_subscriptions())

    async def unsubscribe_expo(self, token: str) -> int:
        await self._store([x for x in self._entries()
                           if not (x.get("kind") == "expo" and x.get("endpoint") == token)])
        return len(self.expo_subscriptions())

    # ------------------------------------------------------------------ sending
    def _book_kind(self, portfolio_id: str | None) -> str | None:
        if not portfolio_id:
            return None
        pf = self.engine.positions.portfolio(str(portfolio_id)) or {}
        if pf.get("book"):                     # a per-source research book, whatever its kind says
            return "shadow"
        return str(pf.get("kind") or "") or None

    def policy(self) -> dict:
        return {"scope": str(self.engine.settings.get("mobile.push_scope", "attention") or "attention"),
                "stats": dict(sorted(self.stats.items()))}

    async def send(self, title: str, body: str, *, url: str = "/armed", tag: str | None = None,
                   level: str = "info", channel: str | None = None, portfolio_id: str | None = None,
                   action: bool = False) -> int:
        """Fan one notification out to every subscription on both transports. Returns how many
        were accepted. Never raises: a transport failure is logged and the other still sends.
        `channel` (one of CHANNELS) overrides the Android channel derived from tag/level.
        `portfolio_id` names the book it is about and `action` says the user must do something:
        `mobile.push_scope` decides from those whether it is worth a buzz (see push_verdict)."""
        scope = str(self.engine.settings.get("mobile.push_scope", "attention") or "attention")
        ok, why = push_verdict(scope, tag=tag, level=level, book_kind=self._book_kind(portfolio_id), action=action)
        # Gateway sync refusals are serialized and latched per book by Engine
        # after acceptance. A pre-send throttle would hide retries and recurrences.
        if ok and tag not in ("test", "ibkr-live-sync", "ibkr-paper-sync"):
            now = time.monotonic()
            key = (title, body[:400])
            last = self._recent.get(key)
            if last is not None and now - last < DEDUPE_SECONDS:
                ok, why = False, "repeat"
            else:
                if len(self._recent) > 500:
                    self._recent = {k: v for k, v in self._recent.items() if now - v < DEDUPE_SECONDS}
                self._recent[key] = now
        self.stats[("sent:" if ok else "quiet:") + why] = self.stats.get(("sent:" if ok else "quiet:") + why, 0) + 1
        if not ok:
            log.info("push kept quiet (%s): %s", why, title)
            return 0
        if channel not in CHANNELS:
            channel = channel_for(tag, level)
        results = await asyncio.gather(
            self._send_web(title, body, url=url, tag=tag, level=level),
            self._send_expo(title, body, url=url, tag=tag, level=level, channel=channel),
            return_exceptions=True)
        total = 0
        for r in results:
            if isinstance(r, asyncio.CancelledError):
                raise r
            if isinstance(r, BaseException):
                log.warning("push transport failed", exc_info=r)
            else:
                total += int(r)
        return total

    async def _post_expo(self, messages: list[dict]) -> list[dict]:
        """POST one batch (<= EXPO_BATCH) to Expo; returns its tickets, one per message in order.
        The one network call of the Expo transport - tests replace this method."""
        async with httpx.AsyncClient(timeout=EXPO_TIMEOUT_S) as http:
            r = await http.post(EXPO_PUSH_URL, json=messages,
                                headers={"Accept": "application/json", "Content-Type": "application/json"})
            r.raise_for_status()
            data = r.json().get("data")
        if isinstance(data, dict):          # a single-message request may answer with one ticket
            data = [data]
        return [t for t in (data or []) if isinstance(t, dict)]

    async def _send_expo(self, title: str, body: str, *, url: str, tag: str | None, level: str,
                         channel: str) -> int:
        tokens = [x["token"] for x in self.expo_subscriptions()]
        if not tokens:
            return 0
        messages = [{"to": t, "title": title, "body": body[:400], "priority": "high", "sound": "default",
                     "channelId": channel, "data": {"url": url, "tag": tag, "level": level}} for t in tokens]
        ok = 0
        dead: list[str] = []
        for i in range(0, len(messages), EXPO_BATCH):
            batch = messages[i:i + EXPO_BATCH]
            try:
                tickets = await asyncio.wait_for(self._post_expo(batch), timeout=EXPO_TIMEOUT_S + 2)
            except Exception as exc:
                log.warning("expo push failed (%d message(s)): %r", len(batch), exc)
                continue
            for msg, ticket in zip(batch, tickets):
                if ticket.get("status") == "ok":
                    ok += 1
                    continue
                err = (ticket.get("details") or {}).get("error")
                if err == "DeviceNotRegistered":      # the app was uninstalled / the token rotated
                    dead.append(msg["to"])
                log.warning("expo push refused (%s): %s", err, ticket.get("message"))
        for token in dead:
            with contextlib.suppress(Exception):
                await self.unsubscribe_expo(token)
        return ok

    async def _send_web(self, title: str, body: str, *, url: str, tag: str | None, level: str) -> int:
        subs = self.subscriptions()
        if not subs or not HAVE_PUSH:
            return 0
        keys = self._vapid()
        payload = json.dumps({"title": title, "body": body[:400], "url": url, "tag": tag, "level": level})
        dead: list[str] = []

        def _one(sub: dict) -> bool:
            try:
                webpush(subscription_info={"endpoint": sub["endpoint"], "keys": sub.get("keys") or {}},
                        data=payload, vapid_private_key=keys["private"],
                        vapid_claims={"sub": "mailto:zargar@localhost"}, ttl=600)
                return True
            except WebPushException as exc:  # type: ignore[misc]
                code = getattr(getattr(exc, "response", None), "status_code", None)
                if code in (404, 410):
                    dead.append(sub["endpoint"])
                log.warning("push failed (%s): %s", code, exc)
                return False
            except Exception:
                log.warning("push failed", exc_info=True)
                return False

        loop = asyncio.get_running_loop()
        results = await asyncio.gather(*(loop.run_in_executor(None, _one, s) for s in subs))
        if dead:
            for ep in dead:
                await self.unsubscribe(ep)
        return sum(1 for r in results if r)

    # ------------------------------------------------------------------ bus taps
    async def start(self) -> None:
        if not HAVE_PUSH:   # the bus taps still run: Expo tokens need no pywebpush
            log.info("pywebpush not installed — web push disabled (Expo push still works)")
        self._tasks = [
            asyncio.create_task(self._technique_loop(), name="push-technique"),
            asyncio.create_task(self._proposal_loop(), name="push-proposals"),
            asyncio.create_task(self._system_loop(), name="push-system"),
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._tasks = []

    def _enabled(self, kind: str) -> bool:
        kinds = self.engine.settings.get("mobile.push_kinds", None)
        if not kinds:
            return True
        return kind in kinds

    async def _technique_loop(self) -> None:
        async with self.engine.bus.subscription(topics.TECHNIQUE) as q:
            while True:
                msg: dict[str, Any] = await q.get()
                try:
                    kind = msg.get("kind")
                    # a desk escalation (desk_alert.escalate) already sent its own push
                    if kind == "alert" and self._enabled("alert") and not msg.get("pushed"):
                        await self.send("⚠ Zargar alert", str(msg.get("text") or ""),
                                        url=f"/armed/{msg.get('runId')}" if msg.get("runId") else "/armed",
                                        tag=f"alert-{msg.get('runId')}", level=str(msg.get("level") or "critical"),
                                        portfolio_id=msg.get("portfolioId"))
                    elif kind == "armed" and msg.get("event") in ARMED_EVENTS and self._enabled("armed"):
                        ap = msg.get("armed") or {}
                        title, body = ARMED_EVENTS[msg["event"]]
                        await self.send(title.format(symbol=ap.get("symbol", "?")),
                                        body.format(text=ap.get("summary") or msg["event"].replace("_", " ")),
                                        url=f"/armed/{ap.get('runId')}", tag=f"armed-{ap.get('runId')}",
                                        level="critical" if msg["event"] == "exit_failed" else "info",
                                        portfolio_id=(ap.get("config") or {}).get("portfolioId")
                                        or ap.get("portfolioId") or (ap.get("portfolio") or {}).get("id"))
                except Exception:
                    log.warning("push technique handler failed", exc_info=True)

    async def _proposal_loop(self) -> None:
        async with self.engine.bus.subscription(topics.PROPOSALS) as q:
            while True:
                p = await q.get()
                try:
                    if p.get("status") == "pending" and self._enabled("proposal"):
                        await self.send(f"? Proposal: {p.get('side')} {p.get('qty')} {p.get('symbol')}",
                                        "waiting for your approval", url="/inbox", tag=f"proposal-{p.get('id')}",
                                        portfolio_id=p.get("portfolioId"), action=True)
                except Exception:
                    log.warning("push proposal handler failed", exc_info=True)

    async def _system_loop(self) -> None:
        async with self.engine.bus.subscription(topics.SYSTEM) as q:
            while True:
                m = await q.get()
                try:
                    if m.get("kind") == "halt" and m.get("engaged") and self._enabled("halt"):
                        await self.send("🛑 Kill switch engaged", str(m.get("reason") or ""), url="/armed",
                                        tag="halt", level="critical")
                except Exception:
                    log.warning("push system handler failed", exc_info=True)


def public_url(settings) -> str:
    """The origin phones reach the app at (Tailscale/HTTPS) — for deep links in
    Telegram messages. Empty = no links."""
    return str(settings.get("mobile.public_url", "") or "").rstrip("/")
