import asyncio
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from config import Config, ConfigError, RiskConfig
from database import Database, EmptyImportError
from gainers.providers import ProviderError, ProviderInfo
from models import StockEntry
from risk.monitor import RiskMonitor
from risk.rules import (AGGRESSIVE, CONSERVATIVE, RULES, SECTOR_STRATEGY, configure, decide, levels, normalize_sector,
                        risk_title, state_name, unrealized_return)
from scheduler import Scheduler
from stocktrak.base import AdapterError, ImportResult
from tests.helpers import tmpdb
from tests.test_core import GOOD
from tests.test_delivery_scheduler import FakeAdapter
from tests.test_gainers import Clock, FakeProvider, nosleep
from tests.test_resilience import FULL, SeqFetcher, sched

T0 = datetime(2026, 10, 20, 14, 0, tzinfo=timezone.utc)  # Tuesday 10:00 New York: regular session
TP, SL = 1565038172331708477, 1565038465429545031
D = Decimal


def rcfg(**kw):
    base = dict(enabled=True, take_profit_channel_id=TP, stop_loss_channel_id=SL, max_attempts=3)
    return replace(Config.load(GOOD, use_dotenv=False), risk=RiskConfig(**{**base, **kw}))


class RH:
    def __init__(self, db=None, start=T0, send=None, **kw):
        self.clock = Clock(start)
        self.t0 = start
        self.prov = FakeProvider(self.clock)
        self.db = db or tmpdb()[0]
        self.cfg = rcfg(**kw)
        self.sent = []

        async def default_send(a):
            self.sent.append(a)
            return f"m-{a['id']}"

        self.sched = Scheduler(self.cfg, self.db, FakeAdapter(), None, None)
        self.mon = RiskMonitor(self.cfg, self.db, self.prov, self.sched, send or default_send, clock=self.clock, sleep=nosleep)

    async def load(self, *entries):
        self.sched.adapter = FakeAdapter(ImportResult(list(entries), [], "test"))
        return await self.mon.sync()

    async def tick(self, price, off=0, sym="MU"):
        self.clock.t = self.t0 + timedelta(seconds=off)
        if price is not None:
            self.prov.prices[sym] = D(price)
        return await self.mon.run_cycle()

    def alerts(self):
        return list(reversed(self.db.risk_recent_alerts(50)))


def MU(**kw):
    return StockEntry("MU", "Micron Technology", 10.0, 100.0, **{"sector": "Technology", **kw})


def LLY(**kw):
    return StockEntry("LLY", "Eli Lilly", 5.0, 100.0, **{"sector": "Health Care", **kw})


