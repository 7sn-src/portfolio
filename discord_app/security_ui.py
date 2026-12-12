"""Discord UI for unauthorized-server review. All decisions are re-validated server-side by SecurityService."""
from __future__ import annotations

import discord

from text import fmt_bahrain, parse_iso, sanitize_for_discord, truncate


def build_security_embed(row: dict) -> discord.Embed:
    e = discord.Embed(title="UNAUTHORIZED SERVER DETECTED", colour=discord.Colour.red())
    e.add_field(name="Server name", value=truncate(sanitize_for_discord(row.get("name") or "unknown"), 200), inline=True)
    e.add_field(name="Server ID", value=str(row["guild_id"]), inline=True)
    if row.get("member_count") is not None:
        e.add_field(name="Members", value=str(row["member_count"]), inline=True)
    if row.get("owner_id"):
        e.add_field(name="Owner ID", value=str(row["owner_id"]), inline=True)
    e.add_field(name="Detected at", value=fmt_bahrain(parse_iso(row["first_detected_at"])), inline=True)
    e.add_field(name="Detected via", value="joined server" if row["source"] == "join" else "startup check", inline=True)
    e.add_field(name="Action taken", value=truncate(sanitize_for_discord(row.get("action_taken") or ""), 500), inline=False)
    e.set_footer(text="Only the authorized user can review. The bot never modifies other servers; the only action is leaving.")
    return e


def _svc(interaction: discord.Interaction):
    return interaction.client.services.security


async def _refuse(interaction: discord.Interaction, what: str) -> None:
    _svc(interaction).deny(interaction.user.id, interaction.guild_id, what)
    if interaction.response.is_done():
        await interaction.followup.send("You are not authorized to do this.", ephemeral=True)
    else:
        await interaction.response.send_message("You are not authorized to do this.", ephemeral=True)


class _OwnerOnlyView(discord.ui.View):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _svc(interaction).actor_allowed(interaction.user.id, interaction.guild_id):
            return True
        await _refuse(interaction, "use review/confirm view")
        return False


class ConfirmLeaveView(_OwnerOnlyView):
    def __init__(self, guild_id: int):
        super().__init__(timeout=60)
        self.guild_id = guild_id

    @discord.ui.button(label="Confirm: leave this server", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = self.guild_id

        async def leaver():
            g = interaction.client.get_guild(gid)
            if g is None:
                raise RuntimeError("the bot is no longer in that server")
            await g.leave()

        ok, msg = await _svc(interaction).perform_leave(gid, interaction.user.id, interaction.guild_id, leaver)
        self.stop()
        await interaction.response.edit_message(content=("✅ " if ok else "⚠️ ") + msg, embed=None, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        _svc(interaction).db.security_log_add("leave_cancelled", self.guild_id, interaction.user.id, "", _svc(interaction).clock())
        self.stop()
        await interaction.response.edit_message(content="Cancelled. No action was taken.", embed=None, view=None)


async def request_leave_confirmation(interaction: discord.Interaction, guild_id: int) -> None:
    svc = _svc(interaction)
    if not svc.actor_allowed(interaction.user.id, interaction.guild_id):
        return await _refuse(interaction, f"request leave {guild_id}")
    ok, why = svc.can_leave(guild_id)
    if not ok:
        svc.db.security_log_add("leave_refused", guild_id, interaction.user.id, why, svc.clock())
        return await interaction.response.send_message(why, ephemeral=True)
    row = svc.db.security_guild(guild_id) or {}
    name = sanitize_for_discord(row.get("name") or "unknown")
    await interaction.response.send_message(
        f"**Confirm leaving `{name}` (ID {guild_id})?** The bot will leave that server and make no other change there. "
        "It can only be re-added by someone with permission in that server.", view=ConfirmLeaveView(guild_id), ephemeral=True)


class ReviewActionsView(_OwnerOnlyView):
    def __init__(self, guild_id: int):
        super().__init__(timeout=120)
        self.guild_id = guild_id

    @discord.ui.button(label="Leave this server…", style=discord.ButtonStyle.danger)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        await request_leave_confirmation(interaction, self.guild_id)

    @discord.ui.button(label="Keep for now (mark reviewed)", style=discord.ButtonStyle.secondary)
    async def keep(self, interaction: discord.Interaction, button: discord.ui.Button):
        ok, msg = _svc(interaction).dismiss(self.guild_id, interaction.user.id, interaction.guild_id)
        self.stop()
        await interaction.response.edit_message(content=("✅ " if ok else "⚠️ ") + msg, embed=None, view=None)


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button], template=r"sec:review:(?P<gid>[0-9]+)"):
    """Persistent: its custom_id carries the flagged guild id, so it keeps working after a bot restart."""

    def __init__(self, guild_id: int):
        super().__init__(discord.ui.Button(label="Review Unauthorized Server", style=discord.ButtonStyle.danger,
                                           custom_id=f"sec:review:{guild_id}"))
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(int(match["gid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        svc = _svc(interaction)
        if not svc.actor_allowed(interaction.user.id, interaction.guild_id):
            return await _refuse(interaction, f"press review button for {self.guild_id}")
        row = svc.db.security_guild(self.guild_id)
        if row is None:
            return await interaction.response.send_message("No record of that server.", ephemeral=True)
        svc.db.security_log_add("review_opened", self.guild_id, interaction.user.id, "", svc.clock())
        await interaction.response.send_message(
            content=f"Status: **{row['status']}**. Safe actions: leave the server (asks for confirmation) or keep it and mark reviewed. "
                    "No channels, roles, messages or other resources are ever touched.",
            embed=build_security_embed(row), view=ReviewActionsView(self.guild_id), ephemeral=True)
