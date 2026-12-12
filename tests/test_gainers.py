import asyncio
import json
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from config import Config, ConfigError, GainersConfig
from database import Database
from gainers.market import holidays, is_early_close, is_trading_day, session_at
from gainers.monitor import GainersMonitor, pct_change
from gainers.providers import AssetInfo, Mover, ProviderError, ProviderInfo, Quote, parse_ts, to_decimal
from text import fmt_price
from tests.helpers import tmpdb
from tests.test_core import GOOD
from tests.test_resilience import FULL, SeqFetcher, sched

T0 = datetime(2026, 10, 20, 14, 0, tzinfo=timezone.utc)  # Tuesday 10:00 EDT, regular session


async def nosleep(_):
    return None


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakeProvider:
    info = ProviderInfo("Fake Feed", True, "Real-time (test data)", "test volume")

    def __init__(self, clock):
        self.clock, self.movers, self.prices, self.error, self.ts = clock, [Mover("ABC", Decimal("20"), Decimal("12.4"))], {}, None, {}
        self.calls = 0

    async def top_gainers(self, limit):
        self.calls += 1
        if self.error:
            raise self.error
        return self.movers

    async def quotes(self, symbols):
        if self.error:
            raise self.error
        return {s: Quote(s, self.prices[s], self.ts.get(s, self.clock()), Decimal("12.4"), 5000, 10**6, Decimal("18"))
                for s in symbols if s in self.prices}

    async def asset_info(self, symbol):
        return AssetInfo("Example Corporation", "NASDAQ")


def gcfg(**kw):
    base = dict(enabled=True, channel_id=1563257152645111949, min_price=Decimal("0.01"))
    return replace(Config.load(GOOD, use_dotenv=False), gainers=GainersConfig(**{**base, **kw}))


class H:
    def __init__(self, db=None, send=None, start=T0, **kw):
        self.clock = Clock(start)
        self.prov = FakeProvider(self.clock)
        self.db = db or tmpdb()[0]
        self.sent = []

        async def default_send(a):
            self.sent.append(a)
            return f"msg-{a['id']}"

        self.mon = GainersMonitor(gcfg(**kw), self.db, self.prov, send or default_send, clock=self.clock, sleep=nosleep)
        self.t0 = start

    async def tick(self, offset, price=None, sym="ABC"):
        self.clock.t = self.t0 + timedelta(seconds=offset)
        if price is not None:
            self.prov.prices[sym] = Decimal(price)
        return await self.mon.run_cycle()

    async def flat(self, price, start=0, end=270, step=30):
        for off in range(start, end + 1, step):
            await self.tick(off, price)

    def alerts(self):
        return self.db.recent_gainer_alerts(50)


