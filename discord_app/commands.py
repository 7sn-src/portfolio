"""Slash commands. All responses are ephemeral (holdings are personal); alerts go to the news channel."""
from __future__ import annotations

import time

import discord
from discord import app_commands

from config import live_cfg
from discord_app.auth import authorize
from discord_app.embeds import TEST_ARTICLE
from models import normalize_ticker
from gainers.market import session_at
from news.health import ORDER, format_source_line, source_status
from news.sources import build_sources
from text import fmt_bahrain, parse_iso, sanitize_for_discord, truncate

HELP = (
    "**TradeQuest commands**\n"
    "**Everyone**\n"
    "`/stocks` tracked stocks (portfolio / watchlist / manual)\n"
    "`/news [ticker]` recent stored articles\n"
    "`/gainers top`, `/gainers check SYMBOL` top gainers; 5-minute change for one symbol\n"
    "`/risk rules` take-profit / stop-loss rules\n"
    "`/help` this message\n"
    "**Authorized user only**\n"
    "`/sync` re-import holdings and watchlist\n"
    "`/stock add TICKER [company]`, `/stock remove TICKER` manage manual tickers\n"
    "`/status`, `/sources`, `/testnews [ticker]` bot health, news sources, test alert\n"
    "`/gainers status`, `/gainers config` gainer monitor state and settings\n"
    "`/portfolio show`, `/portfolio transactions SYMBOL`, `/portfolio check SYMBOL`, `/portfolio sync`\n"
    "`/risk portfolio`, `/risk check TICKER`, `/risk status`, `/risk classify TICKER VALUE`, `/risk sync`\n"
    "`/api status` Finnhub connection and rate usage\n"
    "`/ai status` AI assistant on/off, requests used today, key health\n"
    "`/global digest REGION` build a region's latest market-close digest now (only you see it; digests are posted automatically when `GLOBAL_DIGEST_CHANNEL_ID` is set)\n"
    "`/reload` reload `.env`, config, stocks data, scheduler and AI without restarting (token, server ID and database path still need a restart)\n"
    "`/security status`, `/security servers`, `/security review`, `/security leave GUILD_ID`\n"
    "`/gainers`, `/portfolio` and `/risk` need `GAINERS_ENABLED` / `RISK_ENABLED` set to true.\n"
    "News is posted automatically (earnings and 8-K Item 2.02 filings go to the earnings channel when `EARNINGS_CHANNEL_ID` is set); commands never trade or modify your StockTrak account."
)


