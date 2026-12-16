"""Synthetic HTTP fixtures only. No provider, engine, database, or network is used."""
import datetime as dt
from types import SimpleNamespace

import httpx
import pytest

from zargar.techniques.scout.research_sources import ResearchSources

NOW = dt.datetime(2026, 12, 14, 15, tzinfo=dt.UTC)
ACCESSION = "0000000123-26-000001"
BASE = "https://www.sec.gov/Archives/edgar/data/123/000000012326000001/"
TICKERS = {"0": {"ticker": "QXYZ", "title": "Example Corp.", "cik_str": 123}}


def _recent(**overrides):
    recent = {"form": ["8-K"], "accessionNumber": [ACCESSION], "acceptanceDateTime": ["2026-12-14T19:45:00Z"],
              "primaryDocument": ["release.htm"], "items": ["2.02,9.01"]}
    recent.update(overrides)
    return {"cik": "0000000123", "filings": {"recent": recent}}


def _reader(handler):
    requests = []

    def reply(request):
        requests.append(request)
        if request.url.path == "/files/company_tickers.json":
            return httpx.Response(200, json=TICKERS)
        return handler(request)

    svc = SimpleNamespace(s=lambda key, default: "Test contact@example.invalid" if key == "edgar_user_agent" else 4)
    reader = ResearchSources(svc, NOW, transport=httpx.MockTransport(reply))
    reader._gap = 0
    return reader, requests


async def test_near_cutoff_uses_official_eastern_time_and_reads_actual_exhibit():
    def handle(request):
        if request.url.host == "data.sec.gov":
            return httpx.Response(200, json=_recent())
        if request.url.path.endswith(".hdr.sgml"):
            return httpx.Response(200, text="<ACCEPTANCE-DATETIME>20261214094500")
        assert str(request.url) == BASE + ACCESSION + ".txt"
        return httpx.Response(200, text="""
            <DOCUMENT><TYPE>8-K
            <TEXT>cover page only</TEXT></DOCUMENT>
            <DOCUMENT><TYPE>EX-99.1
            <TEXT><style>secret</style><script>script text</script><ix:hidden>hidden</ix:hidden>
            <p>Quarterly revenue rose 7%.</p><a href="http://localhost">Release</a>
            <p>Guidance unchanged.</p></TEXT></DOCUMENT>""")

    reader, requests = _reader(handle)
    result = await reader.search("QXYZ", "announcements", "earnings")
    assert result["status"] == "ok"
    item, = result["items"]
    assert item["publishedAt"] == "2026-12-14T14:45:00+00:00" and "2.02" in item["title"]
    assert item["url"] == BASE + ACCESSION + ".txt"
    assert (await reader.search("QXYZ", "filings", ""))["items"] == [item]
    assert len(requests) == 3
    for bad in [{**item, "url": "http://127.0.0.1/"}, {**item, "publishedAt": NOW.isoformat()}, {"url": []}]:
        assert (await reader.read(bad))["status"] == "invalid"
    assert len(requests) == 3
    excerpt = await reader.read({**item, "id": "S1"})
    assert excerpt["items"][0]["text"] == "Quarterly revenue rose 7%. Release Guidance unchanged."
    assert len(requests) == 4
    assert all(r.headers["user-agent"] == "Test contact@example.invalid" for r in requests)


@pytest.mark.parametrize(("header", "status"), [
    ("<ACCEPTANCE-DATETIME>20261214100001", "empty"),
    ("<ACCEPTANCE-DATETIME>20261214100000", "ok"),
    ("no acceptance", "unavailable"),
    ("<ACCEPTANCE-DATETIME>20261214999999", "unavailable"),
])
async def test_cutoff_is_inclusive_but_requires_a_verified_publication(header, status):
    def handler(request):
        if request.url.host == "data.sec.gov":
            return httpx.Response(200, json=_recent())
        return httpx.Response(200, text=header)
    reader, _ = _reader(handler)
    result = await reader.search("QXYZ", "filings", "")
    assert result["status"] == status
    assert bool(result["items"]) == (status == "ok")


async def test_filing_paths_and_freshness_are_checked_before_a_read():
    recent = _recent(form=["10-Q"], acceptanceDateTime=["2026-11-05T18:00:00Z"],
                     primaryDocument=["quarter.htm"], items=[""])
    reader, requests = _reader(lambda r: httpx.Response(200, json=recent))
    assert (await reader.search("QXYZ", "announcements", "outlook"))["status"] == "empty"
    item, = (await reader.search("QXYZ", "filings", "quarterly"))["items"]
    assert item["url"] == BASE + "quarter.htm"
    assert len(requests) == 2
    for key, value in [("primaryDocument", "../x.htm"), ("primaryDocument", "//unsafe.example/x.htm"),
                       ("accessionNumber", "../../"), ("acceptanceDateTime", "unknown")]:
        bad = _recent(form=["10-Q"], **{key: [value]})
        other, requests = _reader(lambda r, data=bad: httpx.Response(200, json=data))
        assert (await other.read(item))["status"] == "invalid"
        assert (await other.search("QXYZ", "filings", "risks"))["status"] == "unavailable"
        assert len(requests) == 2
    stale, _ = _reader(lambda r: httpx.Response(200, json=_recent(acceptanceDateTime=["2026-01-10T15:00:00Z"])))
    assert (await stale.search("QXYZ", "announcements", "guidance"))["status"] == "stale"


