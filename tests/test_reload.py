"""/reload tests: a real Config, Database, Scheduler, SecurityService, risk and gainers monitors and AI service are built in a
temp folder; the `.env` there is edited and `reload_all` is run against them."""
import asyncio
import json
import logging
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import reloader
from config import Config, LiveConfig
from database import Database
from gainers.monitor import GainersMonitor
from news.fetch import HttpFetcher
from reloader import Prepared, ReloadError, reload_all
from risk.monitor import RiskMonitor
from scheduler import Scheduler
from security.service import SecurityService
from stocktrak.browser import build_adapter

TOKEN = "MTIzNDU2Nzg5MDEyMzQ1Njc4.GabcDE.abcdefghijklmnopqrstuvwxyz0123456789"
NEW_TOKEN = "NEWTOKEN.GzzzZZ.zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
FK1, FK2 = "FINNHUBKEYAAAAAAAAAA111111", "FINNHUBKEYBBBBBBBBBB222222"
GROQ, GEM = "gsk_SECRETGROQKEY_000000000000", "AIzaSECRETGEMINIKEY_0000000000"
OWNER, OTHER = 345678901234567890, 999999999999999999
GUILD = 123456789012345678


def base_env(d, **over):
    env = {"DISCORD_BOT_TOKEN": TOKEN, "DISCORD_GUILD_ID": str(GUILD), "DISCORD_CHANNEL_ID": "234567890123456789",
           "AUTHORIZED_USER_ID": str(OWNER), "DATABASE_PATH": f"{d}/bot.db", "NEWS_POLL_INTERVAL_SECONDS": "300",
           "PORTFOLIO_SYNC_INTERVAL_HOURS": "8", "HTTP_CONTACT": "ops@tradequest.test", "FINNHUB_API_KEY": FK1,
           "RISK_ENABLED": "true", "TAKE_PROFIT_CHANNEL_ID": "345678901234567891", "STOP_LOSS_CHANNEL_ID": "345678901234567892",
           "GAINERS_ENABLED": "true", "TOP_GAINERS_CHANNEL_ID": "345678901234567893",
           "GAINERS_UNIVERSE_FILE": f"{d}/universe.txt", "SECTOR_MAP_FILE": f"{d}/sector_map.json", "STOCKTRAK_CSV_DIR": f"{d}/import"}
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


class Rig:
    """The running bot as /reload sees it, built from a `.env` in a temp folder."""

    def __init__(self, **over):
        self.d = tempfile.mkdtemp()
        self.env_file = Path(self.d) / ".env"
        self.write(**over)
        self.patch = mock.patch.dict(os.environ)  # /reload edits os.environ: restore it after each test
        self.patch.start()
        self.finder = mock.patch.object(reloader, "find_env_file", lambda: self.env_file)  # never touch a real project .env
        self.finder.start()
        from dotenv import dotenv_values
        for k, v in dotenv_values(self.env_file).items():
            os.environ[k] = v or ""  # what load_dotenv did at startup
        self.cfg = Config.load(dict(os.environ), use_dotenv=False)
        self.db = Database(self.cfg.db_path)
        self.fetcher = HttpFetcher(self.cfg.user_agent, timeout=self.cfg.http_timeout, retries=self.cfg.http_retries)
        sched = Scheduler(self.cfg, self.db, build_adapter(self.cfg), self.fetcher, None)
        from gainers.providers import build_provider
        prov = build_provider(self.cfg, self.fetcher, store=self.db)
        self.s = SimpleNamespace(cfg=self.cfg, db=self.db, started_at=time.time(), sender=SimpleNamespace(cfg=self.cfg), fetcher=self.fetcher,
                                 scheduler=sched, security=SecurityService(self.cfg, self.db), ai=None, provider=prov,
                                 env_keys=reloader.env_file_keys(self.env_file))
        self.s.risk = RiskMonitor(self.cfg, self.db, prov, sched, None)
        self.s.gainers = GainersMonitor(self.cfg, self.db, prov, None)

    def write(self, **over):
        self.env_file.write_text("\n".join(f"{k}={v}" for k, v in base_env(self.d, **over).items()) + "\n", encoding="utf-8")

    def reload(self):
        return reload_all(self.s, env_file=self.env_file)

    def close(self):
        self.finder.stop()
        self.patch.stop()
        self.db.close()


