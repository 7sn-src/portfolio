"""Risk-management dashboard rows (aggressive AND conservative, never one set of thresholds for both).

Uses the SAME rules and classification as the live Discord monitor. Returns are measured against the entry price (cost basis),
never the daily change. An ASSESSMENT is a warning to review; a SELL TRIGGER is the threshold itself.
"""
from __future__ import annotations

from decimal import Decimal

from database import Database
from risk.monitor import classify_position
from risk.rules import RULES, levels, load_sector_map, pct_text
from text import parse_iso, utcnow


def _ranges(strategy: str) -> dict:
    r = RULES[strategy]
    return {"take_profit_assess": f"{pct_text(r.take_assess)} to {pct_text(r.take_sell)}", "take_profit_sell": f"{pct_text(r.take_sell)} or higher",
            "stop_loss_assess": f"{pct_text(r.stop_assess)} to {pct_text(r.stop_sell)}", "stop_loss_sell": f"{pct_text(r.stop_sell)} or worse"}


ACTIONS = {
    "take_profit_sell": "SELL TRIGGER (take profit) reached: review and decide whether to sell per the strategy",
    "stop_loss_sell": "SELL TRIGGER (stop loss) reached: review and decide whether to sell per the strategy",
    "take_profit_assess": "ASSESSMENT (take profit): in the assessment zone - review the position",
    "stop_loss_assess": "ASSESSMENT (stop loss): in the assessment zone - review the position",
    "normal": "Hold / keep monitoring",
}


def build_risk_rows(db: Database, sector_map_file: str = "data/sector_map.json") -> dict:
    now = utcnow()
    states, overrides = db.risk_states(), db.risk_overrides()
    smap = load_sector_map(sector_map_file)
    positions = db.risk_positions()
    profiles = {p["ticker"]: db.get_profile_any_age(p["ticker"]) for p in positions}
    held, out = {p["ticker"] for p in positions}, {"aggressive": [], "conservative": [], "unclassified": [], "considered": []}
    for p in positions:
        st = states.get(p["position_key"], {})
        cls = classify_position(p, overrides, smap, profiles)
        row = {"ticker": p["ticker"], "company": p.get("company"), "sector": cls["sector"] or "UNCLASSIFIED",
               "classification": cls["strategy"].capitalize() if cls["strategy"] else "Unclassified",
               "classification_source": cls["source"] or cls["reason"], "quantity": p.get("quantity"),
               "entry_price": p.get("avg_cost"), "entry_price_ex_fees": p.get("entry_price"), "cost_source": p.get("cost_source"),
               "recon_status": p.get("recon_status"), "current_price": st.get("last_price"), "price_time": st.get("last_price_ts"),
               "unrealized_return_pct": st.get("last_return"), "unrealized_pnl": None, "data_status": st.get("status") or "no evaluation yet"}
        if cls["strategy"]:
            row.update(_ranges(cls["strategy"]))
        price_age = (now - parse_iso(st["last_price_ts"])).total_seconds() if st.get("last_price_ts") else None
        row["price_age_hours"] = None if price_age is None else round(price_age / 3600, 2)
        if st.get("last_price") and p.get("avg_cost") and p.get("quantity"):
            row["unrealized_pnl"] = str((Decimal(st["last_price"]) - Decimal(p["avg_cost"])) * Decimal(p["quantity"]))
        if not p.get("avg_cost"):
            row["status"], row["action"] = "NO ENTRY PRICE", "Entry price missing: import StockTrak transactions to compute the return"
        elif not cls["strategy"]:
            row["status"], row["action"] = "UNCLASSIFIED", f"Review needed: {cls['reason']}. Classify with /risk classify or the sector map"
        elif not st.get("last_return"):
            row["status"], row["action"] = "NO PRICE", "No valid market price stored yet"
        else:
            tk, sl = levels(Decimal(st["last_return"]), RULES[cls["strategy"]])
            key = ("take_profit_sell" if tk == 2 else "take_profit_assess" if tk == 1 else "stop_loss_sell" if sl == 2 else "stop_loss_assess" if sl == 1 else "normal")
            row["status"] = {"take_profit_sell": "SELL TRIGGER - take profit", "stop_loss_sell": "SELL TRIGGER - stop loss",
                             "take_profit_assess": "ASSESSMENT - take profit", "stop_loss_assess": "ASSESSMENT - stop loss", "normal": "Within thresholds"}[key]
            row["action"] = ACTIONS[key]
            if price_age is not None and price_age > 24 * 3600:
                row["action"] += f" (price is {price_age / 3600:.0f}h old - may be stale)"
        out[cls["strategy"] or "unclassified"].append(row)
    for s in db.list_stocks():  # stocks we consider buying (watchlist / manually tracked) but do not hold
        if s["ticker"] in held or not (s["in_watchlist"] or s["manual"]):
            continue
        fake = {"ticker": s["ticker"], "sector_raw": None}
        cls = classify_position(fake, overrides, smap, {s["ticker"]: db.get_profile_any_age(s["ticker"])})
        out["considered"].append({"ticker": s["ticker"], "company": s["company_name"], "sector": cls["sector"] or "UNCLASSIFIED",
                                  "classification": cls["strategy"].capitalize() if cls["strategy"] else "Unclassified",
                                  "classification_source": cls["source"] or cls["reason"],
                                  **(_ranges(cls["strategy"]) if cls["strategy"] else {}),
                                  "action": "Not held: thresholds apply from the entry price once bought" if cls["strategy"] else f"Review needed: {cls['reason']}"})
    return out
