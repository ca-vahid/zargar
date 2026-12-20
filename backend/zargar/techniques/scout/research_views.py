"""Scout independent research. Replay saved decisions against their original shadow entries.

The opportunity set is the union of both frozen shortlists and all paper mirrors in
the window, including missed reviews. No paper or brokerage returns enter the panel.
"""
from __future__ import annotations

import datetime as dt
import re
from collections import Counter
from statistics import fmean
from urllib.parse import urlsplit

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import Portfolio, ScoutCandidate, ScoutEntry, ScoutResearchRun, utcnow
from .agent import AGENT_BOOKS, PAPER_BOOK
from .independent import MAX_REVIEW_SECONDS, evidence_text
from .lab_metrics import _risk_multiple, _session
from .lab_skills import _instant, _items, _number, _obj, _text
from .selection import CONTROL, DISCOVERY, PAPER_SOURCE, SIM_ONLY

_LANES = ("claude", "gpt")
_KINDS = ("filings", "announcements", "reporting")
_REASONS = {
    "missing_credentials", "unknown_pricing", "model_timeout", "provider_error", "budget_limit",
    "invalid_response", "after_cutoff", "interrupted", "disabled", "no_candidates", "tool_limit",
    "unsupported_coverage", "missing_usage", "source_error",
}
_SEARCH_STATES = {"ok", "empty", "skipped", "error", "budget", "timeout", "limited", "stale", "invalid", "unavailable"}


def _link(url):
    if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return None
    try:
        u = urlsplit(url)
        if u.scheme != "https" or not u.hostname or u.username is not None or u.password is not None:
            return None
        if u.port not in (None, 443):
            return None
        # A fragment or hostname capitalization cannot turn one document into two.
        return u._replace(netloc=u.netloc.lower().removesuffix(":443"), fragment="").geturl()
    except ValueError:
        return None


def _sources(run) -> dict:
    rows = _items(run.sources)
    counts = Counter((_text(s.get("ticker")), _text(s.get("id"))) for s in rows)
    result = {}
    for s in rows:
        ticker, sid = _text(s.get("ticker")), _text(s.get("id"))
        key = (ticker, sid)
        date, url = _instant(s.get("publishedAt")), _link(s.get("url"))
        if (not ticker or not re.fullmatch(r"S[1-9]\d{0,5}", sid) or counts[key] != 1 or not url
                or s.get("kind") not in _KINDS or not date or not run.completed_at or date > run.started_at):
            continue
        comparison = None
        raw = _obj(s.get("comparison"))
        if s.get("format") == "quarterly" and s.get("opened") is True and _number(raw.get("revenueGrowthPct")) is not None:
            try:
                current, prior = (dt.date.fromisoformat(raw[k]) for k in ("end", "prior"))
                if current <= date.date() and 355 <= (current-prior).days <= 375:
                    comparison = {"end": str(current), "prior": str(prior),
                                  **{field: _number(raw.get(field)) for field in
                                     ("revenueGrowthPct", "grossMarginChangePp", "operatingMarginChangePp")}}
            except (TypeError, ValueError, KeyError):
                pass
        result[key] = {"id": sid, "ticker": ticker, "kind": s["kind"], "url": url, "comparison": comparison,
                       "title": _text(s.get("title"), 300), "publisher": _text(s.get("publisher"), 150),
                       "publishedAt": date.isoformat(), "format": _text(s.get("format"), 20),
                       "opened": s.get("opened") is True}
    return result


def _run_card(run, sources):
    searches = [{"ticker": _text(s.get("ticker"), 32), "kind": s["kind"],
                 "status": s["status"] if _text(s.get("status")) in _SEARCH_STATES else "unknown",
                 "count": _number(s.get("count"))}
                for s in _items(run.searches) if s.get("kind") in _KINDS and _number(s.get("count")) is not None]
    status = run.status
    reason = run.reason if run.reason in _REASONS else None
    if status == "running" and not run.completed_at and (utcnow() - run.started_at).total_seconds() > MAX_REVIEW_SECONDS + 60:
        # An interrupted claim stays durable and is never automatically rebilled.
        status, reason = "incomplete", "interrupted"
    return {"lane": run.lane, "model": run.model, "version": run.version, "status": status,
            "reason": reason, "startedAt": run.started_at.isoformat(),
            "completedAt": run.completed_at.isoformat() if run.completed_at else None,
            "costUsd": _number(run.cost_usd), "toolCalls": run.tool_calls,
            "sources": list(sources.values()), "searches": searches}


