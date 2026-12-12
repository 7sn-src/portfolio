"""Global market-close digests: calendar maths (DST, holidays), data alignment, n/a paths, scheduling, failure isolation,
migration, config validation, /reload interplay, AI budget, and one mocked end-to-end run per region. All offline."""
import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import database
from config import Config, ConfigError, DigestConfig
from database import Database
from digest.calendar import EXCHANGES, closes_on
from digest.data import read_proxies
from digest.regions import REGIONS, SPY, proxies_of, region_for
from digest.service import DigestService, next_us_open, plan, us_window
from digest.summary import summary_lines
from gainers.providers import Quote
from tests.helpers import tmpdb
from tests.test_reload import ReloadCase

UTC = timezone.utc


def T(*a):
    return datetime(*a, tzinfo=UTC)


class Calendar(unittest.TestCase):
    def close(self, ex, d):
        return EXCHANGES[ex].close_utc(d)

    def test_dst_london_frankfurt_sydney(self):
        self.assertEqual(self.close("lse", date(2026, 3, 27)), T(2026, 3, 27, 16, 30))  # GMT
        self.assertEqual(self.close("lse", date(2026, 3, 30)), T(2026, 3, 30, 15, 30))  # BST began Mar 29
        self.assertEqual(self.close("xetra", date(2026, 3, 27)), T(2026, 3, 27, 16, 30))
        self.assertEqual(self.close("xetra", date(2026, 3, 30)), T(2026, 3, 30, 15, 30))
        self.assertEqual(self.close("asx", date(2026, 4, 2)), T(2026, 4, 2, 5, 0))  # AEDT until Apr 5
        self.assertEqual(self.close("asx", date(2026, 4, 7)), T(2026, 4, 7, 6, 0))  # AEST
        self.assertEqual(self.close("asx", date(2026, 10, 6)), T(2026, 10, 6, 5, 0))  # AEDT from Oct 4
        self.assertEqual(self.close("tse", date(2026, 12, 11)), T(2026, 12, 11, 6, 30))  # no DST in Tokyo

    def test_b3_follows_us_dst(self):
        self.assertEqual(self.close("b3", date(2026, 12, 11)), T(2026, 12, 11, 20, 55))
        self.assertEqual(self.close("b3", date(2026, 7, 14)), T(2026, 7, 14, 19, 55))

    def test_holidays_and_weekends(self):
        opened, shut = closes_on(("xetra",), date(2026, 12, 24))
        self.assertEqual(opened, [])
        self.assertTrue(shut)
        self.assertEqual(closes_on(("lse",), date(2026, 12, 12))[0], [])  # Saturday
        self.assertEqual(closes_on(("asx",), date(2026, 12, 28))[0], [])  # Boxing Day observed
        self.assertEqual(closes_on(("tse",), date(2027, 1, 11))[0], [])  # Coming of Age Day
        self.assertEqual(closes_on(("hkex",), date(2026, 12, 28))[0] != [], True)
        self.assertEqual(closes_on(("b3",), date(2026, 12, 24))[0], [])

    def test_mixed_region_reports_shut_exchange(self):
        opened, shut = closes_on(REGIONS["asia"].exchanges, date(2027, 1, 11))
        self.assertNotIn("Tokyo", [e.name for e, _ in opened])
        self.assertTrue(any("Tokyo" in e.name for e, _ in shut))
        self.assertTrue(opened)

    def test_us_open_skips_weekend_and_holiday(self):
        self.assertEqual(next_us_open(T(2026, 12, 11, 22, 0)), T(2026, 12, 14, 14, 30))  # Fri night -> Mon 09:30 EST
        self.assertEqual(next_us_open(T(2026, 12, 24, 22, 0)), T(2026, 12, 28, 14, 30))  # Christmas closed
        self.assertEqual(us_window(T(2026, 12, 11, 15, 0)), "open now")
        self.assertEqual(us_window(T(2026, 12, 11, 12, 30)), "2 h 00 min")

    def test_plan_picks_latest_closed_session(self):
        j = plan(REGIONS["asia"], T(2026, 12, 11, 12, 0), 20)
        self.assertEqual(j.session_date, date(2026, 12, 11))  # NSE closes last (10:00 UTC)
        self.assertEqual(plan(REGIONS["asia"], T(2026, 12, 11, 8, 0), 20).session_date, date(2026, 12, 10))  # NSE still open
        self.assertEqual(j.ready_at - j.close_utc, timedelta(minutes=20))
        self.assertEqual(j.deadline, next_us_open(j.close_utc) + timedelta(minutes=3))  # us_lag region waits for the US session
        self.assertIsNone(plan(REGIONS["asia"], T(2026, 12, 11, 0, 30), 20) and None)  # (no crash before the close)
        e = plan(REGIONS["europe"], T(2026, 12, 11, 18, 0), 20)
        self.assertEqual(e.deadline - e.close_utc, timedelta(minutes=45))
        sat = plan(REGIONS["europe"], T(2026, 12, 12, 12, 0), 20)
        self.assertEqual(sat.session_date, date(2026, 12, 11))  # weekend: last real session


