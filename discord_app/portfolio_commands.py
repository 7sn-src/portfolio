"""/portfolio and /api commands. NOTE: Discord cannot have both `/portfolio` and `/portfolio transactions`, so the overview
is `/portfolio show`. Everything is ephemeral and restricted to the authorized user (holdings are sensitive)."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import discord
from discord import app_commands

from config import live_cfg
from discord_app.auth import authorize
from models import normalize_ticker
from risk.rules import RULES, STATE_LABEL, pct_text
from stocktrak.ledger import reconstruct
from text import fmt_bahrain, fmt_price, parse_iso, sanitize_for_discord, truncate, utcnow


async def _t(fn, *a):
    return await asyncio.to_thread(fn, *a)


def _age(ts, now) -> str:
    if not ts:
        return "never"
    if not isinstance(ts, str):
        s = int((now - ts).total_seconds())
    else:
        s = int((now - parse_iso(ts)).total_seconds())
    return f"{s}s ago" if s < 120 else f"{s // 60}m ago" if s < 7200 else f"{s // 3600}h ago"


def register(tree: app_commands.CommandTree, services) -> None:
    cfg, db = live_cfg(services), services.db  # cfg follows /reload
    mon = lambda: getattr(services, "risk", None)  # noqa: E731

    async def ok(inter: discord.Interaction, need_risk: bool = True) -> bool:
        owner = inter.guild.owner_id if inter.guild else None
        if not authorize(cfg, inter.user.id, inter.guild_id, admin=True, guild_owner_id=owner):
            await inter.response.send_message("You are not authorized to use this command here.", ephemeral=True)
            return False
        if need_risk and mon() is None:
            await inter.response.send_message("Portfolio monitoring is not enabled (RISK_ENABLED=false).", ephemeral=True)
            return False
        return True

    portfolio = app_commands.Group(name="portfolio", description="StockTrak positions and transactions", guild_ids=[cfg.guild_id])

    async def context():
        m = mon()
        pos, states, ov = await _t(db.risk_positions), await _t(db.risk_states), await _t(db.risk_overrides)
        profiles = {p["ticker"]: await _t(db.get_profile_any_age, p["ticker"]) for p in pos}
        return m, pos, states, ov, m.sector_map(), profiles

    @portfolio.command(name="show", description="Current positions with entry price, price, P/L, return and strategy")
    async def p_show(inter: discord.Interaction):
        if not await ok(inter):
            return
        m, pos, states, ov, smap, profiles = await context()
        now = utcnow()
        if not pos:
            return await inter.response.send_message("No active positions yet. Run `/portfolio sync`.", ephemeral=True)
        lines, total = [], Decimal(0)
        for p in pos:
            st, cls = states.get(p["position_key"], {}), m.classify(p, ov, smap, profiles)
            strat = cls["strategy"].capitalize() if cls["strategy"] else "UNCLASSIFIED"
            cost = f"{fmt_price(p['avg_cost'])}" if p.get("avg_cost") else "NO COST"
            price = fmt_price(st["last_price"]) if st.get("last_price") else "no price"
            pl = ""
            if st.get("last_price") and p.get("avg_cost") and p.get("quantity"):
                v = (Decimal(st["last_price"]) - Decimal(p["avg_cost"])) * Decimal(p["quantity"])
                total += v
                pl = f" P/L {'-' if v < 0 else '+'}${abs(v):,.2f}"
            ret = f" {float(st['last_return']):+.2f}%" if st.get("last_return") else ""
            flag = "" if (p.get("recon_status") in ("reconciled", "transactions_only")) else " ⚠" + (p.get("recon_status") or "?")
            stale = " (stale)" if st.get("status") in ("stale", "no_price") else ""
            lines.append(f"`{p['ticker']}` {p.get('quantity') or '?'} @ {cost} -> {price}{stale}{pl}{ret} | {strat} | "
                         f"{STATE_LABEL.get(st.get('state') or 'normal', 'normal')}{flag}")
        lines.append(f"Total unrealized P/L (valid prices only): {'-' if total < 0 else '+'}${abs(total):,.2f}")
        lines.append("Entry price = cost basis from StockTrak transactions where reconciled; ⚠ = see /portfolio check.")
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @portfolio.command(name="transactions", description="StockTrak transaction history for one stock")
    @app_commands.describe(symbol="e.g. MU")
    async def p_txns(inter: discord.Interaction, symbol: str):
        if not await ok(inter, need_risk=False):
            return
        t = normalize_ticker(symbol)
        rows = await _t(db.txn_list, t) if t else []
        if not rows:
            return await inter.response.send_message(f"No stored transactions for `{sanitize_for_discord(symbol)[:12]}`. "
                                                     "Run `/portfolio sync` or import transactions.csv.", ephemeral=True)
        L = reconstruct(rows, cfg.risk.cost_method)[t]
        lines = [f"**{t}** {len(rows)} transaction(s) | open qty {L.quantity} | avg entry {L.avg_entry or 'n/a'} "
                 f"| cost basis {L.cost_basis(cfg.risk.include_fees) or 'n/a'} | realized P/L ${L.realized_pnl:,.2f} "
                 f"(locally calculated, {cfg.risk.cost_method} cost - StockTrak's own method is unverified)"]
        for r in rows[-12:]:
            fee = f" fee {r['fees']}" if Decimal(r["fees"]) else ""
            lines.append(f"{fmt_bahrain(parse_iso(r['executed_at']))[:16]} {r['type'].upper():5} {r['quantity']} @ {fmt_price(r['price'])}{fee}")
        lines += [f"⚠ {a}" for a in L.anomalies]
        if len(rows) > 12:
            lines.append(f"(showing the latest 12 of {len(rows)})")
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @portfolio.command(name="check", description="Entry price, current price, return, thresholds and risk status")
    @app_commands.describe(symbol="e.g. MU")
    async def p_check(inter: discord.Interaction, symbol: str):
        if not await ok(inter):
            return
        m, pos, states, ov, smap, profiles = await context()
        t, now = normalize_ticker(symbol), utcnow()
        p = next((x for x in pos if x["ticker"] == t), None)
        if p is None:
            return await inter.response.send_message("That ticker is not an active holding.", ephemeral=True)
        st, cls = states.get(p["position_key"], {}), m.classify(p, ov, smap, profiles)
        lines = [f"**{t}** {sanitize_for_discord(p.get('company') or '')}",
                 f"Quantity {p.get('quantity') or 'n/a'} | entry price (ex-fees) {fmt_price(p['entry_price']) if p.get('entry_price') else 'n/a'} "
                 f"| cost basis used {fmt_price(p['avg_cost']) if p.get('avg_cost') else 'MISSING'}",
                 f"Cost source: {m.cost_label(p)}",
                 f"Current price: {fmt_price(st['last_price']) if st.get('last_price') else 'n/a'} ({_age(st.get('last_price_ts'), now)}, {m.provider.info.name})",
                 (f"Return: {float(st['last_return']):+.2f}%" if st.get("last_return") else "Return: n/a")
                 + (f" | unrealized P/L ${(Decimal(st['last_price']) - Decimal(p['avg_cost'])) * Decimal(p['quantity']):,.2f}" if st.get("last_price") and p.get("avg_cost") and p.get("quantity") else ""),
                 f"Sector: {cls['sector'] or 'UNCLASSIFIED'}" + (f" (via {cls['source']})" if cls["source"] else f" - {cls['reason']}"),
                 f"Risk status: {STATE_LABEL.get(st.get('state') or 'normal', 'normal')} | data: {st.get('status')}" + (f" - {sanitize_for_discord(st['detail'])}" if st.get("detail") else "")]
        if cls["strategy"]:
            r = RULES[cls["strategy"]]
            lines.append(f"{cls['strategy'].capitalize()} thresholds: take profit assess {pct_text(r.take_assess)}, sell {pct_text(r.take_sell)}; "
                         f"stop loss assess {pct_text(r.stop_assess)}, sell {pct_text(r.stop_sell)}")
        if p.get("recon_status") and p["recon_status"] not in ("reconciled",):
            lines.append(f"⚠ Reconciliation [{p['recon_status']}]: {sanitize_for_discord(p.get('recon_detail') or '')}")
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    @portfolio.command(name="sync", description="Refresh StockTrak holdings and transactions, then recalculate risk")
    async def p_sync(inter: discord.Interaction):
        if not await ok(inter):
            return
        await inter.response.defer(ephemeral=True)
        out = await mon().sync()
        cyc = await mon().run_cycle()
        n = await _t(db.txn_count)
        issues = await _t(db.issues_recent, 3)
        rc = await _t(db.recon_all)
        flagged = [r["ticker"] for r in rc if r["status"] not in ("reconciled", "transactions_only")]
        tail = f" Stored transactions: {n}. Reconciliation flags: {', '.join(flagged) or 'none'}."
        if issues:
            tail += " Recent import notes: " + "; ".join(sanitize_for_discord(i["detail"])[:120] for i in issues)
        if cyc is not None:
            tail += f" Evaluation: {cyc.skipped}." if cyc.skipped else f" Evaluated {cyc.evaluated}; alerts queued {cyc.alerts}."
        await inter.followup.send(truncate(("✅ " if out.ok else "⚠️ ") + sanitize_for_discord(out.message) + tail, 1900), ephemeral=True)

    tree.add_command(portfolio)

    api = app_commands.Group(name="api", description="Market-data API status", guild_ids=[cfg.guild_id])

    @api.command(name="status", description="Finnhub connection, rate usage, freshness and recent errors")
    async def api_status(inter: discord.Interaction):
        if not await ok(inter, need_risk=False):
            return
        prov = getattr(services, "provider", None)
        if prov is None:
            return await inter.response.send_message("Market data is not enabled (RISK_ENABLED and GAINERS_ENABLED are both false).", ephemeral=True)
        s, now = prov.status(), utcnow()
        eps = ", ".join(f"{k}={v}" for k, v in sorted(s["endpoints"].items())) or "not probed yet (run --check-finnhub)"
        lines = [f"Provider: {prov.info.name} - {prov.info.freshness}",
                 f"Requests: {s['calls']} (ok {s['ok']}) | errors: {s['errors'] or 'none'} | rate-limit hits {s['rate_limit_hits']} | deferred {s['deferred']}",
                 f"Finnhub keys: {len(s['keys'])} configured, {sum(k['state'] == 'ready' for k in s['keys'])} ready",
                 f"Budget used in the last minute: {s['budget_used_last_minute']}/{cfg.finnhub_calls_per_minute}",
                 f"Last successful request: {_age(s['last_success_at'], now) if s['last_success_at'] else 'never'}",
                 f"Newest quote timestamp: {fmt_bahrain(s['newest_quote_ts']) + ' (' + _age(s['newest_quote_ts'], now) + ')' if s['newest_quote_ts'] else 'none yet'}",
                 f"Endpoints (plan='premium/forbidden'): {eps}",
                 f"Last error: {sanitize_for_discord(s['last_error']) if s['last_error'] else 'none'}"
                 + (f" ({_age(s['last_error_at'], now)})" if s["last_error_at"] else "")]
        await inter.response.send_message(truncate("\n".join(lines), 1900), ephemeral=True)

    tree.add_command(api)
