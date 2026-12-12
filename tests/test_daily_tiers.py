"""Daily-gain tier alerts: 'up X% on the day' (1%, 3%, 5%, 10% ...) across the scanned universe."""
import unittest
from decimal import Decimal

from config import Config, ConfigError
from discord_app.embeds import build_gainer_embed
from gainers.providers import Mover, Quote
from tests.test_core import GOOD
from tests.test_gainers import H, FakeProvider

PREV = Decimal("100")


def tiers(**kw):
    return dict(daily_tiers=(Decimal(1), Decimal(3), Decimal(5), Decimal(10)), spike_enabled=False, **kw)


class Harness(H):
    """Fake provider whose price is expressed as a % move vs a previous close of 100."""

    def __init__(self, **kw):
        super().__init__(**{**tiers(), **kw})
        prov = self.prov

        async def quotes(symbols):
            return {s: Quote(s, self.px[s], prov.ts.get(s, self.clock()), None, None, None, PREV)
                    for s in symbols if s in self.px}

        self.px = {}
        prov.quotes = quotes

    async def at(self, offset, sym, pct):
        self.px[sym] = PREV * (1 + Decimal(pct) / 100)
        self.prov.movers = [Mover(s, p, Decimal(20)) for s, p in self.px.items()]  # market-wide list: everything is quoted
        return await self.tick(offset)


class DailyTiers(unittest.IsolatedAsyncioTestCase):
    async def test_crossing_each_higher_tier_alerts_once(self):
        h = Harness()
        await h.at(0, "ABC", "0.4")                       # below every tier: seen, nothing to say
        self.assertEqual(h.alerts(), [])
        await h.at(30, "ABC", "1.2")                      # crossed 1%
        await h.at(60, "ABC", "1.5")                      # same tier: silent
        await h.at(90, "ABC", "3.1")                      # crossed 3%
        await h.at(120, "ABC", "5.0")                     # exactly 5% counts
        await h.at(150, "ABC", "2.0")                     # pulled back: silent
        await h.at(180, "ABC", "5.4")                     # back above 5, tier already handled: silent
        tiers_seen = [Decimal(a["tier"]) for a in reversed(h.alerts())]
        self.assertEqual(tiers_seen, [Decimal(1), Decimal(3), Decimal(5)])
        a = h.alerts()[0]
        self.assertEqual((a["kind"], a["status"]), ("daily", "pending"))
        self.assertEqual(Decimal(a["daily_change"]), Decimal("5.0"))
        self.assertEqual(a["ref_price"], "100")           # previous close
        self.assertEqual((a["rank"], a["scanned"]), (1, 1))

    async def test_jump_straight_to_top_tier_gives_one_alert(self):
        h = Harness()
        await h.at(0, "ABC", "0.2")
        await h.at(30, "ABC", "11")                       # skipped 1/3/5: one alert at 10, not four
        (a,) = h.alerts()
        self.assertEqual(Decimal(a["tier"]), Decimal(10))

    async def test_restart_does_not_flood_low_tiers_but_reports_big_movers(self):
        h = Harness()
        h.px = {"LOW": Decimal("102"), "BIG": Decimal("107")}   # both already up when the bot first looks
        h.prov.movers = [Mover("LOW", Decimal("102"), Decimal(20)), Mover("BIG", Decimal("107"), Decimal(20))]
        await h.tick(0)
        (a,) = h.alerts()                                       # only BIG (>= 5% catch-up floor)
        self.assertEqual((a["symbol"], Decimal(a["tier"])), ("BIG", Decimal(5)))
        self.assertIn("first scanned", a["volume_note"])
        await h.at(30, "LOW", "2.5")                            # still tier 1: already baselined, silent
        self.assertEqual(len(h.alerts()), 1)
        await h.at(60, "LOW", "3.2")                            # a later higher tier DOES alert
        self.assertEqual({(x["symbol"], Decimal(x["tier"])) for x in h.alerts()}, {("BIG", Decimal(5)), ("LOW", Decimal(3))})

    async def test_state_survives_a_new_monitor_instance(self):
        h = Harness()
        await h.at(0, "ABC", "0.1")
        await h.at(30, "ABC", "3.4")
        self.assertEqual(len(h.alerts()), 1)
        h2 = Harness(db=h.db)                                    # simulated bot restart, same database
        await h2.at(60, "ABC", "3.9")
        self.assertEqual(len(h.alerts()), 1)                    # tier 3 already alerted today

    async def test_rank_and_top_list(self):
        h = Harness()
        for sym, pct in (("AAA", "0.5"), ("BBB", "0.7"), ("CCC", "0.2")):
            h.px[sym] = PREV * (1 + Decimal(pct) / 100)
        await h.at(0, "AAA", "0.5")
        await h.at(30, "AAA", "6.0")                             # rank 1 of 3 scanned
        a = h.alerts()[0]
        self.assertEqual((a["symbol"], a["rank"], a["scanned"]), ("AAA", 1, 3))
        import json
        top = json.loads(h.db.get_setting("gainers.top"))
        self.assertEqual([r["symbol"] for r in top][:2], ["AAA", "BBB"])

    async def test_stale_and_outlier_quotes_are_ignored(self):
        from datetime import timedelta
        h = Harness()
        await h.at(0, "OLD", "0.1")
        h.prov.ts["OLD"] = h.clock() - timedelta(seconds=600)    # quote 10 minutes old (halted / illiquid)
        await h.at(30, "OLD", "12")
        self.assertEqual(h.alerts(), [])
        h.prov.ts.clear()
        del h.px["OLD"]
        await h.at(60, "BAD", "0.1")
        await h.at(90, "BAD", "80")                              # single bad tick: awaits confirmation
        self.assertEqual(h.alerts(), [])

    async def test_max_alerts_per_cycle_defers_the_rest_without_losing_them(self):
        h = Harness(max_alerts_per_cycle=1)
        for s in ("AAA", "BBB"):
            h.px[s] = PREV * Decimal("1.002")
        await h.at(0, "AAA", "0.2")
        for s, p in (("AAA", "3.5"), ("BBB", "6")):
            h.px[s] = PREV * (1 + Decimal(p) / 100)
        h.prov.movers = [Mover(s, p, Decimal(20)) for s, p in h.px.items()]
        r = await h.tick(30)
        self.assertEqual((r.created, r.deferred), (1, 1))
        self.assertEqual(h.alerts()[0]["symbol"], "BBB")         # biggest mover first
        await h.tick(60)
        self.assertEqual({a["symbol"] for a in h.alerts()}, {"AAA", "BBB"})

    async def test_embed_renders(self):
        h = Harness()
        await h.at(0, "ABC", "0.1")
        await h.at(30, "ABC", "5.5")
        a = dict(h.alerts()[0])
        e = build_gainer_embed(a)
        self.assertIn("5% TIER", e.title)
        self.assertIn("+5.50%", e.description)
        self.assertIn("#1 of 1", " ".join(f.value for f in e.fields))

    async def test_spike_alerts_can_be_switched_off_and_old_behaviour_kept(self):
        h = Harness(spike_enabled=False, daily_tiers=())         # neither: nothing alerts
        await h.at(0, "ABC", "0")
        await h.at(30, "ABC", "9")
        self.assertEqual(h.alerts(), [])


