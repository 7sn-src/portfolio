"""/reload - re-read .env, stocks data, risk rules, AI chain, market data, sources and scheduler timing without a restart.
Restricted to the authorized user (the same check as the other admin commands); the reply is ephemeral and never contains
a secret value (only variable names, counts and what changed). The work is done by `reloader.reload_all`."""
from __future__ import annotations

import logging

import discord
from discord import app_commands

from config import live_cfg
from discord_app.auth import authorize
from reloader import reload_all
from text import sanitize_for_discord, truncate

log = logging.getLogger("reload")


def register(tree: app_commands.CommandTree, services) -> None:
    cfg = live_cfg(services)  # follows /reload
    guild = discord.Object(id=cfg.guild_id)

    @tree.command(name="reload", description="Reload .env, stocks data, scheduler and AI without restarting the bot", guild=guild)
    async def reload_(inter: discord.Interaction):
        owner = inter.guild.owner_id if inter.guild else None
        if not authorize(cfg, inter.user.id, inter.guild_id, admin=True, guild_owner_id=owner):
            return await inter.response.send_message("You are not authorized to use this command here.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        log.info("Reload requested by user %s", inter.user.id)
        report = await reload_all(services)
        await inter.followup.send(truncate(sanitize_for_discord(report.render()), 1900), ephemeral=True)
