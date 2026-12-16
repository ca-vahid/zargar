"""Isolated research protocol tests. No real models, network, quote or order calls."""
import asyncio
import datetime as dt
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from zargar.db import make_engine, make_session_factory
from zargar.domain import new_id
from zargar.models import Event, Order, Portfolio, ScoutCandidate, ScoutEntry, ScoutResearchRun
from zargar.techniques.scout.form4 import ET
from zargar.techniques.scout.independent import IndependentResearch, ResearchError, Reviewer, assess
from zargar.techniques.scout.research_views import research_view

from .conftest import TEST_DB_URL

NOW = dt.datetime(2026, 12, 14, 8, 15, tzinfo=ET)
DAY = str(NOW.date())
RATES = {"model": {"in": 4, "out": 20}}
PICK = {"ticker": "AAA", "candidateId": "internal-only", "source": "agent_screen", "reference": 100,
        "targets": [108, 112], "stop": 96, "horizon": 10}


def source(kind, *, ticker="AAA", observed=NOW):
    news = kind == "reporting"
    return {"title": f"{ticker} guidance", "publisher": "Fixture",
            "url": ("https://news.google.com/rss/articles/" if news else "https://www.sec.gov/Archives/") + ticker,
            "publishedAt": observed.isoformat(),
            "text": "Weaker demand in recent quarters" if news else "Issuer metadata"}


class Reader:
    def __init__(self, *args):
        self.calls = []

    async def search(self, ticker, kind, query):
        self.calls.append((ticker, kind, query))
        return {"status": "ok", "items": [source(kind, ticker=ticker)]}

    async def read(self, item):
        return {"status": "ok", "items": [{**item, "text": "Quarterly sales increased 10 percent"}]}


def verdict(ticker="AAA", verdict="take"):
    return {"ticker": ticker, "verdict": verdict, "thesis": "Demand is steady",
            "counterevidence": "Costs are rising", "changeOfView": "Revenue guidance falls",
            "evidence": [{"id": "S1", "quote": "sales increased 10 percent"},
                         {"id": "S2", "quote": "Weaker demand"}]}


class Client:
    def __init__(self, lane, *, fail=None):
        self.messages = self.responses = self
        self.lane, self.fail = lane, fail
        self.prompts = []

    def with_options(self, **kwargs):
        assert kwargs == {"max_retries": 0}
        return self

    async def create(self, **kw):
        claude = self.lane == "claude"
        prompt = kw["messages"][0]["content"] if claude else kw["input"]
        self.prompts.append(json.loads(prompt))
        assert "internal-only" not in prompt and "candidateId" not in prompt and "agent_screen" not in prompt
        assert len(kw["tools"]) == 1
        tool = kw["tools"][0]["name"]
        if self.fail == "provider":
            raise RuntimeError("secret diagnostic")
        if self.fail == "timeout":
            raise TimeoutError
        if tool == "record_assessment":
            assert "Quarterly sales increased" in prompt
            obj = {"decisions": [verdict(verdict="take" if claude else "pass")]}
        elif len(self.prompts) == 1:
            assert not self.prompts[-1]["evidence"]
            # Omit reporting deliberately. Scout must request that missing source.
            obj = {"requests": [{"kind": "filings", "ticker": "AAA", "query": "guidance"},
                                {"kind": "reporting", "ticker": "NOPE", "query": "earnings"},
                                {"kind": "read", "ticker": "AAA", "query": "https://arbitrary.invalid/"}]}
        else:
            assert len(self.prompts[-1]["evidence"]) == 2
            obj = {"requests": [{"ticker": "AAA", "kind": "read", "query": "S1"}]}
        usage = None if self.fail == "usage" else NS(input_tokens=500, output_tokens=120)
        if claude:
            return NS(usage=usage, content=[NS(type="tool_use", name=tool, input=obj)])
        return NS(usage=usage, output=[NS(type="function_call", name=tool, arguments=json.dumps(obj))])


async def test_stale_topic_search_falls_back_to_recent_issuer_and_broad_news():
    class NarrowClient(Client):
        async def create(self, **kw):
            res = await super().create(**kw)
            if len(self.prompts) == 1:
                res.content[0].input["requests"] = [
                    {"kind": "announcements", "ticker": "AAA", "query": "sales"},
                    {"kind": "reporting", "ticker": "AAA", "query": "sales"},
                ]
            return res

    class StaleReader(Reader):
        async def search(self, ticker, kind, query):
            if query:
                self.calls.append((ticker, kind, query))
                return {"status": "stale", "items": []}
            return await super().search(ticker, kind, query)

    reader = StaleReader()
    reviewer = Reviewer("claude", "model", NarrowClient("claude"), reader, NOW, 1, RATES)
    result, = await reviewer.review([PICK])
    assert result["verdict"] == "take"
    assert reader.calls[-2:] == [("AAA", "filings", ""), ("AAA", "reporting", "")]
    assert [s["status"] for s in reviewer.searches] == ["stale", "stale", "ok", "ok", "ok"]