class Rules(unittest.TestCase):
    def test_return_formula_is_vs_cost_basis(self):
        self.assertEqual(unrealized_return(D("111.24"), D("100")), D("11.24"))
        self.assertEqual(unrealized_return(D("94.8"), D("100")), D("-5.2"))
        self.assertEqual(unrealized_return(D("0.21"), D("0.20")), D("5"))

    def test_thresholds_configured_from_reference_image(self):
        a, c = RULES[AGGRESSIVE], RULES[CONSERVATIVE]
        self.assertEqual((a.take_assess, a.take_sell, a.stop_assess, a.stop_sell), (D(8), D(11), D(-6), D(-8)))
        self.assertEqual((c.take_assess, c.take_sell, c.stop_assess, c.stop_sell), (D(4), D(7), D(-2), D(-5)))

    def test_every_boundary_both_strategies(self):
        cases = {AGGRESSIVE: [("7.99", "normal"), ("8", "take_profit_assess"), ("10.99", "take_profit_assess"),
                              ("11", "take_profit_sell"), ("25", "take_profit_sell"), ("0", "normal"), ("-5.99", "normal"),
                              ("-6", "stop_loss_assess"), ("-7.99", "stop_loss_assess"), ("-8", "stop_loss_sell"),
                              ("-30", "stop_loss_sell")],
                 CONSERVATIVE: [("3.99", "normal"), ("4", "take_profit_assess"), ("6.99", "take_profit_assess"),
                                ("7", "take_profit_sell"), ("-1.99", "normal"), ("-2", "stop_loss_assess"),
                                ("-4.99", "stop_loss_assess"), ("-5", "stop_loss_sell"), ("-6", "stop_loss_sell")]}
        for strat, rows in cases.items():
            for ret, expect in rows:
                self.assertEqual(state_name(*levels(D(ret), RULES[strat])), expect, f"{strat} {ret}")

    def test_direct_jump_skips_assessment(self):
        for strat, ret, side in ((AGGRESSIVE, "12", "take_profit"), (AGGRESSIVE, "-9", "stop_loss"),
                                 (CONSERVATIVE, "8", "take_profit"), (CONSERVATIVE, "-6", "stop_loss")):
            d = decide(RULES[strat], D(ret), 0, 0, T0, None, D("0.5"))
            self.assertEqual((d.alert["kind"], d.alert["side"], d.alert["level"]), ("threshold", side, 2))

    def test_assessment_then_threshold_and_no_repeat(self):
        r = RULES[AGGRESSIVE]
        d = decide(r, D("9"), 0, 0, T0, None, D("0.5"))
        self.assertEqual(d.alert["kind"], "assessment")
        self.assertIsNone(decide(r, D("10"), d.take_level, d.stop_level, T0, T0, D("0.5")).alert)
        d2 = decide(r, D("11"), d.take_level, d.stop_level, T0, T0, D("0.5"))
        self.assertEqual((d2.alert["kind"], d2.take_level), ("threshold", 2))
        self.assertIsNone(decide(r, D("15"), 2, 0, T0, T0, D("0.5")).alert)

    def test_sector_normalisation(self):
        for raw, sec, strat in (("Information Technology", "Technology", AGGRESSIVE), ("tech", "Technology", AGGRESSIVE),
                                ("Financial Services", "Financials", AGGRESSIVE), ("Health Care", "Healthcare", CONSERVATIVE),
                                ("Consumer Cyclical", "Consumer Discretionary", CONSERVATIVE),
                                ("Utilities", "Utilities", CONSERVATIVE), ("utility", "Utilities", CONSERVATIVE),
                                ("Energy", "Energy", AGGRESSIVE), ("Industrials", "Industrials", AGGRESSIVE)):
            r = normalize_sector(raw)
            self.assertEqual((r.sector, r.strategy), (sec, strat), raw)
        # not in the configured lists (Consumer Staples left the conservative list in the current spec): review, never guess
        for raw in ("Consumer Staples", "CONSUMER-DEFENSIVE", "Real Estate", "Communication Services", "Materials", "Crypto", "", None):
            r = normalize_sector(raw)
            self.assertEqual((r.sector, r.strategy), (None, None), raw)
        self.assertIn("review needed", normalize_sector("Consumer Staples").reason)

    def test_sector_lists_and_stop_sell_are_configurable(self):
        try:
            configure(("Technology",), ("Healthcare", "Consumer Staples"), D(-6))  # restore staples; literal "-6% or worse"
            self.assertEqual(normalize_sector("Consumer Defensive").strategy, CONSERVATIVE)
            self.assertIsNone(normalize_sector("Utilities").strategy)
            self.assertIsNone(normalize_sector("Financials").strategy)
            self.assertEqual(state_name(*levels(D("-6"), RULES[AGGRESSIVE])), "stop_loss_sell")
            with self.assertRaises(ValueError):
                configure(("Technology",), ("Technology",))  # a sector cannot be in both lists
            with self.assertRaises(ValueError):
                configure(("Space Mining",), ())
        finally:
            configure()
        self.assertEqual(RULES[AGGRESSIVE].stop_sell, D(-8))
        self.assertEqual(sorted(k for k, v in SECTOR_STRATEGY.items() if v == CONSERVATIVE), ["Consumer Discretionary", "Healthcare", "Utilities"])

    def test_titles_label_assessments(self):
        base = {"ticker": "MU", "side": "take_profit", "level": 1}
        self.assertEqual(risk_title({**base, "kind": "assessment"}), "ASSESSMENT — TAKE-PROFIT RANGE ENTERED — MU")
        self.assertEqual(risk_title({**base, "kind": "threshold", "level": 2}), "TAKE-PROFIT THRESHOLD REACHED — MU")
        self.assertEqual(risk_title({**base, "side": "stop_loss", "kind": "threshold", "level": 2}), "STOP-LOSS THRESHOLD REACHED — MU")
        self.assertTrue(risk_title({**base, "kind": "reminder"}).startswith("REMINDER"))