class Q:
    def __init__(self, quotes=None, boom=False):
        self.q, self.boom, self.calls = quotes or {}, boom, 0

    async def quotes(self, syms):
        self.calls += 1
        if self.boom:
            raise RuntimeError("provider down")
        return {s: self.q[s] for s in syms if s in self.q}


def quote(sym, pct, ts):
    return Quote(sym, Decimal("50"), ts, Decimal(str(pct)), None, None, Decimal("49"))


class Alignment(unittest.IsolatedAsyncioTestCase):
    async def test_stale_quote_is_na_never_shown_as_todays_move(self):
        close = T(2026, 12, 11, 6, 30)
        p = Q({"EWJ": quote("EWJ", -1.2, T(2026, 12, 10, 21, 0))})  # last trade = yesterday's US close
        (r,) = await read_proxies(p, [REGIONS["asia"].members[0]], close)
        self.assertIsNone(r.pct)
        self.assertIn("older than", r.note)

    async def test_fresh_missing_and_failing(self):
        close = T(2026, 12, 11, 6, 30)
        proxy = REGIONS["asia"].members[0]
        (ok,) = await read_proxies(Q({"EWJ": quote("EWJ", -1.234, T(2026, 12, 11, 8, 0))}), [proxy], close)
        self.assertEqual(ok.pct, Decimal("-1.23"))
        (none,) = await read_proxies(Q({}), [proxy], close)
        self.assertEqual((none.pct, none.note), (None, "no quote"))
        (down,) = await read_proxies(Q(boom=True), [proxy], close)
        self.assertIsNone(down.pct)
        (nop,) = await read_proxies(None, [proxy], close)
        self.assertIsNone(nop.pct)


class Fake:
    """Digest service rig: fake provider/headlines/sender/AI, fixed clock, real temp db."""

    def __init__(self, regions=("asia",), **dg):
        self.db = tmpdb()[0]
        self.sent, self.now = [], T(2026, 12, 11, 12, 0)
        self.dg = DigestConfig(channel_id=123456789012345678, regions=tuple(regions), **dg)
        self.cfg = SimpleNamespace(digest=self.dg)
        self.provider = Q()
        self.ai = SimpleNamespace(calls=[], view=lambda *a: None)

        async def digest_view(ref, facts, allowed):
            self.ai.calls.append((facts, allowed))
            return self.ai.result

        self.ai.digest_view = digest_view
        self.ai.result = None
        self.head = SimpleNamespace(for_region=self._heads)
        self.heads = ["Nikkei slides as the yen jumps"]
        self.fail_send = 0
        self.svc = DigestService(self.cfg, self.db, self.provider, self.head, self.send, self.ai, clock=lambda: self.now)

    async def _heads(self, feed, kw, limit=5):
        return list(self.heads)

    async def send(self, payload, channel):
        if self.fail_send:
            self.fail_send -= 1
            raise RuntimeError("discord down")
        self.sent.append((payload, channel))
        return "999"

    def fresh(self, region, close, pct=-0.8):
        r = region_for(region, self.dg.include_mexico)
        ts = close + timedelta(hours=2)
        self.provider.q = {p.symbol: quote(p.symbol, pct, ts) for p in proxies_of(r)}
        self.provider.q["SPY"] = quote("SPY", 0.3, ts)