@pytest.mark.parametrize("lane", ["claude", "gpt"])
async def test_model_requests_its_own_search_then_reads_evidence_then_votes(lane):
    client, reader = Client(lane), Reader()
    reviewer = Reviewer(lane, "model", client, reader, NOW, 1, RATES)
    results = await reviewer.review([PICK])
    assert len(results) == 1 and results[0]["verdict"] == ("take" if lane == "claude" else "pass")
    assert results[0]["citations"] == ["S1", "S2"]
    assert len(client.prompts) == 3 and 0 < reviewer.cost < 1
    assert reader.calls == [("AAA", "filings", "guidance"), ("AAA", "reporting", "")]
    assert len(reviewer.searches) == 3


@pytest.mark.parametrize("bad", ["different-issuer", "copy", "fake quote", "no read", "missing reply",
                                 "no challenge", "no invalidation", "multiple decisions"])
def test_unsupported_conclusion_downgraded_to_uncertain(bad):
    sources = [dict(source("filings"), id="S1", ticker="AAA", kind="filings", opened=True,
                    text="Quarterly sales increased 10 percent"),
               dict(source("reporting"), id="S2", ticker="AAA", kind="reporting", opened=False)]
    row = verdict()
    replies = [row]
    if bad == "different-issuer":
        sources[0]["ticker"] = "BBB"
    if bad == "copy":
        sources[1]["url"] = sources[0]["url"]
    if bad == "fake quote":
        row["evidence"][0]["quote"] = "new data that was never sent"
    if bad == "no read":
        sources[0]["opened"] = False
    if bad == "no challenge":
        del row["counterevidence"]
    if bad == "no invalidation":
        del row["changeOfView"]
    if bad == "multiple decisions":
        replies.append(row)
    if bad == "missing reply":
        replies.clear()
    assert assess([PICK], replies, sources)[0]["verdict"] == "uncertain"


@pytest.mark.parametrize("status", ["unavailable", "empty", "stale", "invalid"])
async def test_missing_news_never_votes_against_the_stock(status):
    r = Reviewer("gpt", "model", None, NS(search=AsyncMock(return_value={"status": status, "items": []})),
                 NOW, 1, RATES)
    await r._lookup("AAA", "reporting", "")
    assert not r.sources and r.searches[0]["status"] == status


async def test_reject_future_publication_or_unapproved_host():
    records = [source("filings", observed=NOW + dt.timedelta(seconds=1)),
               {**source("filings"), "url": "https://wrong.test/doc"}]
    reader = NS(search=AsyncMock(return_value={"status": "ok", "items": records}))
    r = Reviewer("claude", "model", None, reader, NOW, 1, RATES)
    await r._lookup("AAA", "filings", "guidance")
    assert not r.sources and r.searches[0]["status"] == "unavailable"


@pytest.mark.parametrize(("rates", "limit", "expected"), [({}, 1, "unknown_pricing"), (RATES, 0.01, "budget_limit")])
async def test_unknown_price_or_budget_stops_before_paid_work(rates, limit, expected):
    fake = Client("claude")
    r = Reviewer("claude", "model", fake, Reader(), NOW, limit, rates)
    with pytest.raises(ResearchError, match=expected):
        await r.review([PICK])
    assert not fake.prompts and r.cost == 0


async def test_missing_usage_stops_a_lane():
    client = Client("gpt", fail="usage")
    r = Reviewer("gpt", "model", client, Reader(), NOW, 1, RATES)
    with pytest.raises(ResearchError, match="missing_usage"):
        await r.review([PICK])
    assert len(client.prompts) == 1 and r.cost is None