class Monitoring(unittest.IsolatedAsyncioTestCase):
    async def test_boundaries_end_to_end_and_routing(self):
        table = [(MU, AGGRESSIVE, [("107.99", None), ("108", ("assessment", "take_profit")), ("111", ("threshold", "take_profit")),
                                   ("94.01", None), ("94", ("assessment", "stop_loss")), ("92", ("threshold", "stop_loss"))]),
                 (LLY, CONSERVATIVE, [("103.99", None), ("104", ("assessment", "take_profit")), ("107", ("threshold", "take_profit")),
                                      ("98.01", None), ("98", ("assessment", "stop_loss")), ("95", ("threshold", "stop_loss"))])]
        for make, strat, rows in table:
            for price, expect in rows:
                h = RH()
                await h.load(make())
                await h.tick(price, sym=make().ticker)
                al = h.alerts()
                if expect is None:
                    self.assertEqual(al, [], f"{strat} {price}")
                    continue
                (a,) = al
                self.assertEqual((a["kind"], a["side"], a["strategy"]), (*expect, strat), f"{strat} {price}")
                self.assertEqual(a["channel_id"], str(TP if a["side"] == "take_profit" else SL))  # routing

    async def test_jump_directly_to_threshold_single_alert(self):
        h = RH()
        await h.load(MU())
        await h.tick("100")
        await h.tick("112", off=60)
        (a,) = h.alerts()
        self.assertEqual((a["kind"], a["level"], a["channel_id"]), ("threshold", 2, str(TP)))
        self.assertEqual((a["assess_threshold"], a["sell_threshold"]), ("+8%", "+11%"))
        self.assertEqual(a["avg_cost"], "100.0")

    async def test_no_repeat_while_state_persists_then_escalation(self):
        h = RH()
        await h.load(MU())
        for i, p in enumerate(["108", "108.5", "109", "110.9", "108", "109.5"]):
            await h.tick(p, off=i * 60)
        self.assertEqual(len(h.alerts()), 1)
        await h.tick("111.5", off=600)
        self.assertEqual([a["kind"] for a in h.alerts()], ["assessment", "threshold"])
        for i in range(5):
            await h.tick("120", off=700 + i * 60)
        self.assertEqual(len(h.alerts()), 2)

    async def test_hysteresis_prevents_flicker_but_allows_realert_after_recovery(self):
        h = RH(rearm_buffer=D("0.5"))
        await h.load(MU())
        await h.tick("108")
        for i, p in enumerate(["107.8", "108.2", "107.6", "108"]):  # hovering within 0.5 points of the boundary
            await h.tick(p, off=60 * (i + 1))
        self.assertEqual(len(h.alerts()), 1)
        await h.tick("106", off=400)  # genuinely recovered
        await h.tick("108.5", off=460)  # re-enters the assessment range
        self.assertEqual(len(h.alerts()), 2)

    async def test_reminder_interval(self):
        h = RH(reminder_seconds=600)
        await h.load(MU())
        await h.tick("109")
        await h.tick("109", off=300)
        self.assertEqual(len(h.alerts()), 1)
        await h.tick("109", off=700)
        self.assertEqual([a["kind"] for a in h.alerts()], ["assessment", "reminder"])

    async def test_dedup_survives_restart_and_pending_alert_is_delivered(self):
        db, path = tmpdb()
        h = RH(db=db)
        await h.load(MU())
        await h.tick("112")
        h.db.close()
        h2 = RH(db=Database(path))
        for off in (60, 120):
            await h2.tick("113", off=off)
        self.assertEqual(len(h2.alerts()), 1)  # no duplicate after restart
        d = await h2.mon.deliver()
        self.assertEqual((d["sent"], h2.alerts()[0]["status"], h2.alerts()[0]["message_id"]), (1, "sent", "m-1"))

    async def test_stale_missing_and_invalid_data_never_alert(self):
        h = RH()
        await h.load(MU(), StockEntry("NOCOST", "No Cost Inc", 1.0, None, sector="Technology"),
                     StockEntry("ZERO", "Zero Cost", 1.0, 0.0, sector="Technology"))
        h.prov.prices.update({"MU": D("150"), "NOCOST": D("50"), "ZERO": D("5")})
        h.prov.ts["MU"] = T0 - timedelta(seconds=900)  # stale quote
        r = await h.tick(None)
        self.assertEqual((h.alerts(), r.stale, r.missing), ([], 1, 2))
        st = h.db.risk_state("default:MU")
        self.assertEqual(st["status"], "stale")
        self.assertIn("old", st["detail"])
        self.assertEqual(h.db.risk_state("default:NOCOST")["status"], "missing_cost")
        h.prov.ts["MU"] = T0 + timedelta(minutes=5)  # future timestamp
        await h.tick(None, off=1)
        self.assertEqual((h.alerts(), h.db.risk_state("default:MU")["status"]), ([], "no_price"))
        del h.prov.prices["MU"]
        await h.tick(None, off=2)
        self.assertEqual(h.db.risk_state("default:MU")["status"], "no_price")

    async def test_outage_is_not_a_recovery(self):
        h = RH()
        await h.load(MU())
        await h.tick("109")
        self.assertEqual(len(h.alerts()), 1)
        h.prov.error = ProviderError("down", "timeout")
        for off in (60, 120, 180):
            r = await h.tick(None, off=off)
            self.assertEqual(r.error_category, "timeout")
        self.assertEqual(h.db.risk_state("default:MU")["take_level"], 1)  # level untouched by the outage
        h.prov.error = None
        await h.tick("109", off=240)
        self.assertEqual(len(h.alerts()), 1)  # no fake "re-entry" alert
        self.assertEqual(h.db.get_setting("risk.failures"), "0")

    async def test_unclassified_holdings_are_reported_not_guessed(self):
        h = RH()
        await h.load(MU(sector=None), StockEntry("UTL", "Some Landlord", 1.0, 100.0, sector="Real Estate"),
                     StockEntry("ZZZ", "Mystery", 1.0, 100.0))
        h.prov.prices.update({"MU": D("130"), "UTL": D("130"), "ZZZ": D("130")})
        r = await h.tick(None)
        self.assertEqual((r.unclassified, h.alerts()), (3, []))
        st = h.db.risk_state("default:UTL")
        self.assertEqual(st["status"], "unclassified")
        self.assertIn("outside the configured", st["detail"])
        self.assertEqual(h.mon.classify(h.db.risk_positions()[0], {}, {})["strategy"], None)

    async def test_manual_override_and_sector_map_file(self):
        import json, os, tempfile
        h = RH()
        await h.load(MU(sector=None))
        await h.tick("112")
        self.assertEqual(h.alerts(), [])
        h.db.risk_set_override("MU", AGGRESSIVE, None, "345678901234567890", T0)
        await h.tick("112", off=60)
        (a,) = h.alerts()
        self.assertEqual((a["strategy"], a["sector"]), (AGGRESSIVE, "Manual (aggressive)"))
        # StockTrak-exported sector is used when there is no override; the map file is the last resort
        h2 = RH()
        path = os.path.join(tempfile.mkdtemp(), "m.json")
        with open(path, "w") as fh:
            json.dump({"MU": "Information Technology"}, fh)
        h2.mon.r = replace(h2.mon.r, sector_map_file=path)
        await h2.load(MU(sector=None))
        self.assertEqual(h2.mon.classify(h2.db.risk_positions()[0], {}, h2.mon.sector_map())["source"], "sector map file")
        self.assertEqual(h2.mon.classify(h2.db.risk_positions()[0], {"MU": {"strategy": CONSERVATIVE, "sector": None}}, {})["source"], "manual override")

    async def test_reclassification_applies_new_rules(self):
        h = RH()
        await h.load(MU())
        await h.tick("105")  # aggressive: normal
        self.assertEqual(h.alerts(), [])
        h.db.risk_set_override("MU", CONSERVATIVE, "Healthcare", "x", T0)
        await h.tick("105", off=60)  # conservative: +5% is in its assessment range (4..7)
        self.assertEqual([a["strategy"] for a in h.alerts()], [CONSERVATIVE])

    async def test_portfolio_changes_and_duplicate_positions(self):
        h = RH()
        await h.load(MU(), LLY())
        self.assertEqual({p["position_key"] for p in h.db.risk_positions()}, {"default:MU", "default:LLY"})
        await h.tick("109")
        self.assertEqual(h.db.risk_state("default:MU")["take_level"], 1)
        # MU is sold; a zero-quantity row is ignored
        await h.load(LLY(), StockEntry("GONE", "Gone", 0.0, 10.0, sector="Energy"))
        self.assertEqual([p["ticker"] for p in h.db.risk_positions()], ["LLY"])
        st = h.db.risk_state("default:MU")
        self.assertEqual((st["status"], st["take_level"]), ("closed", 0))
        self.assertEqual(len(h.db.risk_positions(active_only=False)), 2)  # history kept
        await h.load(MU(), LLY())  # bought again: evaluated afresh, alerts again
        await h.tick("109", off=60)
        self.assertEqual(len(h.alerts()), 2)
        snaps = h.db._all("SELECT COUNT(*) n FROM risk_snapshots")[0]["n"]
        self.assertEqual(snaps, 5)  # portfolio snapshot per import

    async def test_failed_or_suspicious_stocktrak_import_keeps_positions(self):
        h = RH()
        await h.load(MU())
        h.sched.adapter = FakeAdapter(error=AdapterError("StockTrak session expired"))
        out = await h.mon.sync()
        self.assertFalse(out.ok)
        self.assertEqual([p["ticker"] for p in h.db.risk_positions()], ["MU"])
        h.sched.adapter = FakeAdapter(ImportResult([], [], "browser"))  # suspicious empty scrape
        self.assertFalse((await h.mon.sync()).ok)
        self.assertEqual([p["ticker"] for p in h.db.risk_positions()], ["MU"])
        await h.tick("109")  # monitoring continues on the last good positions
        self.assertEqual(len(h.alerts()), 1)
        self.assertIn("Import returned no stocks", h.db.get_setting("risk.last_sync_error"))

    async def test_discrepancy_with_stocktrak_reported_return(self):
        h = RH()
        await h.load(MU(market_price=110.0, reported_return_pct=5.0))  # StockTrak says 5% but cost basis implies 10%
        pos = h.db.risk_positions()[0]
        self.assertIn("StockTrak reports +5.00%", h.mon.import_discrepancy(pos))
        await h.tick("112")
        self.assertIn("StockTrak reports", h.alerts()[0]["note"])
        h2 = RH()
        await h2.load(MU(market_price=110.0, reported_return_pct=10.0))
        self.assertIsNone(h2.mon.import_discrepancy(h2.db.risk_positions()[0]))
        h3 = RH()
        await h3.load(MU())
        self.assertIsNone(h3.mon.import_discrepancy(h3.db.risk_positions()[0]))

    async def test_market_hours_and_extended_hours_and_delayed_label(self):
        sat = datetime(2026, 10, 24, 15, 0, tzinfo=timezone.utc)
        h = RH(start=sat)
        await h.load(MU())
        calls = []
        orig = h.prov.quotes
        h.prov.quotes = lambda s: (calls.append(s), orig(s))[1]
        r = await h.tick("150")
        self.assertTrue(r.skipped.startswith("market closed"))
        self.assertEqual((calls, h.alerts()), ([], []))
        pre = datetime(2026, 10, 20, 13, 0, tzinfo=timezone.utc)  # 09:00 New York
        hn = RH(start=pre, extended_hours=False)
        await hn.load(MU())
        self.assertIn("pre-market", (await hn.tick("150")).skipped)
        hp = RH(start=pre, extended_hours=True)
        await hp.load(MU())
        await hp.tick("112")
        self.assertTrue(hp.alerts()[0]["freshness"].endswith("extended hours"))
        hd = RH()
        hd.prov.info = ProviderInfo("Delayed Feed", False, "15-minute delayed quotes")
        await hd.load(MU())
        await hd.tick("112")
        self.assertEqual(hd.alerts()[0]["freshness"], "Delayed - 15-minute delayed quotes")

    async def test_delivery_failure_retries_then_succeeds(self):
        calls = []

        async def flaky(a):
            calls.append(a["id"])
            if len(calls) < 3:
                raise RuntimeError("Discord 503")
            return "msg-ok"

        h = RH(send=flaky)
        await h.load(MU())
        await h.tick("112")
        await h.mon.deliver()
        self.assertEqual((h.alerts()[0]["status"], h.alerts()[0]["attempts"]), ("failed", 1))
        for _ in range(2):
            h.clock.t += timedelta(minutes=10)
            await h.mon.deliver()
        a = h.alerts()[0]
        self.assertEqual((a["status"], a["message_id"], len(calls)), ("sent", "msg-ok", 3))

    async def test_abandoned_delivery_rearms_so_the_alert_is_not_lost(self):
        async def down(a):
            raise RuntimeError("down")

        h = RH(send=down, max_attempts=2)
        await h.load(MU())
        await h.tick("112")
        for _ in range(3):
            h.clock.t += timedelta(minutes=10)
            await h.mon.deliver()
        self.assertEqual(h.alerts()[0]["status"], "abandoned")
        self.assertEqual(h.db.risk_state("default:MU")["take_level"], 0)
        await h.tick("112", off=3600)  # next poll alerts again with fresh data
        self.assertEqual(len(h.alerts()), 2)

    async def test_no_overlapping_cycles(self):
        gate = asyncio.Event()
        h = RH()
        await h.load(MU())

        async def slow(symbols):
            await gate.wait()
            return {}

        h.prov.quotes = slow
        t = asyncio.create_task(h.mon.run_cycle())
        await asyncio.sleep(0.05)
        self.assertIsNone(await h.mon.run_cycle())
        gate.set()
        self.assertIsNotNone(await t)

    async def test_stocktrak_and_risk_failures_do_not_stop_other_features(self):
        s, db = sched(SeqFetcher(FULL))
        h = RH(db=db)
        h.sched.adapter = FakeAdapter(error=AdapterError("StockTrak login required"))
        h.prov.error = RuntimeError("price source exploded")

        async def quick(_):
            await asyncio.sleep(0.01)

        h.mon.sleep = quick
        h.mon.start()
        await asyncio.sleep(0.08)
        news = await s.run_news_cycle()  # the news feed keeps working
        self.assertEqual(news["stored"], 3)
        self.assertTrue(all(not t.done() for t in h.mon._tasks))  # risk loops survive both failures
        await h.mon.stop()