class ReloadCase(unittest.IsolatedAsyncioTestCase):
    def rig(self, **over):
        r = Rig(**over)
        self.addCleanup(r.close)
        return r


class SuccessfulReload(ReloadCase):
    async def test_new_env_values_reach_every_object_that_kept_a_copy(self):
        r = self.rig()
        old = r.s.cfg
        r.write(NEWS_POLL_INTERVAL_SECONDS="120", PORTFOLIO_SYNC_INTERVAL_HOURS="1", HTTP_TIMEOUT_SECONDS="9",
                RELEVANCE_THRESHOLD="6", GAINERS_SPIKE_PCT="7", RISK_POLL_INTERVAL_SECONDS="45", FINNHUB_API_KEY=FK2)
        rep = await r.reload()
        self.assertTrue(rep.ok and rep.committed, rep.render())
        new = r.s.cfg
        self.assertIsNot(new, old)
        self.assertEqual((new.news_interval, new.sync_interval, new.relevance_threshold), (120, 3600, 6))
        for holder in (r.s.sender, r.s.scheduler, r.s.security, r.s.risk, r.s.gainers, r.s.scheduler.adapters["sec"]):
            self.assertIs(holder.cfg, new)
        self.assertIs(r.s.risk.r, new.risk)
        self.assertIs(r.s.gainers.g, new.gainers)
        self.assertEqual((r.s.gainers.g.spike_pct, r.s.risk.r.poll_interval), (new.gainers.spike_pct, 45))
        self.assertEqual(r.s.fetcher.timeout, 9)  # the shared HTTP client was updated in place
        self.assertEqual(os.environ["NEWS_POLL_INTERVAL_SECONDS"], "120")  # override: the changed value replaced the old one

    async def test_summary_names_changed_variables_but_never_values(self):
        r = self.rig()
        r.write(NEWS_POLL_INTERVAL_SECONDS="120", FINNHUB_API_KEY=FK2, GROQ_API_KEY=GROQ)
        rep = await r.reload()
        text = rep.render()
        self.assertIn("changed", text)
        for name in ("NEWS_POLL_INTERVAL_SECONDS", "FINNHUB_API_KEY", "GROQ_API_KEY"):
            self.assertIn(name, text)
        for secret in (FK1, FK2, GROQ, TOKEN):
            self.assertNotIn(secret, text)
        self.assertNotIn("=120", text)
        self.assertTrue(text.startswith("✅ Reload complete"))
        self.assertIn("Failures: none", text)

    async def test_deleting_a_variable_from_env_returns_it_to_its_default(self):
        r = self.rig(NEWS_POLL_INTERVAL_SECONDS="120")
        await r.reload()
        self.assertEqual(r.s.cfg.news_interval, 120)
        r.write(NEWS_POLL_INTERVAL_SECONDS=None)
        rep = await r.reload()
        self.assertTrue(rep.ok, rep.render())
        self.assertEqual(r.s.cfg.news_interval, 300)
        self.assertNotIn("NEWS_POLL_INTERVAL_SECONDS", os.environ)

    async def test_stocks_data_is_reloaded_and_caches_dropped(self):
        r = self.rig()
        from models import StockEntry
        from tests.helpers import NOW
        r.db.apply_import([StockEntry("MU", "Micron", 1, 1)], [StockEntry("KO", "Coca-Cola", None, None)], NOW)
        Path(r.d, "universe.txt").write_text("# my scan list\nAAPL\nMSFT, NVDA\nbad!!symbol\n")
        Path(r.d, "sector_map.json").write_text(json.dumps({"_comment": "x", "mu": "Technology", "KO": "Consumer Staples"}))
        Path(r.d, "sec_company_tickers.json").write_text(json.dumps(
            {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}, "1": {"cik_str": 789019, "ticker": "MSFT", "title": "MICROSOFT"}}))
        ciks = r.s.scheduler.adapters["sec"].ciks
        self.assertIsNone(ciks._map)
        r.s.risk._map_cache = (1.0, {"OLD": "Stale"})
        r.s.gainers._assets["OLD"] = None
        r.s.gainers._scan_pos = 99
        rep = await r.reload()
        self.assertTrue(rep.ok, rep.render())
        stocks = [s for s in rep.steps if s.name == "Stocks"][0].summary
        self.assertIn("2 tracked (1 held)", stocks)
        self.assertIn("universe 3 symbols", stocks)
        self.assertIn("SEC map 2", stocks)
        self.assertIn("sector map 2 entries", stocks)
        self.assertEqual(set(ciks._map), {"AAPL", "MSFT"})
        self.assertIsNone(r.s.risk._map_cache)
        self.assertEqual((r.s.gainers._assets, r.s.gainers._scan_pos), ({}, 0))

    async def test_ai_chain_and_everything_that_holds_it_are_rebuilt(self):
        r = self.rig()
        self.assertIsNone(r.s.ai)
        r.write(GROQ_API_KEY=GROQ, GEMINI_API_KEY=GEM)
        rep = await r.reload()
        self.assertTrue(rep.ok, rep.render())
        ai = r.s.ai
        self.assertEqual([c.name for c in ai.client.clients], ["groq", "gemini"])
        self.assertEqual((r.s.scheduler.enrich, r.s.risk.advisor), (ai.enrich_article, ai))
        line = [s.summary for s in rep.steps if s.name == "AI"][0]
        self.assertIn("primary groq + 1 fallback", line)
        self.assertNotIn(GROQ, rep.render())
        again = await r.reload()  # nothing changed: the same service (and its counters / cooldowns) stays
        self.assertIs(r.s.ai, ai)
        self.assertIn("unchanged", [s.summary for s in again.steps if s.name == "AI"][0])
        r.write(AI_ENABLED="false", GROQ_API_KEY=GROQ, GEMINI_API_KEY=GEM)
        await r.reload()
        self.assertEqual((r.s.ai, r.s.scheduler.enrich, r.s.risk.advisor), (None, None, None))

    async def test_market_data_client_is_rebuilt_only_when_its_settings_changed(self):
        r = self.rig()
        first = r.s.provider
        same = await r.reload()
        self.assertIs(r.s.provider, first)  # quote cache and rate budget kept
        self.assertIn("unchanged", [s.summary for s in same.steps if s.name == "Market data"][0])
        r.write(FINNHUB_API_KEY=FK1, FINNHUB_API_KEYS=FK2)
        rep = await r.reload()
        self.assertTrue(rep.ok, rep.render())
        self.assertIsNot(r.s.provider, first)
        self.assertIs(r.s.risk.provider, r.s.provider)
        self.assertIs(r.s.gainers.provider, r.s.provider)
        self.assertEqual(len(r.s.provider.keys), 2)
        self.assertNotIn(FK2, rep.render())

    async def test_redaction_masks_new_keys_from_the_moment_they_load(self):
        from bot import RedactFilter
        r = self.rig()
        flt = RedactFilter(*r.s.cfg.secrets())
        handler = logging.StreamHandler()
        handler.addFilter(flt)
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)
        r.write(GROQ_API_KEY=GROQ)
        await r.reload()
        rec = logging.LogRecord("x", logging.INFO, "", 0, f"oops {GROQ} and {TOKEN}", (), None)
        flt.filter(rec)
        self.assertNotIn(GROQ, rec.getMessage())
        self.assertNotIn(TOKEN, rec.getMessage())

    async def test_settings_that_cannot_change_at_runtime_keep_their_value_and_are_reported(self):
        r = self.rig()
        r.write(DISCORD_BOT_TOKEN=NEW_TOKEN, DATABASE_PATH=f"{r.d}/other.db", DISCORD_GUILD_ID="123456789012345999",
                GAINERS_ENABLED="false", NEWS_POLL_INTERVAL_SECONDS="90")
        rep = await r.reload()
        self.assertTrue(rep.ok, rep.render())
        cfg = r.s.cfg
        self.assertEqual((cfg.token, cfg.db_path, cfg.guild_id, cfg.gainers.enabled), (TOKEN, f"{r.d}/bot.db", GUILD, True))
        self.assertEqual(cfg.news_interval, 90)  # the rest of the new file did apply
        for name in ("DISCORD_BOT_TOKEN", "DATABASE_PATH", "DISCORD_GUILD_ID", "GAINERS_ENABLED"):
            self.assertIn(name, " ".join(rep.restart_needed))
        text = rep.render()
        self.assertIn("Needs a restart", text)
        self.assertNotIn(NEW_TOKEN, text)
        self.assertNotIn(TOKEN, text)

    async def test_changed_intervals_are_rescheduled_not_duplicated(self):
        r = self.rig()
        r.write(NEWS_POLL_INTERVAL_SECONDS="120", PORTFOLIO_SYNC_INTERVAL_HOURS="1", GAINERS_POLL_INTERVAL_SECONDS="20")
        rep = await r.reload()
        line = [s.summary for s in rep.steps if s.name == "Scheduler"][0]
        self.assertIn("3 job(s) rescheduled", line)
        self.assertIn("sync 8h->1h", line)
        self.assertIn("news 5m->2m", line)
        self.assertIn("gainers poll 30s->20s", line)
        same = await r.reload()
        self.assertIn("no interval changed", [s.summary for s in same.steps if s.name == "Scheduler"][0])

    async def test_a_sleeping_scheduler_loop_picks_up_the_new_interval_at_once(self):
        r = self.rig()
        sched, runs, interval = r.s.scheduler, [], [3600.0]

        async def job():
            runs.append(time.monotonic())

        task = asyncio.get_running_loop().create_task(sched._loop("test", lambda: interval[0], job))
        self.addCleanup(task.cancel)
        await asyncio.sleep(0.1)
        self.assertEqual(len(runs), 1)  # ran once, now asleep for an hour
        interval[0] = 0.05
        self.assertEqual(sched.reschedule(), 1)
        await asyncio.sleep(0.4)
        self.assertGreaterEqual(len(runs), 2)  # woke up and used the new interval: the SAME task, no second job
        self.assertEqual(len([t for t in asyncio.all_tasks() if t.get_name().startswith("sync")]), 0)


    async def test_a_sleeping_gainers_or_risk_poll_loop_picks_up_the_new_interval_at_once(self):
        r = self.rig()
        for mon, attr, loop in ((r.s.gainers, "g", "_loop"), (r.s.risk, "r", "_poll_loop")):
            runs = []

            async def cycle(runs=runs):
                runs.append(time.monotonic())

            async def nothing():
                return None

            mon.run_cycle, mon.deliver = cycle, nothing
            setattr(mon, attr, SimpleNamespace(poll_interval=3600.0))
            task = asyncio.get_running_loop().create_task(getattr(mon, loop)())
            self.addCleanup(task.cancel)
            await asyncio.sleep(0.1)
            self.assertEqual(len(runs), 1, attr)  # ran once, now asleep for an hour
            setattr(mon, attr, SimpleNamespace(poll_interval=0.05))  # what the reload's config swap does
            mon.reschedule()
            await asyncio.sleep(0.4)
            self.assertGreaterEqual(len(runs), 2, attr)  # the SAME task woke and used the new interval
            task.cancel()

    async def test_a_failure_backoff_is_not_cut_short_by_a_reload(self):
        r = self.rig()
        mon = r.s.gainers
        mon.g = SimpleNamespace(poll_interval=0.05)
        task = asyncio.get_running_loop().create_task(mon._nap(3600.0, normal=False))
        self.addCleanup(task.cancel)
        await asyncio.sleep(0.05)
        mon.reschedule()
        await asyncio.sleep(0.2)
        self.assertFalse(task.done())  # still backing off (e.g. after a 429), the reload did not end it

    async def test_reload_wakes_the_poll_loop_only_when_its_interval_changed(self):
        r = self.rig()
        with mock.patch.object(r.s.gainers, "reschedule") as g, mock.patch.object(r.s.risk, "reschedule") as k:
            await r.reload()
            g.assert_not_called()
            r.write(GAINERS_POLL_INTERVAL_SECONDS="20")
            await r.reload()
            g.assert_called_once()
            k.assert_not_called()


