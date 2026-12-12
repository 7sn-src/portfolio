"""Trade performance from the full StockTrak transaction history (pure, Decimal arithmetic).

For every SELL: realized P/L = net proceeds - cost of the shares sold.
  cost: `average` method = running weighted-average cost; `fifo` = the oldest lots sold first (+ buy fees when include_fees).
  holding period: ALWAYS the quantity-weighted age of the oldest lots consumed (FIFO) - an approximation under the average method.
Win = realized P/L > 0, loss = < 0, break-even = 0 (counted in the win-rate denominator).
Cash impact: buy = -(qty x price + fee), sell = +(qty x price - fee). Short/cover rows are listed but not analysed.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from datetime import timezone

from text import parse_iso


def _when(x) -> datetime:
    if isinstance(x, datetime):
        return x if x.tzinfo else x.replace(tzinfo=timezone.utc)
    return parse_iso(x)

Z = Decimal(0)


@dataclass
class TradeRow:
    when: datetime
    ticker: str
    side: str
    quantity: Decimal
    price: Decimal
    fees: Decimal
    cash_impact: Decimal
    # sells only
    cost: Decimal | None = None
    pnl: Decimal | None = None
    pct: Decimal | None = None
    holding_days: Decimal | None = None
    note: str = ""


@dataclass
class TradeAnalysis:
    rows: list[TradeRow] = field(default_factory=list)
    sells: list[TradeRow] = field(default_factory=list)
    total_profit: Decimal = Z
    total_loss: Decimal = Z
    net: Decimal = Z
    wins: int = 0
    losses: int = 0
    breakeven: int = 0
    win_rate: Decimal | None = None
    avg_win: Decimal | None = None
    avg_loss: Decimal | None = None
    avg_holding_days: Decimal | None = None
    realized_pct_on_cost: Decimal | None = None
    best_by_pnl: list[TradeRow] = field(default_factory=list)
    worst_by_pnl: list[TradeRow] = field(default_factory=list)
    best_by_pct: list[TradeRow] = field(default_factory=list)
    worst_by_pct: list[TradeRow] = field(default_factory=list)
    by_ticker: dict[str, Decimal] = field(default_factory=dict)
    n_trades: int = 0
    first_trade: datetime | None = None
    last_trade: datetime | None = None
    active_days: int = 0
    trades_per_active_day: Decimal | None = None
    trades_per_week: Decimal | None = None
    net_cash_flow: Decimal = Z
    anomalies: list[str] = field(default_factory=list)
    method: str = "average"
    include_fees: bool = True


def analyze_trades(txns: list[dict], method: str = "average", include_fees: bool = True) -> TradeAnalysis:
    A = TradeAnalysis(method=method, include_fees=include_fees)
    lots: dict[str, deque] = {}  # ticker -> deque of [qty_left, price, fee_left, when]
    avg: dict[str, list] = {}  # ticker -> [qty, cost, fees]
    for t in txns:
        side, tk = t["type"], t["ticker"]
        q, p, fee = Decimal(str(t["quantity"])), Decimal(str(t["price"])), Decimal(str(t.get("fees") or 0))
        when = _when(t["executed_at"])
        if side in ("short", "cover"):
            A.anomalies.append(f"{when:%Y-%m-%d} {tk}: {side} trade listed but not analysed (short selling is not supported)")
            continue
        if side not in ("buy", "sell"):
            continue
        A.first_trade, A.last_trade = A.first_trade or when, when
        if side == "buy":
            row = TradeRow(when, tk, "buy", q, p, fee, -(q * p + fee))
            lots.setdefault(tk, deque()).append([q, p, fee, when])
            a = avg.setdefault(tk, [Z, Z, Z])
            a[0] += q
            a[1] += q * p
            a[2] += fee
        else:
            row = TradeRow(when, tk, "sell", q, p, fee, q * p - fee)
            dq = lots.setdefault(tk, deque())
            held = sum((lot[0] for lot in dq), Z)
            sold = min(q, held)
            if q > held:
                row.note = f"sold {q} but only {held} were held: history incomplete (or a short sale); only {sold} analysed"
                A.anomalies.append(f"{when:%Y-%m-%d} {tk}: {row.note}")
            if sold > 0:
                fifo_cost, age_weighted, remaining = Z, Z, sold
                a = avg[tk]
                avg_price = a[1] / a[0]
                avg_fee = a[2] / a[0]
                while remaining > 0 and dq:
                    lot = dq[0]
                    take = min(remaining, lot[0])
                    lot_fee = lot[2] * (take / lot[0])
                    fifo_cost += take * lot[1] + (lot_fee if include_fees else Z)
                    age_weighted += take * Decimal(str((when - lot[3]).total_seconds() / 86400))
                    lot[0] -= take
                    lot[2] -= lot_fee
                    remaining -= take
                    if lot[0] <= 0:
                        dq.popleft()
                avg_cost = sold * avg_price + (sold * avg_fee if include_fees else Z)
                a[0] -= sold
                a[1] -= sold * avg_price
                a[2] -= sold * avg_fee
                if a[0] <= 0:
                    avg[tk] = [Z, Z, Z]
                row.cost = fifo_cost if method == "fifo" else avg_cost
                net_proceeds = sold * p - fee * (sold / q)
                row.pnl = net_proceeds - row.cost
                row.pct = row.pnl / row.cost * 100 if row.cost else None
                row.holding_days = age_weighted / sold
                A.sells.append(row)
        A.rows.append(row)
    A.n_trades = len(A.rows)
    A.net_cash_flow = sum((r.cash_impact for r in A.rows), Z)
    pnls = [r.pnl for r in A.sells]
    A.total_profit = sum((x for x in pnls if x > 0), Z)
    A.total_loss = sum((x for x in pnls if x < 0), Z)
    A.net = A.total_profit + A.total_loss
    A.wins, A.losses = sum(1 for x in pnls if x > 0), sum(1 for x in pnls if x < 0)
    A.breakeven = len(pnls) - A.wins - A.losses
    if pnls:
        A.win_rate = Decimal(A.wins) / len(pnls) * 100
    A.avg_win = A.total_profit / A.wins if A.wins else None
    A.avg_loss = A.total_loss / A.losses if A.losses else None
    qty_sold = sum((r.quantity for r in A.sells), Z)
    weighted = [(r.holding_days, r.quantity) for r in A.sells if r.holding_days is not None]
    if weighted:
        tq = sum((q for _, q in weighted), Z)
        A.avg_holding_days = sum((d * q for d, q in weighted), Z) / tq if tq else None
    total_cost = sum((r.cost for r in A.sells), Z)
    A.realized_pct_on_cost = A.net / total_cost * 100 if total_cost else None
    A.best_by_pnl, A.worst_by_pnl = sorted(A.sells, key=lambda r: -r.pnl)[:5], sorted(A.sells, key=lambda r: r.pnl)[:5]
    with_pct = [r for r in A.sells if r.pct is not None]
    A.best_by_pct, A.worst_by_pct = sorted(with_pct, key=lambda r: -r.pct)[:5], sorted(with_pct, key=lambda r: r.pct)[:5]
    for r in A.sells:
        A.by_ticker[r.ticker] = A.by_ticker.get(r.ticker, Z) + r.pnl
    days = {r.when.date() for r in A.rows}
    A.active_days = len(days)
    if A.rows:
        A.trades_per_active_day = Decimal(A.n_trades) / A.active_days
        span = max((A.last_trade - A.first_trade).total_seconds() / 86400, 1)
        A.trades_per_week = Decimal(A.n_trades) / Decimal(str(span)) * 7
    _ = qty_sold
    return A
