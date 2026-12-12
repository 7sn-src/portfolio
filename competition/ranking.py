"""Parse a StockTrak ranking export (CSV or XLSX) into normalised records, and decide each record's snapshot date.

Written against the columns you listed (UserName, Value, Rank, PctReturn, SharpeRatio, CreateDate, TradesMade, UserID, Alpha,
Beta, IsActive) - the real export was NOT available to me, so nothing about units or meanings is assumed:
  * every original cell is preserved verbatim in `raw`; numbers are only parsed, never rescaled (PctReturn is kept as given);
  * `Value` is treated as the total portfolio value (to be confirmed against your file);
  * CreateDate is only used as the snapshot date when that is unambiguous (see `resolve_dates`).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from stocktrak.transactions import dec, parse_when

NY = ZoneInfo("America/New_York")
KEYS = {
    "user_id": {"userid", "id"}, "username": {"username", "user", "name", "team", "teamname", "school", "schoolname", "account"},
    "value": {"value", "portfoliovalue", "totalvalue", "accountvalue", "equity"}, "rank": {"rank", "ranking", "position"},
    "pct_return": {"pctreturn", "percentreturn", "returnpct", "return"}, "market_value": {"marketvalue", "positionsvalue", "investedvalue"}, "sharpe": {"sharperatio", "sharpe"},
    "created": {"createdate", "created", "createdat", "date"}, "trades": {"tradesmade", "trades", "numberoftrades", "numtrades"},
    "alpha": {"alpha"}, "beta": {"beta"}, "active": {"isactive", "active"},
}


class RankingParseError(Exception):
    pass


@dataclass
class RankingParse:
    records: list[dict] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    columns: dict[str, str] = field(default_factory=dict)  # canonical -> original header
    unmapped: list[str] = field(default_factory=list)  # headers kept in `raw` only


def _norm(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (h or "").lower())


def find_columns(headers: list[str]) -> dict[str, int] | None:
    cols: dict[str, int] = {}
    for key, names in KEYS.items():
        for i, h in enumerate(headers):
            if _norm(h) in names and i not in cols.values():
                cols[key] = i
                break
    return cols if "username" in cols and "value" in cols else None


def _bool(x: str | None):
    t = (x or "").strip().lower()
    return True if t in ("true", "1", "yes", "y") else False if t in ("false", "0", "no", "n") else None


def _int(x: str | None):
    d = dec(x)
    return int(d) if d is not None and d == d.to_integral() else None


def parse_rows(headers: list[str], rows: list[list[str]]) -> RankingParse:
    cols = find_columns(headers)
    if cols is None:
        raise RankingParseError("no header row with a user-name column and a Value column found "
                                f"(headers seen: {', '.join(h for h in headers if h)[:200]})")
    out = RankingParse(columns={k: headers[i] for k, i in cols.items()},
                       unmapped=[h for i, h in enumerate(headers) if i not in cols.values() and h])
    cell = lambda r, k: (r[cols[k]].strip() if k in cols and len(r) > cols[k] else "")  # noqa: E731
    for n, r in enumerate(rows, start=1):
        if not any(c.strip() for c in r):
            continue
        name = cell(r, "username")
        if not name:
            out.issues.append(f"row {n}: no user name - skipped")
            continue
        value = dec(cell(r, "value"))
        if value is None:
            out.issues.append(f"row {n} ({name}): no usable Value - kept without a value")
        created = cell(r, "created")
        rec = {"user_id": cell(r, "user_id") or None, "username": name, "value": value, "rank": _int(cell(r, "rank")),
               "pct_return": dec(cell(r, "pct_return")), "sharpe": dec(cell(r, "sharpe")), "trades_made": _int(cell(r, "trades")),
               "market_value": dec(cell(r, "market_value")), "alpha": dec(cell(r, "alpha")), "beta": dec(cell(r, "beta")), "is_active": _bool(cell(r, "active")),
               "created_raw": created or None, "created_dt": parse_when(created, NY) if created else None,
               "raw": json.dumps({h: (r[i].strip() if i < len(r) else "") for i, h in enumerate(headers) if h}, ensure_ascii=False)}
        rec["user_key"] = (rec["user_id"] or name).strip().lower()
        out.records.append(rec)
    if not out.records:
        raise RankingParseError("the file has a header but no usable rows")
    return out


def parse_text(text: str) -> RankingParse:
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("\ufeff"))) if any(c.strip() for c in r)]
    for i, r in enumerate(rows):
        if find_columns(r):
            return parse_rows(r, rows[i + 1:])
    raise RankingParseError("no header row with a user-name column and a Value column found")


def parse_xlsx(path: Path) -> RankingParse:
    try:
        import openpyxl
    except ImportError as e:  # pragma: no cover
        raise RankingParseError("reading .xlsx needs the optional 'openpyxl' package (pip install openpyxl), or save the file as CSV") from e
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = [["" if c is None else (c.isoformat(sep=" ") if isinstance(c, datetime) else str(c)) for c in row] for row in ws.iter_rows(values_only=True)]
    rows = [r for r in rows if any(x.strip() for x in r)]
    for i, r in enumerate(rows):
        if find_columns(r):
            return parse_rows(r, rows[i + 1:])
    raise RankingParseError("no header row with a user-name column and a Value column found")


def file_sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def parse_file(path: str | Path) -> tuple[RankingParse, str]:
    p = Path(path)
    data = p.read_bytes()
    if p.suffix.lower() in (".xlsx", ".xlsm"):
        return parse_xlsx(p), file_sha1(data)
    return parse_text(data.decode("utf-8-sig", "replace")), file_sha1(data)


_FILE_DATE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")


def resolve_dates(parse: RankingParse, *, override: date | None, filename: str, today: date) -> tuple[list[date], str, list[str]]:
    """One snapshot date per record + how it was decided + warnings. Never guesses silently."""
    recs, warns = parse.records, []
    if override:
        return [override] * len(recs), "--date override", warns
    dts = [r["created_dt"] for r in recs]
    if all(d is not None for d in dts):
        days = [d.astimezone(NY).date() for d in dts]
        if len(set(days)) == 1:
            return days, "CreateDate (single date in the file)", warns
        seen: dict[tuple, int] = {}
        for r, d in zip(recs, days):
            seen[(r["user_key"], d)] = seen.get((r["user_key"], d), 0) + 1
        repeated_users = len({r["user_key"] for r in recs}) < len(recs)
        if repeated_users and all(v == 1 for v in seen.values()):
            return days, "CreateDate per row (the file contains several dates per competitor: a history)", warns
        warns.append("CreateDate differs between competitors but each appears once: it may be the ACCOUNT creation date, not the snapshot "
                     "date, so it was NOT used")
    elif any(d is not None for d in dts):
        warns.append("CreateDate is present for only some rows: not used")
    m = _FILE_DATE.search(filename)
    if m:
        try:
            return [date(int(m[1]), int(m[2]), int(m[3]))] * len(recs), "date in the file name", warns
        except ValueError:
            pass
    warns.append(f"no usable snapshot date in the file: using today's date ({today}); pass --date YYYY-MM-DD to set it")
    return [today] * len(recs), "import date (assumed)", warns


def to_db_rows(parse: RankingParse, dates: list[date], *, source_file: str, sha1: str) -> list[dict]:
    """Add rank derivation (only when the file has no rank) and the dedup hash."""
    rows = []
    for r, d in zip(parse.records, dates):
        rows.append({**{k: r[k] for k in ("user_key", "user_id", "username", "value", "rank", "pct_return", "sharpe", "trades_made",
                                          "alpha", "beta", "is_active", "created_raw", "raw")},
                     "snapshot_date": d.isoformat(), "rank_derived": False, "source_file": source_file, "file_sha1": sha1,
                     "captured_at": r["created_dt"]})
    by_day: dict[str, list[dict]] = {}
    for r in rows:
        by_day.setdefault(r["snapshot_date"], []).append(r)
    for day_rows in by_day.values():
        if any(r["rank"] is None for r in day_rows) and all(r["value"] is not None for r in day_rows):
            for i, r in enumerate(sorted(day_rows, key=lambda x: x["value"], reverse=True), start=1):
                r["rank"], r["rank_derived"] = i, True  # explicitly marked: derived from Value, not provided by StockTrak
    for r in rows:
        sig = "|".join(str(r.get(k)) for k in ("snapshot_date", "user_key", "value", "rank", "pct_return", "sharpe", "trades_made", "alpha", "beta", "is_active"))
        r["row_hash"] = hashlib.sha1(sig.encode()).hexdigest()
    return rows
