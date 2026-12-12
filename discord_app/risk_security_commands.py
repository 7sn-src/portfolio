"""/security and /risk slash commands. Everything is ephemeral; nothing here can trade or modify other servers."""
from __future__ import annotations

import asyncio

import discord
from discord import app_commands

from config import live_cfg
from discord_app.auth import authorize
from discord_app.security_ui import request_leave_confirmation
from models import normalize_ticker
from risk.rules import AGGRESSIVE, CONSERVATIVE, RULES, SECTOR_STRATEGY, STATE_LABEL, normalize_sector, pct_text
from text import fmt_bahrain, fmt_price, parse_iso, sanitize_for_discord, truncate, utcnow


async def _t(fn, *a):
    return await asyncio.to_thread(fn, *a)


def _age(ts: str | None, now) -> str:
    if not ts:
        return "never"
    s = int((now - parse_iso(ts)).total_seconds())
    return f"{s}s ago" if s < 120 else f"{s // 60}m ago" if s < 7200 else f"{s // 3600}h ago"


def rules_text() -> str:
    def row(name, r):
        secs = ", ".join(s for s, st in SECTOR_STRATEGY.items() if st == name)
        return (f"**{name.capitalize()}** ({secs})\n"
                f"Take profit: assess {pct_text(r.take_assess)} to {pct_text(r.take_sell)}, sell threshold {pct_text(r.take_sell)} or higher\n"
                f"Stop loss: assess {pct_text(r.stop_assess)} to {pct_text(r.stop_sell)}, sell threshold {pct_text(r.stop_sell)} or lower")
    return (row(AGGRESSIVE, RULES[AGGRESSIVE]) + "\n\n" + row(CONSERVATIVE, RULES[CONSERVATIVE]) +
            "\n\nReturns are measured against your average COST BASIS, not the daily change. Boundaries are inclusive. "
            "These are alerts only; the bot never trades.")


