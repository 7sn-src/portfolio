"""Fallback importer: StockTrak CSV exports or plain ticker lists.

Files (in STOCKTRAK_CSV_DIR): portfolio.csv|txt and watchlist.csv|txt (either may be missing, not both).
CSV needs a Symbol/Ticker column; Company/Name, Quantity and Avg Price columns are optional.
TXT: one ticker per line, or comma/space separated.
"""
from __future__ import annotations

import asyncio
import csv
import io
import re
from pathlib import Path

from models import StockEntry, normalize_ticker
from stocktrak.base import AdapterError, ImportResult
from stocktrak.parsing import find_columns, rows_to_entries


def parse_csv_text(text: str) -> list[StockEntry]:
    text = text.lstrip("\ufeff")
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        return []
    # StockTrak exports may have title lines before the header: find the first row with a symbol column
    for i, r in enumerate(rows):
        if find_columns(r):
            return rows_to_entries(r, rows[i + 1:])
    if all(len(r) == 1 for r in rows):  # bare single-column ticker list
        return [e for e in (StockEntry(t) for t in (normalize_ticker(r[0]) for r in rows) if t)]
    raise AdapterError("CSV has no Symbol/Ticker column")


def parse_ticker_text(text: str) -> list[StockEntry]:
    seen: dict[str, StockEntry] = {}
    for tok in re.split(r"[,\s;]+", text):
        t = normalize_ticker(tok)
        if t and t not in seen:
            seen[t] = StockEntry(t)
    return list(seen.values())


class CsvAdapter:
    """portfolio.csv|txt, watchlist.csv|txt and (new) transactions.csv - the transaction history export/copy."""

    def __init__(self, directory: Path, tz: str = "America/New_York", method: str = "average", include_fees: bool = True):
        self.dir, self.tz, self.method, self.include_fees = Path(directory), tz, method, include_fees

    def _read(self, stem: str) -> list[StockEntry] | None:
        for ext, parser in ((".csv", parse_csv_text), (".txt", parse_ticker_text)):
            p = self.dir / f"{stem}{ext}"
            if p.exists():
                return parser(p.read_text(encoding="utf-8-sig"))
        return None

    async def fetch(self) -> ImportResult:
        def work() -> ImportResult:
            from stocktrak.ledger import entries_from_ledgers, reconstruct
            from stocktrak.transactions import TxnParseError, parse_csv

            port, watch = self._read("portfolio"), self._read("watchlist")
            txns, issues = None, []
            tp = self.dir / "transactions.csv"
            if tp.exists():
                try:
                    parsed = parse_csv(tp.read_text(encoding="utf-8-sig"), "csv", self.tz)
                except TxnParseError as e:
                    raise AdapterError(f"transactions.csv: {e}") from e
                txns, issues = parsed.rows, list(parsed.issues)
                if parsed.ignored_other:
                    issues.append(f"{parsed.ignored_other} non-trade rows (dividends/fees/etc.) ignored")
            if port is None and watch is None and txns is None:
                raise AdapterError(f"No portfolio/watchlist/transactions .csv or .txt found in {self.dir}")
            known = port is not None
            if port is None and txns:  # holdings derived from the history only
                port = entries_from_ledgers(reconstruct(txns, self.method), self.include_fees)
            return ImportResult(port or [], watch or [], source="csv", transactions=txns, holdings_known=known, issues=issues)

        return await asyncio.to_thread(work)
