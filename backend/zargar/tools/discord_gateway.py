"""EXPERIMENTAL Discord gateway DM listener (user token) — POC intake tap.

⚠️  NOT ToS-sanctioned. Automating a *user* account (a "self-bot") violates
Discord's Terms; the risk is to THIS account (Discord may ban it if self-bot
activity is detected). The user opted into this experiment knowingly, on their
own laptop, for their own DMs from rooms they joined. Boundary that still
holds: this is READ-ONLY — it opens a gateway socket, sends the mandatory
IDENTIFY + heartbeats, and listens. It never sends a message, reaction, typing
event, or any other write as you. Auto-EXECUTION of alerts stays gated in the
pipeline (RiskGate never-list unchanged). See docs/techniques/tip/INTAKE-PLAN.md.

Why a bare socket (not discord.py-self / discum): minimal footprint. A full
self-bot library polls many REST endpoints (guild sync, member chunks, read
states) that are exactly what detection watches for. This sends the two frames
the protocol requires and otherwise only receives.

Token: set ZARGAR_DISCORD_TOKEN (your user token). NEVER commit it, never log
it. It is your account password-equivalent. Get it from the Discord web client:
DevTools > Network > any request > Request Headers > `authorization`.

Usage (from backend/):
  # learn the shape first — dump every DM to JSONL, ingest nothing:
  ZARGAR_DISCORD_TOKEN=... .venv/Scripts/python -m zargar.tools.discord_gateway --dump
  # then ingest DMs (optionally only from a bot/author/channel):
  ZARGAR_DISCORD_TOKEN=... .venv/Scripts/python -m zargar.tools.discord_gateway \
      --from-bots-only --ingest
  ZARGAR_SESSION=$(python -m zargar.tools.mint_session)   # if the app has auth on
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import random
import sys
import time
from pathlib import Path

GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
API_DEFAULT = "http://127.0.0.1:8420"

OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11


# Discord close codes that retrying cannot fix: 4004 authentication failed, 4010-4014
# bad shard/version/intents. A human has to refresh the token (or the config).
FATAL_CLOSE_CODES = (4004, 4010, 4011, 4012, 4013, 4014)


def is_auth_failure(exc: BaseException) -> bool:
    code = getattr(getattr(exc, "rcvd", None), "code", None) or getattr(exc, "code", None)
    if code in FATAL_CLOSE_CODES:
        return True
    text = str(exc)
    return any(f"received {c} " in text for c in FATAL_CLOSE_CODES) or "Authentication failed" in text


def _identify(token: str) -> dict:
    # user-account IDENTIFY: token + client properties, NO intents (intents are
    # bot-only). Properties mimic a desktop web client.
    return {"op": OP_IDENTIFY, "d": {
        "token": token,
        "capabilities": 16381,
        "properties": {
            "os": "Windows", "browser": "Chrome", "device": "",
            "system_locale": "en-US",
            "browser_user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/125.0.0.0 Safari/537.36"),
            "browser_version": "125.0.0.0", "os_version": "10",
            "referrer": "", "referring_domain": "",
            "release_channel": "stable", "client_build_number": 300000,
        },
        "presence": {"status": "online", "since": 0, "activities": [], "afk": False},
        "compress": False,
    }}


IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
MAX_IMAGE_BYTES = 8 * 1024 * 1024      # the ingest endpoint decodes this inline


MAX_INGEST_ATTACHMENTS = 6             # POST body bound; the app applies its own techniques.tip.intake_max_images


def collect_attachments(msg: dict) -> list[dict]:
    """The message's supported IMAGE attachment set with STABLE ids and
    ordering (KFIN-07): real attachments (Discord attachment id) first, then
    embed images (`embed-<n>-<key>`). One entry per distinct URL:
    {id, url, filename, contentType, bytes, kind}."""
    out: list[dict] = []
    seen: set[str] = set()
    for i, att in enumerate(msg.get("attachments") or [], start=1):
        ct = str(att.get("content_type") or "")
        name = str(att.get("filename") or "")
        if ct.startswith("image/") or name.lower().endswith(IMAGE_EXT):
            u = att.get("url") or att.get("proxy_url")
            if u and str(u) not in seen:
                seen.add(str(u))
                out.append({"id": str(att.get("id") or f"att-{i}"), "url": str(u),
                            "filename": name, "contentType": ct,
                            "bytes": int(att.get("size") or 0), "kind": "attachment"})
    for i, e in enumerate(msg.get("embeds") or [], start=1):
        for key in ("image", "thumbnail"):
            u = (e.get(key) or {}).get("url") or (e.get(key) or {}).get("proxy_url")
            if u and str(u) not in seen:
                seen.add(str(u))
                out.append({"id": f"embed-{i}-{key}", "url": str(u), "filename": "",
                            "contentType": "", "bytes": 0, "kind": "embed"})
    return out


def collect_images(msg: dict) -> list[str]:
    """Image URLs on a message: real attachments first, then embed images.

    Alert rooms often post a CHART with little or no text (user, 2026-08-28) —
    those must reach the vision transcription path, not ingest as empty text."""
    return [a["url"] for a in collect_attachments(msg)]


async def fetch_attachments_for_ingest(http, attachments: list[dict]) -> list[dict]:
    """Every attachment becomes a manifest entry the app can trust: bytes as a
    data URL when the fetch succeeded, else an explicit status — `failed`
    (HTTP error / exception, reason kept), `skipped-over-budget` (size cap or
    beyond MAX_INGEST_ATTACHMENTS). Nothing is silently dropped."""
    import base64
    out: list[dict] = []
    for i, att in enumerate(attachments, start=1):
        entry = {"id": att["id"], "filename": att.get("filename") or "",
                 "contentType": att.get("contentType") or "",
                 "bytes": int(att.get("bytes") or 0), "url": att["url"]}
        if i > MAX_INGEST_ATTACHMENTS:
            entry.update(status="skipped-over-budget",
                         error=f"beyond the gateway's {MAX_INGEST_ATTACHMENTS}-attachment cap")
            out.append(entry)
            continue
        try:
            r = await http.get(att["url"], timeout=30)
            if r.status_code != 200:
                entry.update(status="failed", error=f"image fetch HTTP {r.status_code}")
                print(f"    ! image fetch {r.status_code} for {att['url'][:70]}")
                out.append(entry)
                continue
            blob = r.content
            if len(blob) > MAX_IMAGE_BYTES:
                entry.update(status="skipped-over-budget", bytes=len(blob),
                             error=f"{len(blob) // 1024}kB exceeds the {MAX_IMAGE_BYTES // 1024}kB cap")
                print(f"    ! image too large ({len(blob) // 1024}kB) — skipped")
                out.append(entry)
                continue
            ct = (r.headers.get("content-type") or "image/png").split(";")[0].strip()
            if not ct.startswith("image/"):
                ct = "image/png"
            entry.update(bytes=len(blob), contentType=ct,
                         dataUrl=f"data:{ct};base64,{base64.b64encode(blob).decode('ascii')}")
        except Exception as exc:
            entry.update(status="failed", error=f"image fetch failed: {str(exc)[:160]}")
            print(f"    ! image fetch failed: {exc}")
        out.append(entry)
    return out


async def fetch_image_data_url(http, url: str) -> str | None:
    """Discord CDN URL -> data: URL for /api/ingest/manual. CDN links are
    signed but public; no Authorization header is sent (and none is needed)."""
    import base64
    try:
        r = await http.get(url, timeout=30)
        if r.status_code != 200:
            print(f"    ! image fetch {r.status_code} for {url[:70]}")
            return None
        blob = r.content
        if len(blob) > MAX_IMAGE_BYTES:
            print(f"    ! image too large ({len(blob) // 1024}kB) — skipped")
            return None
        # media type from the response; the app re-sniffs the bytes anyway
        ct = (r.headers.get("content-type") or "image/png").split(";")[0].strip()
        if not ct.startswith("image/"):
            ct = "image/png"
        return f"data:{ct};base64,{base64.b64encode(blob).decode('ascii')}"
    except Exception as exc:
        print(f"    ! image fetch failed: {exc}")
        return None


TEXT_CHANNEL_TYPES = {0, 5, 15}     # text, announcement, forum
DM_CHANNEL_TYPES = {1, 3}           # dm, group dm


def build_catalog(ready_d: dict) -> dict:
    """READY payload -> the menu the UI shows. The user-account READY (verified
    2026-08-28) puts DM recipients in `recipient_ids` (names live in a top-level
    `users` array) and the guild name in `properties.name`, not `name`."""
    users = {str(u.get("id")): u for u in ready_d.get("users") or []}

    def uname(uid: str) -> tuple[str, bool]:
        u = users.get(str(uid)) or {}
        return (u.get("global_name") or u.get("username") or "unknown", bool(u.get("bot")))

    dms = []
    for ch in ready_d.get("private_channels") or []:
        if ch.get("is_spam"):
            continue
        rids = [str(x) for x in (ch.get("recipient_ids") or [])]
        if ch.get("type") == 3:                  # group DM
            name = ch.get("name") or ", ".join(uname(r)[0] for r in rids) or "group"
            is_bot = False
        else:
            name, is_bot = uname(rids[0]) if rids else ("unknown", False)
        dms.append({"channelId": str(ch.get("id")), "name": name, "isBot": is_bot,
                    "isRequest": bool(ch.get("is_message_request"))})
    guilds = []
    for g in ready_d.get("guilds") or []:
        props = g.get("properties") or {}
        gname = props.get("name") or g.get("name") or "server"
        raw = g.get("channels") or []
        # type 4 = category ("folder"); text channels point at one via parent_id.
        # Carrying the category name/order lets the UI mirror Discord's sidebar.
        cats = {str(c.get("id")): {"name": c.get("name") or "",
                                   "position": c.get("position", 0)}
                for c in raw if c.get("type") == 4}
        chans = []
        for c in raw:
            if c.get("type") not in TEXT_CHANNEL_TYPES:
                continue
            cat = cats.get(str(c.get("parent_id") or ""))
            chans.append({"channelId": str(c.get("id")), "name": c.get("name") or "?",
                          "position": c.get("position", 0),
                          "category": cat["name"] if cat else "",
                          "categoryPos": cat["position"] if cat else -1})
        # Discord order: uncategorized first, then categories by position,
        # channels by position inside each
        chans.sort(key=lambda c: (c["categoryPos"], c["category"].lower(),
                                  c["position"], c["name"]))
        if chans:
            guilds.append({"guildId": str(g.get("id")), "guildName": gname,
                           "channelCount": len(chans), "channels": chans})
    guilds.sort(key=lambda x: x["guildName"].lower())
    user = ready_d.get("user") or {}
    return {"user": {"id": str(user.get("id") or ""), "username": user.get("username")},
            "dms": sorted(dms, key=lambda d: d["name"].lower()), "guilds": guilds}


def flatten_message(msg: dict) -> str:
    """A DM message → plain text the extractor can read: content plus every
    embed's title/description/fields/footer (alert bots put the trade in an
    embed, not the content)."""
    parts: list[str] = []
    if msg.get("content"):
        parts.append(str(msg["content"]))
    for e in msg.get("embeds") or []:
        if e.get("author", {}).get("name"):
            parts.append(str(e["author"]["name"]))
        if e.get("title"):
            parts.append(str(e["title"]))
        if e.get("description"):
            parts.append(str(e["description"]))
        for f in e.get("fields") or []:
            nm, val = f.get("name", ""), f.get("value", "")
            parts.append(f"{nm}: {val}".strip(": ").strip())
        if e.get("footer", {}).get("text"):
            parts.append(str(e["footer"]["text"]))
    return "\n".join(p for p in parts if p.strip())


def describe_author(msg: dict) -> str:
    a = msg.get("author") or {}
    name = a.get("global_name") or a.get("username") or "unknown"
    return f"{name}{' [bot]' if a.get('bot') else ''}"


class GatewayStore:
    """Durable envelope LEDGER next to the DM log (gateway envelope 2026-09-09;
    hardened per Codex review G2/G3, 2026-09-09). Guarantees:

    - accept() persists an envelope BEFORE any processing (write-ahead) — a
      hard kill between receive and delivery loses nothing;
    - drain_spool() LEASES retryable entries instead of erasing them; an entry
      leaves the file only on ack() after the destination confirmed. Leases are
      in-process only, so a restart re-offers everything undelivered;
    - per-entry backoff (attempt n waits ~60*2^(n-1)s before re-lease) so five
      quick failures during one app outage don't burn the whole budget;
    - entries dead after MAX_ATTEMPTS stay in the file marked dead=true
      (visible in the status line, never replayed);
    - pending_min() lets the cursor stay CONTIGUOUS: it never advances past
      the oldest undelivered create in a channel, so gap recovery can always
      reconstruct a failure. Persistence failures count in io_errors."""
    MAX_ATTEMPTS = 5

    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.cursors_path = root / "gateway_cursors.json"
        self.spool_path = root / "gateway_spool.jsonl"
        self.io_errors = 0
        self._leased: set[str] = set()
        self._acks_since_compact = 0
        try:
            self.cursors: dict[str, str] = json.loads(
                self.cursors_path.read_text(encoding="utf-8"))
        except Exception:
            self.cursors = {}
        self._entries: dict[str, dict] = {}
        self._load_spool()

    @staticmethod
    def key(env: dict) -> str:
        """Ledger identity. Updates carry their REVISION (edited timestamp —
        Codex review A1, 2026-09-09): two edits of one message are two ledger
        entries, so ACKing the old edit can never erase the newer pending one."""
        kind = env.get("kind") or "create"
        base = f"{kind}:{env.get('cid')}:{env.get('mid')}"
        if kind == "update":
            rev = str((env.get("msg") or {}).get("edited_timestamp")
                      or env.get("editedAt") or "")
            return f"{base}:{rev}"
        return base

    def _load_spool(self) -> None:
        try:
            lines = self.spool_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for ln in lines:
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except ValueError:
                self.io_errors += 1          # corrupt line: counted, not silent
                continue
            # canonical identity travels IN the record (Codex review B1,
            # 2026-09-09): a done tombstone has no msg body, so recomputing the
            # revision-bearing key from it resurrected acknowledged edits —
            # replay by the persisted ledgerKey, falling back to key() for
            # records written before it existed
            k = rec.get("ledgerKey") or self.key(rec)
            if rec.get("state") == "done":
                self._entries.pop(k, None)   # tombstone from a completed delivery
            else:
                self._entries[k] = rec
        self._compact()

    def _append(self, rec: dict) -> None:
        try:
            with self.spool_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        except OSError:
            self.io_errors += 1
            print(f"[gateway] ! spool write FAILED ({self.io_errors} so far) — "
                  f"delivery is only as durable as RAM until this clears")

    def _compact(self) -> None:
        """Rewrite the journal to live entries only (drops done tombstones) —
        ATOMICALLY (Codex review A2, 2026-09-09): the replacement is written
        and fsynced to a temp file first and swapped in with os.replace; the
        committed ledger is never truncated while its replacement is being
        produced, so an interruption mid-compaction loses nothing."""
        tmp = self.spool_path.with_name(self.spool_path.name + ".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                f.write("".join(json.dumps(r, default=str) + "\n"
                                for r in self._entries.values()))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.spool_path)
            self._acks_since_compact = 0
        except OSError:
            self.io_errors += 1
            try:
                tmp.unlink()
            except OSError:
                pass

    def accept(self, env: dict) -> bool:
        """Write-ahead: persist an accepted envelope BEFORE processing and
        lease it (it is about to sit in the in-memory queue). A DUPLICATE
        delivery of an entry already in the ledger preserves the existing
        retry count and destination ACKs (Codex A1) — merged INTO THE CALLER'S
        ENVELOPE, not just the stored copy, so the object the worker actually
        processes carries them (Codex review B2, 2026-09-09). Returns True
        when the key was already leased (an owner is queued or in flight):
        the caller must not queue a second concurrent logical owner."""
        k = self.key(env)
        env.setdefault("attempts", 0)
        prev = self._entries.get(k)
        if prev is not None:
            env["attempts"] = max(int(env.get("attempts") or 0),
                                  int(prev.get("attempts") or 0))
            if prev.get("emDone"):
                env["emDone"] = True
        rec = dict(env)
        rec["state"] = "pending"
        rec["ledgerKey"] = k
        rec["acceptedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
        already = k in self._leased
        self._entries[k] = rec
        self._leased.add(k)
        self._append(rec)
        return already

    def release(self, env: dict) -> None:
        """Drop the lease without judging the attempt (queue overflow, worker
        cancellation, deliberate ordering deferral) — the entry stays pending
        and the retry loop re-offers it."""
        self._leased.discard(self.key(env))

    def release_all(self) -> None:
        self._leased.clear()

    def spool(self, env: dict, error: str) -> None:
        """Record one FAILED attempt; the entry stays durable for retry (or is
        marked dead=true at MAX_ATTEMPTS — kept on disk, never replayed)."""
        k = self.key(env)
        rec = dict(env)
        rec["attempts"] = int(env.get("attempts") or 0) + 1
        rec["error"] = str(error)[:300]
        rec["spooledAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
        rec["state"] = "pending"
        rec["ledgerKey"] = k
        if rec["attempts"] >= self.MAX_ATTEMPTS:
            rec["dead"] = True
        self._entries[k] = rec
        self._leased.discard(k)
        self._append(rec)

    def ack(self, env: dict) -> None:
        """Destination(s) confirmed: the entry may leave the ledger. The
        tombstone carries the EXACT ledger identity (Codex B1) — a done record
        recomputed without the revision resurrected acknowledged edits."""
        k = self.key(env)
        self._leased.discard(k)
        if self._entries.pop(k, None) is not None:
            self._append({"kind": env.get("kind") or "create", "cid": env.get("cid"),
                          "mid": env.get("mid"), "ledgerKey": k, "state": "done"})
            self._acks_since_compact += 1
            if self._acks_since_compact >= 200:
                self._compact()

    @staticmethod
    def _due(rec: dict) -> bool:
        """Backoff: attempt n re-offers ~60*(2^(n-1)-1)s after its failure
        (attempt 1 is due immediately — a fresh failure retries on the next
        drain)."""
        attempts = int(rec.get("attempts") or 0)
        if attempts <= 1 or not rec.get("spooledAt"):
            return True
        try:
            at = dt.datetime.fromisoformat(str(rec["spooledAt"]))
        except ValueError:
            return True
        wait = 60.0 * (2 ** (attempts - 1) - 1)
        return (dt.datetime.now(dt.timezone.utc) - at).total_seconds() >= wait

    def drain_spool(self) -> list[dict]:
        """LEASE every due retryable entry, oldest mid first per channel.
        Entries stay on disk until ack(); a restart re-offers everything."""
        out: list[dict] = []
        for k, rec in self._entries.items():
            if rec.get("dead") or k in self._leased or not self._due(rec):
                continue
            out.append(dict(rec))
        for r in out:
            self._leased.add(self.key(r))

        def _mid(r: dict) -> int:
            try:
                return int(r.get("mid") or 0)
            except (TypeError, ValueError):
                return 0
        out.sort(key=lambda r: (str(r.get("cid") or ""), _mid(r)))
        return out

    def pending_min(self, cid: str) -> int | None:
        """Smallest undelivered (non-dead) CREATE mid in a channel — the
        cursor containment bound and the ordered-delivery check."""
        vals: list[int] = []
        for rec in self._entries.values():
            if str(rec.get("cid")) != str(cid) or rec.get("dead"):
                continue
            if (rec.get("kind") or "create") != "create":
                continue
            try:
                vals.append(int(rec.get("mid") or ""))
            except (TypeError, ValueError):
                continue
        return min(vals) if vals else None

    def counts(self) -> tuple[int, int]:
        """(pending, dead) — the status line's visibility numbers."""
        dead = sum(1 for r in self._entries.values() if r.get("dead"))
        return len(self._entries) - dead, dead

    def advance(self, cid: str, mid: str) -> None:
        """Move a channel's cursor forward (never backward — snowflakes sort),
        CONTIGUOUSLY: never past the oldest still-undelivered create, so a
        later success cannot hide an earlier failure from gap recovery."""
        if not mid:
            return
        try:
            m = int(mid)
        except (TypeError, ValueError):
            return
        pm = self.pending_min(cid)
        if pm is not None and pm <= m:
            m = pm - 1
        cur = self.cursors.get(cid)
        try:
            if cur is None or m > int(cur):
                self.cursors[cid] = str(m)
                self.cursors_path.write_text(json.dumps(self.cursors), encoding="utf-8")
        except ValueError:
            pass
        except OSError:
            self.io_errors += 1


