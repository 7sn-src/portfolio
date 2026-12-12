"""Background loops: StockTrak sync, news polling, delivery. No overlapping cycles."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from config import Config
from database import Database, EmptyImportError
from delivery import Sender, deliver_batch
from news.adapters import RssAdapter, SecAdapter
from news.feeds import FeedParseError
from news.fetch import FetchError
from news.sec import SecCikMap
from news.matching import Matcher
from news.pipeline import IngestStats, ingest
from news.sources import build_sources
from stocktrak.base import AdapterError
from text import iso, utcnow

log = logging.getLogger("scheduler")


@dataclass
class SyncOutcome:
    ok: bool
    message: str
    counts: dict | None = None
    result: object | None = None  # the ImportResult of a successful sync


class Scheduler:
    def __init__(self, cfg: Config, db: Database, adapter, fetcher, send: Sender, robots=None, *,
                 sleep=asyncio.sleep, adapters: dict | None = None):
        self.cfg, self.db, self.adapter, self.fetcher, self.send, self.robots = cfg, db, adapter, fetcher, send, robots
        if adapters is None and fetcher is not None:
            rss = RssAdapter(fetcher, sleep=sleep)
            cik = SecCikMap(fetcher, cfg.sec_user_agent, Path(cfg.db_path).parent / "sec_company_tickers.json")
            adapters = {"rss": rss, "sec": SecAdapter(fetcher, cfg, cik, rss, sleep=sleep)}
        self.adapters = adapters or {}
        self.import_hooks: list = []  # async callables(ImportResult) run after every SUCCESSFUL import
        self.enrich = None  # optional async callable(article_row): adds AI extras (translation, summary, sentiment) in place
        self._sync_lock, self._news_lock, self._deliver_lock = asyncio.Lock(), asyncio.Lock(), asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self._wake: dict[str, asyncio.Event] = {}  # per loop: set by reschedule() so a sleeping loop re-reads its interval

    # ------------------------------------------------------------------ sync
    async def run_sync(self) -> SyncOutcome:
        if self._sync_lock.locked():
            return SyncOutcome(False, "A sync is already running.")
        async with self._sync_lock:
            try:
                result = await self.adapter.fetch()
                counts = await asyncio.to_thread(self.db.apply_import, result.holdings, result.watchlist)
            except (AdapterError, EmptyImportError) as e:
                msg = str(e)
            except Exception as e:  # noqa: BLE001 - never crash the loop; keep message generic
                log.exception("Unexpected sync failure")
                msg = f"Unexpected error ({type(e).__name__}); see logs."
            else:
                await asyncio.to_thread(self.db.record_sync, "stocktrak", True, counts["total"], result.source)
                for hook in self.import_hooks:
                    try:
                        await hook(result)
                    except Exception:  # noqa: BLE001  a hook bug must not fail the import itself
                        log.exception("Import hook failed")
                return SyncOutcome(True, f"Imported {counts['portfolio']} holdings and "
                                         f"{counts['watchlist']} watchlist stocks ({counts['total']} unique).", counts, result)
            log.warning("StockTrak sync failed: %s", msg)
            await asyncio.to_thread(self.db.record_sync, "stocktrak", False, None, msg)
            return SyncOutcome(False, msg)

    # ------------------------------------------------------------------ news
    async def run_news_cycle(self) -> dict | None:
        if self._news_lock.locked():
            log.info("News cycle skipped: previous cycle still running")
            return None
        async with self._news_lock:
            stocks = await asyncio.to_thread(self.db.list_stocks)
            totals = IngestStats()
            polled = failed = 0
            if stocks:
                matcher = Matcher(stocks, threshold=self.cfg.relevance_threshold)
                for src in build_sources(self.cfg, [s["ticker"] for s in stocks]):
                    now = utcnow()
                    state = await asyncio.to_thread(self.db.get_source_state, src.name)
                    if state["next_poll_at"] and iso(now) < state["next_poll_at"]:
                        continue
                    polled += 1
                    try:
                        if src.provider == "rss" and self.robots and not await self.robots.allowed(src.url):
                            raise FetchError("disallowed by robots.txt", "robots")
                        pr = await self.adapters[src.provider].poll(src, state)
                        for a in pr.articles:
                            a.category = a.category or src.category
                            if src.explicit_ticker:
                                a.explicit_tickers = (src.explicit_ticker,)
                        if pr.articles:
                            st = await asyncio.to_thread(
                                lambda: ingest(self.db, matcher, pr.articles, max_age_hours=self.cfg.max_article_age_hours))
                            for f in ("seen", "invalid", "stale", "duplicate", "irrelevant", "stored"):
                                setattr(totals, f, getattr(totals, f) + getattr(st, f))
                        if pr.degraded:
                            log.warning("Source %s degraded (%s): kept %d complete entries", src.name, pr.category,
                                        len(pr.articles))
                        await asyncio.to_thread(
                            lambda: self.db.source_ok(
                                src.name, pr.etag, pr.last_modified, utcnow() + timedelta(seconds=src.min_interval),
                                None, pr.not_modified, degraded=pr.degraded, category=pr.category,
                                http_status=pr.status, latest_article_at=pr.latest_article_at, detail=pr.detail))
                    except (FetchError, FeedParseError) as e:
                        failed += 1
                        await self._fail(src, e)
                    except Exception as e:  # noqa: BLE001  one provider's bug must not stop the others
                        failed += 1
                        log.exception("Unexpected error polling %s", src.name)
                        await self._fail(src, FetchError(f"Unexpected {type(e).__name__}", "error"))
                    if src.delay:
                        await asyncio.sleep(src.delay)
            await asyncio.to_thread(self.db.set_setting, "last_news_poll", iso(utcnow()))
            summary = {"polled": polled, "failed": failed, **totals.__dict__}
            log.info("News cycle: %s", summary)
            return summary

    async def _fail(self, src, e: Exception) -> None:
        n = await asyncio.to_thread(self.db.get_source_state, src.name)
        delay = min(src.min_interval * 2 ** min(n["consecutive_failures"] + 1, 8), 6 * 3600)  # capped; never disabled
        delay = max(delay, getattr(e, "retry_after", None) or 0)
        category, status = getattr(e, "category", "error"), getattr(e, "status", None)
        await asyncio.to_thread(lambda: self.db.source_failed(src.name, str(e), delay, category=category, http_status=status))
        log.warning("Source %s failed [%s%s]: %s (retry in %ds)", src.name, category,
                    f" HTTP {status}" if status else "", e, delay)

    # -------------------------------------------------------------- delivery
    async def run_delivery(self) -> dict | None:
        if self._deliver_lock.locked():
            return None
        async with self._deliver_lock:
            return await deliver_batch(self.db, self.send, batch_size=self.cfg.delivery_batch_size,
                                       delay=self.cfg.delivery_delay, expire_hours=self.cfg.max_article_age_hours,
                                       enrich=self.enrich)

    # ----------------------------------------------------------------- loops
    async def _loop(self, name: str, interval, fn, first_delay: float = 0) -> None:
        """Run `fn` forever; `interval` is seconds or a callable returning them (read again after every run and on reschedule())."""
        every = interval if callable(interval) else (lambda: interval)
        await asyncio.sleep(first_delay)
        while True:
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Loop %s crashed; continuing", name)
            await self._nap(name, every, time.monotonic())

    async def _nap(self, name: str, every, since: float) -> None:
        """Sleep until `every()` seconds have passed since `since`; wakes early to re-check when the interval was changed."""
        wake = self._wake.setdefault(name, asyncio.Event())
        while True:
            remaining = every() - (time.monotonic() - since)
            if remaining <= 0:
                return
            wake.clear()
            try:
                await asyncio.wait_for(wake.wait(), remaining)
            except asyncio.TimeoutError:
                return

    def job_intervals(self) -> dict[str, float]:
        """Seconds between runs of each loop, from the CURRENT config (used by /reload to report what changed)."""
        return {"sync": self.cfg.sync_interval, "news": self.cfg.news_interval, "retry": 60.0}

    def reschedule(self) -> int:
        """Apply changed intervals NOW: sleeping loops re-read their interval (no cancelled cycle, no duplicate job)."""
        for ev in self._wake.values():
            ev.set()
        return len(self._wake)

    async def _news_then_deliver(self) -> None:
        await self.run_news_cycle()
        await self.run_delivery()

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._loop("sync", lambda: self.cfg.sync_interval, self.run_sync), name="sync"),
            loop.create_task(self._loop("news", lambda: self.cfg.news_interval, self._news_then_deliver, 20), name="news"),
            loop.create_task(self._loop("retry", 60, self.run_delivery, 45), name="retry"),
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
