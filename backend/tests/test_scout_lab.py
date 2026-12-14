"""Scout Lab runs against fixtures or the isolated test DB, never market data or a provider."""
import datetime as dt
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import func, select

from zargar.api.routes_scout import build_scout_routes
from zargar.marketstructure.market_calendar import previous_trading_day
from zargar.models import ScoutAgentRun, ScoutCandidate, ScoutEntry
from zargar.techniques.scout import lab, lab_skills
from zargar.techniques.scout.agent import AgentDesk
from zargar.techniques.scout.form4 import ET

DAY = dt.date(2026, 12, 11)


def sample(day=DAY):
    def observation(idx, tool, text):
        return {"id": f"T{idx}", "tool": tool, "args": {"ticker": "AAA"}, "text": text,
                "observedAt": f"{day}T12:01:00+00:00"}

    transcript = [
        observation(1, "chart", f"AAA daily chart as of {previous_trading_day(day)} close (250 sessions)\ntrend: uptrend"),
        observation(2, "fundamentals", f"Today is {day}.\n\nFACT SHEET\n[F1] Company: Example (AAA)\n"
                    "[F2] Sales: 5% increase\nSOURCE R1\n<<< never expose this release >>>"),
        observation(3, "events", f"AAA next earnings date(s): {day + dt.timedelta(days=45)} (calendar)"),
        observation(4, "book", "Sensitive account information"),
    ]
    rec = {"ticker": "AAA", "proposal": {"ticker": "AAA", "entry": {"kind": "now"}, "thesis": "Improving sales",
            "invalidation": "Margin contracts", "evidence": [{"result_id": "T1", "quote": "trend: uptrend"},
                                                          {"result_id": "T2", "quote": "Sales: 5% increase"}]},
           "cutoff": f"{day}T12:03:00+00:00",
           "check": {"ok": True, "plan": {"entry": {"kind": "now", "ref": 100}, "stop": 96,
                                          "targets": [108, 112], "horizon": 5}},
           "tradeCheck": {"monteCarlo": {"stopFirst": 0.4, "paths": 4000, "fromDays": 486},
                          "monteCarloRecent": {"stopFirst": 0.5}, "history": {"entries": 213, "stopFirst": 0.3}}}
    return rec, transcript


def assess(rec, transcript):
    return lab_skills.evaluate(DAY, "claude", "unique-1", rec, transcript, [{"ticker": "AAA"}])


def test_exact_replay_accounts_for_eight_skills_without_exposing_private_context():
    rec, tr = sample()
    receipt = lab_skills.snapshot(str(DAY), "claude", rec, tr, [{"ticker": "AAA"}])
    pick = assess(rec, tr)
    assert lab_skills.receipt(pick) == receipt
    assert pick["verdict"] == "supported" and pick["evidenceCount"] == 2
    assert pick["plan"]["targets"] == [108, 112]
    assert pick["citations"][1] == {"id": "T2", "tool": "fundamentals", "quote": "Sales: 5% increase"}
    skills = {s["name"]: s for s in pick["skills"]}
    assert len(skills) == 8 and skills["technique-review"]["sources"] == ["T1", "T2"]
    assert "Sales" in skills["trader-analyst"]["detail"]
    assert "486" in skills["trade-check"]["detail"] and "213" in skills["trader-timemachine"]["detail"]
    assert "Sensitive account" not in str(pick) and "never expose" not in str(pick)
    rec["tradeCheck"] = {"error": "keep provider errors private"}
    assert assess(rec, tr)["verdict"] == "supported"
    assert "provider errors" not in str(assess(rec, tr))


@pytest.mark.parametrize("case", ["same tool", "cross symbol", "different fact sheet", "duplicate id",
                                  "missing date", "future", "book", "chart stale", "provider error", "unmatched"])
def test_only_matching_distinct_available_support_counts(case):
    rec, tr = sample()
    second = rec["proposal"]["evidence"][1]
    if case == "same tool":
        second.update(result_id="T1", quote="AAA daily chart")
    elif case == "cross symbol":
        tr[1]["args"]["ticker"] = "BBB"
    elif case == "different fact sheet":
        tr[1]["text"] = tr[1]["text"].replace("(AAA)", "(BBB)")
    elif case == "duplicate id":
        tr.append(dict(tr[1]))
    elif case == "missing date":
        del tr[1]["observedAt"]
    elif case == "future":
        tr[1]["observedAt"] = f"{DAY}T12:04:00+00:00"
    elif case == "book":
        second.update(result_id="T4", quote="Sensitive account information")
    elif case == "chart stale":
        tr[0]["text"] = tr[0]["text"].replace("2026-12-10", "2026-12-09")
    elif case == "provider error":
        tr[1]["text"] = "fundamentals failed: Sales: 5% increase"
    else:
        second["quote"] = "Sales grew by 90%"
    result = assess(rec, tr)
    assert result["verdict"] == "incomplete" and result["evidenceCount"] == 1
    assert rec["check"]["ok"] is True


@pytest.mark.parametrize("event,state", [("unknown", "incomplete"), ("2026-12-11", "review"),
                                          ("2026-12-15", "review"), ("2026-12-23", "supported")])
