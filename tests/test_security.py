import unittest
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from config import Config
from database import Database
from security.service import SecurityService
from tests.helpers import tmpdb
from tests.test_core import GOOD

AUTH_GUILD, OWNER, OTHER_USER = 123456789012345678, 345678901234567890, 5
EVIL = 111222333444555666
T0 = datetime(2026, 10, 20, 14, 0, tzinfo=timezone.utc)


@dataclass
class G:
    id: int
    name: str = "Evil Server"
    member_count: int = 42
    owner_id: int = 777


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


def make(db=None, **env):
    cfg = Config.load({**GOOD, "SECURITY_ALERT_CHANNEL_ID": "1565037633019707646", "SECURITY_REMINDER_SECONDS": "3600", **env},
                      use_dotenv=False)
    clock = Clock()
    return SecurityService(cfg, db or tmpdb()[0], clock), clock


class Sender:
    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    async def __call__(self, row):
        if self.fail:
            raise RuntimeError("Missing Access to security channel")
        self.rows.append(row)
        return f"msg-{len(self.rows)}"


class Detection(unittest.IsolatedAsyncioTestCase):
    async def test_authorized_guild_is_excluded(self):
        svc, _ = make()
        send = Sender()
        self.assertIsNone(await svc.process_guild(G(AUTH_GUILD, "Home"), "join", send))
        self.assertEqual((send.rows, svc.db.security_guilds(), svc.db.security_recent_log()), ([], [], []))

    async def test_unauthorized_guild_is_recorded_and_alerted(self):
        svc, _ = make()
        send = Sender()
        det = await svc.process_guild(G(EVIL), "join", send)
        self.assertTrue(det.created)
        (row,) = svc.db.security_guilds()
        self.assertEqual((row["guild_id"], row["name"], row["member_count"], row["owner_id"], row["source"], row["status"]),
                         (str(EVIL), "Evil Server", 42, "777", "join", "pending"))
        self.assertEqual((row["alert_status"], row["alert_message_id"]), ("sent", "msg-1"))
        self.assertIn("no changes", row["action_taken"])
        self.assertIn("unauthorized_guild_detected", [e["event"] for e in svc.db.security_recent_log()])
        self.assertEqual(len(send.rows), 1)
        self.assertEqual(send.rows[0]["guild_id"], str(EVIL))  # alert carries name/id/time/action via the row

    async def test_alert_deduplication_reminder_and_restart(self):
        db, path = tmpdb()
        svc, clock = make(db)
        send = Sender()
        await svc.process_guild(G(EVIL), "join", send)
        for _ in range(3):  # repeated events and startup sweeps do not flood the channel
            await svc.process_guild(G(EVIL), "join", send)
            await svc.process_guild(G(EVIL), "startup", send)
        self.assertEqual(len(send.rows), 1)
        clock.t += timedelta(hours=2)  # still pending after the reminder interval: exactly one reminder
        await svc.process_guild(G(EVIL), "startup", send)
        await svc.process_guild(G(EVIL), "startup", send)
        self.assertEqual(len(send.rows), 2)
        db.close()
        svc2, _ = make(Database(path))  # restart: history persisted, no duplicate alert
        svc2.clock = clock
        await svc2.process_guild(G(EVIL), "startup", send)
        self.assertEqual(len(send.rows), 2)

    async def test_failed_alert_is_exposed_and_retried(self):
        svc, _ = make()
        bad = Sender(fail=True)
        await svc.process_guild(G(EVIL), "join", bad)  # must not raise
        row = svc.db.security_guild(EVIL)
        self.assertEqual((row["alert_status"], row["alert_attempts"]), ("failed", 1))
        self.assertIn("Missing Access", row["alert_error"])
        self.assertIn("Missing Access", svc.db.get_setting("health.security_channel"))  # shown by /security status
        self.assertIn("alert_failed", [e["event"] for e in svc.db.security_recent_log()])
        good = Sender()
        self.assertEqual(await svc.retry_pending(good), 1)
        self.assertEqual((svc.db.security_guild(EVIL)["alert_status"], svc.db.get_setting("health.security_channel")), ("sent", ""))
        self.assertEqual(await svc.retry_pending(good), 0)

    async def test_rejoin_after_leave_is_a_new_event_and_dismissed_stays_quiet(self):
        svc, _ = make()
        send = Sender()
        await svc.process_guild(G(EVIL), "join", send)

        async def leaver():
            return None

        ok, _m = await svc.perform_leave(EVIL, OWNER, AUTH_GUILD, leaver)
        self.assertTrue(ok)
        await svc.process_guild(G(EVIL), "join", send)  # added back
        self.assertEqual((len(send.rows), svc.db.security_guild(EVIL)["status"]), (2, "pending"))
        svc.dismiss(EVIL, OWNER, AUTH_GUILD)
        await svc.process_guild(G(EVIL), "startup", send)
        self.assertEqual(len(send.rows), 2)

    async def test_removal_events(self):
        svc, _ = make()
        await svc.process_guild(G(EVIL), "join", Sender())
        svc.mark_removed(EVIL)
        self.assertEqual((svc.db.security_guild(EVIL)["status"], svc.db.security_guild(EVIL)["present"]), ("removed", 0))
        svc.mark_removed(AUTH_GUILD)
        self.assertIn("authorized_guild_removed", [e["event"] for e in svc.db.security_recent_log()])


