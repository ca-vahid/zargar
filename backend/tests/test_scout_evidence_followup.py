"""Paired study, same-metric comparisons and private model-question routing."""

import datetime as dt

from sqlalchemy import select

from zargar.models import ScoutEntry
from zargar.techniques.scout.books import ensure_book
from zargar.techniques.scout.depth import comparable_quarters, quarterly_facts
from zargar.techniques.scout.form4 import ET
from zargar.techniques.scout.independent import review_inputs
from zargar.techniques.scout.outcomes import exits
from zargar.techniques.scout.selection import CONTROL, TRAIL

from .test_scout_discovery import DAY, NOW, paired  # noqa: F401

CUTOFF = dt.datetime(2026, 12, 18, 8, 15, tzinfo=ET)
D = dt.date.fromisoformat


def test_shared_idea_keeps_only_its_models_question():
    shared = [{"ticker": "ABC", "reference": 10, "candidateId": "private"}]
    ideas = [
        {"ticker": "ABC", "question": "What did ABC report?", "overlap": True},
        {"ticker": "XYZ", "question": "And XYZ?", "overlap": False, "status": "review"},
    ]
    rows = review_inputs(shared, ideas, {"ABC": {}, "XYZ": {}})
    assert [row["ticker"] for row in rows] == ["ABC", "XYZ"]
    assert rows[0]["question"] == "What did ABC report?"
    assert "question" not in shared[0] and "question" not in review_inputs(shared, [], {})[0]
    assert "overlap" not in rows[1] and "status" not in rows[1]


def test_same_reported_period_only():
    def periods(a, b):
        return {D("2026-09-30"): (D("2026-07-01"), a), D("2025-09-30"): (D("2025-07-01"), b)}

    ops = periods(30, 20)
    gross = periods(72, 50)
    series = {"revenue": periods(120, 100), "GrossProfit": gross, "OperatingIncomeLoss": ops}
    assert comparable_quarters(series, CUTOFF) == {
        "end": "2026-09-30",
        "prior": "2025-09-30",
        "revenueGrowthPct": 20.0,
        "grossMarginChangePp": 10.0,
        "operatingMarginChangePp": 5.0,
    }
    ops[D("2026-09-30")] = (D("2026-06-29"), 30)
    assert "operatingMarginChangePp" not in comparable_quarters(series, CUTOFF)
    assert comparable_quarters({"revenue": periods(40, 0)}, CUTOFF) is None
    assert comparable_quarters(series, CUTOFF + dt.timedelta(days=200)) is None
    series["revenue"][D("2025-09-29")] = (D("2025-07-01"), 33)
    assert comparable_quarters(series, CUTOFF) is None


def test_no_future_restatement_or_segments():
    def fact(year, val, **kw):
        return {
            "start": f"{year}-07-01",
            "end": f"{year}-09-30",
            "form": "10-Q",
            "filed": f"{year}-11-12",
            "val": val,
            **kw,
        }

    series = [
        fact(2025, 200),
        fact(2026, 220),
        fact(2026, 270, filed="2027-03-01"),
        fact(2026, 1000, filed="2026-12-01", segment="not consolidated"),
    ]
    data = {"cik": 9, "facts": {"us-gaap": {"Revenues": {"units": {"USD": series}}}}}
    result = quarterly_facts(data, "9", "TEST", CUTOFF)
    assert result["comparison"]["revenueGrowthPct"] == 10.0
    assert "270" not in result["text"] and "1000" not in result["text"]


async def test_december_18_skipped_standard_is_excluded_even_while_trailing_held(paired, engine):  # noqa: F811
    svc, _ = paired
    await svc.paper_selector.scheduled()
    trail = await ensure_book(engine, TRAIL)
    async with engine.sf() as s, s.begin():
        rows = list(await s.scalars(select(ScoutEntry).where(ScoutEntry.ticker == "AAA")))
        plans = {v.book: v for v in rows}
        plans[CONTROL].status = "skipped"
        plans[CONTROL].reason = "Already held in this study"
        plans[TRAIL].status = "entered"
        plans[TRAIL].entry_ts = NOW
        plans[TRAIL].qty = 1
        plans[TRAIL].entry_price = 100
        plans[TRAIL].portfolio_id = trail["id"]
        plans["paper"].status = "skipped"
        plans["paper"].attempts = [{"reason": "offline"}] * 7
        plans["paper"].reason = "paper_unavailable: Check sign-in"
        await s.flush()
        result = await exits(s, DAY, DAY, DAY)
        assert result["unresolved"] == 2 and result["excluded"] == 1 and result["matched"] == 0
        assert result["trailing"] is result["baseline"] is None
        detail = result["details"][0]
        assert detail["paper"]["attempts"] == 7 and detail["paper"]["issue"] == "Paper connection unavailable"
        assert detail["standard"]["issue"] == "Already held" and detail["trailing"]["qty"] == 1
        assert not (await exits(s, DAY, DAY, "2026-12-16"))["details"]
