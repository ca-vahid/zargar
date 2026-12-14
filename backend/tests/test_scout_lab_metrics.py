"""Scout Lab reads only study projections. No engine, broker or model is needed."""
import datetime as dt
import json

import pytest

from zargar.db import make_engine, make_session_factory
from zargar.domain import new_id
from zargar.models import Portfolio, ScoutCandidate, ScoutEntry
from zargar.techniques.scout.form4 import ET
from zargar.techniques.scout.lab_metrics import comparison

from .conftest import TEST_DB_URL

DAY = "2026-11-16"
MON = dt.datetime(2026, 11, 16, 10, tzinfo=ET)
TUE = MON + dt.timedelta(days=1)


@pytest.fixture
async def session(fresh_db):
    db = make_engine(TEST_DB_URL)
    try:
        async with make_session_factory(db)() as s:
            yield s
    finally:
        await db.dispose()


def _entry(cid, book="agent_claude", net=10, **kw):
    values = {"entry_date": DAY, "status": "closed", "entry_price": 20, "stop_price": 19, "qty": 10, "entry_ts": MON}
    values.update(kw)
    return ScoutEntry(id=new_id(), candidate_id=cid, ticker=cid.upper(), book=book, net_pnl=net, **values)


def _control(cid, pick, net=10, **kw):
    c = ScoutCandidate(id=cid, key=cid, kind="agent_random", ticker=cid.upper(), signal_date=DAY, entry_date=DAY,
                       status="pass", evidence={"matchedCandidateId": pick, "matchedTicker": pick.upper()})
    return c, _entry(cid, "agent_random", net, **kw)


async def test_assignment_and_actual_sessions_are_distinct_from_naive_means(session):
    session.add_all([
        _entry("a", net=30), *_control("ra", "a", net=10),                                  # +2 R
        _entry("b", net=0), *_control("rb", "b", net=10),                                   # -1 R
        _entry("c", net=10), *_control("rc", "c", net=50, entry_ts=TUE),                    # -4 R, later fill
        _entry("d", net=100), *_control("rd", "d", net=None, status="skipped"),             # +10 R, no twin fill
        _entry("e", net=-20), *_control("re", "e", net=20, entry_ts=None),                  # -4 R, unknown day
        _entry("f", net=0, stop_price=20), *_control("rf", "f", net=0),                     # no initial risk
        _entry("g", "agent_gpt", net=-500), _entry("a", "paper", net=700),
    ])
    await session.flush()
    data = await comparison(session, DAY, DAY)
    matched = data["matched"]
    assert matched["assigned"] == 6
    assert matched["validClosed"] == 4 and matched["validClosedMeanDiffR"] == -1.75
    assert matched["pairs"] == 2 and matched["sessions"] == 1 and matched["meanDiffR"] == 0.5
    assert matched["naiveDiffR"] == 0.6  # (3 + 0 + 1 + 10 - 2)/5 - (1 + 1 + 5 + 2 + 0)/5
    assert matched["excluded"] == {"differentSession": 1, "missingSession": 1, "notBothClosed": 1, "missingR": 1}
    assert data["lanes"]["agent_claude"]["missingR"] == 1
    assert data["lanes"]["agent_gpt"]["closedNet"] == -500
    assert data["paper"]["closedNet"] == 700


async def test_no_guessed_twins_and_no_weekend_sessions(session):
    session.add_all([
        _entry("a"), _entry("unlinked", "agent_random"),
        _entry("b"), *_control("rb", "b"), *_control("rb2", "b"),
        _entry("c", entry_ts=MON - dt.timedelta(days=1)),
        *_control("rc", "c", entry_ts=MON - dt.timedelta(days=1)),
        _entry("d"), *_control("rd", "d", entry_date="2026-11-17"),
    ])
    await session.flush()
    data = await comparison(session, DAY, "2026-11-17")
    matched = data["matched"]
    assert matched["assigned"] == matched["validClosed"] == 1
    assert matched["pairs"] == 0 and matched["meanDiffR"] is None
    assert matched["validClosedMeanDiffR"] == matched["naiveDiffR"] == 0
    assert matched["excluded"] == {
        "noControl": 1, "ambiguousControl": 1, "missingSession": 1, "invalidAssignment": 1,
    }