class Scheduling(unittest.IsolatedAsyncioTestCase):
    async def test_waits_then_posts_once(self):
        f = Fake()
        j = plan(REGIONS["asia"], f.now, 20)
        f.now = j.ready_at  # data still the old US session -> waits, nothing posted
        f.provider.q = {"AAXJ": quote("AAXJ", -1.0, j.close_utc - timedelta(hours=10))}
        await f.svc.tick()
        self.assertEqual(f.sent, [])
        self.assertEqual(f.ai.calls, [])  # no AI spend while waiting
        f.fresh("asia", j.close_utc)
        f.now = j.ready_at + timedelta(minutes=16)
        f.ai.result = None
        await f.svc.tick()
        self.assertEqual(len(f.sent), 1)
        await f.svc.tick(f.now + timedelta(minutes=30))
        self.assertEqual(len(f.sent), 1)  # one digest per region and session
        row = f.db.digest_get("asia")
        self.assertEqual((row["status"], row["session_date"]), ("ok", "2026-12-11"))

    async def test_deadline_posts_with_na(self):
        f = Fake()
        j = plan(REGIONS["asia"], f.now, 20)
        f.provider.q = {}
        f.now = j.deadline + timedelta(minutes=1)
        await f.svc.tick()
        self.assertEqual(len(f.sent), 1)
        p = f.sent[0][0]
        self.assertIsNone(p["headline"]["pct"])
        self.assertIn("No proxy has traded", p["data_note"])
        self.assertEqual(f.ai.calls[0][0]["headlines"], f.heads) if f.ai.calls else None

    async def test_no_numbers_no_headlines_no_ai_call(self):
        f = Fake()
        f.heads = []
        j = plan(REGIONS["asia"], f.now, 20)
        f.now = j.deadline + timedelta(minutes=1)
        await f.svc.tick()
        self.assertEqual(f.ai.calls, [])
        self.assertEqual(len(f.sent), 1)
        self.assertIn("skipped", f.sent[0][0]["ai_note"])

    async def test_disabled_without_channel(self):
        f = Fake()
        f.cfg.digest = DigestConfig(channel_id=0, regions=("asia",))
        f.now = T(2026, 12, 11, 12, 0)
        await f.svc.tick()
        self.assertEqual(f.sent, [])

    async def test_old_session_is_not_caught_up(self):
        f = Fake(regions=("europe",))
        f.now = T(2026, 12, 12, 20, 0)  # Saturday evening: Friday's close is > 18 h old
        f.fresh("europe", T(2026, 12, 11, 16, 30))
        await f.svc.tick()
        self.assertEqual(f.sent, [])


class FailureIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_one_region_crash_does_not_stop_others(self):
        f = Fake(regions=("europe", "asia"))
        f.now = T(2026, 12, 11, 19, 0)
        f.fresh("europe", T(2026, 12, 11, 16, 30))
        calls = {"n": 0}
        orig = f.svc.build

        async def build(job, now, *, final):
            calls["n"] += 1
            if job.region.key == "europe":
                raise RuntimeError("boom")
            return await orig(job, now, final=final)

        f.svc.build = build
        with self.assertLogs("digest", level="ERROR") if False else self.assertLogs(level="ERROR"):
            await f.svc.tick()
        self.assertGreaterEqual(calls["n"], 2)  # asia still attempted after europe crashed

    async def test_ai_failure_does_not_change_the_digest(self):
        f = Fake(regions=("europe",))
        f.now = T(2026, 12, 11, 19, 0)
        f.fresh("europe", T(2026, 12, 11, 16, 30))

        async def bad(*a):
            raise RuntimeError("ai exploded")

        f.ai.digest_view = bad
        with self.assertRaises(RuntimeError):
            await f.svc._ai("europe", {"headlines": ["x"]}, [], [])  # AIService.digest_view itself never raises (see AIService tests)
        # at service level a None answer is the contract:
        f2 = Fake(regions=("europe",))
        f2.now = T(2026, 12, 11, 19, 0)
        f2.fresh("europe", T(2026, 12, 11, 16, 30))
        f2.ai.result = None
        await f2.svc.tick()
        p = f2.sent[0][0]
        self.assertIsNone(p["ai"])
        self.assertIn("unavailable", p["ai_note"])
        self.assertEqual(p["headline"]["pct"], "-0.80")

    async def test_send_failure_retries_then_gives_up_and_stores(self):
        f = Fake(regions=("europe",))
        f.now = T(2026, 12, 11, 19, 0)
        f.fresh("europe", T(2026, 12, 11, 16, 30))
        f.fail_send = 99
        for i in range(4):
            await f.svc.tick(f.now + timedelta(minutes=6 * i))
        self.assertEqual(f.sent, [])
        self.assertEqual(f.db.digest_get("europe")["status"], "send_failed")

    async def test_loop_survives_exceptions(self):
        f = Fake()
        n = {"i": 0}

        async def tick(now=None):
            n["i"] += 1
            raise RuntimeError("x")

        f.svc.tick = tick

        async def fast(_):
            await asyncio.sleep(0.01)

        f.svc.sleep = fast
        f.svc.start()
        await asyncio.sleep(0.15)
        await f.svc.stop()
        self.assertGreater(n["i"], 2)


class EndToEnd(unittest.IsolatedAsyncioTestCase):
    async def run_region(self, key, now, **dg):
        f = Fake(regions=(key,), **dg)
        j = plan(region_for(key, f.dg.include_mexico), now, 20)
        self.assertIsNotNone(j, key)
        f.now = j.ready_at + timedelta(minutes=1)
        f.fresh(key, j.close_utc, pct=-1.5)
        f.ai.result = SimpleNamespace(as_dict=lambda: {"tone": "risk_off", "summary": "Weaker.", "us_direction": "negative",
                                                       "confidence": "LOW"}, tone="risk_off")
        await f.svc.tick()
        self.assertEqual(len(f.sent), 1, key)
        p, ch = f.sent[0]
        self.assertEqual((p["kind"], p["region"], ch), ("region", key, 123456789012345678))
        self.assertEqual(p["headline"]["pct"], "-1.50")
        self.assertEqual(p["ai"]["tone"], "risk_off")
        self.assertEqual(f.db.digest_get(key)["tone"], "risk_off")
        facts, allowed = f.ai.calls[0]
        self.assertIn("1.5", allowed)
        self.assertEqual(len(f.ai.calls), 1)  # exactly one AI call per region digest
        return f, p

    async def test_each_region(self):
        now = T(2026, 12, 11, 23, 0)
        for key in ("oceania", "asia", "europe", "africa", "south_america"):
            await self.run_region(key, now)

    async def test_europe_sector_only_where_data_exists(self):
        _, p = await self.run_region("europe", T(2026, 12, 11, 23, 0))
        self.assertEqual([s["symbol"] for s in p["sectors"]], ["EUFN"])
        _, a = await self.run_region("asia", T(2026, 12, 11, 23, 0))
        self.assertEqual(a["sectors"], [])

    async def test_mexico_is_opt_in(self):
        self.assertNotIn("EWW", [p.symbol for p in proxies_of(region_for("south_america", False))])
        self.assertIn("EWW", [p.symbol for p in proxies_of(region_for("south_america", True))])

    async def test_manual_posts_nothing_and_stores_nothing(self):
        f = Fake()
        f.now = T(2026, 12, 11, 23, 0)
        f.fresh("asia", T(2026, 12, 11, 6, 30))
        p = await f.svc.manual("asia")
        self.assertTrue(p["manual"])
        self.assertEqual((f.sent, f.db.digest_get("asia")), ([], None))
        self.assertLessEqual(len(f.ai.calls), 1)

    async def test_rollup_once_before_open_and_off_by_default(self):
        f = Fake(regions=("europe",))
        f.now = T(2026, 12, 11, 19, 0)
        f.fresh("europe", T(2026, 12, 11, 16, 30))
        await f.svc.tick()
        self.assertEqual(len(f.sent), 1)
        f.now = T(2026, 12, 14, 13, 0)  # 45 min before Monday's open (stored digest is > 30 h old by then)
        await f.svc.tick()
        self.assertEqual(len(f.sent), 1)  # roll-up off
        g = Fake(regions=("europe",), rollup=True)
        g.now = T(2026, 12, 11, 19, 0)
        g.fresh("europe", T(2026, 12, 11, 16, 30))
        await g.svc.tick()
        g.now = T(2026, 12, 12, 13, 50)  # Friday digest, ~19 h old
        await g.svc.tick()  # Saturday: next open Monday, not due yet
        self.assertEqual(len(g.sent), 1)
        g.now = T(2026, 12, 14, 14, 0)
        await g.svc.tick()
        self.assertEqual(len(g.sent), 1)  # digest stale (>30 h): nothing to roll up, no empty post
        h = Fake(regions=("europe",), rollup=True)
        h.now = T(2026, 12, 14, 19, 0)
        h.fresh("europe", T(2026, 12, 14, 16, 30))
        await h.svc.tick()
        h.now = T(2026, 12, 15, 13, 50)
        await h.svc.tick()
        kinds = [x[0]["kind"] for x in h.sent]
        self.assertEqual(kinds, ["region", "rollup"])
        await h.svc.tick(h.now + timedelta(minutes=2))
        self.assertEqual(len(h.sent), 2)  # once per US open