def _pick(raw, origin):
    source, targets = raw.get("source"), raw.get("targets")
    return {"candidateId": _text(raw.get("candidateId"), 64), "ticker": _text(raw.get("ticker"), 32),
            "source": source if source in (*AGENT_BOOKS, PAPER_SOURCE) else "unknown", "rank": _number(raw.get("rank")),
            "reference": _number(raw.get("reference")), "stop": _number(raw.get("stop")),
            "targets": targets if isinstance(targets, list) and all(_number(x) is not None for x in targets) else [],
            "horizon": _number(raw.get("horizon")), "origin": origin,
            "reviews": dict.fromkeys(_LANES)}


def _review(run, decision, sources):
    ticker, verdict = decision.get("ticker"), decision.get("verdict")
    if verdict not in ("take", "pass", "uncertain"):
        return None
    ids = decision.get("citations")
    ids = ids if isinstance(ids, list) else []
    refs = [sources[ticker, i] for i in ids if isinstance(i, str) and (ticker, i) in sources]
    issuer = {s["url"] for s in refs if s["kind"] in ("filings", "announcements")}
    reporting = {s["url"] for s in refs if s["kind"] == "reporting"}
    # A citation is only displayable if the stored excerpt still supports it.
    records = {s.get("id"): s for s in _items(run.sources)
               if s.get("ticker") == ticker and isinstance(s.get("id"), str)}
    quotes = {}
    for ref in refs:
        sid = ref["id"]
        record = records[sid]
        quote = " ".join(_text(_obj(decision.get("quotes")).get(sid), 260).split())
        if (len(quote) >= 10 and quote.casefold() in evidence_text(record)
                and (ref["kind"] == "reporting" or record.get("opened") is True)):
            quotes[sid] = quote
    # Recheck saved support within the lane, ticker and decision cutoff.
    valid = (run.version in ("independent-v1", "independent-v2", "independent-v3") and run.completed_at and run.started_at <= run.completed_at
             and str(_session(run.started_at)) == run.day == str(_session(run.completed_at))
             and len(refs) == len(ids) == len(quotes) and issuer and reporting and len(issuer | reporting) >= 2
             and len({q.casefold() for q in quotes.values()}) == len(quotes))
    card = {"verdict": verdict, "thesis": _text(decision.get("thesis")),
            "counterevidence": _text(decision.get("counterevidence")),
            "changeOfView": _text(decision.get("changeOfView")), "citations": [s["id"] for s in refs], "quotes": quotes}
    return card, run.completed_at if valid else None


def _outcome(entry, ticker, conflict):
    if conflict:
        return "unverified", None
    if not entry:
        return "missing", None
    # Pending plans may not have reached the portfolio assignment. A return
    # requires positive evidence of a non-quarantined, active shadow book.
    if (entry.ticker != ticker or (entry.portfolio_id is not None or entry.status in ("entered", "closed"))
            and (entry.kind != "shadow" or entry.archived or entry.quarantined)):
        return "unverified", None
    if entry.status in ("pending", "ordering", "entered", "skipped", "unfilled"):
        return entry.status, None
    net_r = _number(_risk_multiple(entry))
    if (net_r is None or not entry.entry_ts or not _session(entry.entry_ts)
            or entry.exit_ts and entry.exit_ts < entry.entry_ts):
        return "unverified", None
    return "closed", net_r


def _match(review, completed, day, entry, status):
    if review["verdict"] == "uncertain":
        return "abstained"
    if (not completed or status == "unverified" or
            (entry and entry.entry_ts and (entry.entry_ts <= completed or str(_session(entry.entry_ts)) != day))):
        return "ineligible"
    return "matched" if status == "closed" else "unresolved"


