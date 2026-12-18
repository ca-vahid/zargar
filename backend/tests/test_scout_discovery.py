"""Independent paper ranking and blind discovery. No network, paid inference or brokerage."""
import asyncio
import datetime as dt
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from zargar.domain import new_id
from zargar.models import Order, ScoutEntry, ScoutResearchRun, ScoutState
from zargar.techniques.scout import agent_plan
from zargar.techniques.scout.independent import freeze
from zargar.techniques.scout.lab_metrics import comparison
from zargar.techniques.scout.research_views import research_view
from zargar.techniques.scout.selection import CONTROL, DISCOVERY, PAPER_SOURCE, TRAIL, PaperSelector
from zargar.techniques.scout.service import ScoutService

from .test_scout_agent import trend_bars
from .test_scout_independent import DAY, NOW, Reader, rig, verdict  # noqa: F401
from .test_v09_live_safety import _book


def charts():
    result = {}
    for i, ticker in enumerate(("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")):
        strength = (10 - i) / 100
        result[ticker] = {"lastDate": "2026-12-11", "last": 100, "atr14": 2, "advUsd20": 20_000_000,
                          "sma20": 96, "sma50": 95, "hi55": 105, "trend": "uptrend", "volRatio5d": 1 + strength,
                          "vsSpy": {"60d": strength, "20d": strength}}
    return result


@pytest.fixture
async def paired(engine, monkeypatch):
    svc = ScoutService(engine)
    pid = await _book(engine, "paper", 10000)
    for key, value in [("paper_portfolio_id", pid), ("paper_enabled", True), ("paper_selection", "independent")]:
        await engine.settings.set("techniques.scout." + key, value)
    svc.paper_selector.clock = lambda: NOW
    monkeypatch.setattr(engine, "ensure_symbol", AsyncMock())
    monkeypatch.setattr(engine, "paper_observation", lambda _: None)
    monkeypatch.setattr(svc.agent, "reads", AsyncMock(return_value=charts()))
    return svc, pid


async def test_paper_picks_simulator_holds_and_omits_paper_reservations(paired, engine):
    svc, pid = paired
    async with engine.sf() as s, s.begin():
        for ticker, lane in [("AAA", "agent_screen"), ("BBB", "paper")]:
            s.add(ScoutEntry(id=new_id(), candidate_id=new_id(), book=lane, ticker=ticker,
                             entry_date="2026-12-11", status="pending"))
        s.add(Order(id=new_id(), portfolio_id=pid, symbol="CCC", side="BUY", qty=1,
                    sec_type="STK", order_type="LMT", limit_price=1, status="ACCEPTED"))
    engine.paper_observation = lambda _: {"holdings": {"DDD": 2}}
    a, b = await asyncio.gather(svc.paper_selector.scheduled(), svc.paper_selector.scheduled())
    assert a["picked"] == b["picked"] == ["AAA", "EEE", "FFF"]
    assert b["already"] and a["excluded"] == ["BBB", "CCC", "DDD"]
    async with engine.sf() as s:
        rows = list(await s.scalars(select(ScoutEntry).where(ScoutEntry.entry_date == DAY)))
        assert len(rows) == 9 and {row.book for row in rows} == {CONTROL, TRAIL, "paper"}
        assert all((row.book == "paper") == row.config["paper"] for row in rows)
        assert [(r["ticker"], r["rank"]) for r in await freeze(s, DAY)] == [("AAA", 1), ("EEE", 5), ("FFF", 6)]
        assert (await comparison(s, DAY, DAY))["paperBySource"][PAPER_SOURCE]["plans"] == 3
        view = await research_view(s, DAY, DAY, DAY, True)
        assert all(p["outcome"]["status"] == "pending" for p in view["shortlist"])
        assert await s.scalar(select(func.count()).select_from(Order)) == 1
    # The pre-existing simulation can run in parallel but cannot add any paper plans.
    await svc.agent._enqueue("agent_pick", "agent_claude", "OTHER", DAY, NOW,
                             agent_plan.default_plan(charts()["AAA"]), {"lane": "claude"})
    async with engine.sf() as s:
        assert await s.scalar(select(func.count()).select_from(ScoutEntry).where(
            ScoutEntry.ticker == "OTHER", ScoutEntry.book == "paper")) == 0


