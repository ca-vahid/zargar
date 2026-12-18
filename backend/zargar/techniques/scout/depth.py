"""Bounded public-company research for independent Scout sessions.

Only fixed data endpoints can be requested. Publisher links are citations only.
Quarter values carry both their period and an availability cutoff.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import re
from urllib.parse import urlsplit

import httpx

from .form4 import ET

NEWS = "https://data.alpaca.markets/v1beta1/news"
FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK"
PUBLISHERS = {
    "reuters.com",
    "apnews.com",
    "bloomberg.com",
    "ft.com",
    "wsj.com",
    "cnbc.com",
    "barrons.com",
    "marketwatch.com",
    "finance.yahoo.com",
    "benzinga.com",
    "morningstar.com",
    "marketbeat.com",
    "investors.com",
    "investing.com",
    "thestreet.com",
    "seekingalpha.com",
    "investopedia.com",
    "fool.com",
    "techcrunch.com",
    "techmeme.com",
    "theverge.com",
    "arstechnica.com",
    "marketscreener.com",
    "fortune.com",
    "forbes.com",
    "businessinsider.com",
    "theinformation.com",
    "nasdaq.com",
    "economist.com",
    "thefly.com",
    "business-standard.com",
}
CONCEPTS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
    "GrossProfit",
    "OperatingIncomeLoss",
    "NetIncomeLoss",
    "ResearchAndDevelopmentExpense",
)


def news_host(url):
    if not isinstance(url, str) or len(url) > 1800 or re.search(r"[\\\s\x00-\x1f]", url):
        return None
    try:
        u = urlsplit(url)
        host = (u.hostname or "").lower().removeprefix("www.")
        if (
            u.scheme == "https"
            and not u.username
            and not u.password
            and not u.port
            and u.netloc.lower() in (host, "www." + host)
            and host in PUBLISHERS
            and len(u.path) > 1
            and not u.fragment
        ):
            return host
    except ValueError:
        pass
    return None


def quarterly_facts(data, cik, ticker, cutoff):
    """Only actual 3-month income-statement flows. Never estimate Q4 from an annual total."""
    if int(data.get("cik") or 0) != int(cik):
        return None
    gaap = data.get("facts", {}).get("us-gaap", {})
    since = cutoff.astimezone(ET).date() - dt.timedelta(days=680)
    lines, used = [], []
    for key in CONCEPTS:
        if key in CONCEPTS[:3] and any(line.startswith("Revenue ") for line in lines):
            continue
        periods = {}
        for r in gaap.get(key, {}).get("units", {}).get("USD", []):
            try:
                if r.get("form") not in ("10-Q", "10-K", "10-Q/A", "10-K/A") or r.get("segment"):
                    continue
                start = dt.date.fromisoformat(r["start"])
                end = dt.date.fromisoformat(r["end"])
                date = dt.date.fromisoformat(r["filed"])
                # A filing day without an acceptance time becomes usable the following day.
                available = dt.datetime.combine(date + dt.timedelta(days=1), dt.time(), ET)
                val = r["val"]
                if (
                    available > cutoff
                    or end > date
                    or end < since
                    or not 79 <= (end - start).days <= 100
                    or type(val) not in (float, int)
                    or not math.isfinite(val)
                ):
                    continue
                if end not in periods or periods[end][0] < available:
                    periods[end] = (available, start, val)
                elif periods[end][0] == available and periods[end][1:] != (start, val):
                    periods[end] = (available, start, None)
            except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
                continue
        values = [(k, v) for k, v in sorted(periods.items(), reverse=True) if v[2] is not None][:6]
        if not values:
            continue
        name = ("Revenue " + key) if key in CONCEPTS[:3] else key
        lines.append(name + " " + ", ".join(f"{end}={val:g}" for end, (_, _, val) in values))
        used.extend(v[0] for _, v in values)
    if not used or (cutoff - max(used)).days > 120:
        return None
    return {
        "url": FACTS + str(cik).zfill(10) + ".json",
        "title": ticker + " · SEC quarterly financials",
        "text": ("USD. Reported three-month periods by end date, gaps possible. " + ". ".join(lines))[:1500],
        "publisher": "SEC Company Facts",
        "publishedAt": max(used).astimezone(dt.UTC).isoformat(),
        "opened": True,
        "format": "quarterly",
    }


def reporting(items, ticker, terms, cutoff, company=""):
    from .research_sources import _clean, _excerpt

    seen, result = set(), []
    for article in items:
        try:
            if (
                not isinstance(article, dict)
                or not isinstance(article.get("symbols"), list)
                or ticker not in article["symbols"]
            ):
                continue
            host = news_host(article.get("url"))
            released = dt.datetime.fromisoformat(article["created_at"])
            updated = dt.datetime.fromisoformat(article["updated_at"])
            if not host or not cutoff - dt.timedelta(days=7) <= released <= updated <= cutoff:
                continue
            title = _clean(article["headline"], 220)
            if not title or re.search(
                r"press release|globenewswire|business wire|pr newswire|sponsored", title, re.IGNORECASE
            ):
                continue
            content = article.get("content")
            if not isinstance(content, str) or not content:
                continue
            txt = _excerpt(content[:120000].encode(), terms)
            # Require an explicit mention as well as the provider symbol tag.
            alias = re.split(
                r"\s+(?:inc|corp|corporation|plc|holdings|ltd|llc|co|technologies)\b",
                company,
                flags=re.IGNORECASE,
            )[0].strip(" ,.-")
            names = [ticker] + ([alias] if len(alias) >= 4 else [])
            identified = any(
                re.search(r"\b" + re.escape(n) + r"\b", title + " " + txt, re.IGNORECASE) for n in names
            )
            if len(txt) < 180 or txt == title or not identified:
                continue
            if re.search(r"globenewswire|business wire|pr newswire|sponsored content", txt, re.IGNORECASE):
                continue
            fingerprint = re.sub(r"\W+", "", title.casefold())
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            result.append(
                {
                    "url": article["url"],
                    "title": title,
                    "publisher": host,
                    "publishedAt": updated.astimezone(dt.UTC).isoformat(),
                    "text": txt[:1300],
                    "opened": True,
                    "format": "article",
                }
            )
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            continue
    result.sort(
        key=lambda x: (sum(term in x["text"].lower() for term in terms), x["publishedAt"]), reverse=True
    )
    return result[:2]


async def articles(reader, ticker, terms):
    if not re.fullmatch(r"[A-Z]{1,6}(?:[.-][A-Z])?", ticker):
        return []
    company = (reader._companies or {}).get(ticker.replace(".", "-"), ("", ""))[1]
    if ticker in reader._news_cache:
        return reporting(reader._news_cache[ticker], ticker, terms, reader.cutoff, company)
    if reader._requests >= 24:
        return []
    cfg = reader._config
    key = getattr(cfg, "alpaca_key_id", "")
    secret = getattr(cfg, "alpaca_secret", "")
    if not (key and secret):
        return []
    reader._news_cache[ticker] = []
    reader._requests += 1
    params = {
        "symbols": ticker,
        "start": (reader.cutoff - dt.timedelta(days=7)).isoformat(),
        "end": reader.cutoff.isoformat(),
        "limit": 50,
        "include_content": "true",
        "sort": "desc",
    }
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret, "Accept-Encoding": "identity"}
    try:
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(
                timeout=4, follow_redirects=False, trust_env=False, transport=reader._transport
            ) as client,
            client.stream("GET", NEWS, params=params, headers=headers) as res,
        ):
            if res.status_code != 200 or res.headers.get("content-encoding", "identity") != "identity":
                return []
            data = bytearray()
            async for chunk in res.aiter_bytes(32768):
                if len(data) + len(chunk) > 3000000:
                    return []
                data.extend(chunk)
            records = json.loads(data).get("news")
            if isinstance(records, list):
                reader._news_cache[ticker] = records[:50]
    except (httpx.HTTPError, ValueError, TypeError, AttributeError, TimeoutError, RecursionError):
        return []
    return reporting(reader._news_cache[ticker], ticker, terms, reader.cutoff, company)