class HotListAndUniverse(unittest.IsolatedAsyncioTestCase):
    async def test_hot_symbols_are_rescanned_before_the_round_robin(self):
        h = Harness(scan_per_cycle=6, daily_hot_refresh_seconds=10)
        mon = h.mon
        uni = [f"S{i:02d}" for i in range(40)]
        old = h.clock().timestamp() - 100
        mon._daily = {"S30": (Decimal("0.9"), Decimal(10), old), "S31": (Decimal("0.1"), Decimal(10), old)}
        batch = mon._pick_batch(uni, 6)
        self.assertEqual(len(batch), 6)
        self.assertIn("S30", batch)                              # near the 1% tier: refreshed
        self.assertNotIn("S31", batch[:2])                       # cold: only via round-robin
        self.assertEqual(len(set(batch)), 6)
        seen = set()
        for _ in range(10):                                      # round-robin still covers everything eventually
            seen |= set(mon._pick_batch(uni, 6))
        self.assertEqual(seen, set(uni))


class Config_(unittest.TestCase):
    def test_tier_parsing_and_validation(self):
        g = Config.load({**GOOD, "GAINERS_DAILY_TIERS": "5, 1 ,3%,10,5"}, use_dotenv=False).gainers
        self.assertEqual(g.daily_tiers, (Decimal(1), Decimal(3), Decimal(5), Decimal(10)))
        for bad in ("abc", "0", "-2"):
            with self.assertRaises(ConfigError):
                Config.load({**GOOD, "GAINERS_DAILY_TIERS": bad}, use_dotenv=False)
        with self.assertRaises(ConfigError):                      # nothing would ever alert
            Config.load({**GOOD, "GAINERS_ENABLED": "true", "TOP_GAINERS_CHANNEL_ID": "1563257152645111949",
                         "FINNHUB_API_KEY": "k", "GAINERS_SPIKE_ENABLED": "false"}, use_dotenv=False)
        c = Config.load(GOOD, use_dotenv=False).gainers          # defaults keep the old behaviour
        self.assertEqual((c.daily_tiers, c.spike_enabled), ((), True))


if __name__ == "__main__":
    unittest.main()