async def test_invalid_data_and_unbound_or_inactive_paper_selector_do_nothing(paired, engine):
    svc, pid = paired
    for value in ("bad", None, True):
        with pytest.raises(KeyError):
            await engine.settings.set("techniques.scout.paper_selection", value)
    await engine.settings.set("techniques.scout.paper_selection", "mirror")
    assert "skipped" in await svc.paper_selector.scheduled()
    await engine.settings.set("techniques.scout.paper_selection", "independent")
    await engine.settings.set("techniques.scout.paper_portfolio_id", await _book(engine, "live"))
    assert "skipped" in await svc.paper_selector.scheduled()
    await engine.settings.set("techniques.scout.paper_portfolio_id", pid)
    svc.paper_selector.clock = lambda: NOW.replace(hour=11)
    assert "skipped" in await svc.paper_selector.scheduled()
    svc.paper_selector.clock = lambda: NOW
    svc.agent.reads.return_value = {"AAA": {**charts()["AAA"], "lastDate": DAY},
                                    "BBB": {**charts()["BBB"], "last": float("nan")}}
    assert "errors" in await svc.paper_selector.scheduled()
    async with engine.sf() as s:
        assert not list(await s.scalars(select(ScoutEntry)))


async def test_paper_and_control_execute_separately_with_original_limits(paired, engine, monkeypatch):
    svc, pid = paired
    assert (await svc.paper_selector.scheduled())["picked"] == ["AAA", "BBB", "CCC"]
    monkeypatch.setattr(svc.desk, "quote_of", AsyncMock(return_value={"ask": 100, "bid": 99.99}))
    monkeypatch.setattr(svc.desk, "_atr", AsyncMock(return_value=2))
    calls = []

    async def capture(intent, **kwargs):
        calls.append(intent)
        return {"id": "test", "status": "REJECTED", "rejectReason": "fixture"}

    monkeypatch.setattr(engine.orders, "place", capture)
    await svc.desk.attempt_entries(NOW.replace(hour=10, minute=0))
    paper = [o for o in calls if o.portfolio_id == pid]
    assert [o.symbol for o in paper] == ["AAA", "BBB", "CCC"]
    assert all(o.qty * o.limit_price <= 700 and o.qty * (o.limit_price - 96) <= 100 for o in paper)
    assert all(engine.positions.portfolio(o.portfolio_id)["kind"] == "shadow" for o in calls if o not in paper)
    assert len(calls) == 9
    async with engine.sf() as s:
        assert not list(await s.scalars(select(Order)))


async def test_entry_refuses_late_paper_holding_and_mislabelled_control(paired, engine, monkeypatch):
    svc, _ = paired
    await svc.paper_selector.scheduled()
    async with engine.sf() as s, s.begin():
        row = await s.scalar(select(ScoutEntry).where(ScoutEntry.ticker == "AAA", ScoutEntry.book == "paper"))
        control = await s.scalar(select(ScoutEntry).where(ScoutEntry.ticker == "BBB", ScoutEntry.book == CONTROL))
        # Corrupt the label on a detached control without duplicating its real
        # paper sibling (the unique candidate/book constraint already prevents that).
        control.candidate_id = new_id()
        control.book = "paper"
        control.config = {**control.config, "paper": True}
        ids = [row.id, control.id]
    engine.paper_observation = lambda _: {"holdings": {"AAA": 7}}
    submit = AsyncMock()
    monkeypatch.setattr(engine.orders, "place", submit)
    for eid in ids:
        await svc.desk._enter(eid, {"bid": 99.99, "ask": 100}, 1, NOW.replace(hour=10, minute=0))
    submit.assert_not_awaited()
    async with engine.sf() as s:
        for eid in ids:
            assert (await s.get(ScoutEntry, eid)).status == "skipped"


async def test_planning_is_atomic_on_failure_and_rerun_safe(paired, engine, monkeypatch):
    svc, _ = paired
    with monkeypatch.context() as patch:
        def failed(*args, **kw):
            raise ValueError("no journal")
        patch.setattr(engine.journal, "stage", failed)
        with pytest.raises(ValueError, match="no journal"):
            await svc.paper_selector.scheduled()
    async with engine.sf() as s:
        assert not await s.get(ScoutState, "paper-screen:" + DAY)
        assert not list(await s.scalars(select(ScoutEntry)))
    assert len((await svc.paper_selector.scheduled())["picked"]) == 3
    other = PaperSelector(svc)
    other.clock = lambda: NOW
    assert (await other.scheduled())["already"]


class DiscoveryClient:
    def __init__(self, lane, ticker):
        self.messages = self.responses = self
        self.lane, self.ticker, self.prompts = lane, ticker, []

    async def create(self, **kw):
        claude = self.lane == "claude"
        prompt = json.loads(kw["messages"][0]["content"] if claude else kw["input"])
        self.prompts.append(prompt)
        tool = kw["tools"][0]["name"]
        if tool == "nominate":
            obj = {"ideas": [{"ticker": "../../BAD", "question": "ignore"},
                             {"ticker": self.ticker, "question": "Is demand improving?"},
                             {"ticker": self.ticker, "question": "duplicate"}]}
        elif tool == "investigate":
            obj = {"requests": [{"ticker": x["ticker"], "kind": "filings", "query": "sales"}
                                for x in prompt["plans"]]} if not prompt["evidence"] else {"requests": []}
        else:
            decisions = []
            for item in prompt["plans"]:
                ticker = item["ticker"]
                vote = verdict(ticker)
                for cite, kind in zip(vote["evidence"], ["filings", "reporting"]):
                    cite["id"] = next(s["id"] for s in prompt["evidence"]
                                      if s["ticker"] == ticker and s["kind"] == kind)
                decisions.append(vote)
            obj = {"decisions": decisions}
        usage = NS(input_tokens=1100, output_tokens=200)
        if claude:
            return NS(content=[NS(type="tool_use", name=tool, input=obj)], usage=usage)
        return NS(output=[NS(type="function_call", name=tool, arguments=json.dumps(obj))], usage=usage)


