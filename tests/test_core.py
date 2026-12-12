import unittest
from datetime import datetime, timezone

from config import Config, ConfigError
from discord_app.auth import authorize
from models import normalize_ticker
from text import canonical_url, fmt_bahrain, headline_hash, sanitize_for_discord

GOOD = {"DISCORD_BOT_TOKEN": "tok", "DISCORD_GUILD_ID": "123456789012345678",
        "DISCORD_CHANNEL_ID": "234567890123456789", "AUTHORIZED_USER_ID": "345678901234567890"}


class Normalisation(unittest.TestCase):
    def test_ticker_normalisation(self):
        self.assertEqual(normalize_ticker(" $msft "), "MSFT")
        self.assertEqual(normalize_ticker("brk.b"), "BRK-B")
        self.assertEqual(normalize_ticker("BRK/B"), "BRK-B")
        for bad in ("", None, "123", "TOOLONGTICKER", "A B!", "<@123>"):
            self.assertIsNone(normalize_ticker(bad), bad)

    def test_canonical_url_and_hash(self):
        a = canonical_url("HTTP://www.Example.com/a/b/?utm_source=x&id=2&fbclid=z#frag")
        self.assertEqual(a, "https://example.com/a/b?id=2")
        self.assertIsNone(canonical_url("javascript:alert(1)"))
        self.assertEqual(headline_hash("Apple beats earnings - Reuters"), headline_hash("Apple beats  EARNINGS | CNBC"))

    def test_sanitize_blocks_mentions(self):
        s = sanitize_for_discord("hi @everyone @here <@123> <@&9>\x00")
        self.assertNotIn("@everyone", s)
        self.assertNotIn("<@123>", s)
        self.assertNotIn("\x00", s)

    def test_bahrain_time(self):
        self.assertEqual(fmt_bahrain(datetime(2026, 10, 23, 7, 30, tzinfo=timezone.utc)), "2026-10-23 10:30 AST")
        self.assertEqual(fmt_bahrain(datetime(2026, 10, 23, 7, 30)), "2026-10-23 10:30 AST")  # naive = UTC


class ConfigAndAuth(unittest.TestCase):
    def test_valid(self):
        c = Config.load(GOOD, use_dotenv=False)
        self.assertEqual((c.guild_id, c.channel_id, c.authorized_user_id), (123456789012345678, 234567890123456789, 345678901234567890))
        self.assertEqual(c.news_interval, 300)
        self.assertNotIn("tok", repr(c))

    def test_missing_secrets(self):
        with self.assertRaises(ConfigError) as cm:
            Config.load({}, use_dotenv=False)
        self.assertIn("DISCORD_BOT_TOKEN", str(cm.exception))
        self.assertIn("DISCORD_GUILD_ID", str(cm.exception))
        with self.assertRaises(ConfigError):
            Config.load({**GOOD, "DISCORD_BOT_TOKEN": "put-your-bot-token-here"}, use_dotenv=False)

    def test_bad_values(self):
        for k, v in (("NEWS_POLL_INTERVAL_SECONDS", "5"), ("DISCORD_GUILD_ID", "abc"), ("STOCKTRAK_MODE", "x"),
                     ("EXTRA_FEEDS", "nourl")):
            with self.assertRaises(ConfigError, msg=k):
                Config.load({**GOOD, k: v}, use_dotenv=False)

    def test_authorization(self):
        c = Config.load(GOOD, use_dotenv=False)
        owner, other, g = 345678901234567890, 5, 123456789012345678
        self.assertTrue(authorize(c, owner, g, admin=True))
        self.assertFalse(authorize(c, other, g, admin=True))
        self.assertFalse(authorize(c, owner, 999, admin=True))      # wrong guild
        self.assertTrue(authorize(c, other, g, admin=False))        # public read-only command
        self.assertFalse(authorize(c, other, None, admin=False))    # DMs rejected
        strict = Config.load({**GOOD, "WHITELIST_ALL_COMMANDS": "true"}, use_dotenv=False)
        self.assertFalse(authorize(strict, other, g, admin=False))
        self.assertTrue(authorize(strict, owner, g, admin=False))
        noid = Config.load({k: v for k, v in GOOD.items() if k != "AUTHORIZED_USER_ID"}, use_dotenv=False)
        self.assertTrue(authorize(noid, 7, g, admin=True, guild_owner_id=7))
        self.assertFalse(authorize(noid, 8, g, admin=True, guild_owner_id=7))


if __name__ == "__main__":
    unittest.main()
