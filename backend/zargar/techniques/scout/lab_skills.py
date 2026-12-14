"""Scout's bounded, deterministic research coordinator.

Readers consume a single lane's saved observations. They cannot see later executions, other
lanes, model clients or an engine. The final assessment describes research coverage only.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass

from ...marketstructure.market_calendar import next_trading_day, previous_trading_day
from .agent_plan import norm
from .form4 import ET

VERSION = "scout-lab.1"
_TOOLS = {"chart", "fundamentals", "events", "news", "options_view", "odds"}


def _text(value, length=700):
    return value.strip()[:length] if isinstance(value, str) else ""


def _items(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _obj(value):
    return value if isinstance(value, dict) else {}


def _number(v):
    if isinstance(v, (float, int)) and not isinstance(v, bool) and abs(v) <= 1e14 and math.isfinite(v):
        return v
    return None


def _day(s):
    try:
        return dt.date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def _instant(s):
    try:
        value = dt.datetime.fromisoformat(s)
        return value if value.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def plan_fields(raw):
    """Bounded copy. Do not invent an entry or a target for an invalid proposal."""
    plan = _obj(raw)
    entry = _obj(plan.get("entry"))
    ref, stop, hold = (_number(entry.get("ref")), _number(plan.get("stop")), _number(plan.get("horizon")))
    targets = plan.get("targets")
    if (entry.get("kind") not in ("now", "limit") or not ref or not stop or not hold
            or not (0 < stop < ref) or not (1 <= hold <= 40 and int(hold) == hold)
            or not isinstance(targets, list) or not 1 <= len(targets) <= 2
            or any(_number(t) is None for t in targets)
            or not all(a < b for a, b in zip([ref, *targets], targets))):
        return None
    return {"kind": entry["kind"], "reference": ref, "stop": stop, "targets": list(targets), "horizon": int(hold)}


@dataclass(frozen=True)
class Observation:
    id: str
    tool: str
    text: str


def _observations(transcript, ticker, day, cutoff):
    """Allowlist known successful response formats. Never quote an exception or a book."""
    rows = _items(transcript)
    counts = Counter(_text(x.get("id")) for x in rows)
    seen = {}
    for row in rows:
        rid, tool = _text(row.get("id")), _text(row.get("tool"))
        if (not re.fullmatch(r"T\d{1,6}", rid) or counts[rid] != 1 or tool not in _TOOLS
                or _text(_obj(row.get("args")).get("ticker")).upper() != ticker):
            continue
        if cutoff is not None or "observedAt" in row:
            observed, limit = _instant(row.get("observedAt")), _instant(cutoff)
            if not observed or not limit or observed > limit:
                continue
        body = _text(row.get("text"), 12000)
        if tool == "chart":
            match = re.match(re.escape(ticker) + r" daily chart as of (\d{4}-\d\d-\d\d) close", body)
            if not match or _day(match[1]) != previous_trading_day(day):
                continue
        elif tool == "fundamentals":
            # Only numbered facts in this issuer's sheet. Release fragments have no field binding.
            if not body.startswith(f"Today is {day}.\n\nFACT SHEET"):
                continue
            body = "\n".join(s for s in body.split("\nSOURCE ")[0].splitlines() if re.match(r"^\[F\d+\] ", s))
            if not re.search(r"(?m)^\[F\d+\] Company: .*" + re.escape(f"({ticker})"), body):
                continue
        elif tool == "events":
            if not body.startswith(f"{ticker} next earnings date(s): "):
                continue
        elif tool == "news":
            if not body.startswith(f"{ticker} headlines (72h): "):
                continue
        elif tool == "odds":
            if not body.startswith(f"{ticker} odds, ") or "stop first" not in body:
                continue
        elif not body.startswith(f"{ticker} options (") or "implied" not in body.lower():
            continue
        seen[rid] = Observation(rid, tool, body)
    return seen


def _citations(proposal, records):
    """One independent vote per reader and normalized quote, scoped to this symbol and run."""
    used, phrases, sources = set(), set(), []
    for cite in _items(proposal.get("evidence"))[:64]:
        rid = _text(cite.get("result_id") or cite.get("resultId")).upper()
        obs = records.get(rid)
        quote = norm(_text(cite.get("quote"), 12001))
        if not obs or len(quote) < 8 or obs.tool in used or quote in phrases:
            continue
        if quote not in norm(obs.text) or (obs.tool == "events" and not re.search(r"\d{4}-\d\d-\d\d", quote)):
            continue
        used.add(obs.tool)
        phrases.add(quote)
        sources.append({"id": rid, "tool": obs.tool, "quote": _text(cite.get("quote"), 260)})
    return sources


def _skill(name, title, state, detail, sources=()):
    return {"name": name, "title": title, "state": state, "detail": detail, "sources": list(sources)}


def _scanner(row, chart):
    rank = row.get("rank")
    flags = row.get("flags")
    details = []
    if rank:
        details.append(f"Screen rank {rank}.")
    if isinstance(flags, list):
        details.extend(_text(x, 64) + "." for x in flags[:3] if _text(x))
    if chart:
        trend = re.search(r"(?m)^trend: (uptrend|downtrend|sideways|mixed|unknown)", chart.text)
        details.append(f"Chart through {chart.text.split(' as of ')[1][:10]}.")
        if trend:
            details.append(f"Trend is {trend[1]}.")
    return _skill("trader-scanner", "Screen and chart", "ok" if chart or rank else "missing",
                  " ".join(details) or "No matching rank or previous close chart.",
                  (["Screen"] if rank else []) + ([chart.id] if chart else []))


def _analyst(facts):
    if not facts:
        return _skill("trader-analyst", "Company fundamentals", "skipped", "No issuer-matched fact sheet in this run.")
    # Restrict the excerpt to a numeric field, never return the full sheet or release.
    rows = [x for x in facts.text.splitlines() if re.match(r"^\[F\d+\] ", x)
            and re.search(r"\d", x.split("] ", 1)[-1]) and "] Company:" not in x]
    if not rows:
        return _skill("trader-analyst", "Company fundamentals", "missing", "No numeric financial fields found.", [facts.id])
    sample = next((x for x in rows if re.search(r"revenue|sales|margin", x, re.IGNORECASE)), rows[0])
    return _skill("trader-analyst", "Company fundamentals", "ok", _text(sample, 200), [facts.id])


def _events(day, plan, events, news):
    ids = [x.id for x in (events, news) if x]
    dates = [] if not events else [_day(x) for x in re.findall(r"\d{4}-\d\d-\d\d", events.text.split(" (")[0])]
    first = min((d for d in dates if d and d >= day), default=None)
    horizon = day
    for _ in range(plan["horizon"] - 1 if plan else 0):
        horizon = next_trading_day(horizon)
    if first is None:
        state, msg = "missing", "Earnings timing is unknown."
    elif first == day:
        state, msg = "warning", "Same-day earnings. Release timing is unresolved."
    elif plan and first <= horizon:
        state, msg = "warning", f"Earnings on {first} overlap the planned holding window."
    else:
        state, msg = "ok", f"Next recorded earnings on {first}."
    msg += " Headlines were collected." if news else " No usable headline snapshot."
    return _skill("trader-news", "Calendar and news", state, msg, ids)


def _geometry(plan):
    if not plan:
        return [_skill("trader-entry", "Entry", "missing", "No complete plan with a valid reference price."),
                _skill("trader-exit", "Exit geometry", "skipped", "Requires a valid plan.")]
    ref, stop, targets = plan["reference"], plan["stop"], plan["targets"]
    ratios = " / ".join(f"{(t-ref)/(ref-stop):.2f}R" for t in targets)
    return [_skill("trader-entry", "Entry", "ok", f"{plan['kind'].capitalize()} at {ref:g}. "
                   f"Distance to stop {(ref-stop)/ref:.1%}.", ["Plan"]),
            _skill("trader-exit", "Exit geometry", "ok", f"Targets at {ratios} over {plan['horizon']} sessions. "
                   "No exit simulation.", ["Plan"])]


def _odds(check):
    full, recent, history = (_obj(check.get(k)) for k in ("monteCarlo", "monteCarloRecent", "history"))
    p, q = _number(full.get("stopFirst")), _number(recent.get("stopFirst"))
    paths, n = _number(full.get("paths")), _number(full.get("fromDays"))
    if p is not None and q is not None and 0 <= p <= 1 and 0 <= q <= 1 and paths and paths > 0 and n and n > 0:
        risk = _skill("trade-check", "Trade Check", "ok",
                      f"Stop hit in {p:.1%} of full-history paths and {q:.1%} of recent paths. "
                      f"{paths:,} paths, {n} observations. Stop only, no target ladder.", ["Trade Check"])
    else:
        risk = _skill("trade-check", "Trade Check", "skipped", "No comparable full and recent simulations recorded.")
    count, p = _number(history.get("entries")), _number(history.get("stopFirst"))
    if count and count > 0 and p is not None and 0 <= p <= 1:
        replay = _skill("trader-timemachine", "Daily replay", "ok", f"The stop was hit in {p:.1%} of {count} "
                        "historical windows. Overlapping windows are possible.", ["History"])
    else:
        replay = _skill("trader-timemachine", "Daily replay", "skipped", "No historical daily windows recorded.")
    return [risk, replay]


def evaluate(day: dt.date, lane: str, key: str, record: dict, transcript, screen) -> dict:
    """Coordinate evidence readers, isolate missing data and run an independent challenge.

    Read only original decision inputs. The optional odds and history readers have no vote.
    """
    baseline = lane == "screen"
    check, proposal = _obj(record.get("check")), _obj(record.get("proposal"))
    original = "screen" if baseline else ("accepted" if check.get("ok") is True else "rejected")
    ticker = _text(record.get("ticker"), 32).upper()
    if not re.fullmatch(r"[A-Z0-9.-]{1,16}", ticker):
        ticker = "?"
    raw = _obj(record.get("plan") if baseline else check.get("plan"))
    plan = plan_fields(raw)
    thesis = _text(raw.get("thesis") if baseline else proposal.get("thesis"), 2000)
    invalidation = _text(proposal.get("invalidation"), 600)
    ranked = next(({**r, "rank": i} for i, r in enumerate(_items(screen), 1) if r.get("ticker") == ticker), {})
    if baseline:
        ranked = {"rank": _number(record.get("screenRank"))}
    records = _observations(transcript, ticker, day, record.get("cutoff")) if not baseline else {}
    by_tool = {r.tool: r for r in records.values()}
    citations = _citations(proposal, records)
    ids = [c["id"] for c in citations]
    scanner = _scanner(ranked, by_tool.get("chart"))
    calendar = _events(day, plan, by_tool.get("events"), by_tool.get("news"))
    skills = [scanner, _analyst(by_tool.get("fundamentals")), calendar, *_geometry(plan),
              *_odds(_obj(record.get("tradeCheck")))]
    gaps, challenges = [], []
    if not plan:
        gaps.append("No valid reference, stop, target and holding window together.")
    if original == "rejected":
        challenges.append("The original proposal failed its checks.")
        reasons = check.get("reasons")
        if isinstance(reasons, list):
            challenges.extend(_text(r, 220) for r in reasons[:3] if _text(r))
    if baseline:
        challenges.append("Rules-only comparison. No model thesis or independent citations were required.")
    else:
        if ticker == "?" or _text(proposal.get("ticker")).upper() != ticker:
            gaps.append("Proposal and research symbol disagree.")
        if not thesis or not invalidation:
            gaps.append("The thesis or its invalidation is missing.")
        if _obj(proposal.get("entry")).get("kind") not in ("now", "limit"):
            gaps.append("The model did not specify an entry type.")
        if "chart" not in by_tool:
            gaps.append("A previous-session chart for this symbol is missing.")
        if len(ids) < 2:
            gaps.append("Fewer than two distinct, matching tool citations for this symbol.")
        if calendar["state"] == "missing":
            gaps.append(calendar["detail"])
        elif calendar["state"] == "warning":
            challenges.append(calendar["detail"])
        cutoff = _instant(record.get("cutoff"))
        if not cutoff or cutoff.astimezone(ET).date() != day:
            challenges.append("Observation times are absent or outside this session. Verify the evidence timing.")
        if ranked.get("trend") == "downtrend" or (_number(ranked.get("vsSpy20")) or 0) < 0:
            challenges.append("The screen shows a downtrend or 20-day underperformance versus SPY.")
        if (_number(ranked.get("rsi14")) or 0) >= 75:
            challenges.append("The screen flagged extended momentum at the decision point.")
    reasons = gaps + challenges
    verdict = "incomplete" if gaps else "review" if challenges else "supported"
    summary = reasons[0] if reasons else "Explicit plan, dated chart, event coverage and independent tool citations."
    skills.append(_skill("technique-review", "Independent review",
                         {"supported": "ok", "review": "warning", "incomplete": "missing"}[verdict],
                         summary, ids))
    return {"id": key, "ticker": ticker, "lane": lane, "original": original, "verdict": verdict,
            "summary": summary, "reasons": reasons, "evidenceCount": len(ids), "citations": citations, "skills": skills,
            "thesis": thesis or None, "invalidation": invalidation or None, "plan": plan}


def snapshot(day, lane, record, transcript, screen):
    """Compact, reproducible receipt on new run records. No edits to previous runs."""
    value = evaluate(dt.date.fromisoformat(day), lane, "", record, transcript, screen)
    return receipt(value)


def receipt(candidate):
    value = {**candidate, "id": ""}
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {"version": VERSION, "digest": hashlib.sha256(encoded.encode()).hexdigest(),
            "verdict": value["verdict"], "evidenceCount": value["evidenceCount"]}
