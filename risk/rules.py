"""Portfolio risk rules (take-profit / stop-loss levels per strategy). Pure functions, Decimal arithmetic.

unrealized_return_pct = ((current_price - average_cost_basis) / average_cost_basis) * 100   (vs COST BASIS, never daily).

Levels per side (take-profit side / stop-loss side): 0 = none, 1 = ASSESSMENT range, 2 = THRESHOLD (sell) breached.
Boundaries are inclusive: gain >= assess and < sell -> assessment; gain >= sell -> threshold.
                          loss <= -assess and > -sell -> assessment; loss <= -sell -> threshold.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

AGGRESSIVE, CONSERVATIVE = "aggressive", "conservative"


@dataclass(frozen=True)
class Rule:
    take_assess: Decimal
    take_sell: Decimal
    stop_assess: Decimal  # negative
    stop_sell: Decimal  # negative


RULES = {
    AGGRESSIVE: Rule(Decimal(8), Decimal(11), Decimal(-6), Decimal(-8)),
    CONSERVATIVE: Rule(Decimal(4), Decimal(7), Decimal(-2), Decimal(-5)),
}
# Default sector lists (conservative = Healthcare, Consumer Discretionary, Utilities). They can be changed
# with RISK_AGGRESSIVE_SECTORS / RISK_CONSERVATIVE_SECTORS / RISK_AGGRESSIVE_STOP_SELL (see `configure`).
DEFAULT_AGGRESSIVE = ("Technology", "Financials", "Industrials", "Energy")
DEFAULT_CONSERVATIVE = ("Healthcare", "Consumer Discretionary", "Utilities")
DEFAULT_AGGRESSIVE_STOP_SELL = Decimal(-8)
SECTOR_STRATEGY: dict[str, str] = {**{s: AGGRESSIVE for s in DEFAULT_AGGRESSIVE}, **{s: CONSERVATIVE for s in DEFAULT_CONSERVATIVE}}
# Every alias maps to a canonical sector NAME; whether that sector has a strategy is decided by SECTOR_STRATEGY.
_ALIASES = {
    "technology": "Technology", "information technology": "Technology", "tech": "Technology",
    "financials": "Financials", "financial": "Financials", "financial services": "Financials", "finance": "Financials",
    "industrials": "Industrials", "industrial": "Industrials",
    "energy": "Energy",
    "healthcare": "Healthcare", "health care": "Healthcare",
    "consumer discretionary": "Consumer Discretionary", "consumer cyclical": "Consumer Discretionary",
    "utilities": "Utilities", "utility": "Utilities",
    "consumer staples": "Consumer Staples", "consumer defensive": "Consumer Staples",
    # StockTrak's own industry names (seen in its dashboard pie chart): unambiguous ones only. "Retail Trade", "Consumer
    # Non-Durables", "Distribution Services", "Commercial Services", "Miscellaneous" stay unclassified on purpose.
    "electronic technology": "Technology", "technology services": "Technology",
    "health technology": "Healthcare", "health services": "Healthcare",
    "finance": "Financials", "energy minerals": "Energy",
    "producer manufacturing": "Industrials", "industrial services": "Industrials", "transportation": "Industrials",
    "consumer durables": "Consumer Discretionary", "consumer services": "Consumer Discretionary",
}
# Real sectors that are not part of the strategy table unless configured: recognised, but NEVER silently mapped.
OUTSIDE = {"materials", "basic materials", "real estate", "communication services", "communications", "telecommunications"}


def configure(aggressive=DEFAULT_AGGRESSIVE, conservative=DEFAULT_CONSERVATIVE, aggressive_stop_sell: Decimal | None = None) -> None:
    """Apply sector lists / the aggressive stop-loss sell trigger (idempotent; called when the risk monitor starts)."""
    def canon(name: str) -> str:
        key = " ".join(name.lower().replace("&", "and").replace("-", " ").split())
        if key not in _ALIASES:
            raise ValueError(f"unknown sector {name!r}; known: {', '.join(sorted(set(_ALIASES.values())))}")
        return _ALIASES[key]
    agg, con = [canon(x) for x in aggressive], [canon(x) for x in conservative]
    both = set(agg) & set(con)
    if both:
        raise ValueError(f"sector(s) in both lists: {', '.join(sorted(both))}")
    SECTOR_STRATEGY.clear()
    SECTOR_STRATEGY.update({**{x: AGGRESSIVE for x in agg}, **{x: CONSERVATIVE for x in con}})
    stop = aggressive_stop_sell if aggressive_stop_sell is not None else DEFAULT_AGGRESSIVE_STOP_SELL
    RULES[AGGRESSIVE] = Rule(Decimal(8), Decimal(11), Decimal(-6), stop)


@dataclass(frozen=True)
class SectorResult:
    sector: str | None  # canonical name among the seven, else None
    strategy: str | None
    reason: str = ""


def normalize_sector(raw: str | None) -> SectorResult:
    key = " ".join((raw or "").lower().replace("&", "and").replace("-", " ").split())
    if not key:
        return SectorResult(None, None, "no sector data")
    if key in _ALIASES:
        sec = _ALIASES[key]
        if sec in SECTOR_STRATEGY:
            return SectorResult(sec, SECTOR_STRATEGY[sec])
        return SectorResult(None, None, f"sector '{raw}' is outside the configured aggressive/conservative sectors - review needed")
    if key in OUTSIDE:
        return SectorResult(None, None, f"sector '{raw}' is outside the configured aggressive/conservative sectors - review needed")
    return SectorResult(None, None, f"unrecognised sector '{raw}'")


def unrealized_return(price: Decimal, cost: Decimal) -> Decimal:
    return (price - cost) / cost * 100


def levels(ret: Decimal, rule: Rule) -> tuple[int, int]:
    take = 2 if ret >= rule.take_sell else 1 if ret >= rule.take_assess else 0
    stop = 2 if ret <= rule.stop_sell else 1 if ret <= rule.stop_assess else 0
    return take, stop


def buffered_levels(ret: Decimal, rule: Rule, buf: Decimal) -> tuple[int, int]:
    """Levels with hysteresis: a level only re-arms once the return is `buf` points back inside the lower zone."""
    take = 2 if ret >= rule.take_sell - buf else 1 if ret >= rule.take_assess - buf else 0
    stop = 2 if ret <= rule.stop_sell + buf else 1 if ret <= rule.stop_assess + buf else 0
    return take, stop


def state_name(take: int, stop: int) -> str:
    if take:
        return "take_profit_sell" if take == 2 else "take_profit_assess"
    if stop:
        return "stop_loss_sell" if stop == 2 else "stop_loss_assess"
    return "normal"


STATE_LABEL = {"normal": "normal", "take_profit_assess": "ASSESS take-profit", "take_profit_sell": "TAKE-PROFIT threshold",
               "stop_loss_assess": "ASSESS stop-loss", "stop_loss_sell": "STOP-LOSS threshold"}


def pct_text(v: Decimal) -> str:
    return f"{v:+f}".rstrip("0").rstrip(".") + "%" if v != v.to_integral() else f"{int(v):+d}%"


@dataclass
class Decision:
    take_level: int
    stop_level: int
    state: str
    alert: dict | None = None  # side, kind, level, assess_threshold, sell_threshold


def decide(rule: Rule, ret: Decimal, take_level: int, stop_level: int, now: datetime,
           last_alert_at: datetime | None, rearm_buffer: Decimal, reminder_seconds: int = 0) -> Decision:
    """Alert on ESCALATION only (including a direct jump to the sell threshold). De-escalation re-arms with hysteresis.
    Called only with a VALID evaluation: data outages never reach this function, so they cannot look like recovery."""
    cur_take, cur_stop = levels(ret, rule)
    buf_take, buf_stop = buffered_levels(ret, rule, rearm_buffer)
    alert = None
    new = {"take": take_level, "stop": stop_level}
    for side, cur, buf, old in (("take", cur_take, buf_take, take_level), ("stop", cur_stop, buf_stop, stop_level)):
        if cur > old:
            new[side] = cur
            alert = {"side": "take_profit" if side == "take" else "stop_loss", "level": cur,
                     "kind": "threshold" if cur == 2 else "assessment"}
        elif cur < old and buf < old:
            new[side] = buf
        elif cur == old >= 1 and reminder_seconds and last_alert_at is not None \
                and now - last_alert_at >= timedelta(seconds=reminder_seconds):
            alert = {"side": "take_profit" if side == "take" else "stop_loss", "level": cur, "kind": "reminder"}
    if alert:
        take_side = alert["side"] == "take_profit"
        alert["assess_threshold"] = pct_text(rule.take_assess if take_side else rule.stop_assess)
        alert["sell_threshold"] = pct_text(rule.take_sell if take_side else rule.stop_sell)
    return Decision(new["take"], new["stop"], state_name(cur_take, cur_stop), alert)


def load_sector_map(path: str | os.PathLike) -> dict[str, str]:
    """Optional user-maintained {"TICKER": "Sector"} JSON file; unreadable files are ignored (reported elsewhere)."""
    p = Path(path)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return {str(k).upper(): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def risk_title(a: dict) -> str:
    """Embed title. ASSESSMENT alerts are always explicitly labelled; thresholds read 'REACHED'."""
    t = "".join(ch for ch in str(a["ticker"]).replace("@", "") if ch.isprintable())
    name = "TAKE-PROFIT" if a["side"] == "take_profit" else "STOP-LOSS"
    if a["kind"] == "assessment":
        return f"ASSESSMENT — {name} RANGE ENTERED — {t}"
    if a["kind"] == "reminder":
        return f"REMINDER — {name} {'THRESHOLD STILL REACHED' if a['level'] == 2 else 'RANGE STILL ACTIVE'} — {t}"
    return f"{name} THRESHOLD REACHED — {t}"


# Finnhub's `finnhubIndustry` is NOT the GICS sector. Only industries that map unambiguously onto one of the seven
# configured sectors are mapped (a documented approximation - verify, and override with /risk classify). Ambiguous or
# out-of-scope industries (e.g. "Retail" = staples OR discretionary) stay UNCLASSIFIED on purpose.
FINNHUB_INDUSTRY = {
    "technology": "Technology", "semiconductors": "Technology",
    "banking": "Financials", "financial services": "Financials", "insurance": "Financials",
    "energy": "Energy",
    "pharmaceuticals": "Healthcare", "biotechnology": "Healthcare", "health care": "Healthcare",
    "life sciences tools & services": "Healthcare",
    "beverages": "Consumer Staples", "food products": "Consumer Staples", "tobacco": "Consumer Staples",
    "utilities": "Utilities",
    "automobiles": "Consumer Discretionary", "auto components": "Consumer Discretionary",
    "hotels, restaurants & leisure": "Consumer Discretionary", "textiles, apparel & luxury goods": "Consumer Discretionary",
    "leisure products": "Consumer Discretionary", "household durables": "Consumer Discretionary",
    "aerospace & defense": "Industrials", "machinery": "Industrials", "electrical equipment": "Industrials",
    "building": "Industrials", "industrial conglomerates": "Industrials", "logistics & transportation": "Industrials",
    "airlines": "Industrials", "trading companies & distributors": "Industrials", "commercial services & supplies": "Industrials",
    "professional services": "Industrials", "construction": "Industrials", "road & rail": "Industrials", "marine": "Industrials",
}


def map_finnhub_industry(industry: str | None) -> SectorResult:
    key = " ".join((industry or "").lower().split())
    if not key:
        return SectorResult(None, None, "no Finnhub industry")
    sec = FINNHUB_INDUSTRY.get(key)
    if sec and sec in SECTOR_STRATEGY:
        return SectorResult(sec, SECTOR_STRATEGY[sec])
    if sec:
        return SectorResult(None, None, f"Finnhub industry '{industry}' maps to {sec}, which is not a configured aggressive/conservative sector - review needed")
    return SectorResult(None, None, f"Finnhub industry '{industry}' does not map unambiguously to one of the configured sectors")
