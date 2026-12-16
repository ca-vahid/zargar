"""Independent Scout Lab evidence and retrospective simulation, with stored fixtures only."""
import datetime as dt
import json

import pytest

from zargar.db import make_engine, make_session_factory
from zargar.domain import new_id
from zargar.models import Portfolio, ScoutEntry, ScoutResearchRun
from zargar.techniques.scout.form4 import ET
from zargar.techniques.scout.research_views import research_view

from .conftest import TEST_DB_URL

DAY = "2026-11-16"
NEXT = "2026-11-17"
START = dt.datetime(2026, 11, 16, 8, 10, tzinfo=ET)
DONE = START + dt.timedelta(minutes=3)
FILL = START.replace(hour=10)


@pytest.fixture
async def session(fresh_db):
    db = make_engine(TEST_DB_URL)
    try:
        async with make_session_factory(db)() as s:
            s.add(Portfolio(id="shadow", name="Scout shadow", kind="shadow"))
            yield s
    finally:
        await db.dispose()


def _run(lane, decisions, **kw):
    picks, calls, sources = [], [], []
    for rank, (ticker, verdict) in enumerate(decisions.items(), 1):
        picks.append({"candidateId": ticker, "ticker": ticker, "source": "agent_screen", "rank": rank,
                      "reference": 20, "stop": 19, "targets": [22, 24], "horizon": 10})
        ids, quotes = [], {}
        for kind in ("filings", "reporting"):
            ids.append(f"S{len(sources) + 1}")
            quotes[ids[-1]] = f"{ticker} reported {kind}"
            sources.append({"id": ids[-1], "ticker": ticker, "kind": kind, "title": "Market report",
                            "publisher": "Example", "url": f"https://example.test/{ticker}/{kind}",
                            "publishedAt": START.isoformat(), "opened": True,
                            "text": quotes[ids[-1]] + " DO NOT EXPOSE SOURCE BODY"})
        calls.append({"ticker": ticker, "verdict": verdict, "citations": ids, "thesis": "Demand",
                      "counterevidence": "Costs", "changeOfView": "Order revision", "quotes": quotes})
    fields = {
        "id": new_id(), "day": DAY, "lane": lane, "model": "fixture", "version": "independent-v1",
        "status": "complete", "started_at": START, "completed_at": DONE, "shortlist": picks,
        "decisions": calls, "sources": sources, "searches": [
            {"kind": "filings", "status": "ok", "ticker": "AAA", "count": 2, "query": "DO NOT EXPOSE QUERY"},
        ],
    }
    return ScoutResearchRun(**{**fields, **kw})


def _entry(symbol, net=10, **kw):
    defaults = {
        "id": new_id(), "entry_date": DAY, "candidate_id": symbol, "ticker": symbol, "book": "agent_screen",
        "portfolio_id": "shadow", "entry_ts": FILL, "entry_price": 20, "stop_price": 19, "qty": 10, "net_pnl": net,
        "exit_ts": FILL + dt.timedelta(days=2), "status": "closed",
    }
    return ScoutEntry(**{**defaults, **kw})


def _mirror(symbol, **kw):
    return _entry(symbol, 90000, book="paper", portfolio_id="paper",
                  config={"mirrorOf": "agent_screen", "plan": {"entry": {"ref": 20}, "stop": 19,
                                                              "targets": [22, 24], "horizon": 10}}, **kw)


async def test_saved_and_legacy_day_distinct_from_all_plans_window_and_paper_returns(session):
    grades = {"AAA": "take", "BBB": "pass", "CCC": "uncertain", "DDD": "take"}
    session.add_all([
        _run("claude", grades), _run("gpt", grades, status="budget", reason="budget_limit"),
        _entry("AAA", 20), _entry("BBB", -10), _entry("CCC", 80),
        _entry("DDD", None, status="pending", portfolio_id=None, entry_ts=None, exit_ts=None),
        _entry("AAA", -80000, book="agent_gpt"), _mirror("AAA"),
        _mirror("LEG", entry_date=NEXT), _entry("LEG", 30, entry_date=NEXT, entry_ts=FILL + dt.timedelta(days=1)),
        _mirror("OUT", entry_date="2026-11-18"),
    ])
    await session.flush()
    uncommitted = _mirror("NEW")
    session.add(uncommitted)
    data = await research_view(session, DAY, NEXT, DAY, True)
    assert uncommitted in session.new and not session.dirty
    assert data["enabled"] and data["sessions"] == [NEXT, DAY]
    assert data["runs"][1]["status"] == "budget" and data["runs"][1]["reason"] == "budget_limit"
    assert "DO NOT EXPOSE" not in json.dumps(data, allow_nan=False)
    a, b, c, d = data["shortlist"]
    assert a["reviews"]["claude"]["quotes"]["S1"] == "AAA reported filings"
    assert a["origin"] == "saved" and a["outcome"] == {"status": "closed", "netR": 2}
    assert a["reviews"]["gpt"] is None and b["reviews"]["claude"]["match"] == "matched"
    assert c["reviews"]["claude"]["match"] == "abstained" and d["reviews"]["claude"]["match"] == "unresolved"
    assert data["window"]["daysWithShortlist"] == 2
    assert data["window"]["lanes"]["claude"] == {
        "plans": 5, "reviewed": 4, "take": 2, "pass": 1, "uncertain": 1, "missing": 1,
        "coverage": 0.8, "matched": 2, "matchedDays": 1, "matchedTake": 1, "matchedPass": 1,
        "unresolved": 1, "ineligible": 0, "baselineMeanR": 0.5, "selectedMeanR": 2, "deltaR": 1.5,
        "policyMeanR": 1, "policyDeltaR": 0.5,
    }
    gpt = data["window"]["lanes"]["gpt"]
    assert gpt["missing"] == 5 and gpt["matched"] == 0 and gpt["policyDeltaR"] is None
    legacy = await research_view(session, DAY, NEXT, NEXT, False)
    assert legacy["window"] == data["window"] and not legacy["enabled"] and not legacy["runs"]
    row, = legacy["shortlist"]
    assert row["origin"] == "paperMirror" and row["reviews"] == {"claude": None, "gpt": None}
    assert row["reference"] == 20 and row["outcome"]["netR"] == 3


