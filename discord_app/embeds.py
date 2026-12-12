from __future__ import annotations

from decimal import Decimal

import discord

from ai.format import advice_text, news_line
from ai.parsing import Advice, NewsRead
from risk.rules import risk_title
from text import discord_ago, fmt_bahrain, fmt_price, window_label, parse_iso, sanitize_for_discord, truncate

TEST_ARTICLE = {
    "headline": "TEST ALERT: this is a synthetic message, not real news",
    "summary": "Sent by /testnews to confirm the bot can post in this channel. No article is associated with it.",
    "publisher": "StockNewsBot (test)", "published_at": None, "first_seen": None, "category": "Test",
    "url": None, "tickers": [],
}


def _label(t: str, names: dict[str, str | None]) -> str:
    n = names.get(t)
    return f"{sanitize_for_discord(n)} ({t})" if n else t


def build_embed(article: dict, names: dict[str, str | None], test: bool = False) -> discord.Embed:
    tickers = article.get("tickers") or []
    who = ", ".join(_label(t, names) for t in tickers[:4]) + (f" +{len(tickers) - 4} more" if len(tickers) > 4 else "")
    title = " — ".join(x for x in (who, article.get("category")) if x) or "Stock news"
    if test:
        title = "[TEST] " + title
    url = article.get("url")
    read = _news_read(article)  # optional AI extras; None = the message is built exactly as it always was
    body = truncate(sanitize_for_discord(article.get("summary") or ""), 600)
    headline = article["headline"]
    colour = discord.Colour.orange() if test else discord.Colour.blue()
    if read:
        body = "**AI summary:** " + truncate(sanitize_for_discord(read.summary), 600)
        if read.headline_en:
            headline = read.headline_en
        if not test:
            colour = {"bullish": discord.Colour.green(), "bearish": discord.Colour.red()}.get(read.sentiment, discord.Colour.light_grey())
    if url:
        safe = url.replace(")", "%29").replace(" ", "%20")
        body = (body + "\n\n" if body else "") + f"[Read full article]({safe})"
    embed = discord.Embed(title=truncate(sanitize_for_discord(headline), 256), description=truncate(body, 4000),
                          url=url or None, colour=colour)
    embed.set_author(name=truncate(title, 256))
    embed.add_field(name="Source", value=truncate(sanitize_for_discord(article.get("publisher") or "Unknown"), 1024), inline=True)
    when = article.get("published_at") or article.get("first_seen")
    embed.add_field(name="Published", value=discord_ago(parse_iso(when)) if when else "n/a", inline=True)
    if read:
        embed.add_field(name="AI read", value=truncate(news_line(read), 1024), inline=False)
        if read.headline_en:
            embed.add_field(name=f"Original headline ({sanitize_for_discord(read.language)})",
                            value=truncate(sanitize_for_discord(article["headline"]), 1024), inline=False)
    if tickers:
        embed.set_footer(text=truncate("Tracked: " + ", ".join(tickers), 2048))
    return embed


def _news_read(article: dict) -> NewsRead | None:
    raw = article.get("ai")
    if not raw:
        return None
    try:
        return NewsRead.from_dict(raw)
    except (KeyError, TypeError, ValueError):  # a malformed AI block must never break the message
        return None


def build_daily_gainer_embed(a: dict) -> discord.Embed:
    """'Up X% on the day' tier alert (the stock crossed a daily-gain tier such as 1%, 3%, 5%, 10%)."""
    sym = sanitize_for_discord(a["symbol"])
    session = {"pre": " (pre-market)", "after": " (after-hours)"}.get(a.get("session"), "")
    tier = Decimal(a["tier"]).normalize()
    pct = Decimal(a["daily_change"])
    colour = (discord.Colour.gold() if tier >= 10 else discord.Colour.orange() if tier >= 5 else discord.Colour.green())
    e = discord.Embed(title=f"TOP GAINER +{tier:f}% TIER — {sym}{session}", colour=colour,
                      description=f"**{sym}** is up **{pct:+.2f}%** today (vs previous close)")
    e.add_field(name="Symbol", value=sym, inline=True)
    if a.get("company"):
        e.add_field(name="Company", value=truncate(sanitize_for_discord(a["company"]), 200), inline=True)
    e.add_field(name="Current price", value=fmt_price(a["price"]), inline=True)
    e.add_field(name="Previous close", value=fmt_price(a["ref_price"]), inline=True)
    e.add_field(name="Change today", value=f"{pct:+.2f}%", inline=True)
    e.add_field(name="Tier reached", value=f"{tier:f}%", inline=True)
    if a.get("rank") and a.get("scanned"):
        e.add_field(name="Rank among scanned", value=f"#{a['rank']} of {a['scanned']}", inline=True)
    if a.get("exchange"):
        e.add_field(name="Exchange", value=sanitize_for_discord(a["exchange"]), inline=True)
    e.add_field(name="Detected", value=discord_ago(parse_iso(a["detected_at"])), inline=True)
    e.add_field(name="Data source", value=truncate(sanitize_for_discord(a["source"]), 200), inline=True)
    if a.get("volume_note"):
        e.add_field(name="Note", value=truncate(sanitize_for_discord(a["volume_note"]), 300), inline=False)
    e.add_field(name="Data freshness", value=discord_ago(parse_iso(a["quote_ts"])), inline=False)
    e.set_footer(text="Automated monitoring alert - not financial advice")
    return e