class FailedReloadKeepsOldState(ReloadCase):
    def snapshot(self, r):
        s = r.s
        return {"cfg": s.cfg, "holders": [x.cfg for x in (s.sender, s.scheduler, s.security, s.risk, s.gainers)], "ai": s.ai,
                "provider": s.provider, "env": dict(os.environ), "keys": set(s.env_keys), "adapter": s.scheduler.adapter,
                "enrich": s.scheduler.enrich, "fetcher": (s.fetcher.timeout, s.fetcher.user_agent)}

    def assertUntouched(self, r, before):
        self.assertEqual(self.snapshot(r), before)
        self.assertIs(r.s.cfg, before["cfg"])

    async def test_invalid_env_changes_nothing_and_says_so(self):
        r = self.rig()
        before = self.snapshot(r)
        r.write(NEWS_POLL_INTERVAL_SECONDS="not-a-number", GROQ_API_KEY=GROQ)
        with self.assertLogs("reload", "ERROR"):
            rep = await r.reload()
        self.assertFalse(rep.ok or rep.committed)
        self.assertUntouched(r, before)
        text = rep.render()
        self.assertIn("nothing was changed", text)
        self.assertIn("NEWS_POLL_INTERVAL_SECONDS", text)
        self.assertEqual([s.ok for s in rep.steps], [False] + [False] * 7)  # every later step is reported as skipped
        self.assertNotIn(GROQ, text)
        self.assertIsNone(r.s.ai)

    async def test_a_good_env_is_not_applied_when_a_later_step_fails(self):
        r = self.rig()
        before = self.snapshot(r)
        r.write(NEWS_POLL_INTERVAL_SECONDS="90", GROQ_API_KEY=GROQ)  # perfectly valid ...
        Path(r.d, "sec_company_tickers.json").write_text("{this is not json")  # ... but the stocks data is damaged
        with self.assertLogs("reload", "ERROR"):
            rep = await r.reload()
        self.assertFalse(rep.ok)
        self.assertTrue([s for s in rep.steps if s.name == ".env"][0].ok)
        self.assertIn("Stocks", rep.failures[0].name)
        self.assertUntouched(r, before)  # not half-reloaded: neither the interval nor the AI key took effect
        self.assertEqual(r.s.cfg.news_interval, 300)
        self.assertIsNone(r.s.ai)

    async def test_damaged_sector_map_and_bad_sector_settings_are_failures_not_silently_ignored(self):
        r = self.rig()
        before = self.snapshot(r)
        Path(r.d, "sector_map.json").write_text("[1, 2")
        rep = await r.reload()
        self.assertEqual([s.name for s in rep.failures], ["Stocks"])
        self.assertIn("not valid JSON", rep.failures[0].summary)
        Path(r.d, "sector_map.json").write_text('{"MU": "Technology"}')
        r.write(RISK_AGGRESSIVE_SECTORS="Technology,Utilities", RISK_CONSERVATIVE_SECTORS="Utilities")
        rep = await r.reload()
        self.assertFalse(rep.ok)  # a sector in both lists is rejected (by the .env or the risk-rules step), nothing applied
        self.assertIn("Utilities", rep.render())
        self.assertUntouched(r, before)

    async def test_failure_while_committing_rolls_everything_back(self):
        r = self.rig()
        before = self.snapshot(r)
        r.write(NEWS_POLL_INTERVAL_SECONDS="90", GROQ_API_KEY=GROQ, FINNHUB_API_KEY=FK2)

        async def boom(ctx):
            def apply(sw):
                raise RuntimeError(f"disk full while saving {GROQ}")
            return Prepared("will fail on commit", apply)

        with mock.patch.object(reloader, "STEPS", [*reloader.STEPS, ("Boom", boom)]), self.assertLogs("reload", "ERROR") as logs:
            rep = await r.reload()
        self.assertFalse(rep.ok or rep.committed)
        self.assertUntouched(r, before)  # config, AI, provider, os.environ, log filters ... all restored
        self.assertIn("rolled back", rep.render())
        self.assertNotIn(GROQ, rep.render() + "\n".join(logs.output))  # even the error text is scrubbed

    async def test_unexpected_crash_in_a_step_is_contained(self):
        r = self.rig()
        before = self.snapshot(r)

        async def crash(ctx):
            raise KeyError("surprise")

        with mock.patch.object(reloader, "STEPS", [*reloader.STEPS, ("Crashy", crash)]), self.assertLogs("reload", "ERROR"):
            rep = await r.reload()
        self.assertFalse(rep.ok)
        self.assertIn("unexpected KeyError", rep.render())
        self.assertUntouched(r, before)

    async def test_a_second_reload_while_one_is_running_is_refused(self):
        r = self.rig()
        r.s.reload_lock = asyncio.Lock()
        await r.s.reload_lock.acquire()
        rep = await r.reload()
        self.assertTrue(rep.busy)
        self.assertIn("already running", rep.render())
        r.s.reload_lock.release()
        self.assertTrue((await r.reload()).ok)

    async def test_a_deleted_or_empty_env_is_refused_instead_of_wiping_the_configuration(self):
        r = self.rig()
        before = self.snapshot(r)
        r.env_file.write_text("")
        with self.assertLogs("reload", "ERROR"):
            rep = await r.reload()
        self.assertFalse(rep.ok)
        self.assertIn("missing or empty", rep.render())
        self.assertUntouched(r, before)
        r.env_file.unlink()
        with self.assertLogs("reload", "ERROR"):
            self.assertFalse((await r.reload()).ok)
        self.assertUntouched(r, before)

    async def test_without_any_env_file_the_process_environment_is_revalidated(self):
        r = self.rig()
        r.s.env_keys = set()  # started from real environment variables only (e.g. set in a hosting panel)
        r.env_file.unlink()
        rep = await r.reload()
        self.assertTrue(rep.ok, rep.render())
        self.assertIn("no .env file", rep.render())
        self.assertEqual(r.s.cfg.news_interval, 300)