async def test_wrong_books_duplicate_assignment_late_and_invalid_r_never_enter_the_matched_sample(session):
    entries = [
        _entry("SAME", entry_ts=DONE), _entry("EARLY", entry_ts=START),
        _entry("CARRIED", entry_ts=FILL + dt.timedelta(days=1)),
        _entry("BADR", stop_price=20), _entry("NONET", None), _entry("NODATE", entry_ts=None),
        _entry("REAL", portfolio_id="live"), _entry("BAD", portfolio_id="quarantined"),
        _entry("OLD", portfolio_id="archived"), _entry("ORPHAN", portfolio_id=None),
        _entry("DIFFERENT", ticker="AAA"), _entry("FUTURE", exit_ts=START),
    ]
    grades = {entry.candidate_id: "take" for entry in entries}
    grades.update(POS="pass", OPEN="take", ABSENT="pass")
    session.add_all([
        *entries, _run("claude", grades), _entry("POS", 20), _entry("OPEN", status="entered", exit_ts=None),
        _entry("ABSENT", book="agent_claude"),
        Portfolio(id="live", name="Real", kind="live"),
        Portfolio(id="quarantined", name="Quarantined", kind="shadow", quarantined=True),
        Portfolio(id="archived", name="Retired", kind="shadow", archived=True),
    ])
    await session.flush()
    data = await research_view(session, DAY, DAY, DAY, True)
    stats = data["window"]["lanes"]["claude"]
    assert stats["matched"] == stats["matchedPass"] == 1
    assert stats["ineligible"] == len(entries) and stats["unresolved"] == 2
    assert stats["baselineMeanR"] == 2 and stats["policyMeanR"] == 0 and stats["policyDeltaR"] == -2
    assert stats["deltaR"] is None and stats["selectedMeanR"] is None
    for p in data["shortlist"]:
        if p["ticker"] in ("REAL", "BAD", "OLD", "ORPHAN", "DIFFERENT", "FUTURE"):
            assert p["outcome"] == {"status": "unverified", "netR": None}


async def test_matching_demands_both_evidence_groups_unique_safe_links_and_a_dated_lane_local_cutoff(session):
    names = ["FUTURE", "NAIVE", "OTHER", "MISSING", "SAME", "UNSAFE", "DUPLICATE", "GOOD"]
    grades = {ticker: "take" for ticker in names}
    run = _run("claude", grades, reason="DO NOT EXPOSE FAILURE")
    run.sources[1]["publishedAt"] = FILL.isoformat()
    run.sources[3]["publishedAt"] = "2026-11-15T20:00:00"
    run.sources[5]["ticker"] = "GOOD"
    run.sources[7]["kind"] = "announcements"
    run.sources[9]["url"] = run.sources[8]["url"] + "#copy"
    run.sources[11]["url"] = "https://DO-NOT-EXPOSE@example.test/news"
    run.sources.append(dict(run.sources[13]))
    run.sources[14]["kind"] = "announcements"
    session.add_all([run, _run("gpt", grades), *[_entry(name) for name in names]])
    await session.flush()
    data = await research_view(session, DAY, DAY, DAY, True)
    assert "DO-NOT-EXPOSE" not in str(data) and "DO NOT EXPOSE" not in str(data)
    claude, gpt = [data["window"]["lanes"][lane] for lane in ("claude", "gpt")]
    assert claude["matched"] == 1 and claude["ineligible"] == len(names) - 1
    assert gpt["matched"] == len(names) and gpt["policyDeltaR"] == 0
    assert claude["deltaR"] is None and claude["selectedMeanR"] == 1


async def test_a_partial_or_ambiguous_run_cannot_select_its_winning_rows(session):
    grades = {"A": "take", "B": "pass"}
    bad = _run("claude", grades)
    bad.decisions.pop()
    dupe = _run("gpt", grades)
    dupe.decisions[1]["ticker"] = "A"
    session.add_all([bad, dupe, _entry("A", 20), _entry("B", -10)])
    await session.flush()
    data = await research_view(session, DAY, DAY, DAY, True)
    for lane in data["window"]["lanes"].values():
        assert lane["missing"] == 2 and lane["reviewed"] == 0 and lane["matched"] == 0
        assert lane["baselineMeanR"] is None and lane["policyMeanR"] is None
    empty = await research_view(session, NEXT, NEXT, None, True)
    assert empty["sessions"] == [] and empty["shortlist"] == []
    assert empty["window"]["lanes"]["claude"]["coverage"] is None