def _stats(plans, lane):
    counts, days = Counter(), set()
    baseline, selected, policy = [], [], []
    for (day, _), pick in plans.items():
        review = pick["reviews"][lane]
        if review is None:
            counts["missing"] += 1
            continue
        verdict, match = review["verdict"], review["match"]
        counts[verdict] += 1
        counts[match] += 1
        if match == "matched":
            r = pick["outcome"]["netR"]
            days.add(day)
            baseline.append(r)
            policy.append(r if verdict == "take" else 0.0)
            if verdict == "take":
                selected.append(r)

    def mean(values):
        return round(fmean(values), 4) if values else None

    reviewed = len(plans) - counts["missing"]
    return {
        "plans": len(plans), "reviewed": reviewed, "coverage": round(reviewed / len(plans), 4) if plans else None,
        **{k: counts[k] for k in ("take", "pass", "uncertain", "missing", "unresolved", "ineligible", "matched")},
        "matchedDays": len(days), "matchedTake": len(selected), "matchedPass": len(baseline) - len(selected),
        "baselineMeanR": mean(baseline), "selectedMeanR": mean(selected), "policyMeanR": mean(policy),
        "policyDeltaR": mean([p - b for p, b in zip(policy, baseline)]),
        "deltaR": round(fmean(selected) - fmean(baseline), 4) if 0 < len(selected) < len(baseline) else None,
    }