def build_gainer_embed(a: dict) -> discord.Embed:
    if a.get("kind") == "daily":
        return build_daily_gainer_embed(a)
    sym = sanitize_for_discord(a["symbol"])
    window = window_label(a["window_seconds"])
    session = {"pre": " (pre-market)", "after": " (after-hours)"}.get(a.get("session"), "")
    e = discord.Embed(title=f"PRICE SPIKE DETECTED — {sym}{session}", colour=discord.Colour.green())
    e.add_field(name="Symbol", value=sym, inline=True)
    if a.get("company"):
        e.add_field(name="Company", value=truncate(sanitize_for_discord(a["company"]), 200), inline=True)
    e.add_field(name="Current price", value=fmt_price(a["price"]), inline=True)
    e.add_field(name=f"Price {window} ago", value=fmt_price(a["ref_price"]), inline=True)
    e.add_field(name=f"{window.capitalize()} change", value=f"{Decimal(a['change_5m']):+.2f}%", inline=True)
    if a.get("daily_change") is not None:
        e.add_field(name="Daily change", value=f"{Decimal(a['daily_change']):+.2f}%", inline=True)
    if a.get("volume"):
        note = f" ({a['volume_note']})" if a.get("volume_note") else ""
        e.add_field(name="Volume", value=f"{int(a['volume']):,}{note}", inline=True)
    if a.get("exchange"):
        e.add_field(name="Exchange", value=sanitize_for_discord(a["exchange"]), inline=True)
    e.add_field(name="Detected", value=discord_ago(parse_iso(a["detected_at"])), inline=True)
    e.add_field(name="Data source", value=truncate(sanitize_for_discord(a["source"]), 200), inline=True)
    e.add_field(name="Data freshness", value=discord_ago(parse_iso(a["quote_ts"])), inline=False)
    e.set_footer(text="Automated monitoring alert - not financial advice")
    return e


def _qty(v) -> str:
    d = Decimal(str(v)).normalize()
    return f"{d:,f}"


def build_risk_embed(a: dict) -> discord.Embed:
    take = a["side"] == "take_profit"
    e = discord.Embed(title=truncate(risk_title(a), 256), colour=discord.Colour.green() if take else discord.Colour.red())
    if a.get("company"):
        e.add_field(name="Company", value=truncate(sanitize_for_discord(a["company"]), 200), inline=True)
    e.add_field(name="Sector", value=sanitize_for_discord(a.get("sector") or "n/a"), inline=True)
    e.add_field(name="Strategy", value=a["strategy"].capitalize(), inline=True)
    e.add_field(name="Quantity held", value=_qty(a["quantity"]) if a.get("quantity") else "n/a", inline=True)
    e.add_field(name="Average entry price (cost basis)", value=fmt_price(a["avg_cost"]), inline=True)
    e.add_field(name="Current price", value=f"{fmt_price(a['price'])} {a.get('currency') or ''}".strip(), inline=True)
    e.add_field(name="Unrealized return", value=f"{Decimal(a['return_pct']):+.2f}%", inline=True)
    if a.get("pnl") is not None:
        pnl = Decimal(a["pnl"])
        e.add_field(name="Unrealized P/L", value=f"{'-' if pnl < 0 else '+'}${abs(pnl):,.2f}", inline=True)
    e.add_field(name="Assessment range", value=f"{a['assess_threshold']} to {a['sell_threshold']}", inline=True)
    e.add_field(name="Threshold", value=a["sell_threshold"], inline=True)
    e.add_field(name="Detected", value=discord_ago(parse_iso(a["detected_at"])), inline=True)
    e.add_field(name="Data freshness", value=discord_ago(parse_iso(a["price_ts"])), inline=True)
    if a.get("note"):
        e.add_field(name="Data check", value=truncate(sanitize_for_discord(a["note"]), 500), inline=False)
    advice = _advice(a)
    if advice:
        e.add_field(name="🤖 AI second opinion", value=truncate(sanitize_for_discord(advice_text(advice)), 1024), inline=False)
    return e


