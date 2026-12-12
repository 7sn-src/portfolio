"""Shared table -> StockEntry logic for CSV files and scraped HTML tables."""
from __future__ import annotations

import re
from typing import Iterable, Sequence

from models import StockEntry, normalize_ticker

SYMBOL = {"symbol", "ticker", "sym", "ticker symbol", "stock symbol"}
NAME = {"company", "name", "description", "security", "company name", "security name", "stock"}


def _num(s: str | None) -> float | None:
    if s is None:
        return None
    m = re.sub(r"[^0-9.\-]", "", str(s))
    try:
        return float(m) if m not in ("", "-", ".") else None
    except ValueError:
        return None


PRICE = {"price", "current price", "last price", "market price", "last", "current", "last trade"}
SECTOR = {"sector", "gics sector", "industry sector"}
CURRENCY = {"currency", "ccy"}
REPORTED = {"gain/loss %", "gain/loss (%)", "% gain/loss", "unrealized %", "unrealized gain/loss %", "return %",
            "% return", "total return %", "unrealized return %", "p/l %", "pl %"}


def find_columns(headers: Sequence[str]) -> dict[str, int] | None:
    h = [re.sub(r"\s+", " ", x.strip().lower()) for x in headers]
    sym = next((i for i, x in enumerate(h) if x in SYMBOL), None)
    if sym is None:
        return None
    cols = {"symbol": sym}
    for i, x in enumerate(h):
        if i == sym:
            continue
        if "name" not in cols and x in NAME:
            cols["name"] = i
        elif "qty" not in cols and x in {"quantity", "qty", "shares", "units"}:
            cols["qty"] = i
        elif "avg" not in cols and (("avg" in x or "average" in x) and ("price" in x or "cost" in x)
                                    or x in {"cost basis", "purchase price", "price paid"}):
            cols["avg"] = i
        elif "price" not in cols and x in PRICE:
            cols["price"] = i
        elif "sector" not in cols and x in SECTOR:
            cols["sector"] = i
        elif "currency" not in cols and x in CURRENCY:
            cols["currency"] = i
        elif "reported" not in cols and x in REPORTED:
            cols["reported"] = i
    return cols


def _cell(r: Sequence[str], cols: dict, key: str) -> str | None:
    if key in cols and len(r) > cols[key] and r[cols[key]].strip():
        return r[cols[key]].strip()
    return None


def merge_lots(old: StockEntry, new: StockEntry) -> StockEntry:
    """Combine two rows of the same ticker (separate lots): sum quantity, weighted-average cost.
    If any lot lacks quantity or cost, the combined cost basis is unknown (None) rather than invented."""
    if old.quantity is not None and new.quantity is not None:
        qty = round(old.quantity + new.quantity, 8)
        if old.avg_price is not None and new.avg_price is not None and qty > 0:
            avg = round((old.quantity * old.avg_price + new.quantity * new.avg_price) / qty, 6)
        else:
            avg = None
    else:
        qty, avg = old.quantity if old.quantity is not None else new.quantity, None
    return StockEntry(old.ticker, old.name or new.name, qty, avg, old.sector or new.sector,
                      old.market_price if old.market_price is not None else new.market_price,
                      old.currency or new.currency, None)  # per-lot reported % no longer applies to the aggregate


def rows_to_entries(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> list[StockEntry]:
    cols = find_columns(headers)
    if cols is None:
        raise ValueError("no Symbol/Ticker column found")
    out: dict[str, StockEntry] = {}
    for r in rows:
        if len(r) <= cols["symbol"]:
            continue
        t = normalize_ticker(r[cols["symbol"]])
        if not t:
            continue
        rep = _num(_cell(r, cols, "reported"))
        entry = StockEntry(t, _cell(r, cols, "name"), _num(_cell(r, cols, "qty")), _num(_cell(r, cols, "avg")),
                           _cell(r, cols, "sector"), _num(_cell(r, cols, "price")), _cell(r, cols, "currency"), rep)
        out[t] = merge_lots(out[t], entry) if t in out else entry
    return list(out.values())


_SNAP = {
    "portfolio_value": r"Portfolio Value\s*\$?([\d,]+\.?\d*)",
    "return_pct": r"Portfolio Return\s*(-?[\d.]+)\s*%",
    "cash": r"Cash Balance\s*\$?([\d,]+\.?\d*)",
    "buying_power": r"Buying Power\s*\$?([\d,]+\.?\d*)",
}


def parse_account_snapshot(html: str) -> dict:
    """Header strip of the dashboard: portfolio value, return %, cash balance, buying power and trades used / limit
    (e.g. 'Trades Made 96 / 400'). Missing fields are simply absent - nothing is guessed."""
    from bs4 import BeautifulSoup

    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    out: dict = {}
    for key, rx in _SNAP.items():
        m = re.search(rx, text)
        if m:
            out[key] = float(m.group(1).replace(",", ""))
    m = re.search(r"Trades Made\s*(\d+)\s*/\s*(\d+)", text)
    if m:
        out["trades_used"], out["trades_limit"] = int(m.group(1)), int(m.group(2))
    return out