async def research_view(session: AsyncSession, start: str, end: str, day: str | None, enabled: bool) -> dict:
    """Use the Lab's existing read transaction. The selected day only controls the detail panel."""
    r, e, c, p = ScoutResearchRun, ScoutEntry, ScoutCandidate, Portfolio
    runs = (select(r.day, r.lane, r.version, r.status, r.reason, r.started_at, r.completed_at,
                   r.model, r.cost_usd, r.tool_calls, r.shortlist, r.decisions, r.sources, r.searches, r.discoveries)
            .where(r.day.between(start, end), r.lane.in_(_LANES)).order_by(r.day.desc(), r.lane))
    mirrors = (select(e.entry_date, e.candidate_id, e.ticker, e.config["plan"].label("plan"),
                      e.config["mirrorOf"].as_string().label("source"), e.config["source"].as_string().label("origin"),
                      c.evidence["screenRank"].label("rank"))
               .outerjoin(c, and_(c.id == e.candidate_id, c.ticker == e.ticker, c.signal_date == e.entry_date))
               .where(e.book == PAPER_BOOK, e.entry_date.between(start, end)))
    shadow = (select(e.entry_date, e.book, e.candidate_id, e.ticker, e.status, e.entry_price, e.stop_price, e.qty,
                     e.entry_ts, e.exit_ts, e.net_pnl, e.portfolio_id, p.kind, p.archived, p.quarantined)
              .outerjoin(p, p.id == e.portfolio_id)
              .where(e.book.in_((*AGENT_BOOKS, *SIM_ONLY)), e.entry_date.between(start, end)))
    plans, reviews, cards, sessions, conflicts = {}, {}, [], set(), set()
    nominations = []

    def remember(date, pick):
        key = date, pick["candidateId"]
        prior = plans.setdefault(key, pick)
        if (prior["ticker"], prior["source"]) != (pick["ticker"], pick["source"]):
            conflicts.add(key)
        return key

    with session.no_autoflush:
        # Discard raw source bodies after each run, even on the 365-day window.
        async for run in await session.stream(runs.execution_options(yield_per=8)):
            sessions.add(run.day)
            sources = _sources(run)
            if day == run.day:
                cards.append(_run_card(run, sources))
            for idea in _items(run.discoveries):
                ticker = _text(idea.get("ticker"), 16)
                decision = _obj(idea.get("review"))
                review = (_review(run, decision, sources)
                          if run.status == "complete" and decision.get("ticker") == ticker else None)
                nominations.append((run.day, run.lane, idea, ticker, review))
            picks = [_pick(raw, "saved") for raw in _items(run.shortlist)]
            decisions = _items(run.decisions)
            symbols = Counter(x["ticker"] for x in picks)
            complete = (run.status == "complete" and all(n == 1 for n in symbols.values())
                        and symbols == Counter(_text(d.get("ticker")) for d in decisions))
            by_symbol = {_text(d.get("ticker")): d for d in decisions} if complete else {}
            for pick in picks:
                key = remember(run.day, pick)
                if complete and pick["ticker"] and pick["candidateId"]:
                    reviews[key, run.lane] = _review(run, by_symbol[pick["ticker"]], sources)

        for row in await session.execute(mirrors):
            sessions.add(row.entry_date)
            plan = _obj(row.plan)
            remember(row.entry_date, _pick({
                "candidateId": row.candidate_id, "source": row.origin or row.source, "ticker": row.ticker, "rank": row.rank,
                "reference": _obj(plan.get("entry")).get("ref"), "stop": plan.get("stop"),
                "targets": plan.get("targets"), "horizon": plan.get("horizon"),
            }, "paperMirror"))
        entries = {(x.entry_date, x.candidate_id, x.book): x for x in await session.execute(shadow)}

    for key, pick in plans.items():
        date, cid = key
        source = CONTROL if pick["source"] == PAPER_SOURCE else pick["source"]
        entry = entries.get((date, cid, source))
        status, net = _outcome(entry, pick["ticker"], key in conflicts or pick["source"] == "unknown")
        pick["outcome"] = {"status": status, "netR": net}
        for lane in _LANES:
            result = reviews.get((key, lane))
            if result:
                review, completed = result
                pick["reviews"][lane] = {**review, "match": _match(review, completed, date, entry, status)}

    # Each model has its own shadow book. No discovery affects the paper policy sample.
    discovery = {lane: {"ideas": [], "nominated": 0, "supported": 0, "filled": 0, "closed": 0,
                        "meanR": None} for lane in _LANES}
    returns = {lane: [] for lane in _LANES}
    for date, lane, idea, ticker, result in nominations:
        group = discovery[lane]
        group["nominated"] += 1
        cid = _text(idea.get("candidateId"))
        entry = entries.get((date, cid, DISCOVERY[lane])) if cid else None
        status, net = _outcome(entry, ticker, False)
        row = _pick(idea, "saved")
        if result:
            review, completed = result
            match = _match(review, completed, date, entry, status)
            row["reviews"][lane] = {**review, "match": match}
            if review["verdict"] == "take" and completed:
                group["supported"] += 1
                if match != "ineligible" and status in ("entered", "closed"):
                    group["filled"] += 1
                if match == "matched":
                    returns[lane].append(net)
        if date == day:
            row["outcome"] = {"status": status if cid else _text(idea.get("status"), 30), "netR": net}
            row["question"] = _text(idea.get("question"), 300)
            row["overlap"] = idea.get("overlap") is True
            group["ideas"].append(row)
    for lane, values in returns.items():
        discovery[lane]["closed"] = len(values)
        discovery[lane]["meanR"] = round(fmean(values), 4) if values else None
    shortlist = [p for (date, _), p in plans.items() if date == day]
    shortlist.sort(key=lambda x: (x["rank"] is None, x["rank"], x["ticker"], x["candidateId"]))
    return {
        "enabled": enabled, "day": day, "sessions": sorted(sessions, reverse=True), "runs": cards,
        "discovery": discovery,
        "shortlist": shortlist,
        "window": {"start": start, "end": end, "daysWithShortlist": len({d for d, _ in plans}), "plans": len(plans),
                   "lanes": {lane: _stats(plans, lane) for lane in _LANES}},
        "notes": [
            "Coverage includes the paper screen and earlier mirrored plans. Unreviewed plans stay missing.",
            "Only completed reviews before a same-session shadow fill can match. Later exits are included.",
            ("Retrospective R uses the original simulated result after costs divided by initial risk. "
             "A pass earns zero in the policy average. The take-only average includes only selected plans."),
            ("Each model has its own matched set. Uncertainty, unresolved plans and invalid evidence do not "
             "contribute returns. These comparisons cannot establish a trading edge."),
        ],
    }