class Detection(unittest.IsolatedAsyncioTestCase):
    async def test_exactly_plus_five_percent_triggers(self):
        h = H()
        await h.flat("20.00")
        self.assertEqual(h.alerts(), [])
        r = await h.tick(300, "21.00")
        self.assertEqual(r.created, 1)
        (a,) = h.alerts()
        self.assertEqual((Decimal(a["change_5m"]), a["price"], a["ref_price"]), (Decimal("5"), "21.00", "20.00"))
        self.assertEqual((a["status"], a["source"], a["freshness"]), ("pending", "Fake Feed", "Real-time (test data)"))

    async def test_more_than_five_triggers_below_and_negative_do_not(self):
        for price, expect in (("21.50", 1), ("20.99", 0), ("19.00", 0), ("20.00", 0)):
            h = H()
            await h.flat("20")
            await h.tick(300, price)
            self.assertEqual(len(h.alerts()), expect, price)

    async def test_decimal_math_avoids_float_error_and_fractional_cents(self):
        self.assertLess((0.21 - 0.2) / 0.2 * 100, 5)  # the float trap: 4.999999999999999
        self.assertEqual(pct_change(Decimal("0.21"), Decimal("0.20")), Decimal("5"))
        h = H()
        await h.flat("0.2000")
        await h.tick(300, "0.2100")
        self.assertEqual(len(h.alerts()), 1)
        self.assertEqual(fmt_price("0.2105"), "$0.2105")
        self.assertEqual(fmt_price("21.00"), "$21.00")

    async def test_insufficient_history_after_startup(self):
        h = H()
        r = await h.tick(300, "21")  # first ever observation
        self.assertEqual((r.no_reference, r.created), (1, 0))
        r = await h.tick(330, "22")
        self.assertEqual((r.no_reference, r.created), (1, 0))  # still no observation ~300s before 330 (within tolerance)

    async def test_stale_or_missing_reference_observation(self):
        h = H()
        await h.tick(0, "20")
        r = await h.tick(400, "22")  # target=100s; the only observation is 100s older than the tolerance allows
        self.assertEqual((r.no_reference, len(h.alerts())), (1, 0))
        ev, _, _ = await h.mon.check_symbol("ABC")
        self.assertEqual(ev.status, "no_reference")

    async def test_stale_future_zero_and_missing_prices(self):
        h = H()
        h.prov.prices["ABC"] = Decimal("20")
        h.prov.ts["ABC"] = T0 - timedelta(seconds=500)
        r = await h.mon.run_cycle()
        self.assertEqual((r.stale, h.db.observation_count()), (1, 0))  # stale quote never stored
        h.prov.ts["ABC"] = T0 + timedelta(minutes=5)
        self.assertEqual((await h.mon.run_cycle()).invalid, 1)
        bad = Quote("ABC", Decimal("0"), T0, None, None, None, None)
        self.assertEqual(h.mon.evaluate(bad, T0, False).status, "invalid")
        self.assertEqual(h.db.observation_count(), 0)

    async def test_outlier_needs_confirmation(self):
        h = H(outlier_pct=Decimal("40"))
        await h.tick(0, "20")
        r = await h.tick(30, "32")  # +60% in one poll: probable bad tick
        self.assertEqual((r.invalid, h.db.observation_count()), (1, 1))
        r = await h.tick(60, "32.1")  # confirmed by the next quote
        self.assertEqual((r.invalid, h.db.observation_count()), (0, 2))

    async def test_sessions_and_extended_hours(self):
        pre = datetime(2026, 10, 20, 13, 0, tzinfo=timezone.utc)  # 09:00 EDT pre-market
        h = H(start=pre, premarket=True)
        await h.tick(0, "20")
        await h.tick(300, "21")
        (a,) = h.alerts()
        self.assertEqual(a["session"], "pre")
        self.assertTrue(a["freshness"].endswith("extended hours"))
        # disabled by default
        h2 = H(start=pre)
        r = await h2.tick(0, "20")
        self.assertIn("pre-market", r.skipped)
        self.assertEqual(h2.prov.calls, 0)  # no provider traffic outside enabled sessions
        # a reference from the pre-market session is not used for a regular-session quote
        edge = datetime(2026, 10, 20, 13, 28, tzinfo=timezone.utc)  # 09:28 EDT
        h3 = H(start=edge, premarket=True)
        await h3.tick(0, "20")
        r = await h3.tick(300, "22")  # 09:33 regular
        self.assertEqual((r.session, r.no_reference, len(h3.alerts())), ("regular", 1, 0))

    def test_reference_requires_same_trading_date_and_session(self):
        db = tmpdb()[0]
        db.add_observation("ABC", T0 - timedelta(seconds=300), "20", "regular", "2026-10-19")
        self.assertIsNone(db.reference_observation("ABC", T0 - timedelta(seconds=300), 90, "2026-10-20", "regular"))
        self.assertIsNotNone(db.reference_observation("ABC", T0 - timedelta(seconds=300), 90, "2026-10-19", "regular"))
        self.assertIsNone(db.reference_observation("ABC", T0 - timedelta(seconds=300), 90, "2026-10-19", "pre"))

    async def test_reference_is_at_or_before_target_never_after(self):
        h = H()
        await h.tick(100, "20")
        await h.tick(200, "30")  # AFTER the target of the next quote: must never be used as reference
        r = await h.tick(390, "21")  # target = 90s -> closest <= target within 90s tolerance: obs@100? no (100 > 90)
        self.assertEqual((r.no_reference, len(h.alerts())), (1, 0))

    async def test_market_closed_makes_no_provider_calls(self):
        for start in (datetime(2026, 10, 24, 15, 0, tzinfo=timezone.utc),  # Saturday
                      datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)):  # Thanksgiving
            h = H(start=start)
            r = await h.tick(0, "20")
            self.assertTrue(r.skipped.startswith("market closed"))
            self.assertEqual(h.prov.calls, 0)

    async def test_daily_gain_alone_never_alerts(self):
        h = H()
        h.prov.movers = [Mover("ABC", Decimal("20"), Decimal("80"))]  # +80% on the day
        await h.flat("20", end=600)
        self.assertEqual(h.alerts(), [])

    async def test_discovery_filters(self):
        h = H(min_daily_pct=Decimal("3"), min_price=Decimal("1"), max_price=Decimal("50"))
        h.prov.movers = [Mover("LOW", Decimal("0.5"), Decimal("20")), Mover("DLY", Decimal("10"), Decimal("1")),
                         Mover("HI", Decimal("90"), Decimal("20")), Mover("OK", Decimal("10"), Decimal("9"))]
        h.prov.prices = {s: Decimal("10") for s in ("LOW", "DLY", "HI", "OK")}
        r = await h.tick(0)
        self.assertEqual((r.discovered, r.monitored), (1, 1))

    async def test_max_symbols_and_alert_rate_per_cycle(self):
        syms = [f"S{i}" for i in range(8)]
        h = H(max_alerts_per_cycle=5)
        h.prov.movers = [Mover(s, Decimal("20"), Decimal("10")) for s in syms]
        for off in range(0, 271, 30):
            for s in syms:
                h.prov.prices[s] = Decimal("20")
            await h.tick(off)
        for s in syms:
            h.prov.prices[s] = Decimal("22")
        r = await h.tick(300)
        self.assertEqual((r.created, r.deferred), (5, 3))
        r = await h.tick(330)
        self.assertEqual(r.created, 3)  # deferred spikes are picked up, nothing duplicated
        self.assertEqual(len({a["symbol"] for a in h.alerts()}), 8)
        h2 = H(max_symbols=3)
        h2.prov.movers = [Mover(s, Decimal("20"), Decimal("10")) for s in syms]
        h2.prov.prices = {s: Decimal("20") for s in syms}
        self.assertEqual((await h2.tick(0)).monitored, 3)


