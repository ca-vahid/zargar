"""Read-only outcomes for Scout Lab. Dates select planned entries, not an as-of snapshot."""
from __future__ import annotations

import datetime as dt
import math
from collections import Counter, defaultdict
from statistics import fmean

from sqlalchemy import Row, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...marketstructure.market_calendar import is_trading_day
from ...models import Portfolio, ScoutCandidate, ScoutEntry
from .agent import AGENT_BOOKS, BOOK_OF, PAPER_BOOK, RANDOM_BOOK
from .form4 import ET
from .selection import PAPER_SOURCE


def _risk_multiple(row: Row) -> float | None:
    """Scout's long-side R, with no substitutes for absent or corrupt observations."""
    if row.status != "closed" or row.net_pnl is None or not math.isfinite(row.net_pnl):
        return None
    if not all(x is not None and math.isfinite(x) and x > 0 for x in (row.entry_price, row.stop_price, row.qty)):
        return None
    risk = (row.entry_price - row.stop_price) * row.qty
    if not math.isfinite(risk) or risk <= 0:
        return None
    value = row.net_pnl / risk
    return value if math.isfinite(value) else None


def _skip_reason(reason: str | None) -> str:
    text = (reason or "").strip().lower()
    code = text.partition(":")[0]
    if code in ("limit_expired", "level_not_reached", "window_missed"):
        return "expired"
    if code in ("paper_unavailable", "paper_wait"):
        return "gateway"
    if "reconcil" in text:
        return "reconciliation"
    if "already holds" in text or code == "capacity":
        return "capacity"
    return {"spread": "spread", "no_quote": "noQuote"}.get(code, "other")


def _lane(rows: list[Row]) -> dict:
    counts = Counter(e.status for e in rows)
    filled = counts["entered"] + counts["closed"]
    reasons = Counter(_skip_reason(e.reason) for e in rows if e.status in ("skipped", "unfilled"))
    nets = [e.net_pnl for e in rows if e.status == "closed" and e.net_pnl is not None and math.isfinite(e.net_pnl)]
    rs = [r for e in rows if (r := _risk_multiple(e)) is not None]
    missing_net = counts["closed"] - len(nets)
    return {
        "plans": len(rows), "filled": filled, "open": counts["entered"], "closed": counts["closed"],
        "pending": counts["pending"], "ordering": counts["ordering"],
        "skipped": counts["skipped"], "unfilled": counts["unfilled"], "skipCounts": dict(reasons),
        "fillRate": round(filled / len(rows), 4) if rows else None,
        "closedNet": round(sum(nets), 2) if nets and not missing_net else None, "missingNet": missing_net,
        "validR": len(rs), "missingR": counts["closed"] - len(rs), "meanR": round(fmean(rs), 4) if rs else None,
    }


def _session(ts: dt.datetime | None) -> dt.date | None:
    if ts is None or ts.tzinfo is None:
        return None
    day = ts.astimezone(ET).date()
    return day if is_trading_day(day) else None


