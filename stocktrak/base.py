from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from models import StockEntry


class AdapterError(Exception):
    """Import failed. Message must be safe to show in Discord (no secrets)."""


class AuthRequired(AdapterError):
    pass


@dataclass
class ImportResult:
    holdings: list[StockEntry] = field(default_factory=list)
    watchlist: list[StockEntry] = field(default_factory=list)
    source: str = ""
    transactions: list[dict] | None = None  # normalised transaction rows (None = this import carried none)
    holdings_known: bool = True  # False when `holdings` were derived from transactions, not read from StockTrak
    issues: list[str] = field(default_factory=list)  # non-fatal problems (unreadable rows, missing page...)


class StockAdapter(Protocol):
    async def fetch(self) -> ImportResult: ...