def _advice(alert: dict) -> Advice | None:
    raw = alert.get("ai_advice")
    if not raw:
        return None
    try:
        return Advice.from_dict(raw)
    except (KeyError, TypeError, ValueError):
        return None


# ------------------------------------------------------------------------------------------------ global digests
def _pct_cell(row: dict) -> str:
    if row.get("pct") is None:
        return "n/a"
    return f"{Decimal(row['pct']):+.2f}%"


def _row_line(row: dict) -> str:
    note = "" if row.get("pct") is not None else f"  ({row.get('note') or 'no data'})"
    return f"{row['symbol']:<5} {row['name'][:34]:<34} {_pct_cell(row):>8}{note}"


def build_digest_embed(p: dict) -> discord.Embed:
    from ai.format import digest_ai_text
    from ai.parsing import DigestRead

    e = discord.Embed(title=truncate(f"🌍 {sanitize_for_discord(p['region_label'])} market close - {p['session_date']}", 256),
                      colour=discord.Colour.blurple())
    closed = parse_iso(p["closed_at"])
    shut = "; ".join(f"{sanitize_for_discord(n)} ({sanitize_for_discord(w)})" for n, w in p.get("shut", []))
    e.description = truncate(f"Last close: {fmt_bahrain(closed)} (Bahrain) · {sanitize_for_discord(p['window'])}\n"
                             f"Traded: {sanitize_for_discord(', '.join(p['open']))}" + (f"\nClosed today: {shut}" if shut else ""), 1000)
    rows = [p["headline"], *p.get("rows", [])]
    e.add_field(name="Proxy moves: US-listed ETF, 1-day change vs previous US close (NOT the local index)",
                value="```\n" + truncate("\n".join(_row_line(r) for r in rows), 900) + "\n```", inline=False)
    if p.get("data_note"):
        e.add_field(name="Data", value=truncate(sanitize_for_discord(p["data_note"]), 300), inline=False)
    if p.get("sectors"):
        e.add_field(name="Sector proxies", value="```\n" + truncate("\n".join(_row_line(r) for r in p["sectors"]), 600) + "\n```", inline=False)
    else:
        e.add_field(name="Sectors", value="n/a - no free regional sector data exists for this region.", inline=False)
    if p.get("us_reference"):
        e.add_field(name="US reference", value=truncate(sanitize_for_discord(p["us_reference"]), 200), inline=False)
    heads = p.get("headlines") or []
    e.add_field(name="Main headlines (CNBC section feeds)",
                value=truncate("\n".join(f"• {sanitize_for_discord(h)}" for h in heads), 900) if heads else "No regional headlines found.",
                inline=False)
    if p.get("ai"):
        e.add_field(name="Spillover to the US (AI)", value=truncate(sanitize_for_discord(digest_ai_text(DigestRead.from_dict(p["ai"]))), 1000),
                    inline=False)
    elif p.get("ai_note"):
        e.add_field(name="Spillover to the US (AI)", value=truncate(sanitize_for_discord(p["ai_note"]), 300), inline=False)
    e.set_footer(text="Data: US-listed proxy ETFs via Finnhub. Advice, not prediction - nothing here trades or changes your rules.")
    return e


def build_rollup_embed(p: dict) -> discord.Embed:
    from ai.format import digest_ai_text
    from ai.parsing import DigestRead

    e = discord.Embed(title="🌅 Global close roll-up before the US open", colour=discord.Colour.blurple())
    e.description = sanitize_for_discord(p["window"])
    lines = []
    for i in p["items"]:
        h = i.get("headline") or {}
        pct = "n/a" if h.get("pct") is None else f"{Decimal(h['pct']):+.2f}%"
        lines.append(f"{sanitize_for_discord(i['region']):<14} {h.get('symbol', '?'):<5} {pct:>8}  {sanitize_for_discord(i.get('tone') or 'no AI view')}")
    e.add_field(name="Regions (proxy ETF, 1-day change vs previous US close)", value="```\n" + truncate("\n".join(lines), 900) + "\n```", inline=False)
    if p.get("ai"):
        e.add_field(name="Spillover to the US (AI)", value=truncate(sanitize_for_discord(digest_ai_text(DigestRead.from_dict(p["ai"]))), 1000), inline=False)
    elif p.get("ai_note"):
        e.add_field(name="Spillover to the US (AI)", value=sanitize_for_discord(p["ai_note"]), inline=False)
    e.set_footer(text="Advice, not prediction. Proxy ETFs are not the local indices.")
    return e