class OneMinuteRule(unittest.IsolatedAsyncioTestCase):
    KW = dict(window_seconds=60, tolerance_seconds=45, spike_pct=Decimal("1"), poll_interval=30)

    async def run_pair(self, first, second, gap, **kw):
        h = H(**{**self.KW, **kw})
        await h.tick(0, first)
        await h.tick(gap, second)
        return h

    async def test_exactly_one_percent_in_one_minute_triggers(self):
        h = await self.run_pair("20.00", "20.20", 60)
        (a,) = h.alerts()
        self.assertEqual((Decimal(a["change_5m"]), a["window_seconds"]), (Decimal("1"), 60))

    async def test_just_below_one_percent_does_not(self):
        self.assertEqual((await self.run_pair("20.00", "20.19", 60)).alerts(), [])

    async def test_reference_tolerance_covers_poll_jitter_but_not_old_prices(self):
        self.assertEqual(len((await self.run_pair("20.00", "20.30", 70)).alerts()), 1)  # reference 70s old: within 45s tolerance
        h = await self.run_pair("20.00", "20.30", 120)  # only 120s-old history: NOT a one-minute move
        self.assertEqual(h.alerts(), [])

    async def test_label_and_config_defaults(self):
        from text import window_label
        self.assertEqual([window_label(s) for s in (60, 120, 300, 90)], ["one minute", "2 minutes", "five minutes", "90 seconds"])
        env = {**GOOD, "GAINERS_SPIKE_PCT": "1", "GAINERS_WINDOW_SECONDS": "60"}
        g = Config.load(env, use_dotenv=False).gainers
        self.assertEqual((g.spike_pct, g.window_seconds, g.tolerance_seconds, g.poll_interval), (Decimal("1"), 60, 45, 30))
        self.assertEqual(Config.load(GOOD, use_dotenv=False).gainers.tolerance_seconds, 90)  # classic default unchanged
        for bad in ({"GAINERS_REFERENCE_TOLERANCE_SECONDS": "10"}, {"GAINERS_REFERENCE_TOLERANCE_SECONDS": "60"}):
            with self.assertRaises(ConfigError):  # tolerance < poll interval, or >= window
                Config.load({**env, **bad}, use_dotenv=False)


