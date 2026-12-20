"""Scout P3 orchestration: analyst lanes -> research books -> entries -> accounting -> daily report.

Schedule (ET, weekdays):
  07:00  scout_daily       (P1) EDGAR catch-up + S1/S2 screens + gates -> scout_candidates
  09:00  scout_verdicts    today's entry candidates that pass every pre-entry gate: masked packet, both
                           analyst lanes (budgeted), lane-book entries planned (pending), random twins drawn
  10:00 .. 11:30 every 15 min  scout_entry_HHMM  ordinary and limit plans
  11:45 .. 15:30 every 15 min  scout_limit_HHMM  limit plans only, before the session close
  16:30  scout_report      sync closed positions, after-cost lane P&L, LLM spend -> scout_reports

Research entries are BUY limit orders on SHADOW research books (sim executor - `Engine.executor_for`
never returns a broker for kind 'shadow'), every one through `OrderManager.place()` (RiskGate inside);
the fill is adopted by the shared durable position manager (`engine.position_manager.adopt`) with a
policy-as-data exit: fixed stop at fill - 2 x daily ATR (judged on the daily close + a resting GTC stop on
the sim executor), time stop after the hold, no trims. Kill switch / book halts are honoured
(`engine.trading_halted`). Journal: ScoutVerdict, ScoutBudgetStop, ScoutEntryAttempt, ScoutEntry,
ScoutGateResult (stage entry_attempt), ScoutDailyReport.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import math
from dataclasses import replace
from functools import partial
from typing import Any

from sqlalchemy import func, select

from ... import events as ev
from ...domain import new_id
from ...models import ManagedPositionRow, Order, ScoutCandidate, ScoutEntry, ScoutReport, ScoutVerdict, utcnow
from ...marketstructure import market_calendar as mcal
from . import agent_plan as ap
from . import analyst as an
from . import books as bk
from . import entry as er
from .form4 import ET
from .selection import CONTROL, DISCOVERY, PAPER_SOURCE, SIM_ONLY, TRAIL, WORKING
from .protection import link_issue, policy_variant, retryable
from .gates import overall
from .screens import S1_KIND, S1_UNCLASSIFIED_KIND, S2_KIND, add_sessions

PAPER_LANE = "paper"          # PLAN 9.10: entries on the configured paper book (agent.PAPER_BOOK)

log = logging.getLogger("zargar.scout.desk")
TECHNIQUE_ID = "scout"
RANDOM_KIND = "random"
AGENT_KINDS = ("agent_pick", "agent_random", "agent_screen", PAPER_SOURCE, *DISCOVERY.values())      # agent.py (PLAN section 9)
_TERMINAL = ("FILLED", "REJECTED", "REJECTED_RISK", "CANCELLED", "EXPIRED", "ERROR")


def pre_entry_status(gates: dict) -> str:
    """Every gate except the entry spread (judged live at 10:00 ET by the entry rule)."""
    return overall({k: v for k, v in (gates or {}).items() if k != "spread"})


def entry_dict(e: ScoutEntry) -> dict:
    return {"id": e.id, "candidateId": e.candidate_id, "book": e.book, "bookLabel": bk.lane_label(e.book),
            "portfolioId": e.portfolio_id, "ticker": e.ticker, "entryDate": e.entry_date,
            "holdSessions": e.hold_sessions, "status": e.status, "reason": e.reason,
            "attempts": e.attempts or [], "spreadPct": e.spread_pct, "orderId": e.order_id,
            "positionId": e.position_id, "qty": e.qty, "entryPrice": e.entry_price,
            "entryTs": e.entry_ts.isoformat() if e.entry_ts else None, "stopPrice": e.stop_price, "atr": e.atr,
            "exitPrice": e.exit_price, "exitTs": e.exit_ts.isoformat() if e.exit_ts else None,
            "exitReason": e.exit_reason, "grossPnl": e.gross_pnl, "fees": e.fees,
            "halfSpreadCost": e.half_spread_cost, "netPnl": e.net_pnl, "ordersFilled": e.orders_filled}


def verdict_dict(v: ScoutVerdict) -> dict:
    return {"id": v.id, "candidateId": v.candidate_id, "lane": v.lane, "model": v.model, "day": v.day,
            "status": v.status, "verdict": v.verdict, "conviction": v.conviction, "reason": v.reason,
            "reasons": v.reasons or [], "claims": v.claims or [], "droppedClaims": v.dropped_claims or [],
            "tokensIn": v.tokens_in, "tokensOut": v.tokens_out, "cacheRead": v.cache_read,
            "cacheWrite": v.cache_write, "costUsd": v.cost_usd, "latencyMs": v.latency_ms,
            "createdAt": v.created_at.isoformat() if v.created_at else None}


class ScoutDesk:
    def __init__(self, svc) -> None:
        self.svc = svc
        self.engine = svc.engine
        # injectable (tests): provider clients, live quote, filing text, issuer facts
        self.claude_client = None
        self.openai_client = None
        self.quote_of = self._quote_of
        self.filing_text = self._filing_text
        self.issuer_facts = self._issuer_facts
        self._budget_stopped: dict[tuple[str, str], bool] = {}
        self.fill_poll_s = 0.25
        self._entry_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._paper_alert = None

    def s(self, key, default=None):
        return self.svc.s(key, default)

    # ------------------------------------------------------------------ schedule
    def rule(self) -> er.EntryRule:
        return er.EntryRule(start=str(self.s("entry_start", "10:00")), end=str(self.s("entry_end", "11:30")),
                            step_minutes=int(self.s("entry_retry_minutes", 15)),
                            max_spread_pct=float(self.s("gate_max_spread_pct", 0.5)))

    def start(self) -> None:
        sch = self.engine.scheduler
        sch.register("scout_verdicts", str(self.s("verdicts_at", "09:00")), self._sched_verdicts)
        rule = self.rule()
        regular = set(rule.slots())
        limits = replace(rule, end=str(self.s("agent_limit_end", "15:30"))).slots()
        sch.register("scout_paper_preflight", "07:05", self.paper_check)
        sch.register("scout_paper_check", "09:45", self.paper_check)
        for slot in sorted(regular.union(limits)):
            prefix = "scout_entry_" if slot in regular else "scout_limit_"
            sch.register(prefix + slot.replace(":", ""), slot, partial(self._sched_entries, slot))
        sch.register("scout_report", str(self.s("report_at", "16:30")), self._sched_report)

    def stop(self) -> None:
        sch = self.engine.scheduler
        for name in [j["name"] for j in sch.status()]:
            if name.startswith(("scout_entry_", "scout_limit_")) or name in ("scout_verdicts", "scout_report", "scout_paper_check", "scout_paper_preflight"):
                sch.unregister(name)

    def _on(self) -> bool:
        return bool(self.s("daily_enabled", True))

    async def _sched_verdicts(self):
        if not self._on() or not mcal.is_trading_day(dt.datetime.now(ET).date()):
            return {"skipped": "off or not a session"}
        return await self.prepare_day()

    async def paper_check(self):
        """One actionable check per session. No private identifiers in notifications."""
        now = dt.datetime.now(ET)
        if (not self.s("paper_enabled", False) or not mcal.is_trading_day(now.date())
                or now.hour * 60 + now.minute >= mcal.session_close_minutes(now.date())):
            return {"skipped": "paper off or outside session"}
        pid = self.s("paper_portfolio_id", "")
        book = self.engine.positions.portfolio(pid) if pid else None
        await self.sync_entries()
        issue = link_issue(self.engine, pid)
        async with self.engine.sf() as session:
            pending = await self._paper_unresolved(session, protected={})
            names = sorted(await session.scalars(select(ScoutEntry.ticker).where(ScoutEntry.id.in_(pending)))) if pending else []
        if issue:
            reason = issue + (". Verify " + ", ".join(names) if names else "")
        elif pending:
            reason = "Paper entries blocked. Verify holdings and working stops for " + ", ".join(names)
        elif not book or book.get("kind") != "paper":
            reason = "Check the designated paper account."
        elif self.engine.orders.entry_block(book, TECHNIQUE_ID) or self.engine.orders.account_mismatch(pid):
            reason = "Check the paper gateway and independent routing settings."
        else:
            self._paper_alert = None
            return {"ok": True}
        key = (now.date(), reason)
        if self._paper_alert != key:
            await self.engine.journal.append("ScoutPaperBlocked", {"reason": reason}, portfolio_id=pid or None)
            if self.engine.push is not None:
                await self.engine.push.send("Scout paper needs review", reason, url="/techniques/scout/agent",
                                            tag="scout-paper", action=True, level="warning")
            self._paper_alert = key
        return {"ok": False, "reason": reason}

    async def _sched_entries(self, slot: str):
        # The scheduler can dispatch every missed slot concurrently after a restart.
        # Recheck the clock inside the lock. Only the current interval may act.
        async with self._entry_lock:
            now = dt.datetime.now(ET)
            if not self._on() or not mcal.is_trading_day(now.date()):
                return {"skipped": "off or not a session"}
            minute = now.hour * 60 + now.minute
            rule = self.rule()
            if not 0 <= minute - er._minutes(slot) < max(1, rule.step_minutes):
                return {"skipped": "superseded entry slot"}
            if minute >= mcal.session_close_minutes(now.date()):
                return {"skipped": "market closed"}
            await self.sync_entries()
            return await self.attempt_entries(now, limits_only=er._minutes(slot) > er._minutes(rule.end))

    async def _sched_report(self):
        if not mcal.is_trading_day(dt.datetime.now(ET).date()):
            return {"skipped": "not a session"}
        return await self.daily_report()

    # ------------------------------------------------------------------ prepare (verdicts + plan)
    def tradeable_kinds(self) -> tuple[str, ...]:
        kinds = []
        if bool(self.s("s1_insider_enabled", True)):
            kinds.append(S1_KIND)
            if bool(self.s("trade_unclassified", True)):
                kinds.append(S1_UNCLASSIFIED_KIND)
        if bool(self.s("s2_earnings_enabled", True)):
            kinds.append(S2_KIND)
        return tuple(kinds)

    async def prepare_day(self, now: dt.datetime | None = None) -> dict:
        """Verdicts for today's gate-passing entry candidates, then the pending lane-book entries."""
        now = (now or dt.datetime.now(ET)).astimezone(ET)
        today = now.date().isoformat()
        async with self.engine.sf() as s:
            rows = (await s.execute(select(ScoutCandidate).where(
                ScoutCandidate.entry_date == today, ScoutCandidate.kind.in_(self.tradeable_kinds())))).scalars().all()
        from .service import candidate_dict
        out = {"day": today, "candidates": len(rows), "eligible": 0, "verdicts": 0, "entriesPlanned": 0,
               "random": 0, "notEligible": []}
        for c in rows:
            cd = candidate_dict(c)
            st = pre_entry_status(cd["gates"])
            if st != "pass":
                out["notEligible"].append({"ticker": c.ticker, "kind": c.kind, "preEntry": st})
                continue
            out["eligible"] += 1
            verdicts = await self.run_lanes(cd, now)
            out["verdicts"] += sum(1 for v in verdicts.values() if v and v.get("status") == "ok")
            if bool(self.s("books_enabled", True)):
                lanes = bk.lanes_for(c.kind, {k: (v or {}).get("verdict") if (v or {}).get("status") == "ok" else None
                                               for k, v in verdicts.items()})
                hold = self._hold(c.kind)
                for lane in lanes:
                    if await self._plan_entry(c.id, lane, c.ticker, today, hold):
                        out["entriesPlanned"] += 1
                if bool(self.s("random_lane_enabled", True)):
                    if await self.draw_random_twin(cd, now):
                        out["random"] += 1
            with contextlib.suppress(Exception):
                await self.engine.ensure_symbol(c.ticker)          # the live quote must flow by 10:00
        # random twins whose (offset) entry date is today need their quotes too
        async with self.engine.sf() as s:
            for t in (await s.execute(select(ScoutEntry.ticker).where(
                    ScoutEntry.entry_date == today, ScoutEntry.status == "pending"))).scalars().all():
                with contextlib.suppress(Exception):
                    await self.engine.ensure_symbol(t)
        return out

    def _hold(self, kind: str) -> int:
        return int(self.s("s2_hold_sessions", 10)) if kind == S2_KIND else int(self.s("s1_hold_sessions", 20))

    async def _plan_entry(self, cid: str, lane: str, ticker: str, entry_date: str, hold: int,
                          config: dict | None = None) -> bool:
        async with self.engine.sf() as s:
            exists = (await s.execute(select(ScoutEntry.id).where(
                ScoutEntry.candidate_id == cid, ScoutEntry.book == lane))).scalar_one_or_none()
            if exists:
                return False
            s.add(ScoutEntry(id=new_id(), candidate_id=cid, book=lane, ticker=ticker, entry_date=entry_date,
                             hold_sessions=hold, status="pending", attempts=[], config=config or self._rules_snapshot(),
                             created_at=utcnow(), updated_at=utcnow()))
            await s.commit()
        return True

    def _rules_snapshot(self) -> dict:
        r = self.rule()
        return {"positionUsd": float(self.s("position_usd", 600.0)), "stopAtrMult": float(self.s("stop_atr_mult", 2.0)),
                "atrDays": int(self.s("atr_days", 14)), "feePerOrder": float(self.s("fee_per_order", 1.0)),
                "entry": {"start": r.start, "end": r.end, "stepMinutes": r.step_minutes, "maxSpreadPct": r.max_spread_pct},
                "promptVersion": an.PROMPT_VERSION}

    # ------------------------------------------------------------------ analyst lanes
    async def _packet(self, cd: dict) -> an.Packet:
        entry = dt.date.fromisoformat(cd["entryDate"])
        bars = await self.svc.daily_bars(cd["ticker"], entry - dt.timedelta(days=60), entry - dt.timedelta(days=1))
        bars = [b for b in sorted(bars or [], key=lambda b: b.ts)
                if dt.datetime.fromtimestamp(b.ts / 1000, ET).date() < entry]
        names, sector = await self.issuer_facts(cd.get("issuerCik"))
        events: list[str] = []
        with contextlib.suppress(Exception):
            dates, src = await self.svc.earnings_dates(cd["ticker"], cd.get("issuerCik"), cd["signalDate"])
            fut = [d for d in (dates or []) if d >= cd["entryDate"]][:3]
            events.append(f"Next earnings date(s): {', '.join(fut)} ({src})" if fut else "Next earnings date: unknown")
        g = cd.get("gates") or {}
        for k in ("earningsInHold", "corporateActions"):
            if g.get(k):
                events.append(f"Gate {k}: {g[k].get('status')} - {g[k].get('why')}")
        text = None
        if cd["kind"] == S2_KIND:
            text, more = await self.filing_text(cd.get("issuerCik"), (cd.get("evidence") or {}).get("accession"))
            names = sorted(set(names) | set(more or []))
        return an.build_packet(cd, bars=bars, sector=sector, events=events, filing_text=text, company_names=names,
                               max_chars=int(self.s("packet_max_chars", 12000)), atr_days=int(self.s("atr_days", 14)))

    async def spent_today(self, day: str) -> dict:
        async with self.engine.sf() as s:
            rows = (await s.execute(select(ScoutVerdict.lane, func.coalesce(func.sum(ScoutVerdict.cost_usd), 0.0),
                                           func.count()).where(ScoutVerdict.day == day)
                                    .group_by(ScoutVerdict.lane))).all()
        by = {lane: {"usd": round(float(usd or 0), 6), "calls": int(n)} for lane, usd, n in rows}
        return {"total": round(sum(v["usd"] for v in by.values()), 6), "byLane": by}

    async def run_lanes(self, cd: dict, now: dt.datetime) -> dict[str, dict | None]:
        """Both lanes on the same packet. Existing verdicts are reused (one per candidate x lane)."""
        async with self.engine.sf() as s:
            have = {v.lane: verdict_dict(v) for v in (await s.execute(select(ScoutVerdict).where(
                ScoutVerdict.candidate_id == cd["id"]))).scalars().all()}
        if all(l in have for l in an.LANES):
            return have
        packet = await self._packet(cd)
        from . import ingest as ing
        await ing.put_state(self.engine.sf, f"packet:{cd['id']}", {"sources": packet.sources, "meta": packet.meta,
                                                                    "hash": packet.hash})
        out = dict(have)
        for lane in an.LANES:
            if lane not in out:
                out[lane] = await self._run_lane(lane, cd, packet, now)
        return out

    def _lane_cfg(self, lane: str) -> tuple[bool, str, str]:
        if lane == an.CLAUDE:
            return (bool(self.s("claude_enabled", True)), str(self.s("claude_model", "claude-opus-5-5")),
                    str(self.s("claude_effort", "medium")))
        return (bool(self.s("openai_enabled", True)), str(self.s("openai_model", "gpt-6.1-sol")),
                str(self.s("openai_effort", "medium")))

    def _client(self, lane: str):
        cfg = self.engine.config
        if lane == an.CLAUDE:
            if self.claude_client is not None:
                return self.claude_client, None
            key = getattr(cfg, "anthropic_api_key", "") or ""
            if not key:
                return None, "skipped: no ANTHROPIC_API_KEY"
            import anthropic
            self.claude_client = anthropic.AsyncAnthropic(api_key=key)
            return self.claude_client, None
        if self.openai_client is not None:
            return self.openai_client, None
        key = getattr(cfg, "openai_api_key", "") or ""
        if not key:
            return None, "skipped: no OPENAI_API_KEY"
        try:
            import openai
        except ImportError:
            return None, "skipped: the openai package is not installed"
        self.openai_client = openai.AsyncOpenAI(api_key=key)
        return self.openai_client, None

    async def _run_lane(self, lane: str, cd: dict, packet: an.Packet, now: dt.datetime) -> dict:
        day = now.date().isoformat()
        enabled, model, effort = self._lane_cfg(lane)
        rates = self.s("llm_rates", {}) or {}
        max_tokens = int(self.s("llm_max_tokens", 8000))
        user = packet.render()
        rec: dict[str, Any] = {"lane": lane, "model": model, "status": "ok"}
        if not enabled:
            rec.update(status="skipped", reason=f"skipped: techniques.scout.{'claude' if lane == an.CLAUDE else 'openai'}_enabled is off")
            return await self._save_verdict(cd, packet, day, rec)
        client, why = self._client(lane)
        if client is None:
            rec.update(status="skipped", reason=why)
            return await self._save_verdict(cd, packet, day, rec)
        budget = float(self.s("llm_budget_usd_day", 15.0) or 0)
        spent = (await self.spent_today(day))["total"]
        proj = an.projected_cost(model, len(an.SYSTEM_PROMPT) + len(user), max_tokens, rates)
        if self._budget_stopped.get((day, lane)) or spent + proj > budget:
            rec.update(status="budget", reason=f"budget: ${spent:.4f} spent today + ${proj:.4f} worst case for this "
                                               f"call > ${budget:.2f} (techniques.scout.llm_budget_usd_day)")
            if not self._budget_stopped.get((day, lane)):
                self._budget_stopped[(day, lane)] = True
                await self.engine.journal.append(ev.SCOUT_BUDGET_STOP, {
                    "technique": TECHNIQUE_ID, "lane": lane, "model": model, "day": day, "spentUsd": spent,
                    "projectedUsd": proj, "budgetUsd": budget}, aggregate_type="scout", aggregate_id=day)
            return await self._save_verdict(cd, packet, day, rec)
        try:
            if lane == an.CLAUDE:
                res = await an.call_claude(client, model=model, effort=effort, system=an.SYSTEM_PROMPT, user=user,
                                           max_tokens=max_tokens, cache=bool(self.s("prompt_cache", True)),
                                           timeout_s=float(self.s("llm_timeout_s", 120.0)))
            else:
                res = await an.call_openai(client, model=model, effort=effort, system=an.SYSTEM_PROMPT, user=user,
                                           max_tokens=max_tokens, timeout_s=float(self.s("llm_timeout_s", 120.0)))
        except Exception as exc:                 # noqa: BLE001 - a lane failure never fails the run
            rec.update(status="error", reason=f"call failed: {type(exc).__name__}: {str(exc)[:300]}")
            return await self._save_verdict(cd, packet, day, rec)
        rec.update(usage=res.usage, latencyMs=res.latency_ms, raw=(res.text or "")[:20000],
                   costUsd=an.cost_usd(model, res.usage, rates))
        if res.stop == "refusal":
            rec.update(status="error", reason="refusal: the provider declined the request")
            return await self._save_verdict(cd, packet, day, rec)
        try:
            g = an.ground(an.parse_json(res.text), packet)
        except (ValueError, TypeError) as exc:
            rec.update(status="error", reason=f"unparseable reply: {str(exc)[:200]}"
                       + (" (max_tokens)" if res.stop in ("max_tokens", "incomplete") else ""))
            return await self._save_verdict(cd, packet, day, rec)
        rec.update(verdict=g.verdict, conviction=g.conviction, reasons=g.reasons, claims=g.claims,
                   droppedClaims=g.dropped_claims, reason=g.reason)
        return await self._save_verdict(cd, packet, day, rec)

    async def _save_verdict(self, cd: dict, packet: an.Packet, day: str, rec: dict) -> dict:
        u = rec.get("usage") or {}
        row = ScoutVerdict(id=new_id(), candidate_id=cd["id"], lane=rec["lane"], model=rec.get("model"), day=day,
                           status=rec["status"], verdict=rec.get("verdict"), conviction=rec.get("conviction"),
                           reason=rec.get("reason"), reasons=rec.get("reasons") or [], claims=rec.get("claims") or [],
                           dropped_claims=rec.get("droppedClaims") or [], packet_hash=packet.hash, raw=rec.get("raw"),
                           tokens_in=int(u.get("in") or 0), tokens_out=int(u.get("out") or 0),
                           cache_read=int(u.get("cacheRead") or 0), cache_write=int(u.get("cacheWrite") or 0),
                           cost_usd=float(rec.get("costUsd") or 0.0), latency_ms=float(rec.get("latencyMs") or 0.0),
                           created_at=utcnow())
        async with self.engine.sf() as s:
            s.add(row)
            await s.commit()
        d = verdict_dict(row)
        await self.engine.journal.append(ev.SCOUT_VERDICT, {
            "technique": TECHNIQUE_ID, "candidateId": cd["id"], "ticker": cd["ticker"], "kind": cd["kind"],
            **{k: d[k] for k in ("lane", "model", "status", "verdict", "conviction", "reason", "reasons", "claims",
                                 "droppedClaims", "tokensIn", "tokensOut", "cacheRead", "cacheWrite", "costUsd",
                                 "latencyMs")},
            "packetHash": packet.hash, "promptVersion": an.PROMPT_VERSION}, aggregate_type="scout", aggregate_id=cd["id"])
        return d

    # ------------------------------------------------------------------ random matched baseline
    async def draw_random_twin(self, cd: dict, now: dt.datetime) -> bool:
        """books.py documents the method. Idempotent per matched candidate."""
        key = f"random:{cd['key']}"[:160]
        async with self.engine.sf() as s:
            if (await s.execute(select(ScoutCandidate.id).where(ScoutCandidate.key == key))).scalar_one_or_none():
                return False
            lo365 = (now.date() - dt.timedelta(days=365)).isoformat()
            lo30 = (now.date() - dt.timedelta(days=30)).isoformat()
            # 2026-10-14: the agent's picks and its comparison lanes are never part of this baseline's pool
            past = (await s.execute(select(ScoutCandidate.ticker, ScoutCandidate.gates, ScoutCandidate.signal_date)
                                    .where(ScoutCandidate.signal_date >= lo365,
                                           ScoutCandidate.kind.notin_((RANDOM_KIND, *AGENT_KINDS))))).all()
        ok = [t for t, g, _ in past if (g or {}).get("price", {}).get("status") == "pass"
              and (g or {}).get("adv", {}).get("status") == "pass"]
        recent = {t for t, _, d in past if d >= lo30}
        # 2026-10-11: the twin comes from the candidate's PEERS (same kind of event, same days) - a matched bar;
        # the old own-history / fixed-megacap pool serves only when there are fewer than 5 peers.
        peers: dict[str, str] = {}
        with contextlib.suppress(Exception):
            peers = {t: c for t, c in await self.svc.peer_pool(cd, now) if t not in recent}
        if len(peers) >= 5:
            pool, pool_kind, tries = sorted(peers), "peers", 10
        else:
            pool, pool_kind, tries, peers = bk.build_pool(ok, recent), "fallback", 5, {}
        max_off = int(self.s("random_max_offset_sessions", 4))
        hold = self._hold(cd["kind"])
        tried = []
        for attempt in range(tries):
            pick = bk.draw_random(cd["key"], pool, exclude={cd["ticker"], *tried}, max_offset=max_off, attempt=attempt)
            if pick is None:
                break
            ticker, off = pick
            tried.append(ticker)
            entry = add_sessions(cd["entryDate"], off)
            exit_date = add_sessions(entry, hold - 1)
            cik = peers.get(ticker)
            gates = await self.svc.evaluate_gates(RANDOM_KIND, ticker, cik, now, entry, exit_date, now)
            gates.pop("spread", None)
            gates["spread"] = {"status": "unknown", "why": f"pending: judged live at the entry attempt ({entry})",
                               "value": None, "threshold": float(self.s("gate_max_spread_pct", 0.5))}
            # a peer has a CIK, so the market-cap gate binds it like the candidate; a fallback name has none
            if pre_entry_status(gates if cik else {k: v for k, v in gates.items() if k != "marketCap"}) != "pass":
                continue
            cid = new_id()
            evidence = {"matchedCandidateId": cd["id"], "matchedKey": cd["key"], "matchedTicker": cd["ticker"],
                        "matchedKind": cd["kind"], "seedAttempt": attempt, "offsetSessions": off,
                        "poolSize": len(pool), "poolKind": pool_kind, "rejectedDraws": tried[:-1],
                        "exitDate": exit_date, "method": bk.RANDOM_METHOD}
            row = ScoutCandidate(id=cid, key=key, kind=RANDOM_KIND, ticker=ticker, issuer_cik=cik, signal_ts=now,
                                 signal_date=now.date().isoformat(), entry_date=entry, status=overall(gates),
                                 evidence=evidence, gates=gates, config=self.svc.config_snapshot(),
                                 created_at=utcnow(), updated_at=utcnow())
            async with self.engine.sf() as s:
                s.add(row)
                await s.commit()
            await self.engine.journal.append(ev.SCOUT_CANDIDATE_FOUND, {
                "technique": TECHNIQUE_ID, "candidateId": cid, "key": key, "kind": RANDOM_KIND, "ticker": ticker,
                "entryDate": entry, "evidence": evidence}, aggregate_type="scout", aggregate_id=cid)
            await self._plan_entry(cid, bk.RANDOM, ticker, entry, hold)
            return True
        await self.engine.journal.append(ev.SCOUT_CANDIDATE_FOUND, {
            "technique": TECHNIQUE_ID, "candidateId": None, "key": key, "kind": RANDOM_KIND, "ticker": None,
            "status": "unmatched", "evidence": {"matchedCandidateId": cd["id"], "rejectedDraws": tried,
                                                "poolSize": len(pool)}}, aggregate_type="scout", aggregate_id=cd["id"])
        return False

    # ------------------------------------------------------------------ entries (10:00 - 11:30 ET)
    async def _quote_of(self, ticker: str):
        q = self.engine.quotes.get(ticker)
        if q is None:
            return None
        now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
        if q.ts and now_ms - int(q.ts) > 120_000:
            return None                                         # stale: never judged as the live quote
        return {"bid": float(q.bid or 0), "ask": float(q.ask or 0), "ts": int(q.ts or 0)}

    async def attempt_entries(self, now: dt.datetime | None = None, *, limits_only: bool = False) -> dict:
        now = (now or dt.datetime.now(ET)).astimezone(ET)
        today = now.date().isoformat()
        rule = self.rule()
        async with self.engine.sf() as s:
            rows = (await s.execute(select(ScoutEntry).where(
                ScoutEntry.status == "pending", ScoutEntry.entry_date <= today))).scalars().all()
        # Route paper checks in plan order, separate from the simulator even when
        # both track one idea. A shadow retry or spread decision cannot decide a paper entry.
        groups: dict[tuple[str, bool], list[ScoutEntry]] = {}
        for e in sorted(rows, key=lambda x: (x.book != PAPER_LANE, x.entry_date,
                                             (x.config or {}).get("rank") or 0, x.created_at, x.id)):
            groups.setdefault((e.candidate_id, e.book == PAPER_LANE), []).append(e)
        out = {"at": now.isoformat(), "candidates": len(groups), "entered": 0, "skipped": 0, "retry": 0, "unfilled": 0}
        for (cid, is_paper), es in groups.items():
            ticker = es[0].ticker
            if any(e.book == bk.RANDOM for e in es):
                # a twin drawn under an older baseline method never enters (the random book holds ONE method)
                async with self.engine.sf() as s:
                    c = await s.get(ScoutCandidate, cid)
                method = ((c.evidence or {}).get("method") if c is not None else None)
                if method != bk.RANDOM_METHOD:
                    for e in es:
                        await self._finish(e.id, status="skipped", code="superseded",
                                           reason=f"superseded: drawn under '{method}', the baseline is now "
                                                  f"'{bk.RANDOM_METHOD}'")
                    out["skipped"] += len(es)
                    continue
            # a LIMIT plan (agent picks and their random twins, PLAN section 9.8, 2026-10-21) is worked through the
            # session (`agent_limit_end`) and for `agent_limit_sessions` sessions: 3 of 18 agent picks filled when the
            # limit was only tried 10:00-11:30 ET on the first day
            plan = (es[0].config or {}).get("plan") or {}
            day_rule, judge_date, carry = rule, es[0].entry_date, False
            is_limit = (plan.get("entry") or {}).get("kind") == "limit"
            if limits_only and not is_limit:
                continue
            if is_limit:
                win = er.limit_window(es[0].entry_date, today, int(self.s("agent_limit_sessions", 3)))
                if win is not None:
                    judge_date, carry = win
                    close = mcal.session_close_minutes(now.date())
                    if now.hour * 60 + now.minute >= close:
                        continue
                    # Use the last scheduled slot strictly before an early close.
                    limit_rule = replace(rule, end=str(self.s("agent_limit_end", "15:30")))
                    slots = [t for t in limit_rule.slots() if er._minutes(t) < close]
                    if not slots or now.hour * 60 + now.minute >= er._minutes(slots[-1]) + max(1, rule.step_minutes):
                        continue
                    day_rule = replace(rule, end=slots[-1])
                elif es[0].attempts:
                    last = es[0].attempts[-1]
                    why = f"limit_expired: last check {last.get('at')} - {last.get('reason', 'window ended')}"
                    for e in es:
                        await self._finish(e.id, status="skipped", reason=why, code="limit_expired")
                    out["skipped"] += len(es)
                    continue
            q = await self.quote_of(ticker) if judge_date == today else None
            sp = er.spread_pct((q or {}).get("bid"), (q or {}).get("ask"))
            seen = any(a.get("spreadPct") is not None for a in (es[0].attempts or []))
            action, why = er.decide(now, judge_date, sp, day_rule, seen_quote=seen or sp is not None)
            if action == er.ENTER:
                # an agent LIMIT plan (PLAN section 9) enters only when the live ask has come to its limit
                ok, lwhy = ap.limit_gate(plan, (q or {}).get("ask"))
                if not ok:
                    last_slot = now.hour * 60 + now.minute >= er._minutes(day_rule.end)
                    action, why = ((er.SKIP, lwhy) if last_slot
                                   else (er.RETRY, f"{lwhy} - re-check in {day_rule.step_minutes} min"))
            if action == er.SKIP and carry and er.reason_code(why) != "window_missed":
                # the limit has sessions left: today's last slot carries it to the next session, never skips it
                action, why = er.RETRY, f"{why} - carried to the next session"
            if action == er.WAIT:
                continue
            # Only defer before the order path. Once submitted, a plan is never retried here.
            if is_paper and action == er.ENTER and len(es) == 1 and (es[0].config or {}).get("source") == PAPER_SOURCE:
                row = es[0]
                data = row.config or {}
                pid = self.s("paper_portfolio_id", "")
                issue = link_issue(self.engine, pid)
                if data.get("paperBinding") != pid or row.order_id or row.position_id:
                    action, why = er.SKIP, "refused: changed binding or prior submission"
                elif issue and retryable(row, now, rule, q):
                    action, why = er.RETRY, "paper_wait: " + issue
                elif issue:
                    action, why = er.SKIP, "paper_unavailable: " + issue
                elif any(str(a.get("reason", "")).startswith("paper_wait:") for a in row.attempts or []):
                    stamp = (q or {}).get("ts")
                    if (type(stamp) not in (int, float) or not 0 <= now.timestamp()*1000 - stamp <= 120000):
                        action = er.RETRY if retryable(row, now, rule, q) else er.SKIP
                        why = "paper_wait: require a fresh two-sided quote"
            att = {"at": now.isoformat(), "bid": (q or {}).get("bid"), "ask": (q or {}).get("ask"),
                   "spreadPct": None if sp is None else round(sp, 4), "action": action, "reason": why}
            await self.engine.journal.append(ev.SCOUT_ENTRY_ATTEMPT, {
                "technique": TECHNIQUE_ID, "candidateId": cid, "ticker": ticker, "books": [e.book for e in es], **att},
                aggregate_type="scout", aggregate_id=cid)
            for e in es:
                await self._update_entry(e.id, attempts=[*(e.attempts or []), att])
            if action == er.RETRY:
                if why.startswith("paper_wait:"):
                    await self._update_entry(es[0].id, reason=why)
                out["retry"] += 1
                continue
            if action == er.SKIP:
                code = er.reason_code(why)
                for e in es:
                    await self._finish(e.id, status="skipped", reason=why, code=code, spread=sp)
                if not is_paper:
                    await self._spread_gate(cid, sp, why)
                out["skipped"] += len(es)
                continue
            if not is_paper:
                await self._spread_gate(cid, sp, why)
            results = await asyncio.gather(*[self._enter(e.id, q, sp, now) for e in es], return_exceptions=True)
            for r in results:
                if isinstance(r, Exception):
                    log.exception("scout entry failed", exc_info=r)
                    out["unfilled"] += 1
                else:
                    out[r] = out.get(r, 0) + 1
        return out

    async def _spread_gate(self, cid: str, sp: float | None, why: str) -> None:
        from .gates import gate_spread
        from .service import _jsonable
        async with self.engine.sf() as s:
            c = await s.get(ScoutCandidate, cid)
            if c is None:
                return
            g = dict(c.gates or {})
            g["spread"] = gate_spread(sp, self.svc.gate_params(), pending_why=why)
            c.gates = _jsonable(g)
            c.status = overall(g)
            c.updated_at = utcnow()
            await s.commit()
            kind, ticker, status = c.kind, c.ticker, c.status
        await self.engine.journal.append(ev.SCOUT_GATE_RESULT, {
            "technique": TECHNIQUE_ID, "candidateId": cid, "kind": kind, "ticker": ticker, "status": status,
            "gates": {"spread": g["spread"]}, "stage": "entry_attempt"}, aggregate_type="scout", aggregate_id=cid)

    async def _update_entry(self, eid: str, **fields) -> None:
        async with self.engine.sf() as s:
            e = await s.get(ScoutEntry, eid)
            for k, v in fields.items():
                setattr(e, k, v)
            e.updated_at = utcnow()
            await s.commit()

    async def _finish(self, eid: str, *, status: str, reason: str, code: str | None = None,
                      spread: float | None = None, **extra) -> str:
        await self._update_entry(eid, status=status, reason=reason, spread_pct=spread, **extra)
        async with self.engine.sf() as s:
            e = await s.get(ScoutEntry, eid)
            d = entry_dict(e)
        await self.engine.journal.append(ev.SCOUT_ENTRY, {
            "technique": TECHNIQUE_ID, "stage": status, "code": code, **{k: d[k] for k in (
                "id", "candidateId", "book", "portfolioId", "ticker", "entryDate", "reason", "spreadPct", "orderId",
                "positionId", "qty", "entryPrice", "stopPrice", "atr")}},
            aggregate_type="scout", aggregate_id=d["candidateId"], portfolio_id=d["portfolioId"])
        return status

    async def _atr(self, ticker: str, entry_date: str) -> float:
        from ...marketstructure.levels import atr as _atr
        d = dt.date.fromisoformat(entry_date)
        bars = await self.svc.daily_bars(ticker, d - dt.timedelta(days=60), d - dt.timedelta(days=1))
        bars = [b for b in sorted(bars or [], key=lambda b: b.ts) if dt.datetime.fromtimestamp(b.ts / 1000, ET).date() < d]
        return float(_atr(bars, int(self.s("atr_days", 14)))) if len(bars) >= 2 else 0.0

    async def _verified_stop(self, session, entry, position):
        """A reviewed, externally held lot still uses capacity. No new management or orders."""
        pid = entry.portfolio_id
        if (not self.engine._paired or not pid or self.s("paper_portfolio_id", "") != pid
                or not entry.qty or not entry.stop_price or not entry.order_id
                or not entry.candidate_id or len(position.legs or []) != 1):
            return None
        leg = position.legs[0]
        if (leg.get("entryOrderId") != entry.order_id or leg.get("qty") != entry.qty
                or leg.get("symbol") != entry.ticker or leg.get("secType") != "STK"):
            return None
        obs = self.engine.paper_observation(pid)
        if not obs or obs["holdings"].get(entry.ticker) != entry.qty:
            return None
        stops = [x for x in obs.get("stops") or [] if x.get("ticker") == entry.ticker]
        if len(stops) != 1:
            return None
        stop = stops[0]
        if (not stop.get("reference") or not stop.get("ownedStop") or stop.get("status") not in ("PreSubmitted", "Submitted")
                or stop.get("tif") != "GTC" or stop.get("remaining") != entry.qty
                or stop.get("price") != entry.stop_price):
            return None
        order = await session.get(Order, stop["reference"])
        if (not order or order.technique != TECHNIQUE_ID or order.portfolio_id != pid
                or order.status != "ACCEPTED" or order.order_type != "STP" or order.side != "SELL"
                or order.sec_type != "STK" or order.tif != "GTC" or order.symbol != entry.ticker
                or order.qty != entry.qty or order.filled_qty or order.stop_price != entry.stop_price
                or not {"scout:paper", "scout:broker-held", f"candidate:{entry.candidate_id}"}.issubset(order.tags or [])):
            return None
        return {"ticker": entry.ticker, "qty": entry.qty, "price": entry.stop_price,
                "observedAt": obs["syncedAt"], "reference": order.id}

    def _check_carried_stops(self, pid, protected):
        """Recheck the current Gateway cache after qualification, immediately before submission."""
        obs = self.engine.paper_observation(pid)
        stops = self.engine.current_paper_stops(pid)
        for item in protected.values():
            symbol = item["ticker"]
            matches = [s for s in stops or [] if s["ticker"] == symbol]
            if (not obs or obs["holdings"].get(symbol) != item["qty"] or len(matches) != 1
                    or not matches[0].get("ownedStop") or matches[0]["reference"] != item["reference"]
                    or matches[0]["remaining"] != item["qty"] or matches[0]["price"] != item["price"]
                    or matches[0]["tif"] != "GTC" or matches[0]["status"] not in ("PreSubmitted", "Submitted")):
                raise ValueError("Paper protection changed. Reconcile existing positions.")

    async def _paper_unresolved(self, session, *, protected=None) -> dict[str, str]:
        """Release ends supervision, not exposure. Do not invent a sale or free capacity."""
        pairs = (await session.execute(
            select(ScoutEntry, ManagedPositionRow)
            .outerjoin(ManagedPositionRow, ManagedPositionRow.id == ScoutEntry.position_id)
            .where(ScoutEntry.book == PAPER_LANE, ScoutEntry.status.in_(("entered", "ordering")))
        )).all()
        unresolved = {}
        for entry, position in pairs:
            if entry.status == "ordering":
                unresolved[entry.id] = "awaiting final order evidence"
            elif position is None:
                unresolved[entry.id] = "missing position"
            elif (position.technique != TECHNIQUE_ID or position.symbol != entry.ticker
                  or position.portfolio_id != entry.portfolio_id):
                unresolved[entry.id] = "position mismatch"
            elif position.status not in {"open", "closing"}:
                # Only the paper desk opts in. Live permissions continue to require full reconciliation.
                if protected is not None and position.status == "released":
                    verified = await self._verified_stop(session, entry, position)
                    if verified:
                        protected[entry.id] = verified
                        continue
                unresolved[entry.id] = "exit evidence pending" if position.status == "closed" else position.status
        return unresolved

    async def _enter(self, eid: str, q: dict, sp: float | None, now: dt.datetime) -> str:
        from ...orders import OrderIntent
        async with self.engine.sf() as s:
            e = await s.get(ScoutEntry, eid)
            lane, ticker, cid, entry_date, hold = e.book, e.ticker, e.candidate_id, e.entry_date, e.hold_sessions
            cfg = dict(e.config or {})
        plan = cfg.get("plan")                   # an agent plan (PLAN section 9): its stop, targets, risk sizing
        waited = er.session_index(entry_date, now.astimezone(ET).date().isoformat()) or 0
        if plan and waited and plan.get("horizon"):
            # a limit filled on a later session keeps the plan's END date (its horizon was cut before earnings)
            plan = {**plan, "horizon": max(1, int(plan["horizon"]) - waited)}
        paper = lane == PAPER_LANE
        if (cfg.get("paper") is True) != paper:
            return await self._finish(eid, status="skipped", code="refused", reason="Inconsistent paper book")
        if cfg.get("study") == "separate-v1" and not (lane in SIM_ONLY or (paper and cfg.get("source") == PAPER_SOURCE)):
            return await self._finish(eid, status="skipped", code="refused", reason="Research route mismatch")
        if lane in SIM_ONLY or cfg.get("source") == PAPER_SOURCE:
            async with self.engine.sf() as session:
                expected = PAPER_SOURCE if lane in (CONTROL, TRAIL) or paper else lane
                candidate = await session.get(ScoutCandidate, cid)
                if (candidate is None or candidate.kind != expected or candidate.ticker != ticker
                        or not plan or cfg.get("study") != "separate-v1" or (lane in SIM_ONLY and cfg.get("paperBinding"))):
                    return await self._finish(eid, status="skipped", code="refused", reason="Unverified research book")
        protected = {}
        if paper:
            # PLAN 9.10 (user decision 2026-10-27): the ONE configured paper book - never a live book, never another
            # kind; the route can be switched off and every cap is checked before the order
            pid = str(self.s("paper_portfolio_id", "") or "")
            book = self.engine.positions.portfolio(pid) if pid else None
            if not bool(self.s("paper_enabled", False)) or not book or book.get("kind") != "paper":
                return await self._finish(eid, status="skipped", code="refused",
                                          reason="refused: the paper route is off or the book is not a paper book")
            if cfg.get("source") == PAPER_SOURCE:
                if e.status != "pending" or e.order_id or e.position_id:
                    return "unfilled"
                if self.s("paper_selection", "mirror") != "independent" or pid != cfg.get("paperBinding"):
                    return await self._finish(eid, status="skipped", code="refused",
                                              reason="Paper selection mode or binding changed")
                async with self.engine.sf() as s:
                    buying = await s.scalar(select(Order.id).where(
                        Order.portfolio_id == pid, Order.symbol == ticker, Order.side == "BUY",
                        Order.status.in_(WORKING)).limit(1))
                observed = self.engine.paper_observation(pid) or {}
                if (buying or self.engine.positions.position_qty(pid, ticker)
                        or (observed.get("holdings") or {}).get(ticker)):
                    return await self._finish(eid, status="skipped", code="size",
                                              reason=f"size: the paper book already holds or is buying {ticker}")
            async with self.engine.sf() as s:
                unresolved = await self._paper_unresolved(s, protected=protected)
                held = (await s.execute(select(func.count()).select_from(ScoutEntry).where(
                    ScoutEntry.book == lane, ScoutEntry.status.in_(("entered", "ordering"))))).scalar_one()
            if unresolved:
                return await self._finish(eid, status="skipped", code="reconciliation_required",
                                          reason="Paper entry blocked until prior holdings are reconciled")
            async with self.engine.sf() as s:
                same = (await s.execute(select(func.count()).select_from(ScoutEntry).where(
                    ScoutEntry.book == lane, ScoutEntry.ticker == ticker, ScoutEntry.id != eid,
                    ScoutEntry.status.in_(("entered", "ordering"))))).scalar_one()
            if same:
                return await self._finish(eid, status="skipped", code="size",
                                          reason=f"size: the paper book already holds {ticker} (one position per name)")
            if held >= int(self.s("paper_max_positions", 3)):
                return await self._finish(eid, status="skipped", code="size",
                                          reason=f"size: the paper book already holds {held} Scout positions "
                                                 f"(max {int(self.s('paper_max_positions', 3))})")
        else:
            book = await bk.ensure_book(self.engine, lane, starting_cash=float(cfg.get("bookCash") or 100_000.0))
            pid = book["id"]
            if lane == TRAIL:
                # A standard position from an earlier session prevents a paired entry.
                # It must never suppress the independent paper plan.
                async with self.engine.sf() as s:
                    unavailable = await s.scalar(select(ScoutEntry.id).where(
                        ScoutEntry.book == CONTROL, ScoutEntry.ticker == ticker, ScoutEntry.candidate_id != cid,
                        ScoutEntry.status.in_(("entered", "ordering"))).limit(1))
                if unavailable:
                    return await self._finish(eid, status="skipped", code="comparison_unavailable",
                                              reason="Already held in the standard comparison")
            if lane in SIM_ONLY:
                async with self.engine.sf() as s:
                    other = await s.scalar(select(ScoutEntry.id).where(
                        ScoutEntry.book == lane, ScoutEntry.ticker == ticker, ScoutEntry.id != eid,
                        ScoutEntry.status.in_(("entered", "ordering"))).limit(1))
                if other or self.engine.positions.position_qty(pid, ticker):
                    return await self._finish(eid, status="skipped", code="size", reason="Already held in this study")
        await self._update_entry(eid, portfolio_id=pid)
        if not paper and (book.get("kind") != "shadow" or self.engine.executor_for(book) is not self.engine.sim_executor):
            return await self._finish(eid, status="skipped", reason="refused: not a simulated research book", code="refused")
        halted = self.engine.trading_halted(pid)
        if halted:
            return await self._finish(eid, status="skipped", reason=f"halted: {halted}", code="halted", spread=sp)
        a = await self._atr(ticker, entry_date)
        if a <= 0:
            return await self._finish(eid, status="skipped", reason="no_atr: no daily history for the ATR stop", code="no_atr", spread=sp)
        ask, bid = float(q["ask"]), float(q["bid"])
        # marketable limit: never above the observed ask by more than the gate's half spread
        limit = round(ask * (1 + float(self.s("gate_max_spread_pct", 0.5)) / 200.0), 2)
        if plan:
            if (plan.get("entry") or {}).get("kind") == "limit" and plan["entry"].get("limit"):
                limit = min(limit, round(float(plan["entry"]["limit"]), 2))
            if cfg.get("study") == "separate-v1" and not (
                    0 < float(plan["stop"]) < ask <= limit < float(plan["targets"][0])):
                return await self._finish(eid, status="skipped", code="invalid_geometry",
                                          reason="Entry outside the original stop and first target")
            eq = await self.engine.positions.equity(pid)
            cash = float(book.get("cash") or 0)
            if paper:
                cash = min(cash, float(self.s("paper_max_position_usd", 700.0)))   # the per-position notional cap
            qty, why = ap.size(equity=eq, cash=cash, fill=limit, stop=float(plan["stop"]),
                               risk_pct=float(cfg.get("riskPct") or 1.0),
                               max_position_pct=float(cfg.get("maxPositionPct") or 20.0),
                               min_one=bool(cfg.get("minOneShare")))
            if qty < 1:
                return await self._finish(eid, status="skipped", reason=f"size: {why}", code="size", spread=sp)
        else:
            qty = math.floor(float(self.s("position_usd", 600.0)) / ask)
        if qty < 1:
            return await self._finish(eid, status="skipped", reason=f"size: ${float(self.s('position_usd', 600.0)):g} buys < 1 share at {ask}", code="size", spread=sp)
        intent = OrderIntent(portfolio_id=pid, symbol=ticker, sec_type="STK", side="BUY", qty=qty, order_type="LMT",
                             limit_price=limit, tif="DAY", source="technique", technique_id=TECHNIQUE_ID,
                             tags=["scout", f"scout:{lane}"])
        await self._update_entry(eid, status="ordering", spread_pct=sp, atr=a)       # write-ahead
        try:
            if protected:
                res = await self.engine.orders.place(intent, before_submit=lambda: self._check_carried_stops(pid, protected))
            else:
                res = await self.engine.orders.place(intent)
        except Exception as exc:                 # noqa: BLE001
            if paper:
                await self._update_entry(eid, order_id=getattr(exc, "order_id", None))
                return await self._finish(eid, status="ordering", code="unknown",
                                          reason="Paper submission uncertain. Reconcile before retrying.")
            return await self._finish(eid, status="unfilled", reason=f"order failed: {type(exc).__name__}: {exc}", code="error", spread=sp)
        oid = res.get("id")
        await self._update_entry(eid, order_id=oid)
        if res.get("status") in ("REJECTED", "REJECTED_RISK", "ERROR"):
            why = str(res.get("rejectReason") or res.get("status"))
            # 2026-10-08 (APOG): a risk refusal for a STALE quote ("quote age 10.6s (max 10s)") is a timing miss, not a
            # verdict on the trade - the entry goes back to pending and the next 15-min attempt retries it (the rule
            # still ends the window at 11:30 ET). Every other refusal stays final.
            if "quote age" in why.lower():
                await self._update_entry(eid, status="pending", reason=f"retry: {why}")
                return "retry"
            return await self._finish(eid, status="unfilled", reason=f"rejected: {why}", code="rejected", spread=sp)
        order = await self._await_fill(oid, float(self.s("entry_fill_wait_s", 30.0)))
        if order is None or order.status != "FILLED":
            with contextlib.suppress(Exception):
                await self.engine.orders.cancel(oid)
            if paper:
                order = await self._await_fill(oid, 5.0)
                if order is None or order.status not in _TERMINAL:
                    return await self._finish(eid, status="ordering", code="cancel_unknown",
                                              reason="Paper cancellation unconfirmed. Verify order and fills.")
                if not order.filled_qty:
                    return await self._finish(eid, status="unfilled", code="unfilled",
                                              reason=f"Paper order ended {order.status} without a fill")
                if not order.avg_fill_price:
                    return await self._finish(eid, status="ordering", code="fill_unknown",
                                              reason="Missing broker fill price. Verify execution.")
            else:
                return await self._finish(eid, status="unfilled", reason=f"unfilled: limit {limit} not filled within "
                                      f"{float(self.s('entry_fill_wait_s', 30.0)):g}s - cancelled", code="unfilled", spread=sp)
        fill, fq = float(order.avg_fill_price), float(order.filled_qty)
        if plan:
            stop = round(float(plan["stop"]), 2)
            targets = [float(t) for t in plan.get("targets") or [] if float(t) > fill]
            policy = ap.policy(plan, stop=stop, targets=targets)
            if lane == TRAIL:
                policy = policy_variant(policy, plan, fq, fill)
        else:
            stop = round(fill - float(self.s("stop_atr_mult", 2.0)) * a, 2)
            policy = {"timeframe": "1d", "stop": {"kind": "fixed", "price": stop},
                      "time_stop_sessions": max(1, hold - 1), "gap_exit": True}
        pos = await self.engine.position_manager.adopt({
            "portfolioId": pid, "symbol": ticker, "direction": "long", "techniqueId": TECHNIQUE_ID,
            "tags": ["scout", f"scout:{lane}", f"candidate:{cid}"], "runId": cid, "entry": fill,
            "risk": max(fill - stop, 0.01),
            "legs": [{"symbol": ticker, "secType": "STK", "qty": fq, "avgFill": fill, "entryOrderId": oid,
                      "origin": "adoption"}],
            "overnight": "venue_stop", "policy": policy, "extras": {"scoutEntryId": eid, "lane": lane}})
        fee = float(self.s("fee_per_order", 1.0))
        await self._update_entry(eid, status="entered", position_id=pos["id"], qty=fq, entry_price=fill,
                                 entry_ts=utcnow(), stop_price=stop, fees=fee, orders_filled=1,
                                 half_spread_cost=round(max(0.0, ask - bid) / 2 * fq, 4), reason=None)
        how = (f"plan stop, targets {policy.get('ladder', {}).get('targets', [])}" if plan
               else f"fill - {float(self.s('stop_atr_mult', 2.0)):g} x ATR {a:.2f}")
        await self._finish(eid, status="entered", reason=f"filled {fq:g} @ {fill:.2f}; stop {stop:.2f} "
                           f"({how}); time exit after {hold} sessions", code="entered", spread=sp)
        return "entered"

    async def _await_fill(self, oid: str | None, timeout_s: float):
        if not oid:
            return None
        loop = asyncio.get_running_loop()
        end = loop.time() + max(0.0, timeout_s)
        while True:
            async with self.engine.sf() as s:
                o = await s.get(Order, oid)
            if o is not None and o.status in _TERMINAL:
                return o
            if loop.time() >= end:
                return o
            await asyncio.sleep(self.fill_poll_s)

    # ------------------------------------------------------------------ accounting
    async def _settle_carried_stop(self, entry_id):
        """Only project an existing, fully evidenced broker sale. Never replay cash or send an order."""
        from ...models import Event, Execution, ExecutionEvidence

        pid = self.s("paper_portfolio_id", "")
        if not pid or not self.engine._paired:
            return False
        async with self.engine.sf() as s, s.begin():
            e = await s.get(ScoutEntry, entry_id, with_for_update=True)
            if (not e or e.status != "entered" or e.book != PAPER_LANE or e.portfolio_id != pid
                    or not e.qty or not e.entry_price or not e.order_id or not e.position_id):
                return False
            p = await s.get(ManagedPositionRow, e.position_id, with_for_update=True)
            if (not p or p.status != "released" or p.portfolio_id != pid or p.technique != TECHNIQUE_ID
                    or p.symbol != e.ticker or len(p.legs or []) != 1
                    or p.legs[0].get("entryOrderId") != e.order_id or p.legs[0].get("qty") != e.qty
                    or p.legs[0].get("symbol") != e.ticker or p.legs[0].get("secType") != "STK"
                    or any(x.get("filledQty") for x in (p.state or {}).get("exits", []))):
                return False
            orders = (await s.scalars(select(Order).where(
                Order.portfolio_id == pid, Order.symbol == e.ticker, Order.technique == TECHNIQUE_ID,
                Order.side == "SELL", Order.order_type == "STP", Order.status == "FILLED",
                Order.sec_type == "STK", Order.tif == "GTC"))).all()
            tags = {"scout:paper", "scout:broker-held", f"candidate:{e.candidate_id}"}
            matches = [o for o in orders if tags.issubset(o.tags or [])]
            if len(matches) != 1:
                return False
            stop = matches[0]
            if stop.qty != e.qty or stop.filled_qty != e.qty or stop.stop_price != e.stop_price:
                return False
            fills = (await s.execute(select(Execution, ExecutionEvidence.evidence).outerjoin(
                ExecutionEvidence, ExecutionEvidence.execution_id == Execution.id).where(
                Execution.order_id.in_([e.order_id, stop.id])))).all()
            obs = self.engine.paper_observation(pid)
            if (not obs or obs.get("stops") is None or obs["holdings"].get(e.ticker, 0) != 0
                    or any(row["ticker"] == e.ticker for row in obs["stops"])):
                return False
            if (not fills or any(not self.engine.matches_paper_execution(pid, proof)
                    or proof.get("commission") == "unknown" or f.symbol != e.ticker or f.portfolio_id != pid
                    or f.side != ("BUY" if f.order_id == e.order_id else "SELL")
                    or not all(math.isfinite(v) for v in (f.qty, f.price, f.commission))
                    or min(f.qty, f.price) <= 0 for f, proof in fills)):
                return False
            buys = [f for f, _ in fills if f.side == "BUY"]
            sells = [f for f, _ in fills if f.side == "SELL"]
            if (not buys or not sells or sum(f.qty for f in buys) != e.qty or sum(f.qty for f in sells) != e.qty
                    or min(f.ts for f in sells) <= max(f.ts for f in buys)):
                return False
            closed = max(f.ts for f in sells)
            if closed > dt.datetime.fromisoformat(obs["syncedAt"]):
                return False
            proceeds = sum(f.qty * f.price for f in sells)
            cost = sum(f.qty * f.price for f in buys)
            if not math.isclose(cost / e.qty, e.entry_price, abs_tol=0.0001):
                return False
            fees = sum(f.commission for f, _ in fills)
            ms = int(closed.timestamp() * 1000)
            reason = "Confirmed broker stop fill"
            record = dict(leg=e.ticker, orderId=stop.id, qty=e.qty, filledQty=e.qty,
                          price=proceeds/e.qty, status="FILLED", kind="venue_stop", reason=reason, ts=ms, filledTs=ms)
            p.legs = [{**p.legs[0], "qty": 0}]
            p.status = "closed"
            p.state = {**(p.state or {}), "exits": [*(p.state or {}).get("exits", []), record],
                       "closedMs": ms, "closeReason": reason, "realizedPnl": proceeds-cost, "venueStopQty": 0}
            e.status, e.exit_price, e.exit_ts, e.exit_reason = "closed", proceeds/e.qty, closed, reason
            e.gross_pnl, e.fees, e.net_pnl, e.orders_filled = proceeds-cost, fees, proceeds-cost-fees, 2
            e.reason = reason
            e.updated_at = p.updated_at = utcnow()
            s.add(Event(type=ev.SCOUT_ENTRY, aggregate_type="scout", aggregate_id=e.candidate_id,
                        portfolio_id=pid, payload=dict(technique=TECHNIQUE_ID, id=e.id, book=e.book, ticker=e.ticker,
                        stage="closed", code="broker_stop", reason=reason, positionId=p.id, orderId=stop.id)))
            return True

    async def sync_entries(self) -> int:
        async with self._sync_lock:
            return await self._sync_entries()

    async def _sync_entries(self) -> int:
        """Entered rows whose managed position closed: exit price, gross/net P&L (after $1 per filled order;
        the half spread is embodied in the ask/bid fills and reported apart, never charged twice)."""
        async with self.engine.sf() as s:
            rows = (await s.execute(select(ScoutEntry).where(ScoutEntry.status == "entered"))).scalars().all()
            pids = [r.position_id for r in rows if r.position_id]
            pos = {p.id: p for p in (await s.execute(select(ManagedPositionRow).where(
                ManagedPositionRow.id.in_(pids)))).scalars().all()} if pids else {}
        n = 0
        fee = float(self.s("fee_per_order", 1.0))
        for e in rows:
            p = pos.get(e.position_id)
            if e.book == PAPER_LANE and p and p.status == "released":
                if await self._settle_carried_stop(e.id):
                    n += 1
                continue
            if p is None or p.status != "closed":
                continue
            if e.book == PAPER_LANE and (p.technique != TECHNIQUE_ID or p.symbol != e.ticker
                                         or p.portfolio_id != e.portfolio_id):
                continue
            st = p.state or {}
            exits = [x for x in st.get("exits") or [] if float(x.get("filledQty") or 0) > 0]
            qty = sum(float(x["filledQty"]) for x in exits)
            if (not e.qty or not math.isclose(qty, e.qty)
                    or any(not x.get("price") for x in exits)):
                # The simulator can deliver the protective order before the manager sees
                # the sale. A zero holding does not establish the exit price or profit.
                if e.book != PAPER_LANE:
                    from .accounting import reconcile_shadow
                    async with self.engine.sf() as session, session.begin():
                        if await reconcile_shadow(session, e.id, fee, commit_changes=True):
                            n += 1
                continue
            px = (sum(float(x["filledQty"]) * float(x.get("price") or 0) for x in exits) / qty) if qty else None
            gross = float(st.get("realizedPnl") or 0.0)
            orders = 1 + len(exits)
            closed_ms = st.get("closedMs")
            await self._update_entry(e.id, status="closed", exit_price=px, gross_pnl=round(gross, 4),
                                     exit_ts=dt.datetime.fromtimestamp(closed_ms / 1000, dt.timezone.utc) if closed_ms else utcnow(),
                                     exit_reason=st.get("closeReason"), orders_filled=orders, fees=orders * fee,
                                     net_pnl=round(gross - orders * fee, 4))
            await self._finish(e.id, status="closed", reason=f"closed: {st.get('closeReason')}", code="closed",
                               spread=e.spread_pct)
            n += 1
        return n

    def _mark(self, ticker: str) -> float | None:
        """Open positions are marked at the bid while the regular session trades. Outside it (the 16:30 ET
        report) the after-hours bid of a mid-cap is thin and low - 2026-10-09 it marked PENG at 75.65 against a
        76.28 close - so the mark is the regular-session price then."""
        q = self.engine.quotes.get(ticker)
        if q is None:
            return None
        reg = float(getattr(q, "reg_price", 0) or 0)
        if reg > 0 and str(getattr(q, "session", "") or "") in ("post", "closed", "pre"):
            return reg
        return float(q.bid) if q.bid and q.bid > 0 else (float(q.last) if q.last else None)

    async def _paper_review(self, session, rows, unresolved):
        """No order actions. Report observed broker quantities separately from Scout's records."""
        entries = [r for r in rows if r.id in unresolved]
        if not entries:
            return []
        pid = str(self.s("paper_portfolio_id", "") or "")
        observation = self.engine.paper_observation(pid)
        stops = (observation or {}).get("stops")
        references = [s["reference"] for s in (stops or []) if s.get("reference")]
        linked = {}
        if references:
            linked = {o.id: o for o in (await session.scalars(select(Order).where(
                Order.id.in_(references), Order.portfolio_id == pid, Order.technique == TECHNIQUE_ID,
                Order.side == "SELL", Order.order_type.in_(("STP", "STP_LMT"))
            ))).all()}
        review = []
        for entry in entries:
            observed = observation if entry.portfolio_id == pid else None
            evidence = []
            if observed and stops is not None:
                for stop in stops:
                    if stop["ticker"] != entry.ticker:
                        continue
                    local = linked.get(stop.get("reference"))
                    status = local.status if local and local.symbol == entry.ticker else None
                    evidence.append({k: stop[k] for k in ("price", "remaining", "status", "tif")}
                                    | {"localStatus": status})
            review.append({"ticker": entry.ticker, "entryDate": entry.entry_date, "qty": entry.qty,
                           "reason": unresolved[entry.id], "observedAt": observed["syncedAt"] if observed else None,
                           "brokerQty": observed["holdings"].get(entry.ticker, 0) if observed else None,
                           "observedStops": evidence if observed and stops is not None else None})
        return sorted(review, key=lambda item: (item["entryDate"], item["ticker"]))

    async def _paper_results(self, session, rows, *, matched=None):
        """Price only matched round trips. Never estimate a missing execution or commission."""
        from ...models import Execution, ExecutionEvidence
        from collections import Counter, defaultdict

        paper = [r for r in rows if r.book == PAPER_LANE]
        closed = [r for r in paper if r.status == "closed"]
        positions = {p.id: p for p in (await session.scalars(select(ManagedPositionRow).where(
            ManagedPositionRow.id.in_([r.position_id for r in closed])))).all()} if closed else {}
        pairs = {}
        for r in closed:
            pos = positions.get(r.position_id)
            if not pos or pos.status != "closed" or pos.technique != TECHNIQUE_ID or not r.order_id:
                continue
            exits = [x.get("orderId") for x in (pos.state or {}).get("exits", []) if x.get("filledQty")]
            if exits and all(exits) and pos.symbol == r.ticker and pos.portfolio_id == r.portfolio_id:
                pairs[r.id] = [r.order_id, *exits]
        uses = Counter(oid for ids in pairs.values() for oid in ids)
        fills = defaultdict(list)
        if uses:
            query = (select(Execution, ExecutionEvidence.evidence).outerjoin(
                ExecutionEvidence, ExecutionEvidence.execution_id == Execution.id)
                .join(Order, Order.id == Execution.order_id)
                .where(Execution.order_id.in_(list(uses)), Order.technique == TECHNIQUE_ID))
            for fill, evidence in (await session.execute(query)).all():
                fills[fill.order_id].append((fill, evidence or {}))
        results = []
        for r in closed:
            ids = pairs.get(r.id, [])
            if not ids or any(uses[oid] != 1 or not fills[oid] for oid in ids):
                continue
            entries = [pair for oid in ids for pair in fills[oid]]
            if any(x.portfolio_id != r.portfolio_id or x.symbol != r.ticker or x.price <= 0 or x.qty <= 0
                   or not all(math.isfinite(v) for v in (x.price, x.qty, x.commission))
                   or x.side != ("BUY" if x.order_id == r.order_id else "SELL")
                   or not evd.get("venue") or evd.get("commission") == "unknown" or not evd.get("account")
                   for x, evd in entries):
                continue
            if len({(evd["venue"], evd["account"]) for _, evd in entries}) != 1:
                continue
            if not all(math.isclose(sum(x.qty for x, _ in entries if x.side == side), r.qty or 0)
                       for side in ("BUY", "SELL")):
                continue
            fees = sum(x.commission for x, _ in entries)
            pnl = sum(x.price * x.qty * (1 if x.side == "SELL" else -1) for x, _ in entries) - fees
            if matched is not None:
                matched[r.id] = (pnl, fees)
            results.append((max(x.ts for x, _ in entries), pnl, fees))
        value = peak = drawdown = 0.0
        for _, net, _ in sorted(results):
            value += net
            peak = max(peak, value)
            drawdown = max(drawdown, peak - value)
        verified = len(results) == len(closed) and bool(results)
        sources = {}
        reasons = Counter()
        for r in paper:
            if r.status in ("skipped", "unfilled"):
                reason = (r.reason or "").lower()
                if reason.startswith(("paper_unavailable:", "paper_wait:")):
                    reasons["gateway"] += 1
                elif "reconcil" in reason:
                    reasons["reconciliation"] += 1
                elif "already holds" in reason:
                    reasons["capacity"] += 1
                elif reason.startswith(("limit_expired:", "level_not_reached:")):
                    reasons["limit"] += 1
                elif reason.startswith("window_missed:"):
                    reasons["window"] += 1
                elif reason.startswith("spread:"):
                    reasons["spread"] += 1
                elif r.status == "unfilled":
                    reasons["unfilled"] += 1
                else:
                    reasons["other"] += 1
            source = (r.config or {}).get("source") or (r.config or {}).get("mirrorOf") or "unknown"
            bucket = sources.setdefault(source, {"plans": 0, "filled": 0})
            bucket["plans"] += 1
            bucket["filled"] += int(r.status in ("closed", "entered"))
        return {"matched": len(results), "closedNet": round(value, 2) if verified else None,
                "commissions": round(sum(x[2] for x in results), 2) if verified else None,
                "closedDrawdown": round(drawdown, 2) if verified else None,
                "wins": sum(x[1] > 0 for x in results), "sources": sources,
                "lastFill": max((r.entry_ts.isoformat() for r in paper if r.entry_ts), default=None),
                "firstSession": min((r.entry_date for r in paper), default=None), "skipCounts": dict(reasons),
                "sessions": len({r.entry_date for r in paper})}

    async def lanes(self) -> list[dict]:
        """Per-lane book stats: open/closed trades, after-cost P&L (closed realized + open marked at the bid
        less the entry fee and the exit fee still to pay), hit rate on closed trades."""
        async with self.engine.sf() as s:
            rows = (await s.execute(select(ScoutEntry))).scalars().all()
            protected = {}
            unresolved = await self._paper_unresolved(s, protected=protected)
            matched = {}
            actual = await self._paper_results(s, rows, matched=matched)
            paper_review = await self._paper_review(s, rows, unresolved)
        # Read projection only. Keep unpriced legacy closes explicitly estimated.
        for entry in rows:
            if entry.id in matched:
                entry.net_pnl, entry.fees = matched[entry.id]
        fee = float(self.s("fee_per_order", 1.0))
        books = {p.get("sourceName", "")[len(bk.LANE_SOURCE_PREFIX):]: p for p in self.engine.positions.portfolios()
                 if p.get("kind") == "shadow" and p.get("book") == bk.BOOK_TAG}
        out = []
        lanes = list(bk.all_lanes())
        lanes.extend(b for b in SIM_ONLY if any(r.book == b for r in rows))
        if any(r.book == PAPER_LANE for r in rows):
            lanes.append(PAPER_LANE)                    # PLAN 9.10: the paper-account mirror of the agent picks
            books[PAPER_LANE] = {"id": str(self.s("paper_portfolio_id", "") or "") or None}
        for lane in lanes:
            mine = [r for r in rows if r.book == lane]
            closed = [r for r in mine if r.status == "closed"]
            open_ = [r for r in mine if r.status == "entered" and r.id not in unresolved]
            disputed = paper_review if lane == PAPER_LANE else []
            realized = sum(float(r.net_pnl or 0) for r in closed)
            unreal = 0.0
            open_rows = []
            for r in open_:
                m = self._mark(r.ticker)
                u = ((m - float(r.entry_price or 0)) * float(r.qty or 0) - 2 * fee) if m is not None else None
                if u is not None:
                    unreal += u
                open_rows.append({**entry_dict(r), "mark": m, "openNetPnl": None if u is None else round(u, 2)})
            wins = sum(1 for r in closed if float(r.net_pnl or 0) > 0)
            incomplete = bool(disputed) or (lane == PAPER_LANE and any(t["mark"] is None for t in open_rows))
            out.append({"lane": lane, "label": "Paper account (Scout)" if lane == PAPER_LANE
                        else bk.lane_label(lane), "portfolioId": (books.get(lane) or {}).get("id"),
                        "entries": len(mine), "open": len(open_), "closed": len(closed),
                        "skipped": sum(1 for r in mine if r.status in ("skipped", "unfilled")),
                        "pending": sum(1 for r in mine if r.status in ("pending", "ordering") and r.id not in unresolved),
                        **({"brokerResults": actual, "realizedEstimated": len(matched) != len(closed), "brokerHeld": [
                            {k: v for k, v in item.items() if k != "reference"} for item in protected.values()]} if lane == PAPER_LANE else {}),
                        "unresolved": len(disputed), "unresolvedTrades": disputed,
                        "realizedNet": round(realized, 2), "openNet": None if incomplete else round(unreal, 2),
                        "totalNet": None if incomplete else round(realized + unreal, 2),
                        "hitRate": round(wins / len(closed), 4) if closed else None,
                        "openTrades": open_rows, "closedTrades": [entry_dict(r) for r in closed][-50:]})
        return out

    # ------------------------------------------------------------------ reads
    async def verdicts_for(self, cids: list[str]) -> dict[str, list[dict]]:
        if not cids:
            return {}
        async with self.engine.sf() as s:
            rows = (await s.execute(select(ScoutVerdict).where(ScoutVerdict.candidate_id.in_(cids)))).scalars().all()
        out: dict[str, list[dict]] = {}
        for v in rows:
            out.setdefault(v.candidate_id, []).append(verdict_dict(v))
        return out

    async def entries_for(self, cids: list[str]) -> dict[str, list[dict]]:
        if not cids:
            return {}
        async with self.engine.sf() as s:
            rows = (await s.execute(select(ScoutEntry).where(ScoutEntry.candidate_id.in_(cids)))).scalars().all()
        out: dict[str, list[dict]] = {}
        for e in rows:
            out.setdefault(e.candidate_id, []).append(entry_dict(e))
        return out

    # ------------------------------------------------------------------ daily report
    async def daily_report(self, now: dt.datetime | None = None) -> dict:
        now = (now or dt.datetime.now(ET)).astimezone(ET)
        day = now.date().isoformat()
        closed_now = await self.sync_entries()
        async with self.engine.sf() as s:
            cands = (await s.execute(select(ScoutCandidate.kind, ScoutCandidate.status, func.count()).where(
                ScoutCandidate.signal_date == day).group_by(ScoutCandidate.kind, ScoutCandidate.status))).all()
            verdicts = (await s.execute(select(ScoutVerdict.lane, ScoutVerdict.status, ScoutVerdict.verdict,
                                               func.count()).where(ScoutVerdict.day == day)
                                        .group_by(ScoutVerdict.lane, ScoutVerdict.status, ScoutVerdict.verdict))).all()
            todays = (await s.execute(select(ScoutEntry).where(ScoutEntry.entry_date == day))).scalars().all()
            exits = (await s.execute(select(ScoutEntry).where(ScoutEntry.status == "closed"))).scalars().all()
        lo = dt.datetime.combine(now.date(), dt.time(0, 0), ET)
        exits_today = [entry_dict(e) for e in exits if e.exit_ts and e.exit_ts >= lo]
        lanes = await self.lanes()
        spend = await self.spent_today(day)
        data = {
            "day": day, "at": now.isoformat(),
            "candidates": [{"kind": k, "status": st, "n": n} for k, st, n in cands],
            "verdicts": [{"lane": l, "status": st, "verdict": v, "n": n} for l, st, v, n in verdicts],
            "entries": [{"ticker": e.ticker, "book": e.book, "status": e.status, "reason": e.reason,
                         "entryPrice": e.entry_price, "qty": e.qty} for e in todays],
            "exits": [{"ticker": e["ticker"], "book": e["book"], "exitReason": e["exitReason"], "netPnl": e["netPnl"]}
                      for e in exits_today],
            "closedNow": closed_now,
            "paperResults": next((l["brokerResults"] for l in lanes if l["lane"] == PAPER_LANE), None),
            "lanes": [{k: l[k] for k in ("lane", "label", "entries", "open", "closed", "realizedNet", "openNet",
                                         "totalNet", "hitRate", "unresolved")} for l in lanes],
            "llm": {**spend, "budgetUsd": float(self.s("llm_budget_usd_day", 15.0))},
        }
        agent = getattr(self.svc, "agent", None)
        if agent is not None:
            try:
                data["agent"] = await agent.summary(day)
            except Exception:                    # noqa: BLE001 - the report never fails on the agent section
                log.exception("scout report: agent summary")
        async with self.engine.sf() as s:
            row = await s.get(ScoutReport, day)
            if row is None:
                s.add(ScoutReport(day=day, data=data, created_at=utcnow()))
            else:
                row.data = data
                row.created_at = utcnow()
            await s.commit()
        await self.engine.journal.append(ev.SCOUT_DAILY_REPORT, {"technique": TECHNIQUE_ID, **data},
                                         aggregate_type="scout", aggregate_id=day)
        return data

    async def reports(self, limit: int = 10) -> list[dict]:
        async with self.engine.sf() as s:
            rows = (await s.execute(select(ScoutReport).order_by(ScoutReport.day.desc()).limit(limit))).scalars().all()
        return [r.data for r in rows]

    # ------------------------------------------------------------------ default providers
    async def _issuer_facts(self, cik: str | None) -> tuple[list[str], str | None]:
        if not cik:
            return [], None
        data = await self.svc._submissions(cik)
        if not data:
            return [], None
        names = [data.get("name") or ""] + [f.get("name") or "" for f in data.get("formerNames") or []]
        return [n for n in names if n], data.get("sicDescription")

    async def _filing_text(self, cik: str | None, accession: str | None) -> tuple[str | None, list[str]]:
        if not cik or not accession:
            return None, []
        client = self.svc.edgar_factory()
        try:
            raw = await client.submission_text(f"edgar/data/{int(str(cik))}/{accession}.txt")
        except Exception as exc:                 # noqa: BLE001 - the packet says "no text", the lane still runs
            log.info("scout 8-K text %s: %s", accession, exc)
            return None, []
        finally:
            await client.aclose()
        return an.release_text(raw)