@pytest.fixture
async def rig(fresh_db):
    from zargar.bus import Bus
    from zargar.events import Journal

    db = make_engine(TEST_DB_URL)
    try:
        sf = make_session_factory(db)
        settings = {"paper_enabled": True, "independent_research_enabled": True,
                    "agent_claude_model": "model", "agent_gpt_model": "model", "llm_rates": RATES}
        clients = {name: Client(name) for name in ("gpt", "claude")}
        svc = NS(s=settings.get, engine=NS(sf=sf, journal=Journal(sf, Bus())),
                 agent=NS(_running=set(), _client=lambda lane: (clients.get(lane), None)))
        svc.independent = IndependentResearch(svc)
        svc.independent.reader = Reader
        svc.independent.clock = lambda: NOW
        plan = {"entry": {"ref": 100, "kind": "now"}, "stop": 96, "targets": [108, 112], "horizon": 10}
        async with sf() as s, s.begin():
            s.add(Portfolio(id="simulated-source", name="Fixture", kind="shadow"))
            s.add(ScoutCandidate(id="internal-only", ticker="AAA", key="mock-key", entry_date=DAY,
                                 signal_date=DAY, kind="agent_screen", status="pass", evidence={"screenRank": 12}))
            s.add(ScoutEntry(id=new_id(), candidate_id="internal-only", ticker="AAA", book="paper",
                             entry_date=DAY, hold_sessions=10, status="pending",
                             config={"mirrorOf": "agent_screen", "paper": True, "plan": plan}))
            s.add(ScoutEntry(id=new_id(), candidate_id="internal-only", ticker="AAA", book="agent_screen",
                             entry_date=DAY, hold_sessions=10, status="pending", config={"plan": plan}))
        yield svc, settings, clients
    finally:
        await db.dispose()


async def test_independent_reviews_once_before_simulated_fill_never_mutate_admission(rig):
    svc, _, clients = rig
    study = svc.independent
    results = await asyncio.gather(study.scheduled(), study.scheduled())
    for lane in clients:
        assert sorted(r["reviews"][lane] for r in results) == ["already_recorded", "complete"]
        assert len(clients[lane].prompts) == 3
    assert clients["claude"].prompts[0] == clients["gpt"].prompts[0]
    async with svc.engine.sf() as s, s.begin():
        assert await s.scalar(select(func.count()).select_from(Order)) == 0
        assert await s.scalar(select(func.count()).select_from(Event).where(Event.type == "ScoutIndependentReview")) == 2
        views = await research_view(s, DAY, DAY, DAY, True)
        pick, = views["shortlist"]
        assert pick["rank"] == 12 and pick["outcome"]["status"] == "pending"
        assert pick["reviews"]["claude"]["verdict"] == "take"
        assert pick["reviews"]["gpt"]["verdict"] == "pass"
        entries = list(await s.scalars(select(ScoutEntry)))
        assert len(entries) == 2 and all(e.status == "pending" and e.order_id is None for e in entries)
        source = next(e for e in entries if e.book == "agent_screen")
        source.portfolio_id = "simulated-source"
        source.status, source.entry_price, source.qty, source.stop_price = "closed", 100, 2, 96
        source.entry_ts = NOW.replace(hour=10)
        source.exit_ts = NOW + dt.timedelta(days=1)
        source.net_pnl = -8
    async with svc.engine.sf() as s:
        after = await research_view(s, DAY, DAY, DAY, True)
        assert after["window"]["lanes"]["gpt"]["policyDeltaR"] == 1
        assert after["window"]["lanes"]["claude"]["policyDeltaR"] == 0


async def test_exceptions_and_missing_credentials_are_isolated_and_not_retried(rig):
    svc, _, clients = rig
    clients.pop("gpt")
    clients["claude"].fail = "provider"
    result = await svc.independent.scheduled()
    assert result["reviews"] == {"claude": "error", "gpt": "skipped"}
    assert (await svc.independent.scheduled())["reviews"]["claude"] == "already_recorded"
    async with svc.engine.sf() as s:
        row = await s.scalar(select(ScoutResearchRun).where(ScoutResearchRun.lane == "claude"))
        assert row.reason == "provider_error" and row.cost_usd is None
        assert not row.decisions


async def test_disabled_late_or_zero_budget_cannot_charge(rig):
    svc, settings, clients = rig
    settings["independent_research_enabled"] = False
    assert (await svc.independent.scheduled())["skipped"] == "disabled"
    settings["independent_research_enabled"] = True
    svc.independent.clock = lambda: NOW.replace(hour=10)
    assert "skipped" in await svc.independent.scheduled()
    svc.independent.clock = lambda: NOW
    settings["independent_research_budget_usd_day"] = 0
    assert set((await svc.independent.scheduled())["reviews"].values()) == {"budget"}
    assert not any(c.prompts for c in clients.values())


async def test_explicit_settings_are_bounded(engine):
    for key, value in [("enabled", "false"), ("at", "09:55"), ("at", "invalid"),
                       ("budget_usd_day", True), ("budget_usd_day", 11), ("budget_usd_day", -1),
                       ("budget_usd_day", float("nan"))]:
        with pytest.raises(KeyError):
            await engine.settings.set("techniques.scout.independent_research_" + key, value)
    assert engine.settings.get("techniques.scout.independent_research_enabled") is False