class Permissions(ReloadCase):
    """The /reload handler itself: owner/admin only (discord_app.auth.authorize), ephemeral replies."""

    def setUp(self):
        try:
            import discord  # noqa: F401
        except ImportError:
            self.skipTest("discord.py not installed")

    def command(self, r):
        import discord
        from discord import app_commands
        from discord_app.reload_commands import register
        client = discord.Client(intents=discord.Intents.none())
        tree = app_commands.CommandTree(client)
        register(tree, r.s)
        return tree.get_command("reload", guild=discord.Object(id=GUILD))

    @staticmethod
    def interaction(user_id, guild_id=GUILD, owner_id=OWNER):
        send, defer, follow = mock.AsyncMock(), mock.AsyncMock(), mock.AsyncMock()
        return SimpleNamespace(user=SimpleNamespace(id=user_id), guild_id=guild_id, guild=SimpleNamespace(owner_id=owner_id),
                               response=SimpleNamespace(send_message=send, defer=defer), followup=SimpleNamespace(send=follow))

    async def test_only_the_authorized_user_can_reload(self):
        r = self.rig()
        cmd = self.command(r)
        with mock.patch("discord_app.reload_commands.reload_all", mock.AsyncMock()) as run:
            for bad in (self.interaction(OTHER), self.interaction(OWNER, guild_id=555), self.interaction(OWNER, guild_id=None)):
                await cmd.callback(bad)
                bad.response.send_message.assert_awaited_once()
                args, kwargs = bad.response.send_message.await_args
                self.assertIn("not authorized", args[0])
                self.assertTrue(kwargs["ephemeral"])
                bad.response.defer.assert_not_awaited()
            run.assert_not_awaited()  # a denied user never triggers a reload

    async def test_authorized_user_gets_an_ephemeral_summary(self):
        r = self.rig()
        cmd = self.command(r)
        inter = self.interaction(OWNER)
        await cmd.callback(inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True)
        args, kwargs = inter.followup.send.await_args
        self.assertTrue(kwargs["ephemeral"])
        self.assertIn("Reload complete", args[0])
        for secret in (TOKEN, FK1):
            self.assertNotIn(secret, args[0])

    async def test_commands_registered_before_a_reload_use_the_reloaded_permissions(self):
        r = self.rig()
        cmd = self.command(r)  # registered with the startup configuration
        r.write(AUTHORIZED_USER_ID=str(OTHER))
        await r.reload()
        old_owner, new_owner = self.interaction(OWNER), self.interaction(OTHER, owner_id=OTHER)
        with mock.patch("discord_app.reload_commands.reload_all", mock.AsyncMock(return_value=SimpleNamespace(render=lambda: "ok"))):
            await cmd.callback(old_owner)
            await cmd.callback(new_owner)
        self.assertIn("not authorized", old_owner.response.send_message.await_args[0][0])
        new_owner.response.defer.assert_awaited_once()

    async def test_help_lists_reload_and_who_can_use_it(self):
        from discord_app.commands import HELP
        line = [l for l in HELP.splitlines() if "/reload" in l]
        self.assertEqual(len(line), 1)
        for word in (".env", "stocks", "scheduler", "AI", "restart"):
            self.assertIn(word, line[0])
        self.assertLess(HELP.index("**Authorized user only**"), HELP.index("/reload"))  # listed under the restricted commands


class LiveConfigView(unittest.TestCase):
    def test_follows_the_current_config_and_is_read_only(self):
        a, b = SimpleNamespace(x=1), SimpleNamespace(x=2)
        services = SimpleNamespace(cfg=a)
        live = LiveConfig(services)
        self.assertEqual(live.x, 1)
        services.cfg = b
        self.assertEqual(live.x, 2)
        with self.assertRaises(AttributeError):
            live.x = 3


if __name__ == "__main__":
    unittest.main()