class Actions(unittest.IsolatedAsyncioTestCase):
    async def test_actor_validation_is_strict_and_server_side(self):
        svc, _ = make()
        self.assertTrue(svc.actor_allowed(OWNER, AUTH_GUILD))
        self.assertFalse(svc.actor_allowed(OTHER_USER, AUTH_GUILD))  # wrong user
        self.assertFalse(svc.actor_allowed(OWNER, EVIL))  # right user, wrong guild
        self.assertFalse(svc.actor_allowed(OWNER, None))  # DM
        noid, _ = make(**{"AUTHORIZED_USER_ID": ""})
        self.assertFalse(noid.actor_allowed(OWNER, AUTH_GUILD))  # no explicit authorized user: security actions disabled

    async def test_unauthorized_user_cannot_leave_or_dismiss(self):
        svc, _ = make()
        await svc.process_guild(G(EVIL), "join", Sender())
        calls = []

        async def leaver():
            calls.append(1)

        for user, gid in ((OTHER_USER, AUTH_GUILD), (OWNER, EVIL), (OWNER, None)):
            ok, _m = await svc.perform_leave(EVIL, user, gid, leaver)
            self.assertFalse(ok)
            self.assertFalse(svc.dismiss(EVIL, user, gid)[0])
        self.assertEqual((calls, svc.db.security_guild(EVIL)["status"]), ([], "pending"))
        self.assertGreaterEqual([e["event"] for e in svc.db.security_recent_log(20)].count("action_denied"), 3)

    async def test_confirmed_leave_succeeds_and_is_logged(self):
        svc, _ = make()
        await svc.process_guild(G(EVIL), "join", Sender())
        calls = []

        async def leaver():
            calls.append(1)

        ok, msg = await svc.perform_leave(EVIL, OWNER, AUTH_GUILD, leaver)
        row = svc.db.security_guild(EVIL)
        self.assertEqual((ok, calls, row["status"], row["present"], row["resolved_by"]), (True, [1], "left", 0, str(OWNER)))
        events = [e["event"] for e in svc.db.security_recent_log(20)]
        self.assertIn("leave_requested", events)
        self.assertIn("leave_succeeded", events)

    async def test_failed_leave_is_reported_and_logged(self):
        svc, _ = make()
        await svc.process_guild(G(EVIL), "join", Sender())

        async def leaver():
            raise RuntimeError("Forbidden")

        ok, msg = await svc.perform_leave(EVIL, OWNER, AUTH_GUILD, leaver)
        self.assertFalse(ok)
        self.assertIn("Forbidden", msg)
        self.assertEqual(svc.db.security_guild(EVIL)["status"], "pending")
        self.assertIn("leave_failed", [e["event"] for e in svc.db.security_recent_log(20)])

    async def test_bot_never_leaves_the_authorized_server(self):
        svc, _ = make()
        calls = []

        async def leaver():
            calls.append(1)

        self.assertFalse(svc.can_leave(AUTH_GUILD)[0])
        ok, msg = await svc.perform_leave(AUTH_GUILD, OWNER, AUTH_GUILD, leaver)
        self.assertEqual((ok, calls), (False, []))
        self.assertIn("authorized server", msg)
        self.assertIn("leave_refused", [e["event"] for e in svc.db.security_recent_log()])

    async def test_dismiss_by_authorized_user(self):
        svc, _ = make()
        await svc.process_guild(G(EVIL), "join", Sender())
        ok, _m = svc.dismiss(EVIL, OWNER, AUTH_GUILD)
        self.assertEqual((ok, svc.db.security_guild(EVIL)["status"]), (True, "dismissed"))


if __name__ == "__main__":
    unittest.main()