class RiskConfigTests(unittest.TestCase):
    def test_requires_channels_and_keys_when_enabled(self):
        with self.assertRaises(ConfigError) as cm:
            Config.load({**GOOD, "RISK_ENABLED": "true"}, use_dotenv=False)
        for needle in ("TAKE_PROFIT_CHANNEL_ID", "STOP_LOSS_CHANNEL_ID", "FINNHUB_API_KEY"):
            self.assertIn(needle, str(cm.exception))
        env = {**GOOD, "RISK_ENABLED": "true", "TAKE_PROFIT_CHANNEL_ID": str(TP), "STOP_LOSS_CHANNEL_ID": str(SL),
               "FINNHUB_API_KEY": "k", "SECURITY_ALERT_CHANNEL_ID": "1565037633019707646"}
        c = Config.load(env, use_dotenv=False)
        self.assertEqual((c.risk.take_profit_channel_id, c.risk.stop_loss_channel_id, c.risk.poll_interval,
                          c.security_channel_id), (TP, SL, 60, 1565037633019707646))
        self.assertFalse(Config.load(GOOD, use_dotenv=False).risk.enabled)

    def test_risk_sector_settings_from_env(self):
        env = {**GOOD, "RISK_CONSERVATIVE_SECTORS": "Healthcare,Consumer Discretionary,Utilities,Consumer Staples", "RISK_AGGRESSIVE_STOP_SELL": "-6"}
        r = Config.load(env, use_dotenv=False).risk
        self.assertEqual((r.conservative_sectors[-1], r.aggressive_stop_sell), ("Consumer Staples", D(-6)))
        self.assertEqual(Config.load(GOOD, use_dotenv=False).risk.conservative_sectors, ("Healthcare", "Consumer Discretionary", "Utilities"))
        for bad in ({"RISK_AGGRESSIVE_STOP_SELL": "8"}, {"RISK_CONSERVATIVE_SECTORS": "Space Mining"}, {"RISK_CONSERVATIVE_SECTORS": "Technology"}):
            with self.assertRaises(ConfigError, msg=bad):
                Config.load({**GOOD, **bad}, use_dotenv=False)
        self.assertEqual(RULES[AGGRESSIVE].stop_sell, D(-8))  # loading a config leaves no global state behind

    def test_authorized_guild_id_and_validation(self):
        env = {k: v for k, v in GOOD.items() if k != "DISCORD_GUILD_ID"}
        with self.assertRaises(ConfigError):
            Config.load(env, use_dotenv=False)
        self.assertEqual(Config.load({**env, "AUTHORIZED_GUILD_ID": "123456789012345678"}, use_dotenv=False).guild_id, 123456789012345678)
        for k, v in (("RISK_POLL_INTERVAL_SECONDS", "1"), ("TAKE_PROFIT_CHANNEL_ID", "abc"), ("SECURITY_ALERT_CHANNEL_ID", "-5")):
            with self.assertRaises(ConfigError, msg=k):
                Config.load({**GOOD, k: v}, use_dotenv=False)


if __name__ == "__main__":
    unittest.main()
