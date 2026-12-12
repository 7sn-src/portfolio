import io
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from bot import RedactFilter
from scripts.configure_env import main as configure_main, merge_env, validate

TOKEN = "MTIzNDU2Nzg5MDEyMzQ1Njc4.GabcDE.abcdefghijklmnopqrstuvwxyz0123456789"
KEY = "abcdefghij0123456789abcdefghij0123456789"
SRC = (f"# my settings\nDISCORD_BOT_TOKEN={TOKEN}\nDISCORD_GUILD_ID=123456789012345678\nDISCORD_CHANNEL_ID=234567890123456789\n"
       f"AUTHORIZED_USER_ID=345678901234567890\nFINNHUB_API_KEY={KEY}\nRISK_POLL_INTERVAL_SECONDS=60\n")


def run(args):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = configure_main(args)
    return code, buf.getvalue()


class Configurator(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.src, self.target = self.d / "up.env", self.d / ".env"

    def test_fresh_target_is_a_verbatim_copy_and_private(self):
        self.src.write_text(SRC)
        code, out = run([str(self.src), "--target", str(self.target)])
        self.assertEqual(code, 0)
        self.assertEqual(self.target.read_text(), SRC)  # values and comments unchanged
        self.assertEqual(oct(os.stat(self.target).st_mode & 0o777), "0o600")
        self.assertEqual(list(self.d.glob(".env.bak*")), [])  # nothing to back up

    def test_never_prints_secrets(self):
        self.src.write_text(SRC)
        _, out = run([str(self.src), "--target", str(self.target)])
        for secret in (TOKEN, KEY, "345678901234567890", "123456789012345678"):
            self.assertNotIn(secret, out)

    def test_backup_preserve_unrelated_and_never_blank_a_credential(self):
        self.target.write_text(f"DISCORD_BOT_TOKEN={TOKEN}\nFINNHUB_API_KEY={KEY}\nMY_OWN_SETTING=keepme\nSTOCKTRAK_MODE=csv\n")
        blank = SRC.replace(TOKEN, "").replace(KEY, "") + "STOCKTRAK_MODE=browser\n"
        self.src.write_text(blank)
        code, out = run([str(self.src), "--target", str(self.target)])
        new = self.target.read_text()
        self.assertIn(f"DISCORD_BOT_TOKEN={TOKEN}", new)  # existing real credentials survive an empty replacement
        self.assertIn(f"FINNHUB_API_KEY={KEY}", new)
        self.assertIn("MY_OWN_SETTING=keepme", new)  # unrelated variable untouched
        self.assertIn("STOCKTRAK_MODE=browser", new)  # ordinary values are updated from the source
        self.assertEqual(len(list(self.d.glob(".env.bak-*"))), 1)
        self.assertIn("Kept existing credentials", out)
        self.assertNotIn(TOKEN, out)
        self.assertEqual(code, 0)

    def test_missing_and_invalid_values_are_reported_not_invented(self):
        bad = SRC.replace(KEY, "").replace("DISCORD_CHANNEL_ID=234567890123456789", "DISCORD_CHANNEL_ID=12ab")
        self.src.write_text(bad)
        code, out = run([str(self.src), "--target", str(self.target), "--dry-run"])
        self.assertEqual(code, 1)
        self.assertIn("FINNHUB_API_KEY is missing", out)
        self.assertIn("DISCORD_CHANNEL_ID is not a valid Discord ID", out)
        self.assertFalse(self.target.exists())  # dry run writes nothing
        self.assertEqual(run([str(self.d / "nope.env")])[0], 2)  # missing source: stop, touch nothing

    def test_validate_uses_the_real_config_loader(self):
        self.assertTrue(all(level == "ok" for level, _ in validate(SRC)))
        broken = validate(SRC.replace("RISK_POLL_INTERVAL_SECONDS=60", "RISK_POLL_INTERVAL_SECONDS=1\nRISK_ENABLED=true"))
        self.assertTrue(any(level == "INVALID" and "Config.load" in msg for level, msg in broken))
        self.assertFalse(any(TOKEN in m or KEY in m for _, m in broken))


class Redaction(unittest.TestCase):
    def test_secrets_masked_in_messages_and_tracebacks(self):
        stream = io.StringIO()
        h = logging.StreamHandler(stream)
        h.addFilter(RedactFilter(TOKEN, KEY))
        lg = logging.getLogger("redaction-test")
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
        lg.propagate = False
        lg.info("token %s and key %s", TOKEN, KEY)
        try:
            raise RuntimeError(f"request failed with {KEY}")
        except RuntimeError:
            lg.exception("boom with %s", TOKEN)
        out = stream.getvalue()
        self.assertNotIn(TOKEN, out)
        self.assertNotIn(KEY, out)
        self.assertIn("***", out)


class RepoHygiene(unittest.TestCase):
    ROOT = Path(__file__).resolve().parent.parent

    def test_env_example_is_placeholders_only(self):
        from dotenv import dotenv_values
        import re
        for k, v in dotenv_values(self.ROOT / ".env.example").items():
            if v and re.search(r"(TOKEN|KEY|SECRET|PASSWORD|COOKIE)", k, re.I):
                self.assertTrue(v.startswith("put-your"), k)

    def test_gitignore_excludes_env_files_and_runtime_state(self):
        lines = (self.ROOT / ".gitignore").read_text().split()
        for needed in (".env", ".env.*", "!.env.example", "*.db", "data/*", "browser_profile/"):
            self.assertIn(needed, lines)


if __name__ == "__main__":
    unittest.main()