async def test_book_filters_mirrors_and_skip_coverage(session):
    session.add_all([
        Portfolio(id="p", name="Paper", kind="paper"), Portfolio(id="l", name="Live", kind="live"),
        Portfolio(id="s", name="Shadow", kind="shadow"),
        Portfolio(id="old", name="Archived", kind="shadow", archived=True),
        Portfolio(id="bad", name="Quarantined", kind="shadow", quarantined=True),
        _entry("a", "paper", portfolio_id="p", config={"mirrorOf": "agent_claude"}),
        _entry("b", "paper", net=-3, portfolio_id="p", config={"mirrorOf": "agent_screen"}),
        _entry("c", "paper", status="skipped", reason="size: the paper book already holds 3 Scout positions (max 3)"),
        _entry("d", "paper", status="skipped", reason="Paper entry blocked until prior holdings are reconciled"),
        _entry("e", "paper", status="unfilled", reason="limit_expired: last check ..."),
        _entry("f", "paper", status="pending", config={"mirrorOf": "private value"}),
        _entry("g", "paper", status="ordering"), _entry("h", "paper", status="entered"),
        _entry("i", "agent_screen", portfolio_id="s", entry_date="2026-11-17"),
        _entry("j", "agent_screen", entry_date="2026-11-15"),
        _entry("k", "agent_screen", entry_date="2026-11-18"),
        _entry("l", "paper", portfolio_id="l"), _entry("m", "agent_screen", portfolio_id="l"),
        _entry("n", "agent_screen", portfolio_id="bad"), _entry("o", "agent_screen", portfolio_id="old"),
        _entry("p", "live"), _entry("q", "s1_keep"),
    ])
    await session.flush()
    # Reads must not flush the caller's pending changes.
    pending = _entry("other", "paper")
    session.add(pending)
    data = await comparison(session, DAY, "2026-11-17")
    assert pending in session.new and not session.dirty
    paper = data["paper"]
    assert paper["plans"] == 8 and paper["filled"] == 3 and paper["fillRate"] == 0.375
    assert paper["closed"] == 2 and paper["closedNet"] == 7 and paper["meanR"] == 0.35
    assert paper["open"] == paper["pending"] == paper["ordering"] == paper["unfilled"] == 1
    assert paper["skipped"] == 2 and paper["skipCounts"] == {"capacity": 1, "reconciliation": 1, "expired": 1}
    assert data["paperBySource"]["unknown"]["plans"] == 6
    assert data["paperBySource"]["agent_claude"]["closedNet"] == 10
    assert data["paperBySource"]["agent_screen"]["closedNet"] == -3
    assert "private value" not in json.dumps(data)
    assert set(data["lanes"]) == {"agent_screen", "agent_gpt", "agent_claude", "agent_random"}
    assert data["lanes"]["agent_screen"]["plans"] == 1
    assert data["lanes"]["agent_claude"]["fillRate"] is None
    assert data["matched"]["naiveDiffR"] is None


async def test_missing_values_do_not_become_flat_returns(session):
    session.add_all([
        _entry("a", net=None), _entry("b", net=float("nan")), _entry("c", qty=0),
        _entry("d", qty=-10, stop_price=21), _entry("e", entry_price=float("inf")),
        _entry("f", stop_price=None), _entry("g", net=0),
        _entry("h", status="skipped", reason="spread: too wide"),
        _entry("i", status="skipped", reason="no_quote: stale"),
        _entry("j", status="skipped", reason="level_not_reached: ask above limit"),
        _entry("k", status="skipped", reason="window_missed: no attempt"),
    ])
    await session.flush()
    data = await comparison(session, DAY, DAY)
    lane = data["lanes"]["agent_claude"]
    assert lane["closedNet"] is None and lane["missingNet"] == 2
    assert lane["validR"] == 1 and lane["meanR"] == 0 and lane["missingR"] == 6
    assert lane["skipCounts"] == {"spread": 1, "noQuote": 1, "expired": 2}
    assert data["paper"]["closedNet"] is None and data["paper"]["meanR"] is None
    assert data["matched"]["validClosedMeanDiffR"] is None
    json.dumps(data, allow_nan=False)