def _matched(picks: list[Row], controls: list[Row]) -> dict:
    """Use the recorded assignment only. Carried limits may enter on different days."""
    by_pick = defaultdict(list)
    for control in controls:
        by_pick[control.matched_id].append(control)
    assigned = 0
    valid_closed = []
    same_session = []
    sessions = set()
    excluded = Counter()
    for pick in picks:
        assigned_controls = by_pick.pop(pick.candidate_id, [])
        if not assigned_controls:
            excluded["noControl"] += 1
            continue
        if len(assigned_controls) > 1:
            excluded["ambiguousControl"] += 1
            continue
        control = assigned_controls[0]
        if (control.candidate_id == pick.candidate_id or control.ticker == pick.ticker
                or control.entry_date != pick.entry_date
                or (control.matched_ticker and control.matched_ticker != pick.ticker)):
            excluded["invalidAssignment"] += 1
            continue
        assigned += 1
        if pick.status != "closed" or control.status != "closed":
            excluded["notBothClosed"] += 1
            continue
        pick_r, control_r = _risk_multiple(pick), _risk_multiple(control)
        if pick_r is None or control_r is None:
            excluded["missingR"] += 1
            continue
        diff = pick_r - control_r
        valid_closed.append(diff)
        day, control_day = _session(pick.entry_ts), _session(control.entry_ts)
        if not day or not control_day:
            excluded["missingSession"] += 1
        elif day != control_day:
            excluded["differentSession"] += 1
        else:
            same_session.append(diff)
            sessions.add(day)

    # The unpaired reference includes valid closes even when the other side never filled.
    pick_rs = [r for e in picks if (r := _risk_multiple(e)) is not None]
    control_rs = [r for e in controls if (r := _risk_multiple(e)) is not None]
    return {
        "assigned": assigned, "validClosed": len(valid_closed),
        "validClosedMeanDiffR": round(fmean(valid_closed), 4) if valid_closed else None,
        "pairs": len(same_session), "sessions": len(sessions),
        "meanDiffR": round(fmean(same_session), 4) if same_session else None,
        "naiveDiffR": round(fmean(pick_rs) - fmean(control_rs), 4) if pick_rs and control_rs else None,
        "excluded": dict(excluded),
    }


async def comparison(session: AsyncSession, start: str, end: str) -> dict:
    """One projection. A plan may lack a portfolio until the desk attempts its entry."""
    e = ScoutEntry
    query = (
        select(e.book, e.candidate_id, e.ticker, e.entry_date, e.status, e.reason, e.entry_ts,
               e.entry_price, e.stop_price, e.qty, e.net_pnl,
               e.config["mirrorOf"].as_string().label("mirror"), e.config["source"].as_string().label("source"),
               ScoutCandidate.evidence["matchedCandidateId"].as_string().label("matched_id"),
               ScoutCandidate.evidence["matchedTicker"].as_string().label("matched_ticker"))
        .outerjoin(ScoutCandidate, ScoutCandidate.id == e.candidate_id)
        .outerjoin(Portfolio, Portfolio.id == e.portfolio_id)
        .where(e.entry_date.between(start, end), e.book.in_((*AGENT_BOOKS, PAPER_BOOK)),
               or_(e.portfolio_id.is_(None),
                   and_(Portfolio.archived.is_(False), Portfolio.quarantined.is_(False),
                        or_(and_(e.book == PAPER_BOOK, Portfolio.kind == "paper"),
                            and_(e.book.in_(AGENT_BOOKS), Portfolio.kind == "shadow")))))
    )
    books = defaultdict(list)
    mirrors = defaultdict(list)
    with session.no_autoflush:
        for row in await session.execute(query):
            books[row.book].append(row)
            if row.book == PAPER_BOOK:
                source = row.mirror if row.mirror in AGENT_BOOKS else "unknown"
                mirrors[PAPER_SOURCE if row.source == PAPER_SOURCE else source].append(row)

    matched = _matched(books[BOOK_OF["claude"]], books[RANDOM_BOOK])
    return {
        "start": start, "end": end,
        "lanes": {book: _lane(books[book]) for book in AGENT_BOOKS},
        "paper": _lane(books[PAPER_BOOK]),
        "paperBySource": {source: _lane(mirrors[source]) for source in sorted(mirrors)},
        "matched": matched,
        "notes": [
            "Dates select planned entries. Outcomes include later fills and exits. Fill rates include pending plans.",
            "R is closed net divided by initial risk. Missing net leaves the total blank. Invalid risk omits that R.",
            "Paper results use saved Scout records and may include estimated costs. Broker totals may differ.",
            "Differences are Claude minus random. The unpaired comparison uses every valid close in each lane.",
            (f"{matched['pairs']} same-session pairs across {matched['sessions']} US trading days. "
             "Matching selects for fills and closes. These observations cannot establish an edge."),
        ],
    }