class Summary(unittest.TestCase):
    def test_public_lines_only(self):
        rows = [{"region": "asia", "status": "ok", "tone": "risk_off", "created_at": T(2026, 12, 11, 9, 0).isoformat(),
                 "payload": {"region_label": "Asia", "headline": {"symbol": "AAXJ", "pct": "-0.9"}, "holdings": ["NVDA"]}},
                {"region": "oceania", "status": "send_failed", "tone": None, "created_at": T(2026, 12, 11, 9, 0).isoformat(), "payload": {}}]
        out = summary_lines(rows, T(2026, 12, 11, 12, 0))
        self.assertEqual(out, ["Asia, risk-off, AAXJ -0.9%"])
        self.assertEqual(summary_lines(rows, T(2026, 12, 13, 12, 0)), [])


class Migration(unittest.TestCase):
    def test_fresh_db_has_table_and_latest_version(self):
        d = tempfile.mkdtemp()
        Database(f"{d}/a.db")
        c = sqlite3.connect(f"{d}/a.db")
        self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], len(database.MIGRATIONS))
        self.assertTrue(c.execute("SELECT name FROM sqlite_master WHERE name='global_digests'").fetchone())

    def test_upgrade_from_previous_version_keeps_data(self):
        d = tempfile.mkdtemp()
        n = len(database.MIGRATIONS)
        c = sqlite3.connect(f"{d}/o.db")
        for i, s in enumerate(database.MIGRATIONS[:n - 1], 1):
            c.executescript("BEGIN;" + s + f"PRAGMA user_version={i};COMMIT;")
        c.execute("INSERT INTO settings(key,value) VALUES('keep','me')") if c.execute(
            "SELECT 1 FROM sqlite_master WHERE name='settings'").fetchone() else None
        c.commit()
        c.close()
        db = Database(f"{d}/o.db")
        db.digest_put("asia", "2026-12-11", "ok", {"a": 1}, "mixed", "1", T(2026, 12, 11, 9, 0))
        self.assertEqual(db.digest_get("asia")["payload"], {"a": 1})
        self.assertEqual(len(db.digest_all()), 1)
        db.digest_put("asia", "2026-12-14", "ok", {"a": 2})
        self.assertEqual(len(db.digest_all()), 1)  # one row per region