def mirror_record(msg: dict, source_name: str | None,
                  guild_name: str | None = None) -> dict:
    """One message -> the mirror row the app stores (full text + image URLs) —
    the source's own history the analyst can search ('bought NVDA' in the
    morning, 'sold 40%' in the afternoon are one story).

    Field PRESENCE is preserved (Codex review G4, 2026-09-09): a partial
    MESSAGE_UPDATE that omits `content`/`attachments` sends text/images as
    None ("absent — keep what you have"), which is different from an explicit
    empty string/list ("the source cleared it")."""
    author = msg.get("author") or {}
    has_text = ("content" in msg) or bool(msg.get("embeds"))
    has_media = ("attachments" in msg) or bool(msg.get("embeds"))
    return {"id": str(msg.get("id") or ""),
            "channelId": str(msg.get("channel_id") or ""),
            "source": source_name, "guild": guild_name,
            "author": describe_author(msg),
            "authorId": str(author.get("id") or "") or None,
            "isBot": bool(author.get("bot")),
            "text": flatten_message(msg) if has_text else None,
            "images": collect_images(msg) if has_media else None,
            "postedAt": str(msg.get("timestamp") or ""),
            "editedAt": str(msg.get("edited_timestamp") or "")}


class Gateway:
    def __init__(self, token: str, api: str, session_token: str, log_path: Path,
                 *, ingest: bool, dump: bool, bots_only: bool,
                 author_id: str, channel_id: str, include_self: bool = False,
                 status_minutes: float = 15.0, all_dms: bool = False,
                 backfill: int = 25, workers: int = 6) -> None:
        self.token = token
        self.api = api
        self.session_token = session_token
        self.log_path = log_path
        self.ingest = ingest
        self.dump = dump
        self.bots_only = bots_only
        self.all_dms = all_dms
        self.author_id = author_id
        self.channel_id = channel_id
        self.include_self = include_self
        self.status_minutes = status_minutes
        self.user_id = ""
        self.seen_count = 0
        self._watch: dict[str, dict] = {}   # channelId -> watch entry (the allowlist)
        # EM method ingestion (docs/techniques/enhanced-market/INGESTION-PLAN.md): a
        # SEPARATE channel set forwarded to EM's inbox. Independent of the tip
        # allowlist above - a channel may be in both, and EM never changes tip behavior.
        self._em: dict[str, dict] = {}
        self._em_loaded = False
        self._watch_loaded = False
        self.backfill = max(0, int(backfill))   # per-channel history mirrored on startup
        self._backfilled_ids = ""               # watch fingerprint last backfilled
        self._http = None                   # shared client for catalog/watch calls
        self._seq: int | None = None
        self._hb_interval = 41.25
        self._acked = True
        self._started = time.time()
        # gateway envelope (2026-09-09, GATEWAY-PLAN.md): receive-path stays
        # hot — matched messages are enqueued and WORKERS do all downstream I/O
        self._store = GatewayStore(self.log_path.parent)
        self._queue: asyncio.Queue | None = None
        self._chan_locks: dict[str, asyncio.Lock] = {}
        self._dropped = 0
        # W1.5 (2026-10-02 Tips review): the per-channel lock is held only until the app has RECORDED the signal
        # (the ingest asks for `asyncAppraisal` - the analyst runs after the app answers), so one slow appraisal no
        # longer queues the next message; 6 workers keep a burst across channels moving (was 2)
        self.workers = max(1, int(workers))
        self.async_appraisal = True
        # EOD-01 (2026-09-14): LIVENESS is a first-class fact. A user-token
        # session receives dispatch frames continuously (presence, typing,
        # messages across every guild); a connected socket that delivers no
        # frame for `idle_seconds` is a stuck pipe whatever the heartbeat says
        # — the 12:35–16:12 ET silence today (26 RTH messages first seen after
        # the close) left no trace because the console was the only log.
        self.idle_seconds = 180.0
        self._connected_at: float | None = None
        self._last_frame: float | None = None       # any frame from Discord
        self._last_dispatch: float | None = None    # any DISPATCH (t) frame
        self._last_message: float | None = None     # a matched MESSAGE_CREATE/UPDATE
        self._chan_last: dict[str, dict] = {}       # cid -> {at, mid, source}
        self._reconnects = 0
        self._idle_reconnects = 0
        self._recovering = False
        # 2026-12-18: a refused login (close 4004 etc.) used to read "connected" all
        # day - sticky until a READY proves the session is accepted again
        self._auth_error: str | None = None
        self.status_path = Path.cwd() / "gateway_status.json"

    async def run(self) -> None:
        import websockets
        backoff = 1.0
        while True:
            try:
                async with websockets.connect(GATEWAY, max_size=8 * 1024 * 1024) as ws:
                    await self._session(ws)
                backoff = 1.0
            except Exception as exc:
                self._reconnects += 1
                self._connected_at = None
                if is_auth_failure(exc):
                    self._auth_error = "Discord rejected the session. Automatic retries stopped."
                    self._write_status(state="auth-failed", note=self._auth_error)
                    print("[gateway] authorization refused. Intake stopped.")
                    return
                else:
                    self._write_status(state="disconnected", note=str(exc)[:200])
                print(f"[gateway] disconnected: {exc}; reconnecting in {backoff:.0f}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _session(self, ws) -> None:
        import httpx
        hello = json.loads(await ws.recv())
        if hello.get("op") != OP_HELLO:
            raise RuntimeError(f"expected HELLO, got op {hello.get('op')}")
        self._hb_interval = hello["d"]["heartbeat_interval"] / 1000.0
        self._acked = True
        self._connected_at = time.time()
        self._last_frame = time.time()
        hb = asyncio.create_task(self._heartbeat(ws))
        status = asyncio.create_task(self._status_loop())
        idle = asyncio.create_task(self._idle_watchdog(ws))
        live = asyncio.create_task(self._liveness_loop())
        await ws.send(json.dumps(_identify(self.token)))
        print(f"[gateway] connected; heartbeat every {self._hb_interval:.1f}s; "
              f"{'DUMP only' if not self.ingest else 'ingesting to ' + self.api}")
        headers = {"Authorization": f"Bearer {self.session_token}"} if self.session_token else {}
        poll = peek = None
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                self._http = http
                self._queue = asyncio.Queue(500)
                workers = [asyncio.create_task(self._worker(http, headers))
                           for _ in range(self.workers)]
                retry = asyncio.create_task(self._retry_loop(http, headers))
                poll = asyncio.create_task(self._watch_loop(http, headers))
                peek = asyncio.create_task(self._peek_loop(http, headers))
                async for raw in ws:
                    await self._on_frame(json.loads(raw), http, headers)
        finally:
            hb.cancel()
            status.cancel()
            # these two outlived every session before 2026-12-18: each reconnect
            # leaked a liveness writer that kept reporting "connected"
            idle.cancel()
            live.cancel()
            if poll:
                poll.cancel()
            if peek:
                peek.cancel()
            for w in locals().get("workers") or []:
                w.cancel()
            if locals().get("retry"):
                retry.cancel()
            # queued-but-undelivered envelopes are still pending in the ledger
            # (write-ahead accept); release their leases so the NEXT session's
            # retry loop re-offers them instead of leaking them with the queue
            self._store.release_all()

    async def _peek_loop(self, http, headers) -> None:
        """Serve the UI's 'show last message' tests: poll the app for pending
        channel ids, fetch each channel's most recent message via Discord REST
        (read-only), and post the preview back."""
        while True:
            try:
                r = await http.get(f"{self.api}/api/tip/discord/peek-pending", headers=headers)
                cids = (r.json() or {}).get("channelIds") or [] if r.status_code == 200 else []
            except Exception:
                cids = []
            for cid in cids:
                res = await self._fetch_last_message(http, str(cid))
                try:
                    await http.post(f"{self.api}/api/tip/discord/peek-result",
                                    headers=headers, json={"channelId": str(cid), **res})
                except Exception:
                    pass
            # 'process last message as a tip' requests (ingest, not just preview)
            try:
                r = await http.get(f"{self.api}/api/tip/discord/process-pending", headers=headers)
                procs = (r.json() or {}).get("channelIds") or [] if r.status_code == 200 else []
            except Exception:
                procs = []
            for cid in procs:
                await self._process_channel(http, headers, str(cid))
            await asyncio.sleep(2.5)

    async def _fetch_last_message(self, http, channel_id: str) -> dict:
        try:
            r = await http.get(
                f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=1",
                headers={"Authorization": self.token}, timeout=20)
            if r.status_code == 403:
                return {"error": "no access to this channel"}
            if r.status_code != 200:
                return {"error": f"discord {r.status_code}"}
            msgs = r.json() or []
            if not msgs:
                return {"error": "no messages yet"}
            m = msgs[0]
            text = flatten_message(m)
            imgs = collect_images(m)
            if not text and imgs:
                text = f"[image] {imgs[0].split('/')[-1][:40]}"
            return {"text": text[:400], "author": describe_author(m),
                    "messageAt": str(m.get("timestamp") or "")}
        except Exception as exc:
            return {"error": str(exc)[:200]}

    async def _mirror(self, http, headers, records: list[dict]) -> bool:
        """Store messages in the app's mirror (the analyst's searchable source
        history). STATUS-CHECKED (gateway envelope 2026-09-09) — the audit
        found failures silently suppressed; callers spool on False."""
        records = [r for r in records if r.get("id")]
        if not records:
            return True
        try:
            r = await http.post(f"{self.api}/api/tip/discord/messages", headers=headers,
                                json={"messages": records})
            return r.status_code == 200
        except Exception:
            return False

    async def _fetch_messages(self, http, cid: str, *, limit: int = 100,
                              before: str | None = None,
                              after: str | None = None) -> list[dict]:
        url = f"https://discord.com/api/v10/channels/{cid}/messages?limit={min(100, limit)}"
        if before:
            url += f"&before={before}"
        if after:
            url += f"&after={after}"
        try:
            r = await http.get(url, headers={"Authorization": self.token}, timeout=20)
            return r.json() if r.status_code == 200 else []
        except Exception:
            return []

    @staticmethod
    def _msg_age_days(msg: dict) -> float:
        try:
            ts = dt.datetime.fromisoformat(str(msg.get("timestamp") or "").replace("Z", "+00:00"))
            return (dt.datetime.now(dt.timezone.utc) - ts).total_seconds() / 86400
        except ValueError:
            return 0.0

    async def _onboard_channel(self, http, headers, cid: str, entry: dict,
                               days: int, st: dict) -> int:
        """Backfill one channel's history back `days` days (paginated, oldest
        continues from what the mirror already holds — never re-downloads)."""
        oldest_at = st.get("oldestAt")
        if oldest_at:
            try:
                oa = dt.datetime.fromisoformat(str(oldest_at).replace("Z", "+00:00"))
                if (dt.datetime.now(dt.timezone.utc) - oa).days >= days:
                    return 0                    # already covered that far back
            except ValueError:
                pass
        src = entry.get("sourceName") or "auto"
        guild = entry.get("guildName") or None
        before = st.get("oldestId")             # extend OLDER than what we hold
        total = 0
        for _page in range(40):                 # hard cap ~4000 msgs per channel
            msgs = await self._fetch_messages(http, cid, limit=100, before=before)
            if not msgs:
                break
            await self._mirror(http, headers,
                               [mirror_record(m, src, guild) for m in msgs])
            total += len(msgs)
            before = str(msgs[-1].get("id") or "")
            if self._msg_age_days(msgs[-1]) >= days or len(msgs) < 100 or not before:
                break
            await asyncio.sleep(1.0)            # gentle on the REST API
        return total

    async def _backfill_watched(self, http, headers) -> None:
        """Mirror history for every WATCHED channel once per run: channels with
        `onboardDays` get a paginated backfill that many days deep (<= 90,
        raised from 17 for the historical-tips experiment, KNOWLEDGE plan
        Phase 1); the rest get the recent --backfill messages as a baseline
        when the mirror holds nothing for them yet."""
        try:
            r = await http.get(f"{self.api}/api/tip/discord/mirror-stats", headers=headers)
            stats = r.json() if r.status_code == 200 else {}
        except Exception:
            stats = {}
        total = 0
        for cid, entry in list(self._watch.items()):
            st = stats.get(str(cid)) or {}
            days = min(90, max(0, int(entry.get("onboardDays") or 0)))
            if days > 0:
                n = await self._onboard_channel(http, headers, cid, entry, days, st)
                if n:
                    print(f"[gateway] onboarded {entry.get('sourceName') or cid}: "
                          f"{n} message(s), ~{days}d deep")
                total += n
            elif not st.get("count") and self.backfill > 0:
                msgs = await self._fetch_messages(http, cid, limit=self.backfill)
                if msgs:
                    await self._mirror(http, headers,
                                       [mirror_record(m, entry.get("sourceName") or "auto",
                                                      entry.get("guildName") or None)
                                        for m in msgs])
                    total += len(msgs)
            await asyncio.sleep(0.7)
        if total:
            print(f"[gateway] mirror updated: {total} message(s) across "
                  f"{len(self._watch)} watched channel(s)")

    async def _recover_gaps(self, http, headers) -> None:
        """Forward-cursor gap check: for every watched OR EM-forwarded channel
        with a cursor (Codex G3 — EM-only channels recover too), enqueue the
        messages Discord holds AFTER it (<=3 pages), oldest first. A capped
        recovery is safe AND visible: the cursor only advances contiguously as
        those messages deliver, so the next reconnect continues where this one
        stopped."""
        # the watch/EM lists may not be loaded yet on the very first READY
        for _ in range(20):
            if self._watch_loaded and self._em_loaded:
                break
            await asyncio.sleep(1.0)
        recovered = 0
        for cid in sorted(set(self._watch) | set(self._em)):
            cur = self._store.cursors.get(cid)
            if not cur:
                continue
            after = cur
            for page in range(3):
                msgs = await self._fetch_messages(http, cid, limit=100, after=after)
                if not msgs:
                    break
                msgs.sort(key=lambda m: int(m.get("id") or 0))   # oldest first
                for m in msgs:
                    m.setdefault("channel_id", cid)
                    self._enqueue("create", m)
                    recovered += 1
                after = str(msgs[-1].get("id") or "")
                if len(msgs) < 100 or not after:
                    break
                if page == 2:
                    print(f"[gateway] gap recovery CAPPED at 3 pages for {cid} — "
                          f"the contiguous cursor continues it next reconnect")
                await asyncio.sleep(0.7)
        if recovered:
            print(f"[gateway] gap recovery: {recovered} message(s) enqueued "
                  f"from cursors after (re)connect")

    async def _watch_loop(self, http, headers) -> None:
        """Poll the app for the watchlist (the allowlist). Empty = manual flags
        decide; non-empty = ingest only channels the user enabled in the UI."""
        while True:
            try:
                r = await http.get(f"{self.api}/api/tip/discord/watch", headers=headers)
                if r.status_code == 200:
                    entries = (r.json() or {}).get("watch") or []
                    self._watch = {str(e["channelId"]): e for e in entries
                                   if e.get("enabled") and e.get("channelId")}
                    if not self._watch_loaded:
                        self._watch_loaded = True
                        print(f"[gateway] watchlist: {len(self._watch)} source(s) enabled"
                              + ("" if self._watch else " (none yet — pick them in the app, "
                                 "Tips > Sources > Discord)"))
                    ids = ",".join(sorted(self._watch))
                    if self._watch and ids != self._backfilled_ids:
                        # first load AND whenever the user adds a source: onboard it
                        self._backfilled_ids = ids
                        asyncio.create_task(self._backfill_watched(http, headers))
            except Exception:
                pass
            # EM ingestion channel set (best-effort; the app owns the list)
            try:
                r = await http.get(f"{self.api}/api/technique/ingest/channels", headers=headers)
                if r.status_code == 200:
                    d = r.json() or {}
                    chans = d.get("channels") or [] if d.get("enabled", True) else []
                    self._em = {str(c["channelId"]): c for c in chans if c.get("channelId")}
                    if not self._em_loaded:
                        self._em_loaded = True
                        print(f"[gateway] EM ingestion: {len(self._em)} channel(s) forwarded to the method inbox")
            except Exception:
                pass
            await asyncio.sleep(30)

    async def _report_catalog(self, ready_d, http, headers) -> None:
        try:
            cat = build_catalog(ready_d)
            await http.post(f"{self.api}/api/tip/discord/catalog", headers=headers, json=cat)
            nch = sum(len(g["channels"]) for g in cat["guilds"])
            print(f"[gateway] reported catalog: {len(cat['dms'])} DM(s), "
                  f"{len(cat['guilds'])} server(s), {nch} channel(s) — pick sources in the app")
        except Exception as exc:
            print(f"[gateway] catalog report failed: {exc}")

    async def _status_loop(self) -> None:
        """Periodic proof-of-life so a quiet window is distinguishable from a
        dead one ('is it working?' — user, 2026-08-28)."""
        if self.status_minutes <= 0:
            return
        while True:
            await asyncio.sleep(self.status_minutes * 60)
            mins = (time.time() - self._started) / 60
            pending, dead = self._store.counts()
            extra = ""
            if pending or dead or self._dropped or self._store.io_errors:
                extra = (f"; ledger: {pending} pending, {dead} dead"
                         f"{f', {self._dropped} overflow deferral(s)' if self._dropped else ''}"
                         f"{f', {self._store.io_errors} spool IO error(s)' if self._store.io_errors else ''}")
            print(f"[{dt.datetime.now():%H:%M:%S}] listening ({mins:.0f} min up, "
                  f"{self.seen_count} matching DM(s) so far{extra})")

    async def _idle_watchdog(self, ws) -> None:
        """EOD-01: no frame at all for `idle_seconds` on a connected socket =
        a stuck pipe (heartbeat ACKs alone are not proof of delivery). Close
        it; `run()` reconnects and READY's gap recovery refetches what each
        watched channel posted past its cursor."""
        while True:
            await asyncio.sleep(15)
            last = self._last_frame or self._connected_at or time.time()
            idle = time.time() - last
            if idle > float(self.idle_seconds):
                self._idle_reconnects += 1
                self._write_status(state="idle-reconnect", note=f"no frame for {idle:.0f}s")
                print(f"[gateway] no frame from Discord for {idle:.0f}s — forcing reconnect (idle watchdog)")
                await ws.close(code=4000)
                return

    async def _liveness_loop(self) -> None:
        while True:
            if self._auth_error:
                self._write_status(state="auth-failed", note=self._auth_error)
            else:
                self._write_status(state="connected")
            await asyncio.sleep(30)

    def _write_status(self, *, state: str, note: str = "") -> None:
        """`gateway_status.json` next to the cursors: the app's
        /api/tip/intake/liveness reads it — the console is not a record."""
        try:
            pending, dead = self._store.counts()
        except Exception:
            pending = dead = None
        now = time.time()
        doc = {"pid": os.getpid(), "at": dt.datetime.now(dt.timezone.utc).isoformat(), "state": state,
               "note": note, "connectedAt": self._iso(self._connected_at),
               "lastFrameAt": self._iso(self._last_frame), "lastDispatchAt": self._iso(self._last_dispatch),
               "lastMessageAt": self._iso(self._last_message),
               "frameAgeS": (round(now - self._last_frame, 1) if self._last_frame else None),
               "seenCount": self.seen_count, "reconnects": self._reconnects,
               "idleReconnects": self._idle_reconnects, "recovering": self._recovering,
               "ledger": {"pending": pending, "dead": dead, "dropped": self._dropped},
               "watched": len(self._watch), "channels": self._chan_last,
               "idleSeconds": self.idle_seconds, "heartbeatS": self._hb_interval}
        try:
            tmp = self.status_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(doc), encoding="utf-8")
            os.replace(tmp, self.status_path)
        except Exception:
            pass

    @staticmethod
    def _iso(t: float | None) -> str | None:
        return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat() if t else None

    async def _heartbeat(self, ws) -> None:
        # jittered first beat per the docs, then every interval; drop the link
        # if a beat goes un-ACKed (zombied connection)
        await asyncio.sleep(self._hb_interval * random.random())
        while True:
            if not self._acked:
                print("[gateway] heartbeat not ACKed — forcing reconnect")
                await ws.close(code=4000)
                return
            self._acked = False
            await ws.send(json.dumps({"op": OP_HEARTBEAT, "d": self._seq}))
            await asyncio.sleep(self._hb_interval)

    async def _on_frame(self, data: dict, http, headers) -> None:
        op = data.get("op")
        if data.get("s") is not None:
            self._seq = data["s"]
        self._last_frame = time.time()
        if op == OP_DISPATCH:
            self._last_dispatch = self._last_frame
        if op == OP_HEARTBEAT_ACK:
            self._acked = True
            return
        if op == OP_HEARTBEAT:
            self._acked = True  # server asked us to beat now; loop will
            return
        if op in (OP_RECONNECT, OP_INVALID_SESSION):
            raise RuntimeError(f"server asked to reconnect (op {op})")
        if op != OP_DISPATCH:
            return
        t = data.get("t")
        if t == "READY":
            self._auth_error = None
            u = (data["d"].get("user") or {})
            self.user_id = str(u.get("id") or "")
            print(f"[gateway] READY as {u.get('username')} "
                  f"({len(data['d'].get('private_channels') or [])} DM channels)")
            await self._report_catalog(data["d"], http, headers)
            # gap recovery (gateway envelope): a reconnect re-identifies with no
            # session resume — fetch what each watched channel posted past its
            # cursor while we were dark, oldest first, through the same queue
            self._recovering = True
            asyncio.create_task(self._recover_gaps(http, headers))
            print("[gateway] listening.")
            return
        if t == "MESSAGE_CREATE":
            self._enqueue("create", data["d"])
            return
        if t == "MESSAGE_UPDATE":
            # edits are revisions with an explicit policy (GATEWAY-PLAN.md):
            # mirror upsert + journal, NEVER auto re-extracted
            self._enqueue("update", data["d"])
            return
        if t == "MESSAGE_DELETE":
            # Delivery B: a deletion on an EM channel is a TOMBSTONE revision for EM's inbox (history kept,
            # nothing re-owned). The tips mirror/intake does not consume deletions (out of scope here).
            self._enqueue("delete", data["d"])
            return

    def _match(self, msg: dict, is_dm: bool, author: dict, is_self: bool):
        """(should_ingest, source_name). The WATCHLIST is the allowlist; manual
        flags are testing overrides. Default (no flags, empty watchlist) matches
        nothing — personal DMs never leak in."""
        cid = str(msg.get("channel_id"))
        if self.channel_id:                       # explicit single-channel test
            return (cid == self.channel_id, "auto")
        if self.author_id:                        # explicit single-author test
            return (str(author.get("id")) == self.author_id, "auto")
        entry = self._watch.get(cid)              # the UI-chosen allowlist
        if entry:
            if entry.get("botsOnly") and not author.get("bot"):
                if not (self.include_self and is_self):
                    return (False, None)
            return (True, entry.get("sourceName") or "auto")
        if self.include_self and is_self and is_dm:   # DM-yourself self test
            return (True, "auto")
        if self.bots_only:                        # legacy: all bot DMs
            return (is_dm and bool(author.get("bot")), "auto")
        if self.all_dms:                          # legacy: every DM
            return (is_dm, "auto")
        return (False, None)                      # allowlist default: no match

    def _enqueue(self, kind: str, msg: dict) -> None:
        """Receive-path half: match cheaply, envelope, hand to the workers.
        NEVER blocks and NEVER awaits — heartbeat ACKs stay instant however
        slow downstream is (the audit's zombie-connection path)."""
        cid = str(msg.get("channel_id") or "")
        mid = str(msg.get("id") or "")
        is_dm = msg.get("guild_id") is None
        author = msg.get("author") or {}
        is_self = bool(self.user_id and str(author.get("id")) == self.user_id)
        em_entry = self._em.get(cid)
        if kind == "create":
            matched, source_name = self._match(msg, is_dm, author, is_self)
        elif kind == "delete":
            matched, source_name = False, None       # deletions: EM only (tips never consume them)
        else:
            matched, source_name = (cid in self._watch), None
        if not matched and em_entry is None:
            return
        if kind in ("update", "delete") and not mid:
            return
        env = {"kind": kind, "cid": cid, "mid": mid, "isDM": is_dm,
               "self": is_self, "source": source_name, "msg": msg,
               "em": bool(em_entry) and kind in ("create", "update", "delete"), "matched": bool(matched),
               "seq": self._seq,                       # the RECEIPT's ordering key (Delivery B); persisted with the spool
               "attempts": 0}
        # write-ahead ACCEPTANCE (Codex G2): durable before RAM — a hard kill
        # between here and delivery loses nothing. A duplicate of a key that
        # already has an owner queued/in flight updates the ledger but does
        # NOT queue a second concurrent owner (Codex B2).
        if self._store.accept(env):
            return
        if self._queue is None:
            self._store.release(env)     # the retry loop offers it once running
            return
        try:
            self._queue.put_nowait(env)
        except asyncio.QueueFull:
            self._dropped += 1
            self._store.release(env)     # stays pending on disk; retry loop delivers
            print(f"[gateway] ! queue full — envelope {env['cid']}:{env['mid']} "
                  f"deferred to the durable spool ({self._dropped} deferral(s) so far)")

    async def _worker(self, http, headers) -> None:
        """Drain the queue through _deliver (lease/ack lifecycle inside)."""
        while True:
            env = await self._queue.get()
            try:
                await self._deliver(http, headers, env)
            finally:
                self._queue.task_done()

    async def _deliver(self, http, headers, env: dict) -> bool:
        """One delivery attempt with the full ledger lifecycle: in-channel
        ORDER held (an older undelivered create defers this one), ACK only
        after the destination(s) succeeded, cursor advanced contiguously,
        failure spooled, cancellation released (stays pending). Returns True
        only when the envelope was acknowledged."""
        cid = str(env.get("cid") or "")
        lock = self._chan_locks.setdefault(cid, asyncio.Lock())
        async with lock:
            # ordering: never let this envelope overtake an older undelivered
            # create in its channel (a close must not beat its failed open)
            try:
                own = int(env.get("mid") or 0)
            except (TypeError, ValueError):
                own = 0
            pm = self._store.pending_min(cid)
            older_pending = pm is not None and own and (
                pm < own or ((env.get("kind") or "create") in ("update", "delete") and pm <= own))
            if older_pending:
                self._store.release(env)     # retry loop replays in (cid, mid) order
                return False
            try:
                await self._process_envelope(http, headers, env)
            except asyncio.CancelledError:
                self._store.release(env)     # still pending: restart re-offers it
                raise
            except Exception as exc:
                self._store.spool(env, str(exc))
                print(f"    ! delivery failed (spooled, attempt "
                      f"{int(env.get('attempts') or 0) + 1}): {str(exc)[:120]}")
                return False
            self._store.ack(env)
            if (env.get("kind") or "create") not in ("update", "delete"):
                self._store.advance(cid, str(env.get("mid") or ""))
            return True

    async def _retry_loop(self, http, headers) -> None:
        """Replay the durable ledger every 60s (app-unavailable case), oldest
        first per channel; a channel stops at its first still-failing entry so
        order is preserved. Entries dead after GatewayStore.MAX_ATTEMPTS stay
        on disk marked dead=true (counted in the status line)."""
        await asyncio.sleep(5)               # pick up a previous run's backlog fast
        while True:
            failed: set[str] = set()
            for env in self._store.drain_spool():
                if env.get("cid") in failed:
                    self._store.release(env)     # keep order behind the failure
                    continue
                ok = await self._deliver(http, headers, env)
                if not ok:
                    failed.add(env.get("cid"))
            await asyncio.sleep(60)

    async def _process_envelope(self, http, headers, env: dict) -> None:
        """Worker half: everything the old receive path did inline, plus
        revisions. Raises on delivery failure (the caller spools); returning
        normally means every destination succeeded — the caller ACKs and
        advances the cursor (Codex G2/G3: no state changes on failure here)."""
        msg, cid, mid = env["msg"], env["cid"], env["mid"]
        entry = self._watch.get(cid) or {}
        source_name = env.get("source") or entry.get("sourceName") or "auto"
        if env["kind"] == "delete":
            if env.get("em") and not env.get("emDone"):
                await self._em_forward(http, headers, msg, self._em.get(cid) or {}, kind="delete", seq=env.get("seq"))
                env["emDone"] = True
            return                                    # deletions never reach the tips mirror/intake
        if env["kind"] == "update" and env.get("em") and not env.get("emDone"):
            # Delivery B: an EDIT on an EM channel is a new source revision for EM's inbox (kind=update);
            # independent of the tips mirror below, RAISES on failure like the create path
            await self._em_forward(http, headers, msg, self._em.get(cid) or {}, kind="update", seq=env.get("seq"))
            env["emDone"] = True
        if env["kind"] == "update" and not env.get("matched"):
            return                                    # an EM-only channel: the tips mirror/intake never sees it
        if env["kind"] == "update":
            ok = await self._mirror(http, headers,
                                    [mirror_record(msg, source_name,
                                                   entry.get("guildName") or None)])
            if not ok:
                raise RuntimeError("mirror upsert failed for edit")
            r = await http.post(f"{self.api}/api/tip/discord/message-edited",
                                headers=headers,
                                json={"messageId": mid,
                                      "editedAt": str(msg.get("edited_timestamp") or ""),
                                      "text": flatten_message(msg)[:2000]})
            if r.status_code != 200:
                raise RuntimeError(f"message-edited HTTP {r.status_code}")
            print(f"[{dt.datetime.now():%H:%M:%S}] EDIT in {source_name}: mirror revised "
                  f"(policy: never auto re-extracted)")
            return
        if env.get("em") and not env.get("emDone"):
            # EM method inbox (independent of tips). RAISES on failure (Codex
            # G3 — a 503 must not be acknowledged); emDone persists with the
            # spooled envelope so a tips-side retry never re-delivers to EM.
            await self._em_forward(http, headers, msg, self._em.get(cid) or {}, seq=env.get("seq"))
            env["emDone"] = True
        if not env.get("matched"):
            return
        text = flatten_message(msg)
        images = collect_images(msg)
        self.seen_count += 1
        self._last_message = time.time()
        self._chan_last[str(cid)] = {"at": dt.datetime.now(dt.timezone.utc).isoformat(),
                                     "mid": str(msg.get("id") or ""),
                                     "posted": str(msg.get("timestamp") or ""),
                                     "source": str(env.get("source") or "")}
        rec = {"at": dt.datetime.now(dt.timezone.utc).isoformat(),
               "channelId": cid, "isDM": env.get("isDM"),
               "author": describe_author(msg), "authorId": (msg.get("author") or {}).get("id"),
               "text": text, "images": images, "self": bool(env.get("self"))}
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        shape = f"{len(text)} chars" + (f" + {len(images)} image(s)" if images else "")
        print(f"[{dt.datetime.now():%H:%M:%S}] DM from {rec['author']} ({shape}): "
              f"{text[:110]!r}")
        # every matched message joins the mirror (the analyst's source history),
        # ingested or not — follow-ups like "sold 40%" rarely extract as tips
        ok = await self._mirror(http, headers, [mirror_record(msg, source_name,
                                                              entry.get("guildName") or None)])
        if not ok:
            raise RuntimeError("mirror store failed")
        # context channels (KNOWLEDGE plan C1): mirrored, never auto-intake
        if (entry.get("mode") or "tips") == "context":
            print("    -> context channel: mirrored only (no tip intake)")
            return
        if not self.ingest:
            return
        out = await self._ingest_message(http, headers, msg, source_name)
        if not out.get("ok"):
            raise RuntimeError(str(out.get("error") or out.get("note") or "ingest failed")[:200])

    async def _em_forward(self, http, headers, msg: dict, entry: dict, *, kind: str = "create",
                          seq: int | None = None) -> None:
        """EM method ingestion: post the message to EM's own inbox. Read-only
        toward Discord; never touches the tip mirror/intake. Failures RAISE
        (Codex G3) so the caller spools + retries instead of acknowledging."""
        rec = mirror_record(msg, None, entry.get("guildName") or None)
        rec["channelName"] = entry.get("label") or ""
        # the video link often lives in an embed card or a video attachment, not the
        # text - surface every URL so EM's link detection sees it
        extra: list[str] = []
        for e in msg.get("embeds") or []:
            for u in (e.get("url"), (e.get("video") or {}).get("url"), (e.get("provider") or {}).get("url")):
                if u and u not in rec["text"] and u not in extra:
                    extra.append(str(u))
        for a in msg.get("attachments") or []:
            u = a.get("url") or ""
            if u and str(a.get("content_type") or "").startswith(("video/", "audio/")) and u not in extra:
                extra.append(str(u))
        if extra:
            rec["text"] = (rec["text"] + "\n" + "\n".join(extra)).strip()
        rec["kind"] = kind
        rec["gatewaySeq"] = seq if seq is not None else self._seq   # the receipt's key, not the worker's clock
        if kind == "create":
            rec["text"] = rec.get("text") or ""       # EM inbox wants a string, not absence
            rec["images"] = rec.get("images") or []
        # an update keeps None for fields absent from the partial payload (Delivery B contract 1)
        r = await http.post(f"{self.api}/api/technique/ingest/message", headers=headers,
                            json=rec, timeout=60)
        if r.status_code != 200:
            print(f"    ! EM forward HTTP {r.status_code} — spooled for retry")
            raise RuntimeError(f"EM forward HTTP {r.status_code}")
        out = r.json() or {}
        tag = "dup" if out.get("duplicate") else f"{out.get('kind')}->{out.get('status')}"
        print(f"[{dt.datetime.now():%H:%M:%S}] EM #{rec['channelName'] or rec['channelId']}: "
              f"{tag} {flatten_message(msg)[:80]!r}")

    async def _ingest_message(self, http, headers, msg: dict, source_name: str, *,
                              async_appraisal: bool | None = None) -> dict:
        """Post one message (text + its supported attachment set) to
        /api/ingest/manual — the shared path for live alerts AND 'process last
        message'. Every attachment travels with a stable id and either its
        bytes or an explicit failed/skipped status (KFIN-07). Returns a
        summary of what the pipeline did (for the process-result report).
        `async_appraisal` (W1.5): the app answers once the signals are recorded and appraises in the background -
        the live path's default; 'process last message' passes False so its report carries the analyst's run."""
        text = flatten_message(msg)
        attachments = await fetch_attachments_for_ingest(http, collect_attachments(msg))
        has_bytes = any(a.get("dataUrl") for a in attachments)
        if not text.strip() and not attachments:
            # TERMINAL, not a failure (first live dead-letter, 2026-09-09): a
            # sticker/reaction-only post has nothing to extract, ever — the
            # message is already mirrored, so this delivery is COMPLETE. An
            # ok:False here made the ledger burn 5 retries and dead-letter it
            # as if a real tip had been lost.
            print("    -> nothing to ingest (no text, no image) — mirrored only")
            return {"ok": True, "signals": [],
                    "note": "nothing to ingest — no text and no image (mirrored only)"}
        if not text.strip() and not has_bytes:
            # images exist but none could be fetched: the app still records the
            # message with its coverage manifest (every attachment explicit as
            # failed/skipped) — a missing image is a fact on the record
            print(f"    -> {len(attachments)} attachment(s), none fetchable — "
                  "recording the coverage manifest only")
        try:
            body = {"text": text, "source_name": source_name or "auto",
                    "subject": f"discord: {describe_author(msg)}",
                    # gateway envelope: identity dedupes BEFORE extraction and
                    # the authoritative posting time beats model inference
                    "messageId": str(msg.get("id") or "") or None,
                    "postedAt": str(msg.get("timestamp") or "") or None,
                    "editedAt": str(msg.get("edited_timestamp") or "") or None,
                    "imageCount": len(attachments) or None,
                    "asyncAppraisal": bool(self.async_appraisal if async_appraisal is None else async_appraisal)}
            if attachments:
                body["attachments"] = [{k: v for k, v in a.items() if k != "url"}
                                       for a in attachments]
            r = await http.post(f"{self.api}/api/ingest/manual", headers=headers,
                                json=body, timeout=200)
            out = r.json() if r.status_code == 200 else {"error": r.text[:200]}
            if out.get("duplicate") and out.get("inFlight"):
                # the app holds a FRESH claim on this message (Codex A3): that
                # is acceptance, not completion — stay pending and retry; once
                # the claim goes stale the app resumes it on our retry
                print("    -> in flight in the app (fresh claim) — will retry to confirm")
                return {"ok": False,
                        "error": "content claimed but not yet processed — retrying"}
            n = len(out.get("signals") or [])
            print(f"    -> ingest {r.status_code}: {n} signal(s) "
                  f"src={out.get('source') or '?'} {out.get('error') or ''}")
            sigs = []
            for item in (out.get("signals") or []):
                s = item.get("signal") or {}
                print(f"       {s.get('ticker')} {s.get('direction')} "
                      f"{s.get('instrument')} [{s.get('status')}] id={s.get('id', '')[:8]}")
                sigs.append({"id": s.get("id"), "ticker": s.get("ticker"),
                             "status": s.get("status"),
                             "analystRunId": ((s.get("extraction") or {})
                                              .get("analyst") or {}).get("runId")})
            if r.status_code != 200:
                return {"ok": False, "error": f"ingest {r.status_code}: {out.get('error') or ''}"}
            if n == 0:
                return {"ok": True, "signals": [], "intakeRunId": out.get("intakeRunId") or "",
                        "note": out.get("note") or "the message did not extract as a trade tip"}
            return {"ok": True, "signals": sigs, "intakeRunId": out.get("intakeRunId") or ""}
        except Exception as exc:
            print(f"    -> ingest failed: {exc}")
            return {"ok": False, "error": f"ingest failed: {str(exc)[:200]}"}

    async def _process_channel(self, http, headers, channel_id: str) -> None:
        """'Process last message as a tip': fetch a channel's most recent message
        via REST, run it through the pipeline (source from the watchlist), and
        REPORT the outcome back to the app — a message that isn't a tip must not
        look like silence (user, 2026-08-28)."""
        async def report(res: dict) -> None:
            try:
                await http.post(f"{self.api}/api/tip/discord/process-result",
                                headers=headers, json={"channelId": str(channel_id), **res})
            except Exception:
                pass
        try:
            r = await http.get(
                f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=1",
                headers={"Authorization": self.token}, timeout=20)
            msgs = r.json() if r.status_code == 200 else []
            if r.status_code == 403:
                print(f"    ! process: no access to {channel_id}")
                return await report({"ok": False, "error": "no access to this channel"})
            if r.status_code != 200:
                print(f"    ! process: discord {r.status_code} for {channel_id}")
                return await report({"ok": False, "error": f"discord {r.status_code}"})
        except Exception as exc:
            print(f"    ! process fetch failed: {exc}")
            return await report({"ok": False, "error": f"fetch failed: {str(exc)[:200]}"})
        if not msgs:
            print(f"    ! process: no messages in {channel_id}")
            return await report({"ok": False, "error": "no messages in this channel yet"})
        entry = self._watch.get(str(channel_id)) or {}
        src = entry.get("sourceName") or "auto"
        print(f"[{dt.datetime.now():%H:%M:%S}] processing last message of {channel_id} as {src}")
        await self._mirror(http, headers,
                           [mirror_record(msgs[0], src, entry.get("guildName") or None)])
        res = await self._ingest_message(http, headers, msgs[0], src, async_appraisal=False)
        await report({"author": describe_author(msgs[0]),
                      "text": flatten_message(msgs[0])[:200], **res})