def _news(title="Example raises guidance", date="Mon, 14 Dec 2026 14:59:59 GMT",
          domain="www.reuters.com", link="https://news.google.com/rss/articles/abc?oc=5"):
    return (f"<item><title>{title} - Reuters</title><pubDate>{date}</pubDate>"
            f'<source url="https://{domain}">Reuters</source><link>{link}</link></item>')


async def test_reporting_only_sends_public_topics_and_filters_duplicates_unverified_and_future():
    data = "".join([_news(), _news(link="https://news.google.com/rss/articles/other"),
                    _news("Example changes guidance", "Mon, 14 Dec 2026 15:00:01 GMT"),
                    _news("Unrelated company"), _news("Example false source", domain="reuters.com.invalid"),
                    _news("Example bad link", link="https://news.google.com.evil.example/articles/xx")])
    reader, requests = _reader(lambda r: httpx.Response(200, text=f"<rss><channel>{data}</channel></rss>"))
    result = await reader.search("QXYZ", "reporting", "PrivateNote FY26 earnings guidance")
    item, = result["items"]
    assert item["publisher"] == "Reuters" and item["title"] == "Example raises guidance"
    assert "Headline only" in item["text"] and item["url"] == "https://news.google.com/rss/articles/abc"
    assert (await reader.read(item))["status"] == "invalid"
    assert len(requests) == 2
    rss = requests[-1]
    assert rss.url.host == "news.google.com"
    q = rss.url.params["q"]
    assert "QXYZ" in q and "earnings guidance" in q and "PrivateNote" not in q and "FY26" not in q
    assert "when:7d" in q
    assert "contact@" not in rss.headers["user-agent"]


@pytest.mark.parametrize(("payload", "status"), [
    ("<rss><channel/></rss>", "empty"),
    ("<rss><channel>" + _news(date="Fri, 4 Dec 2026 12:00:00 GMT") + "</channel></rss>", "stale"),
    ("<rss><channel>" + _news(date="invalid") + "</channel></rss>", "unavailable"),
    ("<rss><channel>" + _news(date="Mon, 14 Dec 2026 15:00:01 GMT") + "</channel></rss>", "empty"),
    ("<!DOCTYPE rss><rss><channel/></rss>", "unavailable"),
    ("not a feed", "unavailable"),
    (" " * 500_001, "unavailable"),
], ids=["empty", "old", "no-date", "future", "doctype", "malformed", "oversize"])
async def test_feed_absence_is_distinct_from_a_failure(payload, status):
    reader, _ = _reader(lambda r: httpx.Response(200, text=payload))
    result = await reader.search("QXYZ", "reporting", "")
    assert result["status"] == status and result["items"] == []


async def test_no_redirects_or_arbitrary_urls_and_bounded_ticker_reads():
    reader, requests = _reader(lambda r: httpx.Response(302, headers={"location": "http://localhost/"}))
    for args in [("QXYZ", "filings", "http://localhost/"), ("bad/", "filings", "guidance"),
                 ("QXYZ", "http://localhost", "results"), ("QXYZ", "filings", "x" * 141)]:
        assert (await reader.search(*args))["status"] == "invalid"
    assert not requests
    for _ in range(26):
        assert (await reader.search("QXYZ", "filings", "earnings"))["status"] == "unavailable"
    assert len(requests) == 24
    assert {r.url.host for r in requests} == {"www.sec.gov", "data.sec.gov"}
    assert all(r.extensions["timeout"]["connect"] == 2 for r in requests)


async def test_unique_reporting_links_and_titles_are_limited_to_four():
    feed = _news("QXYZ newest") + _news("QXYZ same link")
    feed += "".join(_news(f"QXYZ article {n}", link=f"https://news.google.com/articles/x{n}") for n in range(8))
    reader, _ = _reader(lambda r: httpx.Response(200, text=f"<rss><channel>{feed}</channel></rss>"))
    items = (await reader.search("QXYZ", "reporting", ""))["items"]
    assert len(items) == len({i["url"] for i in items}) == 4


async def test_upstream_failures_remain_unavailable_and_do_not_echo_errors():
    def handler(request):
        raise httpx.ReadTimeout("private error text")
    reader, _ = _reader(handler)
    result = await reader.search("QXYZ", "filings", "")
    assert result == {"status": "unavailable", "reason": "Source unavailable", "items": []}


async def test_document_excerpt_is_bounded_and_excludes_error_pages():
    report = _recent(form=["10-Q"], acceptanceDateTime=["2026-11-05T18:00:00Z"], items=[""])
    for text, status in (("<title>Access Denied</title>", "unavailable"),
                         ("<p>Outlook</p><p>" + "research " * 180_000 + "</p>", "ok")):
        def handler(request, body=text):
            if request.url.host == "data.sec.gov":
                return httpx.Response(200, json=report)
            return httpx.Response(200, text=body)
        reader, _ = _reader(handler)
        item, = (await reader.search("QXYZ", "filings", "outlook"))["items"]
        result = await reader.read(item)
        assert result["status"] == status
        if status == "ok":
            assert 0 < len(result["items"][0]["text"]) <= 1500
