"""Pure authorization logic (no discord import, fully unit-tested)."""
from __future__ import annotations

from config import Config


def authorize(cfg: Config, user_id: int, guild_id: int | None, *, admin: bool,
              guild_owner_id: int | None = None) -> bool:
    if guild_id != cfg.guild_id:  # commands only work in the configured server
        return False
    if cfg.authorized_user_id is not None:
        whitelisted = user_id == cfg.authorized_user_id
    else:  # no explicit user configured: fall back to the server owner
        whitelisted = guild_owner_id is not None and user_id == guild_owner_id
    if admin or cfg.whitelist_all:
        return whitelisted
    return True
