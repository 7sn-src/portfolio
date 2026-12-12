"""/global digest REGION - build one region's latest close digest on demand. Authorized user only, ephemeral: nothing is posted to
the channel and nothing is stored (the scheduled digest stays the canonical one). It costs at most one AI request."""
from __future__ import annotations

import discord
from discord import app_commands

from config import DIGEST_REGION_KEYS, live_cfg
from discord_app.auth import authorize
from discord_app.embeds import build_digest_embed

LABELS = {"oceania": "Oceania (ASX)", "asia": "Asia (Tokyo, HK, Shanghai, Seoul, NSE)", "europe": "Europe (London, Frankfurt, Paris)",
          "africa": "Africa (JSE)", "south_america": "South America (B3)"}


def register(tree: app_commands.CommandTree, services) -> None:
    cfg = live_cfg(services)  # follows /reload
    group = app_commands.Group(name="global", description="Global market-close digests (advice only)", guild_ids=[cfg.guild_id])

    @group.command(name="digest", description="Build a region's latest market-close digest now (only you see it)")
    @app_commands.describe(region="Region to summarise")
    @app_commands.choices(region=[app_commands.Choice(name=LABELS[k], value=k) for k in DIGEST_REGION_KEYS])
    async def global_digest(inter: discord.Interaction, region: app_commands.Choice[str]):
        owner = inter.guild.owner_id if inter.guild else None
        if not authorize(cfg, inter.user.id, inter.guild_id, admin=True, guild_owner_id=owner):
            return await inter.response.send_message("You are not authorized to use this command here.", ephemeral=True)
        svc = getattr(services, "digest", None)
        if svc is None or getattr(services, "provider", None) is None:
            return await inter.response.send_message(
                "Global digests need a market-data key (FINNHUB_API_KEY) and a restart if the key was added after start.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            payload = await svc.manual(region.value)
        except Exception:  # noqa: BLE001
            return await inter.followup.send("The digest could not be built (see the bot log).", ephemeral=True)
        if payload is None:
            return await inter.followup.send("No recent trading session found for that region (the last 4 days were weekends or holidays).", ephemeral=True)
        await inter.followup.send(embed=build_digest_embed(payload), ephemeral=True)

    tree.add_command(group)