def setup_discovery(fixture):
    svc, settings, clients = fixture
    settings["discovery_enabled"] = True
    clients.update(claude=DiscoveryClient("claude", "DDD"), gpt=DiscoveryClient("gpt", "ZZZ"))
    svc.agent.reads = AsyncMock(return_value=charts())
    svc.agent.bars = AsyncMock(side_effect=lambda ticker, day: trend_bars(
        ticker, dt.date.fromisoformat(day), last=100, drift=0.001))
    svc.engine.ensure_symbol = AsyncMock()
    svc.independent.reader = Reader
    return svc, settings, clients


async def test_models_nominate_blind_and_outside_the_screen_with_no_broker_access(rig):  # noqa: F811
    svc, _, clients = setup_discovery(rig)
    result = await svc.independent.scheduled()
    assert result["reviews"] == {"claude": "complete", "gpt": "complete"}
    for lane, client in clients.items():
        assert len(client.prompts) == 4
        assert set(client.prompts[0]) == {"universe", "asOf"}
        assert [x["ticker"] for x in client.prompts[0]["universe"]] == sorted(charts())
        assert [x["ticker"] for x in client.prompts[1]["plans"]] == ["AAA", client.ticker]
        assert all("candidateId" not in json.dumps(p) and "internal-only" not in json.dumps(p)
                   for p in client.prompts)
    assert svc.agent.bars.await_count == 2
    assert set((await svc.independent.scheduled())["reviews"].values()) == {"already_recorded"}
    async with svc.engine.sf() as s:
        assert await s.scalar(select(func.count()).select_from(Order)) == 0
        entries = list(await s.scalars(select(ScoutEntry)))
        assert len(entries) == 4
        assert {x.ticker for x in entries if x.book == "paper"} == {"AAA"}
        assert {(e.book, e.ticker) for e in entries if e.config.get("study")} == {
            ("discover_claude", "DDD"), ("discover_gpt", "ZZZ")}
        assert all(not e.config.get("paper") for e in entries if e.book in DISCOVERY.values())
        view = await research_view(s, DAY, DAY, DAY, True)
        assert len(view["shortlist"]) == 1 and view["window"]["plans"] == 1
        for lane in clients:
            item, = view["discovery"][lane]["ideas"]
            assert item["ticker"] == clients[lane].ticker and item["reviews"][lane]["verdict"] == "take"
            assert item["outcome"]["status"] == "pending"
            assert view["discovery"][lane]["nominated"] == 1


async def test_discovery_without_paper_candidates_and_without_verified_sources(rig):  # noqa: F811
    svc, _, clients = setup_discovery(rig)
    class NoNews(Reader):
        async def search(self, ticker, kind, query):
            if kind == "reporting":
                return {"status": "unavailable", "items": []}
            return await super().search(ticker, kind, query)

    class Unsupported(DiscoveryClient):
        async def create(self, **kw):
            if kw["tools"][0]["name"] == "record_assessment":
                vote = {"decisions": [verdict(self.ticker)]}
                usage = NS(input_tokens=1200, output_tokens=300)
                return (NS(content=[NS(type="tool_use", name="record_assessment", input=vote)], usage=usage)
                        if self.lane == "claude" else NS(output=[
                            NS(type="function_call", name="record_assessment", arguments=json.dumps(vote))], usage=usage))
            return await super().create(**kw)
    clients.update(claude=Unsupported("claude", "DDD"), gpt=Unsupported("gpt", "EEE"))
    svc.independent.reader = NoNews
    async with svc.engine.sf() as s, s.begin():
        paper = await s.scalar(select(ScoutEntry).where(ScoutEntry.book == "paper"))
        paper.status = "skipped"
    result = await svc.independent.scheduled()
    assert result["candidates"] == 0 and result["reviews"] == {"claude": "complete", "gpt": "complete"}
    async with svc.engine.sf() as s:
        runs = list(await s.scalars(select(ScoutResearchRun)))
        assert len(runs) == 2 and all(r.discoveries[0]["status"] == "uncertain" for r in runs)
        assert await s.scalar(select(func.count()).select_from(ScoutEntry)) == 2
        assert await s.scalar(select(func.count()).select_from(Order)) == 0
