"""StockTrak transaction parsing (CSV and HTML tables) -> normalised transaction rows.

IMPORTANT: written without access to StockTrak (no network in the build sandbox, no public API/export docs known to me).
Column detection is therefore synonym-based and forgiving, never guessing silently: rows that cannot be understood are
reported as issues, not invented. Use `python bot.py --inspect-stocktrak` to see which columns your pages really have.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from models import normalize_ticker

SYN = {
    "date": {"date", "trade date", "transaction date", "executed", "executed at", "execution time", "time", "date/time",
             "order date", "date time", "datetime", "filled", "fill date", "settlement date", "createdate", "create date"},
    "symbol": {"symbol", "ticker", "sym", "ticker symbol", "stock symbol", "security symbol"},
    "type": {"type", "action", "transaction", "transaction type", "side", "order type", "buy/sell", "trade type", "activity", "transactiontype"},
    "qty": {"quantity", "qty", "shares", "units", "filled quantity", "executed quantity", "no. of shares"},
    "price": {"price", "execution price", "fill price", "exec price", "trade price", "avg price", "average price",
              "executed price", "price per share", "share price", "price paid"},
    "fees": {"commission", "commissions", "fees", "fee", "commission/fees", "commission & fees", "trading fees"},
    "total": {"amount", "total", "net amount", "value", "total amount", "trade value", "gross amount", "proceeds", "cost"},
    "id": {"id", "transaction id", "order id", "trade id", "reference", "reference number", "confirmation", "order #",
           "order number", "ref", "transaction #", "confirmation number"},
    "comment": {"comment", "comments", "notes"},
    "company": {"company", "name", "description", "security", "company name", "security name", "companyname"},
}
FORMATS = ["%m/%d/%Y - %H:%M", "%m/%d/%Y - %I:%M %p", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p",
           "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y", "%Y-%m-%d", "%b %d, %Y %I:%M:%S %p", "%b %d, %Y %I:%M %p",
           "%b %d, %Y %H:%M", "%b %d, %Y", "%B %d, %Y", "%d-%b-%Y", "%m/%d/%y", "%Y/%m/%d"]
DAY_FIRST = ["%d/%m/%Y - %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"]  # only tried when month-first is impossible (e.g. 25/10/2026)


class TxnParseError(Exception):
    pass


@dataclass
class TxnParse:
    rows: list[dict] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    ignored_other: int = 0  # dividends, fees, deposits, splits... (not position-changing trades)


def dec(s) -> Decimal | None:
    if s is None:
        return None
    t = str(s).strip()
    if not t or t in ("-", "—", "N/A", "n/a"):
        return None
    neg = t.startswith("(") and t.endswith(")")
    t = re.sub(r"[^0-9.\-]", "", t)
    if t in ("", "-", "."):
        return None
    try:
        d = Decimal(t)
    except InvalidOperation:
        return None
    return -d if neg else d


def plain(d: Decimal) -> Decimal:
    """Decimal without exponent notation (920, not 9.2E+2)."""
    return Decimal(format(d.normalize(), "f"))


def parse_when(s: str, tz: ZoneInfo) -> datetime | None:
    t = re.sub(r"\s+", " ", (s or "").strip()).replace("Sept ", "Sep ")
    t = re.sub(r"\s*(ET|EST|EDT)$", "", t)
    for fmt in FORMATS + DAY_FIRST:
        try:
            return datetime.strptime(t, fmt).replace(tzinfo=tz).astimezone(timezone.utc)
        except ValueError:
            continue
    try:
        d = datetime.fromisoformat(t.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=tz)).astimezone(timezone.utc)
    except ValueError:
        return None


def normalize_type(raw: str) -> str:
    t = re.sub(r"[^a-z ]", " ", (raw or "").lower())
    t = re.sub(r"\s+", " ", t).strip()
    if "cover" in t:
        return "cover"
    if "short" in t:
        return "short"
    if t.startswith(("buy", "purchase", "bought", "bto", "market buy", "limit buy")) or " buy" in f" {t}" and "sell" not in t:
        return "buy"
    if t.startswith(("sell", "sold", "stc", "market sell", "limit sell")) or "sell" in t:
        return "sell"
    return "other"


def find_columns(headers: list[str]) -> dict[str, int] | None:
    h = [re.sub(r"\s+", " ", x.strip().lower()).rstrip(":") for x in headers]
    cols: dict[str, int] = {}
    for key, names in SYN.items():
        for i, x in enumerate(h):
            if x in names and i not in cols.values():
                cols[key] = i
                break
    need = {"date", "symbol", "type", "qty"}
    return cols if need <= cols.keys() and ("price" in cols or "total" in cols) else None


def parse_rows(headers: list[str], rows: list[list[str]], source: str, tz_name: str = "America/New_York") -> TxnParse:
    cols = find_columns(headers)
    if cols is None:
        raise TxnParseError("could not find Date, Symbol, Type, Quantity and Price/Total columns "
                            f"(headers seen: {', '.join(h for h in headers if h)[:200]})")
    tz = ZoneInfo(tz_name)
    out = TxnParse()
    parsed: list[dict] = []
    cell = lambda r, k: (r[cols[k]].strip() if k in cols and len(r) > cols[k] else "")  # noqa: E731
    for n, r in enumerate(rows, start=1):
        if not any(c.strip() for c in r):
            continue
        t = normalize_ticker(cell(r, "symbol"))
        kind = normalize_type(cell(r, "type"))
        when = parse_when(cell(r, "date"), tz)
        if kind == "other":
            out.ignored_other += 1
            continue
        if not t or when is None:
            out.issues.append(f"row {n}: unreadable symbol/date ({cell(r, 'symbol')!r}, {cell(r, 'date')!r}) - skipped")
            continue
        qty = dec(cell(r, "qty"))
        price, total = dec(cell(r, "price")), dec(cell(r, "total"))
        derived = False
        if qty is not None:
            qty = abs(qty)
        if (price is None or price <= 0) and total is not None and qty:
            price, derived = abs(total) / qty, True
        if qty is None or qty <= 0 or price is None or price <= 0:
            out.issues.append(f"row {n}: {t} {kind} has no usable quantity/price - skipped")
            continue
        fees = abs(dec(cell(r, "fees")) or Decimal(0))
        if derived:
            out.issues.append(f"row {n}: {t} price derived from total/quantity (no price column value)")
        parsed.append({"ticker": t, "company": cell(r, "company") or None, "type": kind, "quantity": plain(qty),
                       "price": plain(price.quantize(Decimal("0.00000001"))), "fees": plain(fees),
                       "total": None if total is None else plain(abs(total)), "executed_at": when,
                       "src_id": cell(r, "id"), "raw": "|".join(c.strip() for c in r)[:500]})
    if len(parsed) >= 2 and parsed[0]["executed_at"] > parsed[-1]["executed_at"]:
        parsed.reverse()  # the page lists newest first: put in chronological order (ties keep that order)
    parsed = sorted(parsed, key=lambda p: p["executed_at"])  # stable
    seen: dict[tuple, int] = {}
    for seq, p in enumerate(parsed):
        sig = (p["executed_at"].isoformat(), p["ticker"], p["type"], str(p["quantity"]), str(p["price"]), str(p["fees"]))
        seen[sig] = seen.get(sig, 0) + 1
        if p["src_id"]:
            p["id"], p["id_synthetic"] = f"st:{p['src_id']}", False
        else:  # no id on the page: stable content hash (+ occurrence counter so identical fills are both kept)
            p["id"], p["id_synthetic"] = "h:" + hashlib.sha1((("|".join(sig)) + f"|{seen[sig]}").encode()).hexdigest()[:20], True
        p.update(seq=seq, source=source)
        del p["src_id"]
        out.rows.append(p)
    return out


def parse_csv(text: str, source: str = "csv", tz_name: str = "America/New_York") -> TxnParse:
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("\ufeff"))) if any(c.strip() for c in r)]
    for i, r in enumerate(rows):  # tolerate title lines before the header
        if find_columns(r):
            return parse_rows(r, rows[i + 1:], source, tz_name)
    raise TxnParseError("no header row with Date, Symbol, Type, Quantity and Price/Total columns found")


def parse_html(html: str, source: str = "browser", tz_name: str = "America/New_York") -> TxnParse | None:
    """First table whose header looks like a transaction list; None if there is no such table."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for table in soup.find_all("table"):
        rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])] for tr in table.find_all("tr")]
        rows = [r for r in rows if r]
        for i, r in enumerate(rows[:3]):
            if find_columns(r):
                return parse_rows(r, rows[i + 1:], source, tz_name)
    return None