def register(tree: app_commands.CommandTree, services) -> None:
    cfg, db = live_cfg(services), services.db  # cfg follows /reload
    guild = discord.Object(id=cfg.guild_id)

    async def allowed(inter: discord.Interaction, admin: bool) -> bool:
        owner = inter.guild.owner_id if inter.guild else None
        if authorize(cfg, inter.user.id, inter.guild_id, admin=admin, guild_owner_id=owner):
            return True
        await inter.response.send_message("You are not authorized to use this command here.", ephemeral=True)
        return False

    def bad_ticker(raw: str) -> str | None:
        return None if normalize_ticker(raw) else f"`{sanitize_for_discord(raw)[:20]}` is not a valid ticker symbol."

    @tree.command(name="stocks", description="List tracked stocks", guild=guild)
    async def stocks(inter: discord.Interaction):
        if not await allowed(inter, False):
            return
        rows = await _thread(db.list_stocks)
        if not rows:
            return await inter.response.send_message("No stocks tracked yet. Use /sync or /stock add.", ephemeral=True)
        lines = []
        for r in rows:
            tags = [n for n, f in (("Portfolio", r["in_portfolio"]), ("Watchlist", r["in_watchlist"]),
                                   ("Manual", r["manual"])) if f]
            name = f" {sanitize_for_discord(r['company_name'])}" if r["company_name"] else ""
            lines.append(f"`{r['ticker']}`{name} — {' + '.join(tags)}")
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @tree.command(name="sync", description="Synchronize StockTrak holdings and watchlist", guild=guild)
    async def sync(inter: discord.Interaction):
        if not await allowed(inter, True):
            return
        await inter.response.defer(ephemeral=True)
        out = await services.scheduler.run_sync()
        await inter.followup.send(("✅ " if out.ok else "⚠️ ") + truncate(sanitize_for_discord(out.message), 1800), ephemeral=True)

    @tree.command(name="news", description="Show recent stored articles", guild=guild)
    @app_commands.describe(ticker="Optional ticker filter")
    async def news(inter: discord.Interaction, ticker: str | None = None):
        if not await allowed(inter, False):
            return
        t = None
        if ticker:
            if (e := bad_ticker(ticker)):
                return await inter.response.send_message(e, ephemeral=True)
            t = normalize_ticker(ticker)
        arts = await _thread(db.recent_articles, t, 8)
        if not arts:
            return await inter.response.send_message("No stored articles yet.", ephemeral=True)
        lines = []
        for a in arts:
            when = fmt_bahrain(parse_iso(a["published_at"] or a["first_seen"]))
            head = sanitize_for_discord(a["headline"]).replace("[", "(").replace("]", ")")
            lines.append(f"**{', '.join(a['tickers'])}** [{truncate(head, 120)}](<{a['url']}>) — {a['publisher']}, {when}")
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True,
                                          suppress_embeds=True)

    stock = app_commands.Group(name="stock", description="Manage manually tracked tickers", guild_ids=[cfg.guild_id])

    @stock.command(name="add", description="Track a ticker manually")
    @app_commands.describe(ticker="e.g. MSFT", company="Optional company name (improves matching accuracy)")
    async def stock_add(inter: discord.Interaction, ticker: str, company: str | None = None):
        if not await allowed(inter, True):
            return
        if (e := bad_ticker(ticker)):
            return await inter.response.send_message(e, ephemeral=True)
        t = await _thread(db.add_manual, ticker, company[:80] if company else None)
        await inter.response.send_message(f"Now tracking `{t}` (manual; survives StockTrak syncs).", ephemeral=True)

    @stock.command(name="remove", description="Stop tracking a ticker")
    async def stock_remove(inter: discord.Interaction, ticker: str):
        if not await allowed(inter, True):
            return
        if (e := bad_ticker(ticker)):
            return await inter.response.send_message(e, ephemeral=True)
        res = await _thread(db.remove_stock, ticker)
        msg = {"removed": "Removed manual tracking.", "disabled": "Imported stock disabled (it stays hidden until it leaves and re-enters StockTrak, or you /stock add it).",
               "unknown": "That ticker is not tracked."}[res]
        await inter.response.send_message(f"`{normalize_ticker(ticker)}`: {msg}", ephemeral=True)

    tree.add_command(stock)

    @tree.command(name="status", description="Bot health and statistics", guild=guild)
    async def status(inter: discord.Interaction):
        if not await allowed(inter, True):
            return
        up = int(time.time() - services.started_at)
        sync = await _thread(db.last_sync, "stocktrak", True)
        last_poll = await _thread(db.get_setting, "last_news_poll")
        n = len(await _thread(db.list_stocks))
        counts = await _thread(db.delivery_counts)
        errs = [s for s in await _thread(db.source_states) if source_status(s) in ("degraded", "unavailable")][:5]
        lines = [f"Uptime: {up // 3600}h {up % 3600 // 60}m",
                 f"Last successful StockTrak sync: {fmt_bahrain(parse_iso(sync['started_at'])) if sync else 'never'}",
                 f"Last news poll: {fmt_bahrain(parse_iso(last_poll)) if last_poll else 'never'}",
                 f"Tracked tickers: {n}", f"Deliveries: {counts or 'none yet'}"]
        lines += [format_source_line(e["name"], e) for e in errs] or ["All polled sources healthy."]
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @tree.command(name="sources", description="Configured news sources and health", guild=guild)
    async def sources(inter: discord.Interaction):
        if not await allowed(inter, True):
            return
        states = {s["name"]: s for s in await _thread(db.source_states)}
        tickers = [s["ticker"] for s in await _thread(db.list_stocks)]
        rows = [(src.name, states.get(src.name)) for src in build_sources(cfg, tickers)]
        rows.sort(key=lambda r: (ORDER[source_status(r[1] or {})], r[0]))  # problems first
        lines = [format_source_line(n, st) for n, st in rows]
        await inter.response.send_message(truncate("\n".join(lines) or "No sources.", 1900), ephemeral=True)

    @tree.command(name="testnews", description="Send a clearly labelled TEST alert to the news channel", guild=guild)
    @app_commands.describe(ticker="Optional: use the latest stored article for this ticker")
    async def testnews(inter: discord.Interaction, ticker: str | None = None):
        if not await allowed(inter, True):
            return
        await inter.response.defer(ephemeral=True)
        article = dict(TEST_ARTICLE)
        if ticker:
            if (e := bad_ticker(ticker)):
                return await inter.followup.send(e, ephemeral=True)
            found = await _thread(db.recent_articles, normalize_ticker(ticker), 1)
            if found:
                article = found[0]
        try:
            await services.sender.send(article, test=True)  # not recorded in delivery_history
        except Exception as e:  # noqa: BLE001
            return await inter.followup.send(f"Test failed: {sanitize_for_discord(str(e))[:300]}", ephemeral=True)
        await inter.followup.send("Test alert sent.", ephemeral=True)

    gainers = app_commands.Group(name="gainers", description="Top-gainer spike alerts", guild_ids=[cfg.guild_id])

    def monitor():
        return getattr(services, "gainers", None)

    async def disabled(inter: discord.Interaction) -> bool:
        if monitor() is None:
            await inter.response.send_message("Top-gainer monitoring is not enabled (GAINERS_ENABLED=false).", ephemeral=True)
            return True
        return False

    @gainers.command(name="status", description="Market session, data source, last poll and errors")
    async def g_status(inter: discord.Interaction):
        if not await allowed(inter, True) or await disabled(inter):
            return
        g, m = cfg.gainers, monitor()
        sess = session_at(m.clock())
        last = await _thread(db.get_setting, "gainers.last_poll")
        err = await _thread(db.get_setting, "gainers.last_error")
        err_at = await _thread(db.get_setting, "gainers.last_error_at")
        fails = await _thread(db.get_setting, "gainers.failures", "0")
        mon = await _thread(db.get_setting, "gainers.monitored", "0")
        counts = {}
        for a in await _thread(db.recent_gainer_alerts, 50):
            counts[a["status"]] = counts.get(a["status"], 0) + 1
        lines = [f"Market session: **{sess.label}** ({sess.local:%Y-%m-%d %H:%M} New York"
                 + (f", {sess.reason}" if sess.reason else "") + ")",
                 f"Data source: {m.provider.info.name} - {m.provider.info.freshness}",
                 f"Last successful poll: {fmt_bahrain(parse_iso(last)) if last else 'never'}",
                 f"Symbols monitored last cycle: {mon} | stored observations: {await _thread(db.observation_count)}",
                 f"Consecutive provider failures: {fails}",
                 f"Last error: {sanitize_for_discord(err) if err else 'none'}" + (f" ({fmt_bahrain(parse_iso(err_at))})" if err_at else ""),
                 f"Recent alerts by status: {counts or 'none'}"]
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @gainers.command(name="top", description="Current top gainers being monitored")
    async def g_top(inter: discord.Interaction):
        if not await allowed(inter, False) or await disabled(inter):
            return
        import json as _json
        raw = await _thread(db.get_setting, "gainers.top")
        rows = _json.loads(raw) if raw else []
        if not rows:
            return await inter.response.send_message("No gainers yet (market closed, or no poll has completed).", ephemeral=True)
        lines = [f"`{r['symbol']}` ${r['price']} - daily {('+' + r['daily_pct'] + '%') if r['daily_pct'] else 'n/a'}" for r in rows[:25]]
        scanned = await _thread(db.get_setting, "gainers.scanned")
        head = "Top gainers by daily % change (vs previous close)" + (f", ranked from {scanned} symbols scanned recently" if scanned else "")
        await inter.response.send_message(truncate(head + ":\n" + "\n".join(lines), 1900), ephemeral=True)

    @gainers.command(name="check", description="Five-minute change for one symbol")
    @app_commands.describe(symbol="e.g. NVDA")
    async def g_check(inter: discord.Interaction, symbol: str):
        if not await allowed(inter, False) or await disabled(inter):
            return
        sym = symbol.strip().upper()
        if (e := bad_ticker(sym)):
            return await inter.response.send_message(e, ephemeral=True)
        await inter.response.defer(ephemeral=True)
        try:
            ev, why, _ = await monitor().check_symbol(sym)
        except Exception as e:  # noqa: BLE001
            return await inter.followup.send(f"Data source error: {sanitize_for_discord(str(e))[:300]}", ephemeral=True)
        if ev is None:
            return await inter.followup.send(f"No usable quote returned for `{sym}`.", ephemeral=True)
        g = cfg.gainers
        meets = ev.status == "alert" and not why
        lines = [f"**{sym}** latest price: ${ev.price} (quote time {fmt_bahrain(ev.ts)})",
                 f"Reference price ({g.window_seconds}s earlier): " + (f"${ev.ref_price} (at {fmt_bahrain(ev.ref_ts)})" if ev.ref_price else "unavailable"),
                 f"{g.window_seconds // 60}-minute change: " + (f"{ev.pct:+.2f}%" if ev.pct is not None else "n/a")
                 + f" (threshold {g.spike_pct}%)",
                 f"Daily change: " + (f"{ev.daily_pct:+.2f}%" if ev.daily_pct is not None else "n/a"),
                 f"Meets alert criteria: **{'yes' if meets else 'no'}** - "
                 + (f"suppressed ({why})" if why else ev.reason or ev.status.replace("_", " "))]
        await inter.followup.send(truncate("\n".join(lines), 1900), ephemeral=True)

    @gainers.command(name="config", description="Non-secret top-gainer settings")
    async def g_config(inter: discord.Interaction):
        if not await allowed(inter, True) or await disabled(inter):
            return
        g = cfg.gainers
        lines = [("Daily-gain tiers: " + ", ".join(f"{t.normalize():f}%" for t in g.daily_tiers)
                  + f" (one alert per symbol per day per higher tier; catch-up alerts only if already >= {g.daily_catchup_min_pct}%)")
                 if g.daily_tiers else "Daily-gain tiers: off (set GAINERS_DAILY_TIERS, e.g. 1,3,5,10)",
                 (f"Spike threshold: {g.spike_pct}% over {g.window_seconds}s (reference tolerance {g.tolerance_seconds}s)")
                 if g.spike_enabled else "Short-window spike alerts: off (GAINERS_SPIKE_ENABLED=false)",
                 f"Poll interval: {g.poll_interval}s | cooldown: {g.cooldown_seconds}s | max alerts/cycle: {g.max_alerts_per_cycle}",
                 f"Discovery: daily gain >= {g.min_daily_pct}%, price >= ${g.min_price}" + (f", <= ${g.max_price}" if g.max_price else "")
                 + f", top {g.top_n}, max {g.max_symbols} symbols",
                 f"Min previous-day volume: {g.min_prev_day_volume or 'off'} | exchanges: {', '.join(g.exchanges) or 'any'}"
                 f" | exclude OTC/ETF/warrants: {g.exclude_otc}/{g.exclude_etfs}/{g.exclude_warrants}",
                 f"Pre-market: {g.premarket} | after-hours: {g.afterhours} | max quote age: {g.max_quote_age}s",
                 f"Provider: {g.provider} | discovery: universe scan of {g.scan_per_cycle} symbols/cycle | alert channel id: {g.channel_id}",
                 "Settings are changed in .env and applied with /reload (or a restart); no secrets are shown here."]
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    tree.add_command(gainers)

    @tree.command(name="help", description="Explain the commands", guild=guild)
    async def help_(inter: discord.Interaction):
        if not await allowed(inter, False):
            return
        await inter.response.send_message(HELP, ephemeral=True)


async def _thread(fn, *args):
    import asyncio

    return await asyncio.to_thread(fn, *args)