def register(tree: app_commands.CommandTree, services) -> None:
    cfg, db, sec = live_cfg(services), services.db, services.security  # cfg follows /reload
    guild = discord.Object(id=cfg.guild_id)

    # ------------------------------------------------------------- /security
    security = app_commands.Group(name="security", description="Server security (authorized user only)", guild_ids=[cfg.guild_id])

    async def sec_ok(inter: discord.Interaction, what: str) -> bool:
        if sec.actor_allowed(inter.user.id, inter.guild_id):
            return True
        sec.deny(inter.user.id, inter.guild_id, what)
        await inter.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return False

    @security.command(name="status", description="Authorized guild, bot memberships and latest security events")
    async def sec_status(inter: discord.Interaction):
        if not await sec_ok(inter, "/security status"):
            return
        guilds = inter.client.guilds
        bad = [g for g in guilds if not sec.is_authorized_guild(g.id)]
        health = await _t(db.get_setting, "health.security_channel")
        chan = ("not configured (SECURITY_ALERT_CHANNEL_ID)" if not cfg.security_channel_id else
                f"{cfg.security_channel_id}: " + (f"⚠️ {sanitize_for_discord(health)}" if health else "OK / no failures recorded"))
        events = await _t(db.security_recent_log, 6)
        lines = [f"Authorized guild ID: `{sec.authorized_guild_id}` (bot is {'in' if any(sec.is_authorized_guild(g.id) for g in guilds) else '**NOT** in'} it)",
                 f"Bot is in {len(guilds)} guild(s); unauthorized: {len(bad)}",
                 f"Security alert channel: {chan}", "Latest events:"]
        lines += [f"- {fmt_bahrain(parse_iso(e['ts']))} {e['event']} guild={e['guild_id'] or '-'}" for e in events] or ["- none"]
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @security.command(name="servers", description="Guilds the bot belongs to")
    async def sec_servers(inter: discord.Interaction):
        if not await sec_ok(inter, "/security servers"):
            return
        rows = {r["guild_id"]: r for r in await _t(db.security_guilds)}
        lines = []
        for g in inter.client.guilds:
            tag = "✅ AUTHORIZED" if sec.is_authorized_guild(g.id) else f"🚨 UNAUTHORIZED ({rows.get(str(g.id), {}).get('status', 'unrecorded')})"
            lines.append(f"{tag} - {sanitize_for_discord(g.name)} (`{g.id}`)")
        await inter.response.send_message(truncate("\n".join(lines) or "No guilds.", 1900), ephemeral=True)

    @security.command(name="review", description="Pending unauthorized-server events")
    async def sec_review(inter: discord.Interaction):
        if not await sec_ok(inter, "/security review"):
            return
        rows = await _t(db.security_guilds, "status='pending' AND present=1")
        lines = [f"🚨 {sanitize_for_discord(r['name'] or 'unknown')} (`{r['guild_id']}`) detected {fmt_bahrain(parse_iso(r['first_detected_at']))}, "
                 f"alert: {r['alert_status']}" for r in rows]
        lines.append("Use the alert's **Review Unauthorized Server** button, or `/security leave guild_id`." if rows else "No pending events.")
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @security.command(name="leave", description="Ask the bot to leave an unauthorized guild (asks for confirmation)")
    @app_commands.describe(guild_id="ID of the unauthorized guild")
    async def sec_leave(inter: discord.Interaction, guild_id: str):
        if not await sec_ok(inter, f"/security leave {guild_id[:20]}"):
            return
        try:
            gid = int(guild_id.strip())
        except ValueError:
            return await inter.response.send_message("guild_id must be a number.", ephemeral=True)
        ok, why = sec.can_leave(gid)
        if not ok:
            return await inter.response.send_message(why, ephemeral=True)
        g = inter.client.get_guild(gid)
        if g is None:
            return await inter.response.send_message("The bot is not a member of that guild.", ephemeral=True)
        await _t(sec.record_guild, g.id, g.name, g.member_count, g.owner_id, "command")
        await request_leave_confirmation(inter, gid)

    tree.add_command(security)

    # ----------------------------------------------------------------- /risk
    risk = app_commands.Group(name="risk", description="Portfolio risk monitoring", guild_ids=[cfg.guild_id])
    mon = lambda: getattr(services, "risk", None)  # noqa: E731

    async def risk_ok(inter: discord.Interaction, admin: bool = True) -> bool:
        owner = inter.guild.owner_id if inter.guild else None
        if not authorize(cfg, inter.user.id, inter.guild_id, admin=admin, guild_owner_id=owner):
            await inter.response.send_message("You are not authorized to use this command here.", ephemeral=True)
            return False
        if mon() is None:
            await inter.response.send_message("Risk monitoring is not enabled (RISK_ENABLED=false).", ephemeral=True)
            return False
        return True

    @risk.command(name="rules", description="The configured take-profit / stop-loss rules")
    async def r_rules(inter: discord.Interaction):
        await inter.response.send_message(rules_text(), ephemeral=True)

    @risk.command(name="portfolio", description="Holdings, strategy, unrealized return and risk state")
    async def r_portfolio(inter: discord.Interaction):
        if not await risk_ok(inter):
            return
        m, now = mon(), utcnow()
        pos, states, ov, smap = await _t(db.risk_positions), await _t(db.risk_states), await _t(db.risk_overrides), m.sector_map()
        if not pos:
            return await inter.response.send_message("No positions yet. Run `/risk sync` (needs a StockTrak import).", ephemeral=True)
        lines = []
        for p in pos:
            st, cls = states.get(p["position_key"], {}), m.classify(p, ov, smap)
            strat = cls["strategy"].capitalize() if cls["strategy"] else "UNCLASSIFIED"
            if st.get("status") == "missing_cost" or not p.get("avg_cost"):
                data = "no cost basis"
            elif st.get("last_return"):
                data = f"{float(st['last_return']):+.2f}% ({_age(st.get('last_price_ts'), now)})"
            else:
                data = "no valid price yet"
            flag = {"stale": " ⚠ stale price", "no_price": " ⚠ no price"}.get(st.get("status"), "")
            lines.append(f"`{p['ticker']}` {strat} | {data} | {STATE_LABEL.get(st.get('state') or 'normal', 'normal')}{flag}")
        await inter.response.send_message(truncate("Return vs cost basis (not daily change):\n" + "\n".join(lines), 1900), ephemeral=True)

    @risk.command(name="check", description="Details for one holding")
    @app_commands.describe(ticker="e.g. MU")
    async def r_check(inter: discord.Interaction, ticker: str):
        if not await risk_ok(inter):
            return
        t = normalize_ticker(ticker)
        m, now = mon(), utcnow()
        p = next((x for x in await _t(db.risk_positions) if x["ticker"] == t), None)
        if not t or p is None:
            return await inter.response.send_message("That ticker is not an active holding.", ephemeral=True)
        st = await _t(db.risk_state, p["position_key"])
        cls = m.classify(p, await _t(db.risk_overrides), m.sector_map())
        lines = [f"**{t}** {sanitize_for_discord(p.get('company') or '')}",
                 f"Sector: {cls['sector'] or 'UNCLASSIFIED'}" + (f" (via {cls['source']})" if cls["source"] else f" - {cls['reason']}"),
                 f"Strategy: {cls['strategy'] or 'none - alerts disabled until classified'}",
                 f"Quantity: {p.get('quantity') or 'n/a'} | average cost basis: {fmt_price(p['avg_cost']) if p.get('avg_cost') else 'MISSING'}",
                 f"Current price: {fmt_price(st['last_price']) if st.get('last_price') else 'n/a'} (price time {fmt_bahrain(parse_iso(st['last_price_ts'])) if st.get('last_price_ts') else 'n/a'}, {_age(st.get('last_price_ts'), now)})",
                 f"Unrealized return: {float(st['last_return']):+.2f}%" if st.get("last_return") else "Unrealized return: n/a",
                 f"State: {STATE_LABEL.get(st.get('state') or 'normal', 'normal')} | data status: {st.get('status')}" + (f" - {sanitize_for_discord(st['detail'])}" if st.get("detail") else "")]
        if cls["strategy"]:
            r = RULES[cls["strategy"]]
            lines.append(f"Take profit: assess {pct_text(r.take_assess)}..{pct_text(r.take_sell)}, threshold {pct_text(r.take_sell)} | "
                         f"stop loss: assess {pct_text(r.stop_assess)}..{pct_text(r.stop_sell)}, threshold {pct_text(r.stop_sell)}")
        lines.append(f"Positions imported from StockTrak: {_age(await _t(db.get_setting, 'risk.last_import'), now)} | last evaluation {_age(st.get('last_eval_at'), now)}")
        if (d := m.import_discrepancy(p)):
            lines.append(f"⚠️ {d}")
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @risk.command(name="status", description="Sync, data freshness, unclassified holdings and errors")
    async def r_status(inter: discord.Interaction):
        if not await risk_ok(inter):
            return
        m, now = mon(), utcnow()
        pos, states, ov, smap = await _t(db.risk_positions), await _t(db.risk_states), await _t(db.risk_overrides), m.sector_map()
        sync = await _t(db.last_sync, "stocktrak", True)
        unclassified = [p["ticker"] for p in pos if m.classify(p, ov, smap)["strategy"] is None]
        counts: dict[str, int] = {}
        for p in pos:
            s = states.get(p["position_key"], {}).get("status", "pending")
            counts[s] = counts.get(s, 0) + 1
        newest = max((s["last_price_ts"] for s in states.values() if s.get("last_price_ts")), default=None)
        alerts = {}
        for a in await _t(db.risk_recent_alerts, 50):
            alerts[a["status"]] = alerts.get(a["status"], 0) + 1
        rc_counts: dict[str, int] = {}
        for r in await _t(db.recon_all):
            rc_counts[r["status"]] = rc_counts.get(r["status"], 0) + 1
        errs = [x for x in (await _t(db.get_setting, "risk.last_error"), await _t(db.get_setting, "risk.last_sync_error")) if x]
        health = [f"{n}: {h}" for n in ("take_profit_channel", "stop_loss_channel")
                  if (h := await _t(db.get_setting, f"health.{n}"))]
        lines = [f"Last successful StockTrak sync: {fmt_bahrain(parse_iso(sync['started_at'])) if sync else 'never'} | positions imported {_age(await _t(db.get_setting, 'risk.last_import'), now)}",
                 f"Monitored positions: {len(pos)} | by data status: {counts or 'none'}",
                 f"Market session: {await _t(db.get_setting, 'risk.session') or 'unknown'} | newest price {_age(newest, now)} | last poll {_age(await _t(db.get_setting, 'risk.last_poll'), now)}",
                 f"Unclassified holdings: {', '.join(unclassified) or 'none'}" + (" - use /risk classify" if unclassified else ""),
                 f"Alerts by status: {alerts or 'none'}",
                 "Reconciliation: " + (", ".join(f"{k}={v}" for k, v in sorted(rc_counts.items())) or "no data yet"),
                 "Recent errors: " + (sanitize_for_discord(" | ".join(errs)) if errs else "none")]
        lines += [f"⚠️ {sanitize_for_discord(h)}" for h in health]
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @risk.command(name="classify", description="Manually set a holding's strategy or sector")
    @app_commands.describe(ticker="e.g. MU", strategy="aggressive, conservative, one of the 7 sector names, or 'clear'")
    async def r_classify(inter: discord.Interaction, ticker: str, strategy: str):
        if not await risk_ok(inter):
            return
        t, v = normalize_ticker(ticker), strategy.strip().lower()
        if not t or not any(p["ticker"] == t for p in await _t(db.risk_positions)):
            return await inter.response.send_message("That ticker is not an active holding.", ephemeral=True)
        if v == "clear":
            done = await _t(db.risk_clear_override, t)
            return await inter.response.send_message("Manual override removed." if done else "No override was set.", ephemeral=True)
        if v in (AGGRESSIVE, CONSERVATIVE):
            strat, sector = v, None
        else:
            res = normalize_sector(strategy)
            if res.strategy is None:
                return await inter.response.send_message(
                    "Use `aggressive`, `conservative`, or one of: " + ", ".join(SECTOR_STRATEGY) + ".", ephemeral=True)
            strat, sector = res.strategy, res.sector
        await _t(db.risk_set_override, t, strat, sector, str(inter.user.id))
        await _t(db.security_log_add, "risk_classify", None, inter.user.id, f"{t} -> {strat} ({sector or 'strategy only'})")
        await inter.response.send_message(f"`{t}` classified as **{strat}** ({sector or 'manual strategy'}) - recorded as a manual override.", ephemeral=True)

    @risk.command(name="sync", description="Refresh holdings from StockTrak and recalculate risk states")
    async def r_sync(inter: discord.Interaction):
        if not await risk_ok(inter):
            return
        await inter.response.defer(ephemeral=True)
        out = await mon().sync()
        cyc = await mon().run_cycle()
        tail = "" if cyc is None else (f" Evaluation skipped: {cyc.skipped}." if cyc.skipped else
                                       f" Evaluated {cyc.evaluated} position(s); alerts queued: {cyc.alerts}; stale/no price: {cyc.stale}; unclassified: {cyc.unclassified}."
                                       + (f" Price source error: {sanitize_for_discord(cyc.error or '')}" if cyc.error else ""))
        await inter.followup.send(truncate(("✅ " if out.ok else "⚠️ ") + sanitize_for_discord(out.message) + tail, 1900), ephemeral=True)

    tree.add_command(risk)