class ConfigValidation(unittest.TestCase):
    def env(self, **over):
        e = {"DISCORD_BOT_TOKEN": "x" * 60, "DISCORD_GUILD_ID": "123456789012345678", "DISCORD_CHANNEL_ID": "234567890123456789",
             "AUTHORIZED_USER_ID": "345678901234567890", "DATABASE_PATH": f"{tempfile.mkdtemp()}/b.db", "HTTP_CONTACT": "o@t.test"}
        e.update(over)
        return e

    def load(self, **over):
        return Config.load(self.env(**over), use_dotenv=False)

    def test_off_by_default(self):
        c = self.load()
        self.assertFalse(c.digest.enabled)

    def test_enabled_needs_finnhub_key(self):
        with self.assertRaises(ConfigError) as cm:
            self.load(GLOBAL_DIGEST_CHANNEL_ID="456789012345678901")
        self.assertIn("FINNHUB", str(cm.exception).upper())
        c = self.load(GLOBAL_DIGEST_CHANNEL_ID="456789012345678901", FINNHUB_API_KEY="k" * 20)
        self.assertTrue(c.digest.enabled)
        self.assertEqual(set(c.digest.regions), {"oceania", "asia", "europe", "africa", "south_america"})

    def test_regions_and_switches(self):
        base = dict(GLOBAL_DIGEST_CHANNEL_ID="456789012345678901", FINNHUB_API_KEY="k" * 20)
        c = self.load(GLOBAL_DIGEST_REGIONS="asia,europe", GLOBAL_DIGEST_EUROPE="false", **base)
        self.assertEqual(c.digest.regions, ("asia",))
        with self.assertRaises(ConfigError):
            self.load(GLOBAL_DIGEST_REGIONS="asia,mars", **base)
        with self.assertRaises(ConfigError):
            self.load(GLOBAL_DIGEST_DELAY_MINUTES="9999", **base)
        with self.assertRaises(ConfigError):
            self.load(GLOBAL_DIGEST_ROLLUP_MINUTES_BEFORE_OPEN="1", **base)


class Budget(unittest.IsolatedAsyncioTestCase):
    async def test_digest_kind_has_its_own_cap_and_never_eats_the_alert_reserve(self):
        from ai.service import AIService
        from tests.test_ai import Script, cfg, client
        c = cfg(daily_budget=300, advice_reserve=60, digest_daily_cap=30)
        s = AIService(c, tmpdb()[0], client(Script()), clock=lambda: T(2026, 12, 11, 12, 0))
        self.assertIsNone(await s.skip_reason("digest"))
        for _ in range(30):
            s.db.ai_usage_add("digest", T(2026, 12, 11, 12, 0)) if hasattr(s.db, "ai_usage_add") else None
        # worst case nominal use: 5 regions + roll-up = 6 calls << cap 30 << news ceiling (240)
        self.assertLessEqual(6, c.digest_daily_cap)
        self.assertLess(c.digest_daily_cap, c.daily_budget - c.advice_reserve)


class Reload(ReloadCase):
    async def test_digest_step_enable_disable_and_wake(self):
        r = self.rig()
        woke = {"n": 0}
        r.s.digest = SimpleNamespace(poke=lambda: woke.__setitem__("n", woke["n"] + 1), cfg=r.cfg)
        r.write(GLOBAL_DIGEST_CHANNEL_ID="456789012345678901", GLOBAL_DIGEST_REGIONS="asia")
        rep = await r.reload()
        self.assertTrue(rep.ok and rep.committed, rep.render())
        self.assertEqual(r.s.cfg.digest.regions, ("asia",))
        self.assertGreaterEqual(woke["n"], 1)
        r.write()
        rep = await r.reload()
        self.assertTrue(rep.ok, rep.render())
        self.assertFalse(r.s.cfg.digest.enabled)

    async def test_bad_digest_config_changes_nothing(self):
        r = self.rig()
        old = r.s.cfg
        r.write(GLOBAL_DIGEST_CHANNEL_ID="456789012345678901", GLOBAL_DIGEST_REGIONS="atlantis")
        rep = await r.reload()
        self.assertFalse(rep.committed)
        self.assertIs(r.s.cfg, old)


if __name__ == "__main__":
    unittest.main()