class Cooldown(unittest.IsolatedAsyncioTestCase):
    async def test_no_repeat_alerts_while_spike_persists(self):
        h = H()
        await h.flat("20")
        await h.tick(300, "21")
        for off in range(330, 600, 30):  # stays above +5% vs reference for several cycles
            await h.tick(off, "21.5")
        self.assertEqual(len(h.alerts()), 1)

    async def test_new_spike_after_cooldown_alerts_again(self):
        h = H(cooldown_seconds=300)
        await h.flat("20")
        await h.tick(300, "21")
        for off in range(330, 600, 30):
            await h.tick(off, "21")
        r = await h.tick(630, "22.5")  # +7.1% vs 21.00 at t=330, past the cooldown
        self.assertEqual(r.created, 1)
        self.assertEqual(len(h.alerts()), 2)

    async def test_same_spike_not_realerted_when_cooldown_shorter_than_window(self):
        h = H(cooldown_seconds=60)
        await h.flat("20")
        await h.tick(300, "21")
        r = await h.tick(390, "21.2")  # cooldown over, but the 5-min window still contains the same rise
        self.assertEqual((r.created, r.suppressed), (0, 1))
        ev, why, _ = await h.mon.check_symbol("ABC")
        self.assertEqual(why, "same_spike")

    async def test_persistence_after_restart(self):
        db, path = tmpdb()
        h = H(db=db)
        await h.flat("20")
        await h.tick(300, "21")
        h.db.close()
        db2 = Database(path)  # simulated restart: same file, fresh objects
        h2 = H(db=db2, start=T0)
        self.assertGreater(db2.observation_count(), 5)
        self.assertEqual(len(h2.alerts()), 1)
        r = await h2.tick(330, "22")  # reference history survived; cooldown survived
        self.assertEqual((r.created, r.suppressed, len(h2.alerts())), (0, 1, 1))
        d = await h2.mon.deliver()  # the pending alert survived too
        self.assertEqual((d["sent"], h2.alerts()[0]["status"]), (1, "sent"))

    async def test_observations_pruned_but_window_history_kept(self):
        h = H()
        h.db.add_observation("OLD", T0 - timedelta(hours=2), "5", "regular", "2026-10-20")
        await h.flat("20", end=90)
        await h.tick(120, "20")
        self.assertEqual(h.db.recent_symbols(T0 - timedelta(hours=3)), ["ABC"])  # OLD pruned
        self.assertGreaterEqual(h.db.observation_count(), 4)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def make_alert(self, send):
        h = H(send=send)
        await h.flat("20")
        await h.tick(300, "21")
        return h

    async def test_failure_then_retry_marks_sent_only_after_confirmation(self):
        calls = []

        async def flaky(a):
            calls.append(a["id"])
            if len(calls) == 1:
                raise RuntimeError("Discord 503")
            return "m-1"

        h = await self.make_alert(flaky)
        await h.mon.deliver()
        st = h.alerts()[0]
        self.assertEqual((st["status"], st["attempts"], st["message_id"]), ("failed", 1, None))
        h.clock.t += timedelta(seconds=10)
        await h.mon.deliver()
        st = h.alerts()[0]
        self.assertEqual((st["status"], st["message_id"], len(calls)), ("sent", "m-1", 2))
        h.clock.t += timedelta(seconds=60)
        await h.mon.deliver()
        self.assertEqual(len(calls), 2)  # never re-sent

    async def test_abandon_and_expiry(self):
        async def down(a):
            raise RuntimeError("down")

        h = await self.make_alert(down)
        for _ in range(6):
            h.clock.t += timedelta(seconds=70)
            await h.mon.deliver()
            if h.alerts()[0]["status"] == "abandoned":
                break
        self.assertEqual(h.alerts()[0]["status"], "abandoned")
        sent = []

        async def ok(a):
            sent.append(a)
            return "m"

        h2 = await self.make_alert(ok)
        h2.clock.t += timedelta(minutes=30)  # a 30-minute-old spike alert is misleading: expire, don't send
        d = await h2.mon.deliver()
        self.assertEqual((d["expired"], sent, h2.alerts()[0]["status"]), (1, [], "expired"))

    async def test_no_overlapping_cycles(self):
        gate = asyncio.Event()
        h = H()

        async def slow(limit):
            await gate.wait()
            return []

        h.prov.top_gainers = slow
        t = asyncio.create_task(h.mon.run_cycle())
        await asyncio.sleep(0.05)
        self.assertIsNone(await h.mon.run_cycle())
        gate.set()
        self.assertIsNotNone(await t)


