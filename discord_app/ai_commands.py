"""/ai status - is the AI assistant on, how many free requests are used today, are the keys healthy.
Read-only; restricted to the authorized user. The AI itself has no commands: it only adds text to alerts and news."""
from __future__ import annotations

import discord
from discord import app_commands

from config import live_cfg
from discord_app.auth import authorize
from text import sanitize_for_discord, truncate


def register(tree: app_commands.CommandTree, services) -> None:
    cfg = live_cfg(services)  # follows /reload
    group = app_commands.Group(name="ai", description="AI assistant status (advice only)", guild_ids=[cfg.guild_id])

    @group.command(name="status", description="AI assistant: on/off, requests used today, key health")
    async def ai_status(inter: discord.Interaction):
        owner = inter.guild.owner_id if inter.guild else None
        if not authorize(cfg, inter.user.id, inter.guild_id, admin=True, guild_owner_id=owner):
            return await inter.response.send_message("You are not authorized to use this command here.", ephemeral=True)
        svc = getattr(services, "ai", None)
        lines = await svc.status_lines() if svc else ["AI assistant: OFF (no provider key such as GROQ_API_KEY / GEMINI_API_KEY / OPENROUTER_API_KEY, or AI_ENABLED=false)."]
        await inter.response.send_message(truncate(sanitize_for_discord("\n".join(lines)), 1900), ephemeral=True)

    tree.add_command(group)
