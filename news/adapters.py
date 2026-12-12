"""Provider adapters. CNBC/RSS and SEC are separate so one provider's failure cannot affect the other."""
from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Callable

from news.feeds import FeedParseError, parse_feed_result
from news.fetch import FetchError
from news.sec import SecCikMap, parse_submissions, placeholder_contact
from models import RawArticle

RETRY_PARSE = {"truncated", "empty", "html_block", "malformed_xml", "malformed_json"}


@dataclass
class PollResult:
    articles: list[RawArticle] = field(default_factory=list)
    status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    degraded: bool = False
    category: str | None = None
    detail: str = ""
    latest_article_at: datetime | None = None


def _latest(arts: list[RawArticle]) -> datetime | None:
    dates = [a.published_at for a in arts if a.published_at]
    return max(dates) if dates else None


class _Base:
    def __init__(self, fetcher, sleep=asyncio.sleep, parse_retries: int = 2, backoff: float = 1.0,
                 rng: Callable[[], float] = random.random):
        self.fetcher, self.sleep, self.parse_retries, self.backoff, self.rng = fetcher, sleep, parse_retries, backoff, rng

    async def _fetch_parse(self, url: str, state: dict, ua: str | None, parse, recover=None) -> PollResult:
        """Fetch, then validate/parse. A truncated/HTML/empty body is re-fetched (without validators)."""
        etag, lm = state.get("etag"), state.get("last_modified")
        last_exc: FeedParseError | None = None
        last = None
        for attempt in range(self.parse_retries + 1):
            res = await self.fetcher.fetch(url, etag, lm, ua)
            if res.status == 304:
                return PollResult([], 304, etag, lm, not_modified=True)
            try:
                arts = parse(res)
            except FeedParseError as e:
                e.status = res.status
                last_exc, last, etag, lm = e, res, None, None
                if e.category in RETRY_PARSE and attempt < self.parse_retries:
                    await self.sleep(self.backoff * 2 ** attempt * (0.5 + self.rng()))
                    continue
                break
            return PollResult(arts, res.status, res.etag, res.last_modified, latest_article_at=_latest(arts))
        if recover and last_exc.category in ("truncated", "malformed_xml") and last is not None:
            try:
                arts = recover(last)
            except FeedParseError:
                arts = []
            if arts:  # complete entries survive, but the feed is reported degraded and re-fetched in full next time
                return PollResult(arts, last.status, None, None, degraded=True, category=last_exc.category,
                                  detail=str(last_exc)[:200], latest_article_at=_latest(arts))
        raise last_exc


class RssAdapter(_Base):
    async def poll(self, src, state: dict) -> PollResult:
        publisher = src.publisher
        return await self._fetch_parse(
            src.url, state, src.user_agent,
            parse=lambda r: parse_feed_result(r.body, publisher, r.content_type).articles,
            recover=lambda r: parse_feed_result(r.body, publisher, r.content_type, recover=True).articles)


class SecAdapter(_Base):
    def __init__(self, fetcher, cfg, cik_map: SecCikMap, rss: RssAdapter, **kw):
        super().__init__(fetcher, **kw)
        self.cfg, self.ciks, self.rss = cfg, cik_map, rss

    async def poll(self, src, state: dict) -> PollResult:
        ua = src.user_agent or self.cfg.sec_user_agent
        if placeholder_contact(ua):
            raise FetchError("SEC_USER_AGENT (or HTTP_CONTACT) must contain your real contact email "
                             "(SEC fair-access policy)", "config")
        ticker = src.explicit_ticker
        info = await self.ciks.lookup(ticker)
        if info is None:
            raise FetchError(f"{ticker} not found in SEC's ticker->CIK map", "unknown_ticker")
        cik, _title = info
        if self.cfg.sec_endpoint == "atom":
            url = (f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik:010d}&type=8-K"
                   "&dateb=&owner=include&count=20&output=atom")
            return await self.rss.poll(replace(src, url=url, provider="rss", user_agent=ua), state)
        forms = set(self.cfg.sec_forms)
        return await self._fetch_parse(
            f"https://data.sec.gov/submissions/CIK{cik:010d}.json", state, ua,
            parse=lambda r: parse_submissions(r.body, ticker, forms, cik))