class _Tee:
    """stdout that also appends to a file (line-buffered, size-rotated)."""
    def __init__(self, console, path: Path, max_bytes: int = 20 * 1024 * 1024):
        self._console = console
        self._path = path
        self._max = max_bytes
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, text: str) -> int:
        try:
            self._console.write(text)
        except Exception:
            pass
        try:
            if self._path.exists() and self._path.stat().st_size > self._max:
                self._path.replace(self._path.with_suffix(self._path.suffix + ".1"))
            with self._path.open("a", encoding="utf-8") as f:
                f.write(text)
        except Exception:
            pass
        return len(text)

    def flush(self) -> None:
        try:
            self._console.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._console, name)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--api", default=os.environ.get("ZARGAR_API", API_DEFAULT))
    p.add_argument("--token", default=os.environ.get("ZARGAR_DISCORD_TOKEN", ""))
    p.add_argument("--session", default=os.environ.get("ZARGAR_SESSION", ""))
    p.add_argument("--log", default="discord_dms.jsonl")
    p.add_argument("--ingest", action="store_true", help="post DMs to the app (default: dump only)")
    p.add_argument("--dump", action="store_true", help="explicit dump-only (no ingest)")
    p.add_argument("--all-dms", action="store_true",
                   help="ignore the watchlist and ingest every DM (testing)")
    p.add_argument("--from-bots-only", action="store_true",
                   help="ingest all bot-authored DMs (legacy; prefer the watchlist)")
    p.add_argument("--author-id", default="", help="only this author id")
    p.add_argument("--channel-id", default="", help="only this channel id (opts into a channel, not just DMs)")
    p.add_argument("--include-self", action="store_true",
                   help="also ingest DMs YOU send to yourself (end-to-end self test)")
    p.add_argument("--backfill", type=int, default=25,
                   help="mirror this many recent messages per WATCHED channel on startup (0 = off)")
    p.add_argument("--status-minutes", type=float, default=15.0,
                   help="proof-of-life line every N minutes (0 = off)")
    p.add_argument("--workers", type=int, default=int(os.environ.get("ZARGAR_GATEWAY_WORKERS", "6") or 6),
                   help="delivery workers (W1.5: 6; per-channel order is kept by the channel lock)")
    p.add_argument("--sync-appraisal", action="store_true",
                   help="ask the app to appraise BEFORE answering (the pre-W1.5 behaviour; rollback)")
    p.add_argument("--idle-seconds", type=float, default=180.0,
                   help="force a reconnect when no frame arrives for this long (EOD-01; 0 = off)")
    p.add_argument("--log-file", default=os.environ.get("ZARGAR_GATEWAY_LOG", "logs/discord-gateway.log"),
                   help="append the console output here too (rotated at 20 MB; '' = console only)")
    p.add_argument("--no-auto-token", action="store_true",
                   help="do NOT auto-grab the token from the local Discord app")
    a = p.parse_args()
    if not a.token and not a.no_auto_token:
        try:
            from .discord_token import grab_token
            a.token = grab_token()
            print("[gateway] token auto-grabbed from the local Discord app")
        except Exception as exc:
            print(f"[gateway] could not auto-grab token ({exc})")
    if not a.token:
        print("No token: set ZARGAR_DISCORD_TOKEN, or let it auto-grab from the "
              "local Discord app (drop --no-auto-token).")
        sys.exit(2)
    if a.log_file:
        sys.stdout = _Tee(sys.stdout, Path(a.log_file))       # EOD-01: the console is not a record
    gw = Gateway(a.token, a.api, a.session, Path(a.log),
                 ingest=a.ingest and not a.dump, dump=a.dump,
                 bots_only=a.from_bots_only, author_id=a.author_id,
                 channel_id=a.channel_id, include_self=a.include_self,
                 status_minutes=a.status_minutes, all_dms=a.all_dms,
                 backfill=a.backfill, workers=a.workers)
    gw.async_appraisal = not a.sync_appraisal
    gw.idle_seconds = float(a.idle_seconds or 0) or 10 ** 9
    try:
        asyncio.run(gw.run())
    except KeyboardInterrupt:
        print("\n[gateway] stopped")


if __name__ == "__main__":
    main()