class Failures(unittest.IsolatedAsyncioTestCase):
    async def test_provider_errors_are_recorded_and_recover(self):
        h = H()
        for err, cat in ((ProviderError("rate limited", "rate_limited", 429, 120.0), "rate_limited"),
                         (ProviderError("timed out", "timeout"), "timeout"),
                         (ProviderError("not JSON", "malformed", 200), "malformed"), (RuntimeError("bug"), "error")):
            h.prov.error = err
            r = await h.tick(0, "20")
            self.assertEqual(r.error_category, cat)
            self.assertIn(f"[{cat}", h.db.get_setting("gainers.last_error"))
        self.assertEqual(h.db.get_setting("gainers.failures"), "4")
        h.prov.error = None
        r = await h.tick(30, "20")
        self.assertIsNone(r.error)
        self.assertEqual((h.db.get_setting("gainers.failures"), h.db.get_setting("gainers.last_poll") is not None), ("0", True))

    async def test_loop_backs_off_and_honours_retry_after(self):
        h = H()
        h.prov.error = ProviderError("rate limited", "rate_limited", 429, 400.0)
        delays = []

        async def rec(d):
            delays.append(d)
            if len(delays) == 2:
                raise asyncio.CancelledError

        h.mon.sleep = rec
        with self.assertRaises(asyncio.CancelledError):
            await h.mon._loop()
        self.assertGreaterEqual(delays[0], 400)  # Retry-After honoured
        self.assertGreater(delays[0], 30)

    async def test_provider_failure_does_not_stop_news_monitoring(self):
        s, db = sched(SeqFetcher(FULL))
        h = H(db=db)
        h.prov.error = RuntimeError("provider exploded")

        async def quick(_):
            await asyncio.sleep(0.01)

        h.mon.sleep = quick
        h.mon.start()
        await asyncio.sleep(0.05)
        news = await s.run_news_cycle()  # news keeps working while the gainers tasks fail repeatedly
        self.assertEqual(news["stored"], 3)
        self.assertTrue(all(not t.done() for t in h.mon._tasks))  # loops survive provider failure
        await h.mon.stop()
        self.assertEqual(h.mon._tasks, [])


class MarketCalendar(unittest.TestCase):
    def test_holidays_2026(self):
        names = {d: n for d, n in holidays(2026).items()}
        for d in (date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25),
                  date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25)):
            self.assertIn(d, names, d)
            self.assertFalse(is_trading_day(d))
        self.assertTrue(is_trading_day(date(2026, 10, 20)))
        self.assertFalse(is_trading_day(date(2026, 10, 24)))

    def test_observed_rules_and_early_closes(self):
        self.assertTrue(is_trading_day(date(2027, 12, 31)))  # Jan 1 2028 is a Saturday: no Friday closure
        self.assertIn(date(2027, 12, 24), holidays(2027))  # Dec 25 2027 Saturday -> Friday observed
        self.assertTrue(is_early_close(date(2025, 7, 3)))
        self.assertTrue(is_early_close(date(2026, 11, 27)))
        self.assertTrue(is_early_close(date(2026, 12, 24)))
        self.assertFalse(is_early_close(date(2026, 7, 3)))  # that day is a holiday
        self.assertIn(date(2024, 3, 29), holidays(2024))  # Good Friday 2024

    def test_sessions(self):
        u = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731
        self.assertEqual(session_at(u(2026, 10, 20, 14, 0)).name, "regular")
        self.assertEqual(session_at(u(2026, 10, 20, 13, 29)).name, "pre")
        self.assertEqual(session_at(u(2026, 10, 20, 20, 0)).name, "after")
        self.assertEqual(session_at(u(2026, 10, 21, 0, 30)).name, "closed")  # 20:30 EDT
        self.assertEqual(session_at(u(2026, 10, 24, 15, 0)).reason, "weekend")
        self.assertEqual(session_at(u(2026, 11, 26, 15, 0)).reason, "Thanksgiving Day")

    def test_daylight_saving_transitions(self):
        u = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731
        # spring forward Sun 2026-03-08: 09:30 ET is 14:30 UTC before, 13:30 UTC after
        self.assertEqual(session_at(u(2026, 3, 6, 14, 29)).name, "pre")
        self.assertEqual(session_at(u(2026, 3, 6, 14, 30)).name, "regular")
        self.assertEqual(session_at(u(2026, 3, 9, 13, 29)).name, "pre")
        self.assertEqual(session_at(u(2026, 3, 9, 13, 30)).name, "regular")
        # fall back Sun 2026-11-01
        self.assertEqual(session_at(u(2026, 10, 30, 13, 30)).name, "regular")
        self.assertEqual(session_at(u(2026, 11, 2, 13, 30)).name, "pre")
        self.assertEqual(session_at(u(2026, 11, 2, 14, 30)).name, "regular")
        # early close: 13:00 ET after Thanksgiving = 18:00 UTC (EST)
        self.assertEqual(session_at(u(2026, 11, 27, 17, 59)).name, "regular")
        self.assertEqual(session_at(u(2026, 11, 27, 18, 0)).name, "after")


