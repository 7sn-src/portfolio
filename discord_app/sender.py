from __future__ import annotations

import logging

import discord

from config import Config
from database import Database
from discord_app.embeds import build_embed
from news.matching import is_earnings

log = logging.getLogger("discord.sender")
NO_MENTIONS = discord.AllowedMentions.none()


class ChannelCheckError(RuntimeError):
    pass


class DiscordSender:
    def __init__(self, client: discord.Client, cfg: Config, db: Database):
        self.client, self.cfg, self.db = client, cfg, db

    async def channel(self, channel_id: int | None = None) -> discord.abc.Messageable:
        cid = channel_id or self.cfg.channel_id
        ch = self.client.get_channel(cid)
        if ch is None:
            try:
                ch = await self.client.fetch_channel(cid)
            except discord.DiscordException as e:
                raise ChannelCheckError(f"Cannot access channel {cid}: {e}") from e
        guild = getattr(ch, "guild", None)
        if guild is None or guild.id != self.cfg.guild_id:
            raise ChannelCheckError(f"Channel {cid} does not belong to the configured guild.")
        perms = ch.permissions_for(guild.me)
        missing = [n for n, ok in (("View Channel", perms.view_channel), ("Send Messages", perms.send_messages),
                                   ("Embed Links", perms.embed_links)) if not ok]
        if missing:
            raise ChannelCheckError(f"Bot is missing permissions in channel {cid}: " + ", ".join(missing))
        return ch

    async def send(self, article: dict, test: bool = False) -> str:
        ch = await self._news_channel(article, test)
        names = await self.client.loop.run_in_executor(None, self.db.names_for, article.get("tickers") or [])
        msg = await ch.send(embed=build_embed(article, names, test=test), allowed_mentions=NO_MENTIONS)
        log.info("Delivered %s article %s as message %s", "test" if test else "news", article.get("id"), msg.id)
        return str(msg.id)

    async def _news_channel(self, article: dict, test: bool) -> discord.abc.Messageable:
        """Earnings (category Earnings, or an 8-K with Item 2.02) go to EARNINGS_CHANNEL_ID when it is set; all other news,
        and test messages, go to the main news channel. If the earnings channel is unusable the article falls back to the
        main channel (with a warning) instead of being retried forever."""
        eid = self.cfg.earnings_channel_id
        if eid and not test and is_earnings(article.get("category"), article.get("headline"), article.get("summary")):
            try:
                return await self.channel(eid)
            except ChannelCheckError as e:
                log.warning("Earnings channel %s unusable (%s); posting this earnings item in the news channel", eid, e)
        return await self.channel()

    async def send_gainer_alert(self, alert: dict) -> str:
        """Returns the Discord message id only after Discord accepted the message."""
        from discord_app.embeds import build_gainer_embed

        ch = await self.channel(self.cfg.gainers.channel_id)
        msg = await ch.send(embed=build_gainer_embed(alert), allowed_mentions=NO_MENTIONS)
        log.info("Delivered spike alert %s (%s) as message %s", alert.get("id"), alert.get("symbol"), msg.id)
        return str(msg.id)

    async def send_risk_alert(self, alert: dict) -> str:
        """Routes by the channel id stored on the alert (take-profit vs stop-loss). Returns the message id."""
        from discord_app.embeds import build_risk_embed

        ch = await self.channel(int(alert["channel_id"]))
        msg = await ch.send(embed=build_risk_embed(alert), allowed_mentions=NO_MENTIONS)
        log.info("Delivered risk alert %s (%s %s) as message %s", alert.get("id"), alert.get("ticker"), alert.get("kind"), msg.id)
        return str(msg.id)

    async def send_security_alert(self, row: dict) -> str:
        from discord_app.security_ui import ReviewButton, build_security_embed

        if not self.cfg.security_channel_id:
            raise ChannelCheckError("SECURITY_ALERT_CHANNEL_ID is not configured")
        ch = await self.channel(self.cfg.security_channel_id)
        view = discord.ui.View(timeout=None)
        view.add_item(ReviewButton(int(row["guild_id"])))
        msg = await ch.send(embed=build_security_embed(row), view=view, allowed_mentions=NO_MENTIONS)
        return str(msg.id)

    async def send_digest(self, payload: dict, channel_id: int) -> str:
        """Global market-close digest (or the morning roll-up). Returns the message id only after Discord accepted it."""
        from discord_app.embeds import build_digest_embed, build_rollup_embed

        ch = await self.channel(channel_id)
        embed = build_rollup_embed(payload) if payload.get("kind") == "rollup" else build_digest_embed(payload)
        msg = await ch.send(embed=embed, allowed_mentions=NO_MENTIONS)
        log.info("Delivered %s digest as message %s", payload.get("region") or "roll-up", msg.id)
        return str(msg.id)