def table_rows(html: str) -> tuple[list[str], list[list[str]]] | None:
    """(header, body rows) of the first transaction-looking table in `html` (a full page or an AJAX fragment), else None."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html if "<table" in html.lower() else f"<table>{html}</table>", "html.parser")
    for table in soup.find_all("table"):
        rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])] for tr in table.find_all("tr")]
        rows = [r for r in rows if r]
        for i, r in enumerate(rows[:3]):
            if find_columns(r):
                return r, rows[i + 1:]
    return None


def xlsx_rows(path) -> list[list[str]]:
    try:
        import openpyxl
    except ImportError as e:  # pragma: no cover
        raise TxnParseError("reading .xlsx needs the optional 'openpyxl' package (pip install openpyxl)") from e
    ws = openpyxl.load_workbook(path, read_only=True, data_only=True).active
    out = []
    for row in ws.iter_rows(values_only=True):
        cells = ["" if c is None else (c.strftime("%m/%d/%Y - %H:%M") if isinstance(c, datetime) else str(c)) for c in row]
        if any(x.strip() for x in cells):
            out.append(cells)
    return out


def parse_xlsx(path, source: str = "xlsx", tz_name: str = "America/New_York") -> TxnParse:
    rows = xlsx_rows(path)
    for i, r in enumerate(rows):
        if find_columns(r):
            return parse_rows(r, rows[i + 1:], source, tz_name)
    raise TxnParseError("no header row with Date, Symbol, Type, Quantity and Price/Total columns found")