def test_unknown_same_day_or_overlapping_earnings(event, state):
    rec, tr = sample()
    tr[2]["text"] = f"AAA next earnings date(s): {event} (calendar)"
    assert assess(rec, tr)["verdict"] == state


def test_missing_entry_hypothesis_and_corrupt_geometry_are_never_silently_repaired():
    rec, tr = sample()
    del rec["proposal"]["entry"]
    del rec["proposal"]["invalidation"]
    rec["check"]["plan"]["entry"]["ref"] = 120
    result = assess(rec, tr)
    assert result["verdict"] == "incomplete" and result["plan"] is None
    assert "invalidation" in str(result["reasons"]) and "entry type" in str(result["reasons"])
    rec["check"]["plan"]["entry"]["ref"] = float("inf")
    json.dumps(assess(rec, tr), allow_nan=False)


def test_legacy_no_timestamps_cannot_claim_full_support_and_no_model_is_invented_for_screen():
    rec, tr = sample()
    del rec["cutoff"]
    for row in tr:
        del row["observedAt"]
    run = NS(lane="claude", status="ok", model="test", prompt_version="old", cost_usd=0, tool_calls=3,
             proposals=[rec], id="run", screen=[], transcript=tr)
    pick = NS(ticker="AAA", id="ranked", evidence={"screenRank": 1}, config={"plan": rec["check"]["plan"]})
    result = lab.replay(DAY, [run], [pick])
    assert result["candidates"][0]["verdict"] == "review"
    assert result["candidates"][1]["original"] == "screen"
    assert result["candidates"][1]["evidenceCount"] == 0 and result["candidates"][1]["plan"]
    assert "no saved" in str(result["notes"]) and "No GPT run" in str(result["notes"])
    rec["lab"] = {"version": "changed"}
    assert "differ" in str(lab.replay(DAY, [run], [])["notes"])


async def test_history_cache_respects_both_windows_and_cutoff():
    requested = []

    async def read(ticker, start, end):
        requested.append((ticker, start, end))
        return [NS(ts=dt.datetime.combine(d, dt.time(12), ET).timestamp() * 1000) for d in (start, end, DAY)]

    fake = NS(_bars={}, svc=NS(daily_bars=read))
    for n in [400, 760, 400]:
        got = await AgentDesk.bars(fake, "aaa", str(DAY), days=n)
        assert len(got) == 2
        assert dt.datetime.fromtimestamp(got[0].ts / 1000, ET).date() == DAY - dt.timedelta(days=n)
    assert [((end - start).days + 1) for _, start, end in requested] == [400, 760]


async def test_read_only_authenticated_api_handles_recent_empty_and_explicit_sessions(engine):
    app = FastAPI()
    allowed = False

    def auth():
        if not allowed:
            raise HTTPException(401)

    # The endpoint receives a session factory only. Access to any other engine surface fails.
    fake = NS(sf=engine.sf, scout_service=NS(desk=NS(sync_entries=AsyncMock(side_effect=AssertionError))))
    build_scout_routes(app, fake, Depends(auth), NS())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/scout/lab"
        assert (await client.get(url)).status_code == 401
        allowed = True
        data = (await client.get(url)).json()
        assert data["sessions"] == [] and data["day"] is None and data["research"]["candidates"] == []
        day = dt.datetime.now(ET).date() - dt.timedelta(days=2)
        rec, tr = sample(day)
        rec["lab"] = lab_skills.snapshot(str(day), "gpt", rec, tr, [])
        async with engine.sf() as session:
            session.add(ScoutAgentRun(id="lab-run", lane="gpt", day=str(day), status="ok", proposals=[rec], transcript=tr))
            session.add(ScoutAgentRun(id="weekly", lane="review", day=str(day + dt.timedelta(days=1)), status="ok"))
            session.add(ScoutCandidate(id="screen", key="lab-screen", kind="agent_screen", ticker="XYZ",
                                       signal_date=str(day), status="pass", evidence={"screenRank": 2},
                                       config={"plan": rec["check"]["plan"]}))
            await session.commit()
            prior = await session.scalar(select(func.count()).select_from(ScoutEntry))
        for params in ({"days": 0}, {"days": 366}, {"day": "bad"}, {"day": "2000-01-01"}):
            assert (await client.get(url, params=params)).status_code == 422
        a = (await client.get(url)).json()
        b = (await client.get(url, params={"day": str(day)})).json()
        assert a == b and a["sessions"] == a["modelSessions"] == [str(day)]
        assert [c["lane"] for c in a["research"]["candidates"]] == ["gpt", "screen"]
        assert "differ" not in str(a["research"]["notes"]) and "Sensitive account" not in str(a)
        assert (await client.get(url, params={"days": 1})).json()["sessions"] == []
        fake.scout_service.desk.sync_entries.assert_not_awaited()
        async with engine.sf() as session:
            assert prior == await session.scalar(select(func.count()).select_from(ScoutEntry))
            assert (await session.get(ScoutAgentRun, "lab-run")).proposals == [rec]
