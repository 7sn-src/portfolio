"""Regional headlines for the digests, from the existing feed layer (HttpFetcher + parse_feed_result + RobotsGuard): three CNBC
section feeds only (Asia, Europe, World). Region filtering is by keyword, so Oceania / Africa / South America often find nothing;
the digest then says so and the AI is told there are no headlines (it must answer with LOW confidence)."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

from news.feeds import parse_feed_result

log = logging.getLogger("digest.headlines")
FEEDS = {"asia": 19832390, "europe": 19794221, "world": 100727362}  # CNBC section ids (feeder.co list of CNBC RSS feeds)
URL = "https://www.cnbc.com/id/{}/device/rss/rss.html"
TTL = 600.0
MAX_AGE = timedelta(hours=36)


class Headlines:
    def __init__(self, fetcher, robots=None, clock=lambda: datetime.now(timezone.utc), mono=time.monotonic):
        self.fetcher, self.robots, self.clock, self.mono = fetcher, robots, clock, mono
        self._cache: dict[str, tuple[float, list]] = {}

    async def _feed(self, name: str) -> list:
        hit = self._cache.get(name)
        if hit and self.mono() - hit[0] < TTL:
            return hit[1]
        url = URL.format(FEEDS[name])
        arts: list = []
        try:
            if self.robots is not None and not await self.robots.allowed(url):
                raise RuntimeError("disallowed by robots.txt")
            res = await self.fetcher.fetch(url)
            arts = parse_feed_result(res.body, "CNBC", res.content_type, recover=True).articles
        except Exception as e:  # noqa: BLE001  - no headlines is a normal, reported state
            log.warning("Digest headlines: %s feed unavailable (%s)", name, e)
        self._cache[name] = (self.mono(), arts)
        return arts

    async def for_region(self, feed: str, keywords: tuple[str, ...], limit: int = 5) -> list[str]:
        now = self.clock()
        out, seen = [], set()
        for a in sorted(await self._feed(feed), key=lambda x: x.published_at or now, reverse=True):
            if a.published_at and now - a.published_at > MAX_AGE:
                continue
            text = f"{a.headline} {a.summary}".lower()
            h = " ".join(a.headline.split())
            if h and h.lower() not in seen and (not keywords or any(k in text for k in keywords)):
                seen.add(h.lower())
                out.append(h)
            if len(out) >= limit:
                break
        return out
