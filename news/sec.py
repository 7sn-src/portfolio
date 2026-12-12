"""SEC EDGAR adapter helpers.

Endpoints (from SEC's "Accessing EDGAR Data" / developer pages; NOT verified live from this build sandbox):
  ticker -> CIK : https://www.sec.gov/files/company_tickers.json   (official mapping, cached on disk)
  filings       : https://data.sec.gov/submissions/CIK##########.json  (JSON, no XML involved)
SEC fair-access policy: <= 10 requests/second and a User-Agent that identifies you with a contact email.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from models import RawArticle, normalize_ticker
from news.feeds import FeedParseError, parse_date
from news.fetch import FetchError

log = logging.getLogger("sec")
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
ITEM_NAMES = {  # standard Form 8-K item numbers
    "1.01": "Entry into a Material Definitive Agreement", "1.02": "Termination of a Material Definitive Agreement",
    "1.03": "Bankruptcy or Receivership", "2.01": "Completion of Acquisition or Disposition of Assets",
    "2.02": "Results of Operations and Financial Condition", "2.03": "Creation of a Direct Financial Obligation",
    "3.01": "Notice of Delisting or Listing Standard Failure", "4.02": "Non-Reliance on Previously Issued Financials",
    "5.02": "Departure or Election of Directors or Officers", "5.07": "Submission of Matters to a Vote of Security Holders",
    "7.01": "Regulation FD Disclosure", "8.01": "Other Events", "9.01": "Financial Statements and Exhibits"}


def placeholder_contact(user_agent: str) -> bool:
    ua = (user_agent or "").lower()
    return "@" not in ua or "example.com" in ua or "your-email" in ua or "set sec_user_agent" in ua


class SecCikMap:
    def __init__(self, fetcher, user_agent: str, cache_path: Path, ttl: float = 7 * 86400):
        self.fetcher, self.ua, self.cache, self.ttl = fetcher, user_agent, Path(cache_path), ttl
        self._map: dict[str, tuple[int, str]] | None = None
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()

    @staticmethod
    def parse(data: bytes) -> dict[str, tuple[int, str]]:
        try:
            raw = json.loads(data)
            out = {}
            for row in raw.values():
                t = normalize_ticker(row["ticker"])
                if t:
                    out[t] = (int(row["cik_str"]), str(row.get("title", "")))
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise FeedParseError(f"unexpected company_tickers.json format ({type(e).__name__})", "not_feed") from e
        if not out:
            raise FeedParseError("company_tickers.json contained no tickers", "not_feed")
        return out

    def _cache_fresh(self) -> bool:
        return self.cache.exists() and time.time() - self.cache.stat().st_mtime < self.ttl

    async def lookup(self, ticker: str) -> tuple[int, str] | None:
        async with self._lock:
            if self._map is None or time.time() - self._loaded_at > self.ttl:
                await self._load()
            return (self._map or {}).get(normalize_ticker(ticker) or "")

    async def _load(self) -> None:
        if self._cache_fresh():
            try:
                self._map, self._loaded_at = self.parse(self.cache.read_bytes()), time.time()
                return
            except (FeedParseError, OSError):
                pass
        try:
            res = await self.fetcher.fetch(TICKERS_URL, user_agent=self.ua, accept="application/json")
            mapping = self.parse(res.body)
        except (FetchError, FeedParseError) as e:
            if self._map is not None:
                log.warning("CIK map refresh failed (%s); keeping stale map", e)
                self._loaded_at = time.time() - self.ttl + 3600  # retry in an hour
                return
            if self.cache.exists():  # stale cache beats no mapping (if it is itself intact)
                try:
                    self._map, self._loaded_at = self.parse(self.cache.read_bytes()), time.time() - self.ttl + 3600
                    log.warning("CIK map download failed (%s); using stale cache", e)
                    return
                except (FeedParseError, OSError):
                    log.warning("CIK map cache unreadable")
            raise FetchError(f"could not obtain SEC ticker->CIK map: {e}", "cik_map",
                             getattr(e, "status", None), transient=True) from e
        self._map, self._loaded_at = mapping, time.time()
        try:
            self.cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache.with_suffix(".tmp")
            tmp.write_bytes(res.body)
            os.replace(tmp, self.cache)
        except OSError:
            log.warning("Could not write CIK cache")


def parse_submissions(data: bytes, ticker: str, forms: set[str], cik: int, limit: int = 20) -> list[RawArticle]:
    head = data.lstrip()[:200].lower()
    if head.startswith((b"<!doctype html", b"<html")):
        raise FeedParseError("HTML page returned instead of SEC JSON", "html_block")
    if not data.strip():
        raise FeedParseError("empty response", "empty")
    try:
        doc = json.loads(data)
    except json.JSONDecodeError as e:
        cat = "truncated" if e.pos >= len(data.rstrip()) - 1 else "malformed_json"
        raise FeedParseError(f"{cat}: {e.msg} at char {e.pos}", cat) from e
    try:
        recent = doc["filings"]["recent"]
        accs = recent["accessionNumber"]
    except (KeyError, TypeError) as e:
        raise FeedParseError("unexpected SEC submissions structure", "not_feed") from e
    name = str(doc.get("name") or ticker)

    def col(key: str, i: int):
        arr = recent.get(key) or []
        return arr[i] if i < len(arr) else None

    out: list[RawArticle] = []
    for i, acc in enumerate(accs):
        form = col("form", i)
        if not acc or not form or form not in forms:
            continue
        items = [s.strip() for s in str(col("items", i) or "").split(",") if s.strip()]
        item_text = "; ".join(f"Item {n}: {ITEM_NAMES[n]}" if n in ITEM_NAMES else f"Item {n}" for n in items)
        doc_name = col("primaryDocument", i)
        nodash = str(acc).replace("-", "")
        url = (f"https://www.sec.gov/Archives/edgar/data/{cik}/{nodash}/{doc_name}" if doc_name
               else f"https://www.sec.gov/Archives/edgar/data/{cik}/{nodash}/{acc}-index.htm")
        when = parse_date(col("acceptanceDateTime", i))
        if when is None and col("filingDate", i):
            try:
                when = datetime.fromisoformat(str(col("filingDate", i))).replace(tzinfo=timezone.utc)
            except ValueError:
                when = None
        out.append(RawArticle(
            url=url, headline=f"{name} ({ticker}) files Form {form}" + (f" - {item_text.split('; ')[0]}" if item_text else ""),
            summary="; ".join(x for x in (item_text, str(col("primaryDocDescription", i) or "")) if x),
            publisher="SEC EDGAR", published_at=when, category="SEC Filing", explicit_tickers=(ticker,)))
        if len(out) >= limit:
            break
    return out