class HelperTests(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(to_decimal("21.05"), Decimal("21.05"))
        for bad in (None, True, "abc", float("nan"), float("inf")):
            self.assertIsNone(to_decimal(bad))
        self.assertIsNone(parse_ts("garbage"))
        self.assertEqual(parse_ts("2026-10-20T14:05:00Z").tzinfo, timezone.utc)


def json_bytes(x):
    return json.dumps(x).encode()


class ConfigTests(unittest.TestCase):
    def test_disabled_by_default_and_enabled_requires_key_and_channel(self):
        c = Config.load(GOOD, use_dotenv=False)
        self.assertFalse(c.gainers.enabled)
        with self.assertRaises(ConfigError) as cm:
            Config.load({**GOOD, "GAINERS_ENABLED": "true"}, use_dotenv=False)
        self.assertIn("TOP_GAINERS_CHANNEL_ID", str(cm.exception))
        self.assertIn("FINNHUB_API_KEY", str(cm.exception))
        env = {**GOOD, "GAINERS_ENABLED": "true", "TOP_GAINERS_CHANNEL_ID": "1563257152645111949",
               "FINNHUB_API_KEY": "SECRETKEYVALUE", "GAINERS_MAX_PRICE": "50"}
        cfg = Config.load(env, use_dotenv=False)
        g = cfg.gainers
        self.assertEqual((g.channel_id, g.spike_pct, g.window_seconds, g.poll_interval, g.cooldown_seconds, g.min_price,
                          g.max_price, g.provider), (1563257152645111949, Decimal("5"), 300, 30, 300, Decimal("1"), Decimal("50"), "finnhub"))
        self.assertEqual(cfg.finnhub_api_key, "SECRETKEYVALUE")
        self.assertNotIn("SECRETKEYVALUE", repr(cfg))
        self.assertNotIn("SECRETKEYVALUE", repr(g))

    def test_alpaca_settings_are_gone(self):
        with self.assertRaises(ConfigError) as cm:  # an old .env that still asks for Alpaca is rejected with a clear reason
            Config.load({**GOOD, "MARKET_DATA_PROVIDER": "alpaca"}, use_dotenv=False)
        self.assertIn("finnhub", str(cm.exception))
        import config
        self.assertFalse(hasattr(config.GainersConfig(), "api_secret"))

    def test_validation(self):
        for k, v in (("GAINERS_POLL_INTERVAL_SECONDS", "1"), ("GAINERS_SPIKE_PCT", "abc"), ("MARKET_DATA_PROVIDER", "x"),
                     ("FINNHUB_CALLS_PER_MINUTE", "0"), ("FINNHUB_BASE_URL", "ftp://x")):
            with self.assertRaises(ConfigError, msg=k):
                Config.load({**GOOD, k: v}, use_dotenv=False)


if __name__ == "__main__":
    unittest.main()
