"""Dated public evidence for one Scout research run. Provider text is untrusted data.

Only SEC archive references made here can be opened. Google News supplies headlines
and a publisher attribution, never independently verified article text.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import time
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx

from .edgar import ARCHIVES, DEFAULT_UA, SUBMISSIONS, TICKERS
from .form4 import parse_acceptance, submissions_json_acceptance

_RSS = "https://news.google.com/rss/search"
_FRESH_DAYS = {"filings": 120, "announcements": 45, "reporting": 7}
_CURRENT = {"8-K", "6-K"}
_FORMS = _CURRENT | {"10-K", "10-Q", "20-F", "40-F", "DEF 14A", "S-1", "S-3", "424B5", "NT 10-K", "NT 10-Q"}
_TOPICS = {
    "earnings", "revenue", "profit", "profits", "sales", "margin", "margins", "guidance",
    "outlook", "forecast", "results", "operations", "liquidity", "debt", "cash", "flow",
    "credit", "financing", "dilution", "offering", "shares", "dividend", "dividends", "buyback",
    "demand", "supply", "pricing", "growth", "production", "costs", "tariffs", "exports",
    "contracts", "orders", "products", "launch", "competition", "investigation", "litigation", "lawsuit",
    "fraud", "legal", "regulatory", "fda", "approval", "recall", "safety", "merger",
    "acquisition", "deal", "partnership", "restructuring", "layoffs", "management", "leadership", "ceo",
    "cfo", "rating", "downgrade", "upgrade", "analyst", "risk", "risks", "ai",
    "chips", "technology", "trial", "data", "security", "breach", "accounting", "quarter",
    "quarterly", "annual", "report", "business", "strategy", "market", "product", "innovation",
    "capacity",
}
_PUBLISHERS = {
    "reuters.com": "Reuters", "apnews.com": "Associated Press", "bloomberg.com": "Bloomberg",
    "ft.com": "Financial Times", "wsj.com": "The Wall Street Journal", "cnbc.com": "CNBC",
    "barrons.com": "Barron's", "marketwatch.com": "MarketWatch", "finance.yahoo.com": "Yahoo Finance",
}
_ITEMS = {
    "1.01": "material agreement", "1.03": "bankruptcy", "2.01": "acquisition or disposal",
    "2.02": "earnings and results", "2.03": "financial obligation", "2.05": "exit costs",
    "2.06": "impairment", "3.01": "listing notice", "3.02": "share sale",
    "4.01": "auditor change", "4.02": "financial restatement", "5.02": "management change",
    "7.01": "Regulation FD disclosure", "8.01": "other events", "9.01": "financial statements or exhibits",
}


def _failed(status="unavailable", reason="Source unavailable") -> dict:
    return {"status": status, "reason": reason, "items": []}


def _clean(value: str, limit: int) -> str:
    # Remove tags, links, control characters and bidi overrides from all model-facing text.
    value = re.sub(r"<[^<>]{0,500}>|(?:https?://|www\.)\S+", " ", value, flags=re.IGNORECASE)
    return " ".join("".join(c if c.isprintable() and c not in "<>" else " " for c in value).split())[:limit]


class _Document(HTMLParser):
    _ignore = frozenset({"script", "style", "noscript", "head", "ix:header", "ix:hidden", "svg", "iframe"})

    def __init__(self):
        super().__init__()
        self.chunks = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if not self.hidden and tag in self._ignore:
            self.hidden = tag

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None

    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(data)


def _excerpt(raw: bytes, terms: tuple[str, ...]) -> str:
    source = raw.decode("utf-8", errors="replace")
    # In a current report prefer the issuer's actual release over the cover sheet.
    if "<DOCUMENT>" in source:
        docs = source.split("<DOCUMENT>")[1:40]
        exhibits = [d for d in docs if re.match(r"\s*<TYPE>EX-99\b", d, re.IGNORECASE)]
        doc = (exhibits or docs)[0].partition("</DOCUMENT>")[0]
        source = doc.partition("<TEXT>")[2].partition("</TEXT>")[0]
    parser = _Document()
    parser.feed(source)
    parser.close()
    text = _clean(" ".join(parser.chunks), 350_000)
    # Prefer the passage with the largest number of requested topics.
    words = terms or ("results", "revenue", "outlook", "operations")
    starts = range(0, max(1, len(text) - 750), 750)
    start = max(starts, key=lambda i: sum(w in text[i:i + 1500].lower() for w in words))
    return text[start:start + 1500].strip()


def _recent(items: list[tuple[dt.datetime, dict]], source: str, cutoff: dt.datetime,
            terms: tuple[str, ...], incomplete: bool) -> dict:
    eligible = [(stamp, item) for stamp, item in items if stamp <= cutoff]
    since = cutoff - dt.timedelta(days=_FRESH_DAYS[source])
    fresh = [(stamp, item) for stamp, item in eligible if stamp >= since]
    if not fresh:
        if incomplete:
            return _failed(reason="Could not verify source records or publication times")
        if eligible:
            return _failed("stale", f"No coverage within {_FRESH_DAYS[source]} days")
        return _failed("empty", "No eligible results by the cutoff")
    seen, titles, result = set(), set(), []
    for stamp, item in sorted(fresh, key=lambda x: (sum(t in x[1]["text"].lower() for t in terms), x[0]),
                              reverse=True):
        fingerprint = re.sub(r"\W+", "", item["title"].lower())
        if not fingerprint or item["url"] in seen or (source == "reporting" and fingerprint in titles):
            continue
        seen.add(item["url"])
        titles.add(fingerprint)
        result.append({**item, "publishedAt": stamp.astimezone(dt.UTC).isoformat()})
        if len(result) == 4:
            break
    if not result:
        return _failed()
    return {"status": "ok", "items": result}


class ResearchSources:
    """One short-lived per-lane reader. No shared evidence, credentials or mutable trading state."""

    _next_sec = 0.0  # pace the two lanes together on the scheduler's event loop

    def __init__(self, svc, cutoff: dt.datetime, *, transport: httpx.AsyncBaseTransport | None = None):
        if cutoff.utcoffset() is None:
            raise ValueError("A timezone-aware research cutoff is required")
        self.cutoff = cutoff.astimezone(dt.UTC)
        self._transport = transport
        self._config = getattr(getattr(svc, "engine", None), "config", None)
        self._news_cache = {}
        self._ua = str(svc.s("edgar_user_agent", DEFAULT_UA))
        self._gap = 1 / min(4, max(0.1, float(svc.s("edgar_max_rps", 4))))
        self._requests = 0
        self._companies = None
        self._submissions = {}
        self._headers = {}
        self._allowed = {}

    async def _get(self, url: str, *, limit: int, params=None, excerpt=False) -> bytes:
        if self._requests >= 24:
            raise ValueError("Request budget reached")
        self._requests += 1
        headers = {"Accept-Encoding": "identity"}
        if url != _RSS:
            if "@" not in self._ua:
                raise ValueError("Missing SEC contact")
            headers["User-Agent"] = self._ua
            while (delay := ResearchSources._next_sec - time.monotonic()) > 0:
                await asyncio.sleep(delay)
            ResearchSources._next_sec = time.monotonic() + self._gap
        # No environment credentials, proxy, cookie reuse or redirects. No model URL is accepted.
        async with (
            httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2), trust_env=False, follow_redirects=False,
                              transport=self._transport) as client,
            client.stream("GET", url, params=params, headers=headers) as response,
        ):
            if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError("Unsupported response")
            if not excerpt and int(response.headers.get("content-length", 0)) > limit:
                raise ValueError("Size limit")
            body = bytearray()
            async for chunk in response.aiter_bytes(32_768):
                remaining = limit - len(body)
                if len(chunk) > remaining:
                    if not excerpt:
                        raise ValueError("Size limit")
                    body.extend(chunk[:remaining])
                    break
                body.extend(chunk)
            return bytes(body)

    async def _issuer(self, ticker: str) -> tuple[str, str] | None:
        if self._companies is None:
            data = json.loads(await self._get(TICKERS, limit=2_000_000))
            companies = {}
            for row in data.values():
                cik = str(row.get("cik_str", ""))
                if re.fullmatch(r"[0-9]{1,10}", cik) and int(cik):
                    companies[row["ticker"]] = (str(int(cik)), _clean(row["title"], 100))
            if not companies:
                raise ValueError("No ticker map")
            self._companies = companies
        return self._companies.get(ticker.replace(".", "-"))

    async def _accepted(self, root: str, accession: str, raw: str) -> dt.datetime | None:
        # See Scout DATA-NOTES 1.4. For recent submissions where the offset could
        # change eligibility, insist on the authoritative SGML timestamp.
        claimed = dt.datetime.fromisoformat(raw)
        if claimed.utcoffset() is None:
            raise ValueError("Missing publication zone")
        if claimed.utcoffset() != dt.timedelta(0):
            return claimed
        if abs(claimed - self.cutoff) > dt.timedelta(hours=6):
            return submissions_json_acceptance(raw)
        if accession not in self._headers:
            header = await self._get(root + accession + ".hdr.sgml", limit=128_000)
            match = re.search(rb"<ACCEPTANCE-DATETIME>([0-9]{14})", header)
            self._headers[accession] = parse_acceptance(match[1].decode()) if match else None
        return self._headers[accession]

    async def _sec(self, ticker: str, source: str, terms: tuple[str, ...]) -> dict:
        issuer = await self._issuer(ticker)
        if issuer is None:
            return _failed(reason="No SEC issuer mapping")
        cik, company = issuer
        if cik not in self._submissions:
            url = SUBMISSIONS.format(cik10=cik.zfill(10))
            data = json.loads(await self._get(url, limit=2_000_000))
            if int(data["cik"]) != int(cik):
                return _failed(reason="Issuer mismatch")
            self._submissions[cik] = data["filings"]["recent"]
        recent = self._submissions[cik]
        if not isinstance(recent["form"], list):
            return _failed()
        entries, incomplete = [], False
        for i, form in enumerate(recent["form"][:1000]):
            base = form.removesuffix("/A")
            if base not in (_CURRENT if source == "announcements" else _FORMS):
                continue
            try:
                accession = recent["accessionNumber"][i]
                if not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
                    raise ValueError("Invalid accession")
                root = f"{ARCHIVES}edgar/data/{cik}/{accession.replace('-', '')}/"
                filename = accession + ".txt" if base in _CURRENT else recent["primaryDocument"][i]
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,130}\.(?:html?|txt)", filename, re.IGNORECASE):
                    raise ValueError("Invalid document")
                date = await self._accepted(root, accession, recent["acceptanceDateTime"][i])
                if date is None:
                    raise ValueError("Unverified acceptance")
                codes = recent.get("items") or []
                codes = re.findall(r"\b\d\.\d\d\b", codes[i]) if i < len(codes) else []
                summary = ", ".join(f"{code} {_ITEMS.get(code, '')}".strip() for code in codes[:6])
                title = f"{ticker} {form} filing" + (f" - {summary}" if summary else "")
                entries.append((date, {"title": title, "publisher": "SEC EDGAR", "url": root + filename,
                                       "text": f"{company} filed {form}. {summary or 'Filing metadata only.'}"}))
            except (ValueError, IndexError, TypeError, KeyError, OverflowError):
                incomplete = True
        result = _recent(entries, source, self.cutoff, terms, incomplete)
        for item in result["items"]:
            self._allowed[item["url"]] = (item.copy(), terms)
        return result

    async def financials(self, ticker: str):
        """Issuer data from a pinned SEC endpoint. It shares the HTTP budget."""
        from .depth import FACTS, quarterly_facts
        if not re.fullmatch(r"[A-Z]{1,6}(?:[.-][A-Z])?", ticker):
            return None
        try:
            async with asyncio.timeout(10):
                issuer = await self._issuer(ticker)
                if not issuer:
                    return None
                cik = issuer[0]
                data = json.loads(await self._get(FACTS + cik.zfill(10) + ".json", limit=18_000_000))
                return quarterly_facts(data, cik, ticker, self.cutoff)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, TimeoutError,
                RecursionError, OverflowError):
            return None

    async def _reporting(self, ticker: str, terms: tuple[str, ...]) -> dict:
        from .depth import articles
        if self._companies is None and getattr(self._config, "alpaca_key_id", None):
            try:
                await self._issuer(ticker)
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
                pass
        coverage = await articles(self, ticker, terms)
        if coverage:
            return {"status": "ok", "items": coverage}
        try:
            issuer = await self._issuer(ticker)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            issuer = None
        name = re.sub(r"[^A-Za-z0-9 ]", " ", issuer[1]).strip() if issuer else ""
        name = re.split(r"\s+(?:inc|co|corp|corporation|plc|ltd|holdings|llc)\b", name, flags=re.IGNORECASE)[0].strip()
        subject = f'("{ticker}" OR "{name}")' if name else f'"{ticker}"'
        window = f"when:{_FRESH_DAYS['reporting']}d"
        params = {"q": " ".join((subject, "stock", *terms, window)), "hl": "en-US", "gl": "US", "ceid": "US:en"}
        raw = await self._get(_RSS, limit=500_000, params=params)
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper() or b"\x00" in raw:
            return _failed()
        channel = ElementTree.fromstring(raw).find("channel")
        if channel is None:
            return _failed()
        entries, incomplete = [], False
        aliases = [ticker, *([name] if name else [])]
        for node in channel.findall("item")[:100]:
            try:
                source = node.find("source")
                if source is None:
                    continue
                host = urlsplit(source.get("url", "")).hostname or ""
                publisher = _PUBLISHERS.get(host.removeprefix("www."))
                if not publisher:
                    continue
                title = _clean((node.findtext("title") or "").removesuffix(f" - {source.text}"), 220)
                if not any(re.search(rf"\b{re.escape(key)}\b", title, re.IGNORECASE) for key in aliases):
                    continue
                link = urlsplit(node.findtext("link") or "")
                if link.scheme != "https" or link.netloc != "news.google.com" or not re.fullmatch(
                        r"/(?:rss/)?articles/[A-Za-z0-9_-]{1,1500}", link.path):
                    raise ValueError("Invalid article reference")
                date = parsedate_to_datetime(node.findtext("pubDate") or "")
                if date.utcoffset() is None:
                    raise ValueError("Missing publication zone")
                entries.append((date, {"title": title, "publisher": publisher,
                                       "url": "https://news.google.com" + link.path,
                                       "text": f"Headline only, via Google News: {title}"}))
            except (TypeError, ValueError, OverflowError):
                incomplete = True
        return _recent(entries, "reporting", self.cutoff, terms, incomplete)

    async def search(self, ticker: str, source: str, query: str) -> dict:
        if (not isinstance(ticker, str) or not re.fullmatch(r"[A-Z]{1,6}(?:[.-][A-Z])?", ticker)
                or not isinstance(source, str) or source not in _FRESH_DAYS
                or not isinstance(query, str) or not re.fullmatch(r"[A-Za-z0-9 ,'.&()/-]{0,140}", query)):
            return _failed("invalid", "Invalid research request")
        # Never forward free-form model text. Only a small topical vocabulary leaves the process.
        terms = tuple(dict.fromkeys(w for w in re.findall("[a-z]+", query.lower()) if w in _TOPICS))[:4]
        try:
            async with asyncio.timeout(8):
                if source == "reporting":
                    return await self._reporting(ticker, terms)
                return await self._sec(ticker, source, terms)
        except (httpx.HTTPError, TimeoutError, ValueError, AttributeError, KeyError, TypeError,
                RecursionError, ElementTree.ParseError, OverflowError):
            return _failed()

    async def read(self, item: dict) -> dict:
        url = item.get("url") if isinstance(item, dict) else None
        known = self._allowed.get(url) if isinstance(url, str) else None
        if not known or any(item.get(k) != v for k, v in known[0].items()):
            return _failed("invalid", "Only a returned SEC filing can be opened")
        record, terms = known
        try:
            async with asyncio.timeout(8):
                raw = await self._get(record["url"], limit=1_500_000, excerpt=True)
                prefix = raw[:4096].lower()
                if any(marker in prefix for marker in (b"access denied", b"undeclared automated tool",
                                                        b"request rate threshold exceeded", b"%pdf-")):
                    return _failed(reason="No readable filing excerpt")
                text = _excerpt(raw, terms)
            if not text:
                return _failed(reason="No readable filing excerpt")
            return {"status": "ok", "items": [{**record, "text": text}]}
        except (httpx.HTTPError, TimeoutError, ValueError, AssertionError, RecursionError):
            return _failed()
