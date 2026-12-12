"""Unauthorized-server detection, alert deduplication, review/leave decisions (discord-free, unit-tested).

Safety rules enforced here (not only in the UI): only AUTHORIZED_USER_ID, acting inside the authorized guild, may
review or request a leave; the authorized guild can never be left; the bot never modifies anything in a foreign guild
(this module has no operation that could - the only action is `leave`)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from config import Config
from database import Database
from text import iso, parse_iso, utcnow

log = logging.getLogger("security")
DEFAULT_ACTION = "Flagged and logged. The bot has made no changes in that server and is awaiting authorized review."


@dataclass
class Detection:
    guild_id: int
    created: bool
    should_alert: bool
    row: dict


class SecurityService:
    def __init__(self, cfg: Config, db: Database, clock: Callable[[], datetime] = utcnow):
        self.cfg, self.db, self.clock = cfg, db, clock

    @property
    def authorized_guild_id(self) -> int:
        return self.cfg.guild_id

    def is_authorized_guild(self, guild_id: int) -> bool:
        return int(guild_id) == self.authorized_guild_id

    # ----------------------------------------------------------------- actors
    def actor_allowed(self, user_id: int, guild_id: int | None) -> bool:
        """Strict, server-side check for every security action (no owner fallback: leaving a guild is consequential)."""
        return (self.cfg.authorized_user_id is not None and int(user_id) == self.cfg.authorized_user_id
                and guild_id is not None and int(guild_id) == self.authorized_guild_id)

    def deny(self, user_id: int, guild_id: int | None, what: str) -> None:
        self.db.security_log_add("action_denied", None, user_id, f"{what} (interaction guild {guild_id})", self.clock())
        log.warning("Denied security action %s by user %s", what, user_id)

    def can_leave(self, guild_id: int) -> tuple[bool, str]:
        if self.is_authorized_guild(guild_id):
            return False, "That is the authorized server: the bot never leaves it through these commands."
        return True, ""

    # -------------------------------------------------------------- detection
    def record_guild(self, guild_id: int, name: str | None, member_count: int | None, owner_id: int | None,
                     source: str) -> Detection | None:
        """None for the authorized guild. Otherwise persist/refresh the flagged guild and decide whether to alert."""
        if self.is_authorized_guild(guild_id):
            return None
        now = self.clock()
        info = {"name": (name or "")[:100], "member_count": member_count,
                "owner_id": None if owner_id is None else str(owner_id), "last_seen_at": iso(now), "present": 1}
        row = self.db.security_guild(guild_id)
        if row is None:
            self.db.security_save_guild(guild_id, {**info, "source": source, "status": "pending", "alert_status": "needed",
                                                   "action_taken": DEFAULT_ACTION}, now)
            self.db.security_log_add("unauthorized_guild_detected", guild_id, None, f"{source}: {info['name']}", now)
            log.warning("Unauthorized guild detected: %s (%s) via %s", info["name"], guild_id, source)
            return Detection(guild_id, True, True, self.db.security_guild(guild_id))
        should = False
        extra: dict = {}
        if row["status"] in ("left", "removed"):  # bot is back in a flagged guild: a new event
            extra = {"status": "pending", "alert_status": "needed", "alert_message_id": None, "alerted_at": None,
                     "alert_attempts": 0, "resolved_at": None, "resolved_by": None, "source": source,
                     "action_taken": DEFAULT_ACTION}
            self.db.security_log_add("unauthorized_guild_rejoined", guild_id, None, info["name"], now)
            should = True
        elif row["status"] == "pending":
            if row["alert_status"] != "sent":
                should = True  # earlier alert never reached the channel: retry
            elif row["alerted_at"] and now - parse_iso(row["alerted_at"]) >= timedelta(seconds=self.cfg.security_reminder_seconds):
                should = True  # at most one reminder per interval while still pending
        # status 'dismissed' (kept by the authorized user): never re-alert
        self.db.security_save_guild(guild_id, {**info, **extra}, now)
        return Detection(guild_id, False, should, self.db.security_guild(guild_id))

    def alert_sent(self, guild_id: int, message_id: str | None) -> None:
        now = self.clock()
        self.db.security_save_guild(guild_id, {"alert_status": "sent", "alert_message_id": message_id,
                                               "alerted_at": iso(now), "alert_error": None}, now)
        self.db.security_log_add("alert_sent", guild_id, None, f"message {message_id}", now)
        self.db.set_setting("health.security_channel", "")

    def alert_failed(self, guild_id: int, error: str) -> None:
        now = self.clock()
        row = self.db.security_guild(guild_id) or {}
        self.db.security_save_guild(guild_id, {"alert_status": "failed", "alert_error": error[:300],
                                               "alert_attempts": (row.get("alert_attempts") or 0) + 1}, now)
        self.db.security_log_add("alert_failed", guild_id, None, error, now)
        self.db.set_setting("health.security_channel", error[:300])
        log.error("Security alert for guild %s could not be delivered: %s", guild_id, error)

    async def process_guild(self, guild, source: str, send_alert: Callable[[dict], Awaitable[str | None]]) -> Detection | None:
        """`guild` is duck-typed (id, name, member_count, owner_id). Never raises: failures are recorded."""
        det = self.record_guild(guild.id, getattr(guild, "name", None), getattr(guild, "member_count", None),
                                getattr(guild, "owner_id", None), source)
        if det and det.should_alert:
            try:
                self.alert_sent(guild.id, await send_alert(det.row))
            except Exception as e:  # noqa: BLE001
                self.alert_failed(guild.id, f"{type(e).__name__}: {e}")
        return det

    async def retry_pending(self, send_alert: Callable[[dict], Awaitable[str | None]]) -> int:
        n = 0
        for row in self.db.security_guilds("status='pending' AND alert_status!='sent' AND present=1"):
            try:
                self.alert_sent(int(row["guild_id"]), await send_alert(row))
                n += 1
            except Exception as e:  # noqa: BLE001
                self.alert_failed(int(row["guild_id"]), f"{type(e).__name__}: {e}")
        return n

    def mark_removed(self, guild_id: int) -> None:
        if self.is_authorized_guild(guild_id):
            self.db.security_log_add("authorized_guild_removed", guild_id, None, "bot was removed from the authorized guild", self.clock())
            return
        row = self.db.security_guild(guild_id)
        if row:
            fields = {"present": 0}
            if row["status"] == "pending":
                fields.update(status="removed", resolved_at=iso(self.clock()), action_taken="Bot is no longer a member (removed or left).")
            self.db.security_save_guild(guild_id, fields, self.clock())
            self.db.security_log_add("bot_removed_from_guild", guild_id, None, row.get("name") or "", self.clock())

    # ---------------------------------------------------------------- decisions
    def dismiss(self, guild_id: int, actor_id: int, context_guild_id: int | None) -> tuple[bool, str]:
        if not self.actor_allowed(actor_id, context_guild_id):
            self.deny(actor_id, context_guild_id, f"dismiss {guild_id}")
            return False, "Not authorized."
        now = self.clock()
        self.db.security_save_guild(guild_id, {"status": "dismissed", "resolved_at": iso(now), "resolved_by": str(actor_id),
                                               "action_taken": "Reviewed by authorized user: bot kept for now."}, now)
        self.db.security_log_add("review_dismissed", guild_id, actor_id, "kept without leaving", now)
        return True, "Marked as reviewed. The bot stays in that server and will not alert about it again."

    async def perform_leave(self, guild_id: int, actor_id: int, context_guild_id: int | None,
                            leaver: Callable[[], Awaitable[None]]) -> tuple[bool, str]:
        """Re-validates everything server-side, then leaves (the ONLY action taken in a foreign guild)."""
        now = self.clock()
        if not self.actor_allowed(actor_id, context_guild_id):
            self.deny(actor_id, context_guild_id, f"leave {guild_id}")
            return False, "Not authorized."
        ok, why = self.can_leave(guild_id)
        if not ok:
            self.db.security_log_add("leave_refused", guild_id, actor_id, why, now)
            return False, why
        self.db.security_log_add("leave_requested", guild_id, actor_id, "confirmed by authorized user", now)
        try:
            await leaver()
        except Exception as e:  # noqa: BLE001
            detail = f"{type(e).__name__}: {e}"[:300]
            self.db.security_save_guild(guild_id, {"action_taken": f"Leave attempt failed: {detail}"}, now)
            self.db.security_log_add("leave_failed", guild_id, actor_id, detail, now)
            return False, f"Could not leave the server: {detail}"
        self.db.security_save_guild(guild_id, {"status": "left", "present": 0, "resolved_at": iso(now),
                                               "resolved_by": str(actor_id),
                                               "action_taken": "Bot left the server at the authorized user's confirmed request."}, now)
        self.db.security_log_add("leave_succeeded", guild_id, actor_id, "", now)
        return True, "The bot has left that server."
