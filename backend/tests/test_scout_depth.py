"""Bounded depth and citation checks. All data is synthetic."""

import datetime as dt
from types import SimpleNamespace as NS

import httpx

from zargar.techniques.scout.depth import NEWS, articles, news_host, quarterly_facts, reporting
from zargar.techniques.scout.independent import Reviewer, _valid_source, assess
from zargar.techniques.scout.research_sources import ResearchSources

NOW = dt.datetime(2026, 12, 16, 13, 15, tzinfo=dt.UTC)


def article(**kw):
    return {
        "created_at": "2026-12-15T13:00:00Z",
        "updated_at": "2026-12-15T14:00:00Z",
        "url": "https://www.benzinga.com/news/123",
        "headline": "TEST sales",
        "symbols": ["TEST"],
        "content": "<p>TEST earnings increased while margins contracted. </p>" * 10,
        **kw,
    }


def test_quarter_cutoff_units_and_duration():
    def fact(**kw):
        return {
            "start": "2026-07-01",
            "end": "2026-09-30",
            "form": "10-Q",
            "filed": "2026-11-10",
            "val": 444,
            **kw,
        }

    facts = [
        fact(),
        fact(start="2026-01-01", val=777),
        fact(filed="2026-12-16", val=999),
        fact(start="2026-04-01", end="2026-06-30", filed="2026-08-06", val=321),
        fact(start="2026-10-01", end="2026-12-31", filed="2027-02-01", val=222),
    ]
    data = {"cik": 12, "facts": {"us-gaap": {"Revenues": {"units": {"USD": facts, "EUR": [fact(val=666)]}}}}}
    value = quarterly_facts(data, "12", "TEST", NOW)
    assert _valid_source(value, "filings", NOW)
    assert "09-30=444" in value["text"] and "06-30=321" in value["text"]
    assert all(x not in value["text"] for x in ("777", "999", "222", "666"))
    assert quarterly_facts(data, "13", "TEST", NOW) is None


def test_article_filtering_and_dual_citations():
    rows = [
        article(),
        article(url="https://benzinga.com/duplicate"),
        article(symbols=["OTHER"]),
        article(updated_at="2026-12-16T13:15:01Z"),
        article(headline="TEST news", content="Short"),
        article(headline="TEST press release"),
        article(url="https://benzinga.com.evil.invalid/story"),
        article(url="http://benzinga.com/story"),
    ]
    (item,) = reporting(rows, "TEST", (), NOW)
    assert item["opened"] and _valid_source(item, "reporting", NOW)
    assert not news_host("https://www.benzinga.com@other.invalid/test")
    assert not reporting([article(symbols=["OTHER"])], "TEST", (), NOW)
    assert not reporting([article(updated_at="2026-12-16T13:15:01Z")], "TEST", (), NOW)
    sources = [
        dict(item, id="S2", kind="reporting", ticker="TEST"),
        dict(
            item,
            id="S1",
            kind="filings",
            ticker="TEST",
            text="Gross margin declined four percent",
            url="https://www.sec.gov/Archives/999/test",
        ),
    ]
    decision = {
        "ticker": "TEST",
        "thesis": "Lower margins",
        "counterevidence": "Rising sales",
        "changeOfView": "Stable margin next quarter",
        "verdict": "pass",
        "evidence": [
            {"id": "S1", "quote": "margin declined four percent"},
            {"id": "S2", "quote": "earnings increased while margins contracted"},
        ],
    }
    assert assess([decision], [decision], sources)[0]["verdict"] == "pass"
    assert assess([decision], [decision], sources[:1])[0]["verdict"] == "uncertain"


async def test_news_request_is_pinned_and_cannot_forward_credentials():
    calls = []

    def handle(req):
        if req.url.path == "/files/company_tickers.json":
            assert req.url.host == "www.sec.gov"
            assert "APCA-API-KEY-ID" not in req.headers and "APCA-API-SECRET-KEY" not in req.headers
            return httpx.Response(200, json={"0": {"ticker": "TEST", "title": "Example Corp.", "cik_str": 1}})
        calls.append(req)
        assert str(req.url).split("?")[0] == NEWS
        assert req.url.params["symbols"] == "TEST" and "private" not in str(req.url)
        return httpx.Response(200, json={"news": [article()]})

    svc = NS(s=lambda k, d: d, engine=NS(config=NS(alpaca_key_id="fixture", alpaca_secret="test")))
    reader = ResearchSources(svc, NOW, transport=httpx.MockTransport(handle))
    result = await reader.search("TEST", "reporting", "private earnings")
    assert len(result["items"]) == 1
    assert await articles(reader, "TEST", ()) and len(calls) == 1
    agent = Reviewer("claude", "model", None, reader, NOW, 1, {})
    await agent._lookup("TEST", "reporting", "")
    assert agent.sources[0]["opened"]
    await agent._lookup("TEST", "read", "S1")
    assert len(calls) == 1


async def test_second_issuer_doc_is_openable_but_never_a_third():
    class Reader:
        async def read(self, item):
            return {"status": "ok", "items": [{**item, "text": "An opened issuer filing"}]}

    agent = Reviewer("gpt", "model", None, Reader(), NOW, 1, {})
    agent.sources = [
        {
            "ticker": "TEST",
            "kind": "filings",
            "id": "S" + str(i),
            "publisher": "EDGAR",
            "title": "filing",
            "publishedAt": NOW.isoformat(),
            "text": "metadata",
            "url": f"https://www.sec.gov/{i}",
            "opened": False,
        }
        for i in range(1, 4)
    ]
    for i in range(1, 4):
        await agent._lookup("TEST", "read", f"S{i}")
    assert [s["opened"] for s in agent.sources] == [True, True, False]
