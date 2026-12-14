"""The morning desk surface (POST-SOAK-BUILD-PLAN Phase 1).

The user is three time zones behind the market: the open is 06:30 local. This
module owns the three technique-agnostic jobs that make mornings safe:

- `roll_watchdog` (09:00 ET): every registered plan runner sweeps for plans the
  close missed (`PlanRunner.roll_stale`) — a restart inside the close window can
  skip both the bar-driven close and the 16:05 clock.
- `soak_nightly` (17:30 ET): the practice-soak scorecard, persisted for free via
  the scheduler's `ScheduledJobRan` journal row.
- `morning_report` (08:25 ET): ONE composed answer to "what needs me" — pushed
  (web push + Telegram) and served at GET /api/desk/morning for the Dashboard.

Everything composes from existing state; this module writes nothing but journal
rows. Times are settings (`desk.*`) so they stay UI-editable and journaled.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import logging
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .events import statement_income_key
from .models import Event, RawContent, Signal

ET = ZoneInfo("America/New_York")
log = logging.getLogger("zargar.desk")


def _prev_close_utc(now: dt.datetime | None = None) -> dt.datetime:
    """The most recent 16:00 ET before now — 'overnight' starts there."""
    now_et = (now or dt.datetime.now(dt.timezone.utc)).astimezone(ET)
    close = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
    if now_et <= close:
        close -= dt.timedelta(days=1)
    while close.weekday() >= 5:                    # weekend: back to Friday
        close -= dt.timedelta(days=1)
    return close.astimezone(dt.timezone.utc)


class DeskService:
    def __init__(self, engine) -> None:
        self.engine = engine
        self.last_report: dict | None = None       # served instantly after compose

    # ------------------------------------------------------------- watchdog
    async def roll_watchdog(self) -> dict:
        out: list[dict] = []
        for tid, runner in (getattr(self.engine, "plan_runners", None) or {}).items():
            try:
                out.extend(await runner.roll_stale())
            except Exception:
                log.exception("roll watchdog failed for %s", tid)
        if out:
            log.warning("roll watchdog acted on %d plan(s): %s", len(out),
                        ", ".join(f"{x['symbol']}({'rolled' if x['rolled'] else x['status']})"
                                  for x in out))
        return {"acted": len(out), "plans": out}

    # ------------------------------------------------------------- soak
    async def soak_nightly(self) -> dict:
        from .tools.soak_report import collect
        out = await collect(self.engine, 30)
        # persistence is the scheduler's ScheduledJobRan row (result payload)
        return out

    async def _latest_job_result(self, job: str) -> dict | None:
        from .scheduler import SCHEDULED_JOB_RAN
        async with self.engine.sf() as session:
            rows = (await session.execute(
                select(Event.payload).where(Event.type == SCHEDULED_JOB_RAN)
                .order_by(Event.ts.desc()).limit(100))).scalars().all()
        for p in rows:
            if (p or {}).get("job") == job:
                return p.get("result") if isinstance(p.get("result"), dict) else None
        return None

    # ------------------------------------------------------------- composer
    async def morning_report(self) -> dict:
        eng = self.engine
        since = _prev_close_utc()
        now = dt.datetime.now(dt.timezone.utc)

        # -- needs you: pending proposals (fail-closed ones called out) --------
        pending = []
        if getattr(eng, "proposals", None) is not None:
            try:
                pending = await eng.proposals.list_pending()
            except Exception:
                log.exception("morning: proposals unavailable")
        from .signals.sources import resolve_policy
        analyst_on = bool(eng.settings.get("techniques.tip.analyst_enabled", True))
        needs_props = []
        for p in pending:
            ctx = p.get("context") or {}
            src = ctx.get("sourceName")
            verdict = (ctx.get("analyst") or {}).get("verdict")
            fail_closed = (analyst_on and not verdict
                           and resolve_policy(eng.settings, src).mode == "auto")
            needs_props.append({
                "id": p.get("id"), "symbol": p.get("symbol"), "source": src,
                "qty": p.get("qty"), "limitPrice": p.get("limitPrice"),
                "expiresAt": p.get("expiresAt"),
                "verdict": verdict,
                "failClosed": fail_closed,
                "why": ("the analyst produced no verdict — auto-approve failed CLOSED"
                        if fail_closed else
                        f"analyst said {verdict}" if verdict else "awaiting your call"),
            })

        # -- needs you: plans flagged / needing attention ----------------------
        attention = []
        armed_by_technique: dict[str, dict] = {}
        for tid, runner in (getattr(eng, "plan_runners", None) or {}).items():
            counts = {"armed": 0, "paused": 0, "inTrade": 0}
            for ap in list(getattr(runner, "_armed", {}).values()):
                if ap.status == "armed":
                    counts["armed"] += 1
                elif ap.status == "paused":
                    counts["paused"] += 1
                if any(t.remaining > 0 for t in ap.trades.values()):
                    counts["inTrade"] += 1
                try:
                    port = eng.positions.portfolio(ap.config.portfolio_id) or {}
                    reasons = ap._attention_reasons(port)
                except Exception:
                    reasons = []
                if reasons:
                    attention.append({"runId": ap.run_id, "symbol": ap.symbol,
                                      "technique": tid, "reasons": reasons})
            armed_by_technique[tid] = counts

        # -- follow-up flags journaled overnight (a "close"/"update_stop" from
        #    the source against a still-waiting plan) --------------------------
        # a run is "still waiting" only if some runner holds it armed/paused —
        # follow-up flags for plans since disarmed are history, not homework
        live_runs: set[str] = set()
        for runner in (getattr(eng, "plan_runners", None) or {}).values():
            for ap in getattr(runner, "_armed", {}).values():
                if ap.status in ("armed", "paused"):
                    live_runs.add(ap.run_id)
        async with eng.sf() as session:
            follow = (await session.execute(
                select(Event.payload).where(
                    Event.type == "TechniquePlanError", Event.ts >= since))).scalars().all()
            seen_runs: dict[str, dict] = {}
            for p in follow:
                if not str((p or {}).get("error", "")).startswith("source follow-up"):
                    continue
                rid = str((p or {}).get("runId") or "")
                if rid and rid not in live_runs:
                    continue                     # already disarmed — not homework
                # one row per plan, latest note wins (eva reposts stop updates)
                seen_runs[rid or f"?{len(seen_runs)}"] = {
                    "symbol": (p or {}).get("symbol"),
                    "note": str((p or {}).get("error"))[:160], "runId": rid or None}
            follow_ups = list(seen_runs.values())
            rolls = (await session.execute(
                select(Event.payload).where(
                    Event.type == "TechniquePlanRolled", Event.ts >= since))).scalars().all()
            overnight_rows = (await session.execute(
                select(Signal).where(Signal.created_at >= since)
                .order_by(Signal.created_at.asc()))).scalars().all()
            from .signals.service import experiment_tag
            overnight = [{"ticker": r.ticker, "source": r.source_name,
                          "status": r.status, "action": r.action,
                          "at": r.created_at.isoformat() if r.created_at else None,
                          "id": r.id}
                         for r in overnight_rows
                         if experiment_tag(r.extraction) is None]   # research batches are not tips
            from sqlalchemy import func
            err_content = int((await session.execute(
                select(func.count()).select_from(RawContent)
                .where(RawContent.status == "error"))).scalar_one())

        report = {
            "date": now.astimezone(ET).strftime("%Y-%m-%d"),
            "generatedAt": now.isoformat(),
            "needsYou": {
                "pendingProposals": needs_props,
                "failClosedCount": sum(1 for x in needs_props if x["failClosed"]),
                "attention": attention,
                "followUps": follow_ups,
            },
            "overnight": {"tips": overnight,
                          "counts": _count_by(overnight, "status")},
            "today": {
                "armedByTechnique": armed_by_technique,
                "rolled": [{"symbol": (p or {}).get("symbol"),
                            "to": (p or {}).get("to"),
                            "runId": (p or {}).get("runId")} for p in rolls],
                "rollWatchdog": await self._latest_job_result("roll_watchdog"),
            },
            "soak": await self._latest_job_result("soak_nightly"),
            "tips": await self._tips_metrics(),
            "intake": {
                "errorContent": err_content,
                # since-boot resilience tally (POST-SOAK 4.4)
                **(getattr(getattr(eng, "signals_service", None), "counters", None) or {}),
                "analystApiRetries": _analyst_retries(),
            },
        }
        self.last_report = report
        return report

    async def _tips_metrics(self) -> dict | None:
        """Tips v0.9 V7.3 (2026-10-05): utilisation, open risk vs cap, horizon mix, MFE kept, noise stop-outs per
        bound Tips book (techniques/tip/desk_metrics.py). Bounded; a failure leaves the block out."""
        try:
            from .techniques.tip.desk_metrics import tips_daily
            import asyncio as _asyncio
            return await _asyncio.wait_for(tips_daily(self.engine), 20.0)
        except Exception:                          # noqa: BLE001 - the morning report never fails on this
            log.debug("morning: tips metrics unavailable", exc_info=True)
            return None

    # ------------------------------------------------------------- ledger
    async def ledger(self, days: int = 30, workspace: str | None = None, scope: str | None = None,
                     currency: str | None = None) -> dict:
        """The plain-language money view (user 2026-09-01: 'what was bought,
        what was sold, how much gain each time'). REAL books only (sim/live/
        paper) — research books never. Round trips are FIFO-paired per
        (book, symbol) from executions; book corrections (PortfolioAdjusted)
        appear as their own rows so the ledger reconciles to the dollar."""
        from sqlalchemy import Numeric, select

        from .models import Event, Execution, Order
        eng = self.engine
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
        # follow the workspace, like the Dashboard headline: practice = sim
        # books; live = the real accounts (research/shadow books never)
        # W6.5: the caller's VIEW when given (the UI switch is per browser); else the routing mode as before
        live_ws = (workspace == "live") if workspace else str(eng.settings.get("trading.mode", "practice")) == "live"
        # 2026-10-05 (user): paper money is never summed with real money - the live workspace shows REAL books
        # (kind live) by default and the IBKR paper book only when asked (scope=paper)
        scope = "paper" if scope == "paper" else ("real" if live_ws else "practice")
        kinds = ("paper",) if scope == "paper" else (("live",) if live_ws else ("sim",))
        real = {p["id"]: p for p in eng.positions.portfolios()
                if p["kind"] in kinds}
        async with eng.sf() as session:
            rows = (await session.execute(
                select(Execution, Order.technique, Order.source, Order.tags)
                .join(Order, Order.id == Execution.order_id)
                .where(Execution.portfolio_id.in_(list(real)))
                .order_by(Execution.ts.asc()))).all()
            # book corrections with a cash effect on THESE books only (a cleanup
            # note with cashDelta 0 never renders); after the 09-01 projection
            # cleanup none remain — kept for the general case
            all_adj = (await session.execute(
                select(Event).where(Event.type == "PortfolioAdjusted").order_by(Event.id))).scalars().all()
            # the journal is append-only: a correction is retired by a LATER
            # event carrying `supersedes: <event id>`, never by editing it
            superseded = {int((a.payload or {}).get("supersedes") or 0) for a in all_adj}
            def adjustment_day(a):
                data = a.payload or {}
                if scope == "paper" and data.get("source") == "ibkr_statement":
                    try:
                        return dt.date.fromisoformat(data.get("effectiveDate")).isoformat()
                    except (TypeError, ValueError):
                        pass
                return a.ts.astimezone(ET).date().isoformat()

            # An imported distribution belongs to its statement day. Preserve the
            # actual journal timestamp and keep historical income in all-time totals.
            adj_rows = []
            seen_income = set()
            for a in all_adj:
                data = a.payload or {}
                if a.portfolio_id not in real or a.id in superseded or (scope != "paper" and a.ts < cutoff):
                    continue
                amount = float(data.get("cashDelta") or 0)
                if not amount or (scope != "paper" and abs(amount) < 0.01):
                    continue
                if scope == "paper" and data.get("source") == "ibkr_statement":
                    # Re-exports can have a different file digest. Derive the same
                    # key for pre-key journal rows without rewriting history.
                    income_key = statement_income_key(data)
                    if income_key:
                        key = (a.portfolio_id, str(income_key))
                        if key in seen_income:
                            continue
                        seen_income.add(key)
                adj_rows.append(a)
            # the book's BASELINE: a sim book can be reset to a flat starting
            # cash (the Practice book was, 2026-08-25) — trades before the last
            # flat point were wiped with the reset and must not count, or
            # start + banked + riding never equals the total (audit 2026-09-01)
            from sqlalchemy import func
            from .models import EquityPoint
            baseline_ms: dict[str, int] = {}
            for pid, p in real.items():
                start = round(float(p.get("startingCash") or 0), 2)
                if start <= 0:
                    continue
                ts = (await session.execute(
                    select(func.max(EquityPoint.ts)).where(
                        EquityPoint.portfolio_id == pid,
                        func.round(EquityPoint.cash.cast(Numeric), 2) == start,
                        func.round(EquityPoint.equity.cast(Numeric), 2) == start))).scalar()
                if ts:
                    baseline_ms[pid] = int(ts)
        rows = [r for r in rows
                if int(r[0].ts.timestamp() * 1000) >= baseline_ms.get(r[0].portfolio_id, 0)]

        # the WHY behind each order, for the row detail: the exit decision that
        # sent it (position manager / armed plan) or the proposal/analyst that
        # opened it — pulled from the journal, never guessed
        order_ids = {r[0].order_id for r in rows}
        reasons: dict[str, str] = {}
        # (leg symbol, ts, text, portfolio) — the PORTFOLIO is part of the
        # identity (Codex v0.7.44 review, 2026-09-10): symbol/time matching
        # without it attached a shadow share plan's "TP1 11.3617 reached" to
        # the Practice option loss on the same underlying. A reason may only
        # explain a fill in ITS OWN book; anything else says so.
        exits: list[tuple[str, dt.datetime, str, str | None]] = []
        if order_ids:
            async with eng.sf() as session:
                evs = (await session.execute(
                    select(Event.type, Event.aggregate_id, Event.payload, Event.ts,
                           Event.portfolio_id).where(
                        Event.type.in_(("ManagedPositionExit", "TechniquePlanExit",
                                        "OrderIntentCreated"))))).all()
            for etype, agg, payload, ts, ev_pid in evs:
                p = payload or {}
                pid = str(p.get("portfolioId") or ev_pid or "") or None
                if etype == "OrderIntentCreated" and agg in order_ids:
                    src = p.get("source")
                    reasons[agg] = ("opened from an approved proposal" if src == "signal" else
                                    "opened automatically (auto mode)" if src == "auto" else
                                    "opened by an armed plan" if src == "technique" else
                                    "placed by hand" if src == "manual" else f"opened · {src}")
                elif etype == "ManagedPositionExit":
                    exits.append((str(p.get("leg") or p.get("symbol") or "").upper(), ts,
                                  f"exit · {p.get('kind')}: {p.get('reason')}", pid))
                elif etype == "TechniquePlanExit":
                    exits.append((str(p.get("optionSymbol") or p.get("symbol") or "").upper(), ts,
                                  f"exit · {p.get('kind')}: {p.get('reason')}", pid))
            # exit decisions don't carry order ids: the SELL fill on the same leg
            # within 10 minutes AFTER the decision, IN THE SAME BOOK, is that
            # decision's order; a candidate in another book is never borrowed
            import re as _re
            for e, _, source, _ in rows:
                if e.side != "SELL":
                    continue
                if scope == "paper" and source == "statement":
                    reasons[e.order_id] = "Paper statement · broker sale, originating order unverified"
                    continue
                sym = e.symbol.upper()
                und = (_re.match(r"^[A-Z]{1,6}", sym) or [sym])[0] if len(sym) > 10 else sym
                best = None
                cross_only = False
                for leg, ts, txt, pid in exits:
                    # armed-plan exits log the underlying; the manager logs the leg
                    if leg in (sym, und) and 0 <= (e.ts - ts).total_seconds() <= 600:
                        if pid and pid != e.portfolio_id:
                            cross_only = True
                            continue
                        if best is None or ts > best[0]:
                            best = (ts, txt)
                if best:
                    reasons[e.order_id] = best[1]
                elif cross_only:
                    reasons[e.order_id] = ("exit · reason unmatched (a same-time decision "
                                           "exists only in another book — not borrowed)")

        def reason_of(oid: str | None) -> str | None:
            return reasons.get(oid or "")

        def label(tech, src, tags):
            tip_src = next((str(t).split(":", 1)[1] for t in (tags or [])
                            if str(t).startswith("source:")), None)
            if tech == "tip" or tip_src:
                return f"tip · {tip_src}" if tip_src else "tip"
            if tech:
                return tech.replace("enhanced_market", "EM Options")
            return {"signal": "approved tip", "auto": "auto", "technique": "technique"}.get(src, src)

        trips: list[dict] = []
        open_lots: dict[tuple, list[dict]] = {}
        # gains are AFTER commissions on both legs (fee per unit carried on the
        # lot, so partial closes share it fairly) — price-only gains left a $63
        # hole against the book (audit 2026-09-01)
        for e, tech, src, tags in rows:
            mult = 100.0 if len(e.symbol) > 10 else 1.0
            lots = open_lots.setdefault((e.portfolio_id, e.symbol), [])
            qty, px = float(e.qty), float(e.price)
            fee_unit = float(e.commission or 0) / qty if qty else 0.0
            sgn = 1.0 if e.side == "BUY" else -1.0
            while qty > 1e-9 and lots and lots[0]["sgn"] != sgn:
                lot = lots[0]
                take = min(qty, lot["qty"])
                fee_in, fee_out = lot["fee_unit"] * take, fee_unit * take
                fees = fee_in + fee_out
                gross = (px - lot["px"]) * take * mult * lot["sgn"]
                gain = gross - fees
                trips.append({
                    "symbol": e.symbol, "secType": ("OPT" if mult > 1 else "STK"),
                    "qty": take, "portfolio": real[e.portfolio_id]["name"],
                    "inPrice": lot["px"], "outPrice": px,
                    "inAt": lot["ts"].isoformat(), "outAt": e.ts.isoformat(),
                    "cost": round(lot["px"] * take * mult, 2),
                    "proceeds": round(px * take * mult, 2),
                    "gross": round(gross, 2),
                    "feeIn": round(fee_in, 2), "feeOut": round(fee_out, 2),
                    # Paper fees have fractional cents. Round only after summation.
                    "fees": fees if scope == "paper" else round(fees, 2),
                    "gain": gain if scope == "paper" else round(gain, 2),
                    "short": lot["sgn"] < 0,
                    "label": lot["label"],
                    "inOrderId": lot["order_id"], "outOrderId": e.order_id,
                    "inReason": lot["reason"], "outReason": reason_of(e.order_id),
                    "day": e.ts.astimezone(ET).strftime("%Y-%m-%d"),
                    "_pid": e.portfolio_id,
                })
                lot["qty"] -= take
                qty -= take
                if lot["qty"] <= 1e-9:
                    lots.pop(0)
            if qty > 1e-9:
                lots.append({"sgn": sgn, "qty": qty, "px": px, "ts": e.ts,
                             "fee_unit": fee_unit, "label": label(tech, src, tags),
                             "order_id": e.order_id, "reason": reason_of(e.order_id)})

        open_positions = []
        for (pid, sym), lots in open_lots.items():
            for lot in lots:
                mult = 100.0 if len(sym) > 10 else 1.0
                # the SAME valuation equity() uses (invariant 22) — marking a
                # lot at the last print while the book marks the mid is what
                # put a "+4.00 unexplained" on this page (2026-09-14)
                mark = eng.positions.mark_price(sym, "OPT" if len(sym) > 10 else "STK")
                fee_in = round(lot["fee_unit"] * lot["qty"], 2)
                open_positions.append({
                    "symbol": sym, "qty": lot["qty"] * lot["sgn"],
                    "portfolio": real[pid]["name"],
                    "inPrice": lot["px"], "inAt": lot["ts"].isoformat(),
                    "cost": round(lot["px"] * lot["qty"] * mult, 2),
                    "fees": fee_in,
                    "inOrderId": lot["order_id"], "inReason": lot["reason"],
                    "mark": mark,
                    # what selling here would bank: mark move minus the entry fee
                    "unrealized": (round((mark - lot["px"]) * lot["qty"] * mult * lot["sgn"]
                                         - fee_in, 2) if mark else None),
                    "label": lot["label"],
                    "_pid": pid,
                })

        adjustments = [{
            "day": adjustment_day(a), "at": a.ts.isoformat(),
            "amount": (float(a.payload["cashDelta"]) if scope == "paper"
                       else round(float(a.payload["cashDelta"]), 2)),
            "reason": str((a.payload or {}).get("reason") or "book correction")[:200],
            "_pid": a.portfolio_id,
        } for a in adj_rows]

        # ONE currency for every amount on the page (2026-10-05: a CAD account and a USD paper book were summed as one
        # number). Money amounts convert at the live USD/CAD rate; per-share PRICES stay in the stock's own currency.
        disp = str(currency or "").upper() or None
        book_ccy = {pid: str(p.get("baseCurrency") or "USD").upper() for pid, p in real.items()}
        if disp is None:
            ccys = set(book_ccy.values())
            disp = ccys.pop() if len(ccys) == 1 else "USD"
        fx_missing: set[str] = set()

        def rate(pid: str) -> float:
            src = book_ccy.get(pid, "USD")
            if src == disp:
                return 1.0
            fx = eng.positions.fx
            r = fx.rate(src, disp) or fx.rate(src, disp, max_age_ms=4 * 86_400_000)
            if r is None:
                fx_missing.add(f"{src}->{disp}")
                return 1.0
            return float(r)

        _MONEY = ("cost", "proceeds", "gross", "feeIn", "feeOut", "fees", "gain", "unrealized", "amount")
        for row in [*trips, *open_positions, *adjustments]:
            pid = row.pop("_pid", None)
            r = rate(pid) if pid else 1.0
            row["currency"] = disp
            row["bookCurrency"] = book_ccy.get(pid, disp) if pid else disp
            if r != 1.0:
                for k in _MONEY:
                    if row.get(k) is not None:
                        value = float(row[k]) * r
                        row[k] = value if scope == "paper" and k in ("fees", "gain", "amount") else round(value, 2)

        banked_adjustments = sum(a["amount"] for a in adjustments)
        if scope == "paper":
            first_day = cutoff.astimezone(ET).date().isoformat()
            adjustments = [a for a in adjustments if a["day"] >= first_day]

            window_trips = [t for t in trips if t["day"] >= first_day]
        else:
            window_trips = [t for t in trips if dt.datetime.fromisoformat(t["outAt"]) >= cutoff]
        # today's row always exists — a quiet day shows 0.00, not yesterday's
        # number at the top (2026-09-03: "today" read Wednesday's −812)
        today_key = dt.datetime.now(dt.timezone.utc).astimezone(ET).strftime("%Y-%m-%d")
        day_keys = sorted({t["day"] for t in window_trips}
                          | {a["day"] for a in adjustments} | {today_key}, reverse=True)
        days_out = [{
            "date": d,
            "realized": round(sum(t["gain"] for t in window_trips if t["day"] == d)
                              + sum(a["amount"] for a in adjustments if a["day"] == d), 2),
            "trips": [t for t in window_trips if t["day"] == d],
            "adjustments": [a for a in adjustments if a["day"] == d],
        } for d in day_keys]

        equity = 0.0
        for pid in real:
            with contextlib.suppress(Exception):
                equity += float(await eng.positions.equity(pid) or 0) * rate(pid)
        # Today, the way the Dashboard says it: mark-to-market against the
        # previous session's close (invariant 21). The per-day rows below book
        # a trip's WHOLE gain on the day it closes, so a day's "realized" and
        # its move are different questions — a trade that lost $200 over four
        # days and closed today shows −200 here and only today's slice there.
        # The page shows both, labelled, instead of two numbers called "today".
        day_start = 0.0
        anchored = True
        for pid in real:
            start = None
            with contextlib.suppress(Exception):
                start = await eng.positions.day_start_equity(pid)
            if start is None:
                anchored = False
                break
            day_start += float(start) * rate(pid)
        starting = round(sum(float(p.get("startingCash") or 0) * rate(pid) for pid, p in real.items()), 2)
        # since the baseline: EVERY trip + adjustment (the window only scopes the
        # day list) — so start + banked + riding == total, by construction
        banked_all = round(sum(t["gain"] for t in trips) + banked_adjustments, 2)
        riding = round(sum(x["unrealized"] or 0 for x in open_positions), 2)
        baseline = min(baseline_ms.values()) if baseline_ms else None
        # a REAL account holds money that predates the app (deposits, other
        # brokers' trades): the start+banked+riding identity is a practice-book
        # concept. Live shows what Zargar itself did — banked and riding — and
        # the brokerage total, with no "unexplained" (it is explained: not ours)
        practice = not live_ws and scope != "paper"
        return {
            "asOf": dt.datetime.now(dt.timezone.utc).isoformat(),
            "windowDays": days,
            "workspace": "live" if live_ws else "practice",
            "scope": scope,
            "currency": disp,
            "fxMissing": sorted(fx_missing),
            "books": sorted(p["name"] for p in real.values()),
            "hasPaper": any(p["kind"] == "paper" and not p.get("archived") for p in eng.positions.portfolios()),
            "total": round(equity, 2),
            "startingCash": starting if practice else None,
            "startedAt": (dt.datetime.fromtimestamp(baseline / 1000, dt.timezone.utc)
                          .astimezone(ET).strftime("%Y-%m-%d") if (baseline and practice) else None),
            "sinceStart": round(equity - starting, 2) if practice else None,
            "banked": banked_all,                     # after fees, since the baseline
            "riding": riding,                         # after entry fees, at the live mark
            "unexplained": (round(equity - starting - banked_all - riding, 2) if practice else None),
            "dayStart": round(day_start, 2) if anchored else None,
            "dayMove": round(equity - day_start, 2) if anchored else None,
            "realized": round(sum(t["gain"] for t in window_trips)
                              + sum(a["amount"] for a in adjustments), 2),
            "openValue": round(sum(x["cost"] for x in open_positions), 2),
            "days": days_out,
            "open": open_positions,
        }

    # ------------------------------------------------------------- delivery
    async def morning_send(self) -> dict:
        """Compose + deliver the short form (push + Telegram). The long form is
        the Dashboard card reading GET /api/desk/morning."""
        r = await self.morning_report()
        ny = r["needsYou"]
        lines = []
        if ny["pendingProposals"]:
            fc = ny["failClosedCount"]
            lines.append(f"{len(ny['pendingProposals'])} proposal(s) waiting"
                         + (f" — {fc} fail-closed (analyst gave no verdict)" if fc else ""))
        if ny["followUps"]:
            lines.append(f"{len(ny['followUps'])} plan(s) flagged by source follow-ups")
        if ny["attention"]:
            lines.append(f"{len(ny['attention'])} plan(s) need attention")
        if not lines:
            lines.append("nothing needs you")
        armed = sum(c.get("armed", 0) for c in r["today"]["armedByTechnique"].values())
        tips_n = len(r["overnight"]["tips"])
        body = (" · ".join(lines)
                + f"\nOvernight: {tips_n} tip(s). Today: {armed} plan(s) armed"
                + (f", {len(r['today']['rolled'])} rolled" if r["today"]["rolled"] else "")
                + ".")
        with contextlib.suppress(Exception):
            from .techniques.tip.desk_metrics import summary_line
            _tl = summary_line(r.get("tips"))
            if _tl:
                body += "\n" + _tl
        title = f"Zargar morning — {r['date']}"
        sent = {"push": False, "telegram": False}
        push = getattr(self.engine, "push", None)
        if push is not None:
            try:
                await push.send(title, body, url="/dashboard", tag="desk-morning")
                sent["push"] = True
            except Exception:
                log.exception("morning push failed")
        tg = getattr(self.engine, "telegram", None)
        if tg is not None:
            try:
                from .approvals.telegram import open_keyboard
                from .push import public_url
                await tg.send(f"☀ {title}\n{body}",
                              open_keyboard(public_url(self.engine.settings), "/dashboard"))
                sent["telegram"] = True
            except Exception:
                log.exception("morning telegram failed")
        return {"sent": sent, "title": title, "body": body,
                "needsYou": len(ny["pendingProposals"]) + len(ny["attention"]) + len(ny["followUps"])}

    async def morning_send_scheduled(self) -> dict:
        """The scheduler's entry: 'runs late rather than never' is right for the
        watchdog and the soak, but an EVENING deploy must not fire a 'morning'
        push (found live 2026-08-31: registering after 08:25 pushed at night).
        Past the cutoff we compose only — the Dashboard card stays fresh."""
        now_et = dt.datetime.now(ET)
        cutoff = str(self.engine.settings.get("desk.morning_push_until", "10:30"))
        try:
            hh, mm = (int(x) for x in cutoff.split(":"))
        except ValueError:
            hh, mm = 10, 30
        if now_et.hour * 60 + now_et.minute > hh * 60 + mm:
            r = await self.morning_report()
            ny = r["needsYou"]
            return {"sent": {"push": False, "telegram": False}, "skippedLate": True,
                    "needsYou": (len(ny["pendingProposals"]) + len(ny["attention"])
                                 + len(ny["followUps"]))}
        return await self.morning_send()


def _analyst_retries() -> int:
    try:
        from .techniques.tip.analyst import API_RETRIES
        return int(API_RETRIES["n"])
    except Exception:  # pragma: no cover - counter is best-effort telemetry
        return 0


def _count_by(rows: list[dict], key: str) -> dict:
    out: dict[str, int] = {}
    for r in rows:
        out[str(r.get(key))] = out.get(str(r.get(key)), 0) + 1
    return out


def attach_desk(engine) -> DeskService:
    """Wire the desk jobs into the engine scheduler (idempotent)."""
    desk = DeskService(engine)
    engine.desk = desk
    s = engine.settings
    engine.scheduler.register("roll_watchdog", str(s.get("desk.roll_watchdog_at", "09:00")),
                              desk.roll_watchdog)
    engine.scheduler.register("soak_nightly", str(s.get("desk.soak_at", "17:30")),
                              desk.soak_nightly)
    if bool(s.get("desk.morning_push", True)):
        engine.scheduler.register("morning_report", str(s.get("desk.morning_at", "08:25")),
                                  desk.morning_send_scheduled)
    return desk
