"""Entry point.  python bot.py [--stocktrak-login | --sync-once | --check-sources | --check-finnhub | --check-ai]"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace

from ai.context import AdviceContext
from ai.service import AIService
from digest.headlines import Headlines
from digest.service import DigestService
from config import Config, ConfigError
from database import Database
from news.fetch import HttpFetcher, RobotsGuard, diagnose_url
from news.sources import build_sources, general_sources
from reloader import env_file_keys
from scheduler import Scheduler
from gainers.monitor import GainersMonitor
from risk.monitor import RiskMonitor
from security.service import SecurityService
from gainers.providers import build_provider
from stocktrak.browser import build_adapter, inspect_pages, interactive_login

log = logging.getLogger("bot")


class RedactFilter(logging.Filter):
    """Masks every configured secret in log messages AND in exception tracebacks before any handler formats them."""

    def __init__(self, *secrets: str):
        super().__init__()
        self.set_secrets(*secrets)

    def set_secrets(self, *secrets: str) -> None:  # /reload calls this so new keys are masked from the moment they load
        self.secrets = [x for x in dict.fromkeys(secrets) if x and len(x) >= 8]

    def _mask(self, text: str) -> str:
        for sec in self.secrets:
            text = text.replace(sec, "***")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if self.secrets:
            msg = record.getMessage()
            if any(sec in msg for sec in self.secrets):
                record.msg, record.args = self._mask(msg), ()
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = self._mask(record.exc_text)
        return True


def setup_logging(cfg: Config) -> None:
    Path("data/logs").mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(), RotatingFileHandler("data/logs/bot.log", maxBytes=2_000_000, backupCount=3,
                                                              encoding="utf-8")]
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(RedactFilter(*cfg.secrets()))
        logging.getLogger().addHandler(h)
    logging.getLogger().setLevel(cfg.log_level)


async def run_bot(cfg: Config) -> None:
    import discord
    from discord import app_commands

    from discord_app.commands import register
    from discord_app.sender import DiscordSender

    db = Database(cfg.db_path)
    fetcher = HttpFetcher(cfg.user_agent, timeout=cfg.http_timeout, retries=cfg.http_retries)
    robots = RobotsGuard(fetcher, "StockNewsBot")

    class Bot(discord.Client):
        def __init__(self) -> None:
            super().__init__(intents=discord.Intents.default(), allowed_mentions=discord.AllowedMentions.none())
            self.tree = app_commands.CommandTree(self)
            self.sender = DiscordSender(self, cfg, db)
            self.services = SimpleNamespace(cfg=cfg, db=db, started_at=time.time(), sender=self.sender, fetcher=fetcher,
                                            scheduler=Scheduler(cfg, db, build_adapter(cfg), fetcher,
                                                                self.sender.send, robots),
                                            env_keys=env_file_keys())  # env_keys: what /reload may replace or remove
            self.services.security = SecurityService(cfg, db)
            # Optional AI assistant (advice only). Off unless a provider key is configured; never required by anything.
            self.services.ai = AIService(cfg.ai, db) if cfg.ai.enabled else None
            if self.services.ai:
                self.services.scheduler.enrich = self.services.ai.enrich_article
            log.info("AI assistant: %s", "ON (advice only)" if self.services.ai else "off")
            if cfg.ai.note:
                log.warning(cfg.ai.note)
            # ONE provider for risk + gainers: they share the quote cache, in-flight de-duplication and rate budget
            self.services.provider = (build_provider(cfg, fetcher, store=db)
                                      if (cfg.risk.enabled or cfg.gainers.enabled or cfg.digest.enabled or cfg.finnhub_api_keys) else None)
            if self.services.ai:  # public context for the advice prompt (market state, today's moves, digests, leaderboard gap)
                self.services.ai.context = AdviceContext(cfg, db, self.services.provider)
            # Global market-close digests: always built (idle while GLOBAL_DIGEST_CHANNEL_ID is empty) so /reload can switch them on
            self.services.digest = DigestService(cfg, db, self.services.provider, Headlines(fetcher, robots), self.sender.send_digest,
                                                 ai=self.services.ai)
            self.services.risk = None
            if cfg.risk.enabled:  # reuses the StockTrak adapter/scheduler and the market-data provider
                self.services.risk = RiskMonitor(cfg, db, self.services.provider, self.services.scheduler,
                                                 self.sender.send_risk_alert, advisor=self.services.ai)
            self._security_task = None
            self.services.gainers = None
            if cfg.gainers.enabled:  # same bot instance, second channel; independent tasks from the news scheduler
                self.services.gainers = GainersMonitor(cfg, db, self.services.provider, self.sender.send_gainer_alert)
            self._started = False

        async def setup_hook(self) -> None:
            register(self.tree, self.services)
            from discord_app.risk_security_commands import register as register_rs
            from discord_app.portfolio_commands import register as register_pf
            from discord_app.security_ui import ReviewButton
            from discord_app.ai_commands import register as register_ai
            from discord_app.reload_commands import register as register_reload
            register_rs(self.tree, self.services)
            register_pf(self.tree, self.services)
            register_ai(self.tree, self.services)
            register_reload(self.tree, self.services)
            from discord_app.digest_commands import register as register_digest
            register_digest(self.tree, self.services)
            self.add_dynamic_items(ReviewButton)  # the review button keeps working across restarts
            await self.tree.sync(guild=discord.Object(id=cfg.guild_id))

        async def on_ready(self) -> None:
            if self._started:
                return
            self._started = True
            try:
                await self.sender.channel()
                log.info("News channel verified")
            except Exception as e:  # noqa: BLE001
                log.error("Channel check failed (deliveries will retry): %s", e)
            if cfg.earnings_channel_id:
                try:
                    await self.sender.channel(cfg.earnings_channel_id)
                    log.info("Earnings channel verified")
                except Exception as e:  # noqa: BLE001
                    log.error("Earnings channel check failed (earnings will go to the news channel): %s", e)
            await self._startup_security_and_channel_checks()
            self.services.scheduler.start()
            self.services.digest.start()
            if cfg.digest.enabled:
                try:
                    await self.sender.channel(cfg.digest.channel_id)
                    log.info("Global digest channel verified")
                except Exception as e:  # noqa: BLE001
                    log.error("Global digest channel check failed (digests will retry): %s", e)
            if self.services.risk:
                self.services.risk.start()
            if self.services.gainers:
                try:
                    await self.sender.channel(cfg.gainers.channel_id)
                    log.info("Top-gainers channel verified")
                except Exception as e:  # noqa: BLE001
                    log.error("Top-gainers channel check failed (alerts will retry): %s", e)
                self.services.gainers.start()
            log.info("Logged in as %s", self.user)

        async def _startup_security_and_channel_checks(self) -> None:
            """Validate every configured destination (errors are recorded, never fatal) and sweep current guilds."""
            checks = [("security_channel", cfg.security_channel_id), ("take_profit_channel", cfg.risk.take_profit_channel_id),
                      ("stop_loss_channel", cfg.risk.stop_loss_channel_id)]
            for name, cid in checks:
                if not cid or (name != "security_channel" and not cfg.risk.enabled):
                    continue
                try:
                    await self.sender.channel(cid)
                    await asyncio.to_thread(db.set_setting, f"health.{name}", "")
                except Exception as e:  # noqa: BLE001
                    log.error("Configured %s %s is unusable: %s", name, cid, e)
                    await asyncio.to_thread(db.set_setting, f"health.{name}", str(e)[:300])
            svc = self.services.security
            if not any(svc.is_authorized_guild(g.id) for g in self.guilds):
                log.error("The bot is not a member of the authorized guild %s", svc.authorized_guild_id)
            for g in self.guilds:
                await svc.process_guild(g, "startup", self.sender.send_security_alert)
            self._security_task = asyncio.get_running_loop().create_task(self._security_retry_loop())

        async def _security_retry_loop(self) -> None:
            while True:
                await asyncio.sleep(300)
                try:
                    await self.services.security.retry_pending(self.sender.send_security_alert)
                except Exception:  # noqa: BLE001
                    log.exception("Security retry loop failed; continuing")

        async def on_guild_join(self, guild) -> None:
            await self.services.security.process_guild(guild, "join", self.sender.send_security_alert)

        async def on_guild_remove(self, guild) -> None:
            await asyncio.to_thread(self.services.security.mark_removed, guild.id)

        async def close(self) -> None:
            if self._security_task:
                self._security_task.cancel()
            if self.services.risk:
                await self.services.risk.stop()
            await self.services.digest.stop()
            await self.services.scheduler.stop()
            if self.services.gainers:
                await self.services.gainers.stop()
            await fetcher.close()
            db.close()
            await super().close()

    bot = Bot()
    async with bot:
        await bot.start(cfg.token)


async def sync_once(cfg: Config) -> int:
    from risk.monitor import ingest_result
    from text import utcnow

    db = Database(cfg.db_path)
    sched = Scheduler(cfg, db, build_adapter(cfg), None, None)

    async def hook(result):
        await ingest_result(db, cfg.risk, result, utcnow())
        print(f"Transactions in this import: {len(result.transactions) if result.transactions is not None else 'none (page/file not configured or failed)'}"
              f" | holdings read from StockTrak: {result.holdings_known}")
        for issue in result.issues:
            print(f"  note: {issue}")

    sched.import_hooks.append(hook)
    out = await sched.run_sync()
    print(out.message)
    for s in db.list_stocks():
        print(f"  {s['ticker']:8} {s['company_name'] or '':30} portfolio={s['in_portfolio']} watchlist={s['in_watchlist']}")
    print(f"Stored transactions: {db.txn_count()}")
    for p in db.risk_positions():
        print(f"  position {p['ticker']:6} qty={p['quantity']} cost basis={p['avg_cost']} entry={p['entry_price']} "
              f"source={p['cost_source']} recon={p['recon_status']}")
    for r in db.recon_all():
        if r["status"] not in ("reconciled", "transactions_only"):
            print(f"  RECON {r['ticker']} [{r['status']}] {r['detail']}")
    return 0 if out.ok else 1


async def check_sources(cfg: Config) -> int:
    """Diagnose every general feed AND each tracked SEC source with real requests (run this on your PC)."""
    from news.feeds import parse_feed_result

    fetcher = HttpFetcher(cfg.user_agent, timeout=cfg.http_timeout, retries=1)
    bad = 0
    for src in general_sources(cfg):
        d = await diagnose_url(fetcher, src.url)
        line = f"{src.name}: status={d.get('status')} raw={d.get('raw_bytes')}B decoded={d.get('decoded_bytes')}B"
        print(line, d.get("error", ""), d.get("headers", ""))
        try:
            body = d["preview"] and (await fetcher.fetch(src.url)).body
            res = parse_feed_result(body, src.publisher)
            print(f"  OK {len(res.articles)} entries")
        except Exception as e:  # noqa: BLE001
            bad += 1
            print(f"  FAIL [{getattr(e, 'category', 'error')}] {e}")
            print(f"  preview: {d.get('preview', '')[:160]}")
    db = Database(cfg.db_path)
    sched = Scheduler(cfg, db, None, fetcher, None)
    for st in db.list_stocks():
        src = next(x for x in build_sources(cfg, [st["ticker"]]) if x.provider == "sec") if cfg.enable_sec else None
        if src:
            try:
                pr = await sched.adapters["sec"].poll(src, {})
                print(f"{src.name}: OK {len(pr.articles)} filings")
            except Exception as e:  # noqa: BLE001
                bad += 1
                print(f"{src.name}: FAIL [{getattr(e, 'category', 'error')}] {e}")
    return 1 if bad else 0


async def check_finnhub(cfg: Config) -> int:
    """Live Finnhub diagnostics (run on your PC with your key; the key is never printed)."""
    from gainers.market import session_at
    from gainers.providers import ProviderError
    from text import fmt_bahrain, utcnow

    if not cfg.finnhub_api_key:
        print("Set FINNHUB_API_KEY in .env first.")
        return 2
    fetcher = HttpFetcher(cfg.user_agent, timeout=cfg.http_timeout, retries=1)
    db = Database(cfg.db_path)
    prov = build_provider(cfg, fetcher, store=db)
    print(f"Provider: {prov.info.name} | {prov.info.freshness} | API keys configured: {len(cfg.finnhub_api_keys)}")
    print(f"Market session now: {session_at(utcnow()).label} | budget {cfg.finnhub_calls_per_minute} calls/min")
    held = [r["ticker"] for r in db.risk_positions()][:3]
    bad = 0
    print("Endpoint availability on YOUR plan (403 = premium):")
    for ep, status in (await prov.probe("AAPL")).items():
        print(f"  {ep:18} {status}")
        bad += status != "ok" and ep != "/stock/candle"  # candles are premium on many plans: informative, not a failure
    for sym in (held or ["AAPL", "MSFT"]):
        try:
            q = await prov.quote(sym)
            if q is None:
                print(f"  quote {sym}: no data (unknown symbol or no recent trade)")
            else:
                print(f"  quote {sym}: price={q.price} trade_time={fmt_bahrain(q.ts)} age={int((utcnow() - q.ts).total_seconds())}s daily={q.daily_pct and round(q.daily_pct, 2)}%")
        except ProviderError as e:
            bad += 1
            print(f"  quote {sym}: FAIL [{e.category}] {e}")
    try:
        bogus = await prov.quote("ZZZZNOTREAL")
        print(f"  invalid-ticker handling: {'returns no data (OK)' if bogus is None else 'UNEXPECTED data'}")
    except ProviderError as e:
        print(f"  invalid-ticker handling: [{e.category}] {e}")
    s = prov.status()
    print(f"Calls: {s['calls']} ok: {s['ok']} errors: {s['errors'] or 'none'} last error: {s['last_error'] or 'none'}")
    return 1 if bad else 0


async def check_ai(cfg: Config, *, service: AIService | None = None, get=None) -> int:
    """Live AI diagnostics. Run it ON THE SERVER that hosts the bot (python bot.py --check-ai): it shows whether that machine
    can reach each provider's host and whether the chain answers quickly. Uses ONE small request; keys are never printed."""
    from ai.client import probe, urllib_get
    from ai.parsing import parse_advice
    from ai.prompts import advice_prompt

    a = cfg.ai
    if not a.provider_list():
        print("No AI provider key is set. Put GROQ_API_KEY (recommended), GEMINI_API_KEY and/or OPENROUTER_API_KEY in .env first.")
        return 2
    if not a.enabled:
        print("AI_ENABLED=false: the assistant is switched off in the bot (checking the providers anyway).")
    svc = service or AIService(a, Database(cfg.db_path))
    chain = svc.client
    print(f"Chain: {' -> '.join(c.name for c in chain.clients)} | per-provider timeout {a.provider_timeout:g}s, whole chain {a.timeout:g}s | "
          f"budget {a.daily_budget} requests/day (news stops at {a.daily_budget - a.advice_reserve}) | {a.per_minute}/min")
    bad = 0
    print("Reachability from THIS machine (GET <base>/models, no tokens used):")
    for cl in chain.clients:
        r = await probe(cl, get=get or urllib_get)
        bad += not r["ok"]
        print(f"  {cl.name}: {'OK  ' if r['ok'] else 'FAIL'} {r['detail']} ({r['ms']} ms) | {len(cl.keys)} key(s) | models: {', '.join(cl.models)}")
    system, user = advice_prompt({"ticker": "TEST", "company": "Test Company", "sector": "Technology", "strategy": "aggressive",
                                  "side": "stop_loss", "kind": "assessment", "assess_threshold": "-6%", "sell_threshold": "-8%",
                                  "return_pct": "-6.4"}, [])
    try:
        out = await chain.ask(system, user, parse=parse_advice, max_tokens=250, total_timeout=a.timeout)
        c, adv = out.completion, out.result
        print(f"Test request OK via {c.provider} {c.key_label} (model reported: {c.served_by or c.model}) in {out.elapsed:.1f}s"
              + (f" after falling through: {chain.scrub('; '.join(out.tried))}" if out.tried else "")
              + (" [needed the JSON retry]" if out.nudged else "") + f": {adv.action} / {adv.confidence} - {adv.reason}")
        if out.elapsed > 5:
            print("  Note: slower than the 5 s target - consider a faster model first in <PROVIDER>_MODELS.")
    except Exception as e:  # noqa: BLE001
        bad += 1
        print(f"Test request FAILED (the bot would send alerts/news without the AI part): {chain.scrub(str(e))}")
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stocktrak-login", action="store_true", help="log in to StockTrak by hand (saves session)")
    ap.add_argument("--inspect-stocktrak", action="store_true", help="show the table headers of your StockTrak pages")
    ap.add_argument("--sync-once", action="store_true", help="run one StockTrak import and print the result")
    ap.add_argument("--check-finnhub", "--check-gainers", dest="check_finnhub", action="store_true",
                    help="probe Finnhub endpoints/plan with your API key")
    ap.add_argument("--check-sources", action="store_true", help="test the general news feeds")
    ap.add_argument("--check-ai", action="store_true", help="test the AI provider chain: host reachability + one small request (run it on the server)")
    args = ap.parse_args()
    try:
        cfg = Config.load()
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    setup_logging(cfg)
    try:
        if args.stocktrak_login:
            asyncio.run(interactive_login(cfg))
            return 0
        if args.inspect_stocktrak:
            asyncio.run(inspect_pages(cfg))
            return 0
        if args.sync_once:
            return asyncio.run(sync_once(cfg))
        if args.check_finnhub:
            return asyncio.run(check_finnhub(cfg))
        if args.check_sources:
            return asyncio.run(check_sources(cfg))
        if args.check_ai:
            return asyncio.run(check_ai(cfg))
        asyncio.run(run_bot(cfg))
    except KeyboardInterrupt:
        log.info("Shutting down")
    return 0


if __name__ == "__main__":
    sys.exit(main())
