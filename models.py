"""Plain data types and ticker normalisation (no third-party imports)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

_TICKER_RE = re.compile(r"^[A-Z0-9]{1,6}(?:-[A-Z0-9]{1,3})?$")


def normalize_ticker(raw: object) -> str | None:
    """'$brk.b ' -> 'BRK-B'. Returns None for anything that is not a plausible ticker."""
    if raw is None:
        return None
    t = str(raw).strip().upper().lstrip("$")
    t = t.replace("/", "-").replace(".", "-").replace(" ", "")
    if _TICKER_RE.match(t) and any(c.isalpha() for c in t):
        return t
    return None


@dataclass(frozen=True)
class StockEntry:
    ticker: str
    name: str | None = None
    quantity: float | None = None
    avg_price: float | None = None
    sector: str | None = None
    market_price: float | None = None
    currency: str | None = None
    reported_return_pct: float | None = None  # unrealized % as reported by StockTrak (same cost basis), if exported


@dataclass
class RawArticle:
    url: str
    headline: str
    summary: str = ""
    publisher: str = ""
    published_at: datetime | None = None
    category: str | None = None
    explicit_tickers: tuple[str, ...] = ()


@dataclass(frozen=True)
class Match:
    ticker: str
    score: int
    reasons: tuple[str, ...]
