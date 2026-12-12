"""Cost-basis reconstruction from the full transaction history (pure, Decimal arithmetic).

Methods
  average : weighted-average cost. Buys add shares at their price; a partial sale removes shares at the CURRENT average
            (the per-share average is unchanged by a sale); a position that reaches zero is closed and a later buy opens
            a fresh position at its own price.
  fifo    : sales consume the oldest lots first; the remaining lots define the cost basis.
StockTrak's own method is UNVERIFIED: results are labelled "locally calculated" and are reconciled against what StockTrak
displays (see reconcile.py).
Fees: buy commissions can be folded into the cost (`include_fees`); sell commissions reduce realized P/L.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal

from models import StockEntry

ZERO = Decimal(0)
Q6 = Decimal("0.000001")


@dataclass
class Ledger:
    ticker: str
    company: str | None = None
    quantity: Decimal = ZERO
    cost: Decimal = ZERO  # price * quantity of the open shares (ex-fees)
    fees: Decimal = ZERO  # buy fees attributable to the open shares
    realized_pnl: Decimal = ZERO
    buys: int = 0
    sells: int = 0
    opened_at: object = None
    last_at: object = None
    short_qty: Decimal = ZERO  # short sales not yet covered (unsupported by the risk rules)
    anomalies: list[str] = field(default_factory=list)
    lots: deque = field(default_factory=deque)  # fifo bookkeeping [qty, price, fee]

    @property
    def is_open(self) -> bool:
        return self.quantity > 0

    @property
    def avg_entry(self) -> Decimal | None:
        """Average entry price per open share, before fees."""
        return (self.cost / self.quantity).quantize(Q6) if self.quantity > 0 else None

    def cost_basis(self, include_fees: bool = True) -> Decimal | None:
        if self.quantity <= 0:
            return None
        return ((self.cost + (self.fees if include_fees else ZERO)) / self.quantity).quantize(Q6)

    def total_cost(self, include_fees: bool = True) -> Decimal:
        return self.cost + (self.fees if include_fees else ZERO)


def reconstruct(txns: list[dict], method: str = "average") -> dict[str, Ledger]:
    """`txns` must be chronological (DB `txn_list` order). Returns one Ledger per ticker (open or closed)."""
    if method not in ("average", "fifo"):
        raise ValueError(method)
    out: dict[str, Ledger] = {}
    for t in txns:
        L = out.setdefault(t["ticker"], Ledger(t["ticker"]))
        q, p, fee = Decimal(str(t["quantity"])), Decimal(str(t["price"])), Decimal(str(t.get("fees") or 0))
        L.company = L.company or t.get("company")
        L.last_at = t["executed_at"]
        kind = t["type"]
        if kind == "buy":
            if L.quantity <= 0:
                L.opened_at = t["executed_at"]  # (re)opened
            L.quantity += q
            L.cost += q * p
            L.fees += fee
            L.buys += 1
            L.lots.append([q, p, fee])
        elif kind == "sell":
            L.sells += 1
            sold = min(q, L.quantity)
            if q > L.quantity:
                L.anomalies.append(f"{t['executed_at']:%Y-%m-%d}: sold {q} but only {L.quantity} were held (history incomplete or a short sale)")
            if sold <= 0:
                continue
            sell_fee = fee * (sold / q)
            if method == "average":
                avg = L.cost / L.quantity
                fee_per = L.fees / L.quantity
                L.realized_pnl += (p - avg) * sold - sell_fee
                L.cost -= avg * sold
                L.fees -= fee_per * sold
                L.quantity -= sold
            else:
                remaining, realized = sold, ZERO
                while remaining > 0 and L.lots:
                    lot = L.lots[0]
                    take = min(remaining, lot[0])
                    lot_fee = lot[2] * (take / lot[0])
                    realized += (p - lot[1]) * take
                    L.cost -= lot[1] * take
                    L.fees -= lot_fee
                    lot[2] -= lot_fee
                    lot[0] -= take
                    L.quantity -= take
                    remaining -= take
                    if lot[0] <= 0:
                        L.lots.popleft()
                L.realized_pnl += realized - sell_fee
            if L.quantity <= 0:  # closed: reset so a later re-buy starts clean
                L.quantity, L.cost, L.fees = ZERO, ZERO, ZERO
                L.lots.clear()
        elif kind == "short":
            L.short_qty += q
        elif kind == "cover":
            if q > L.short_qty:
                L.anomalies.append(f"{t['executed_at']:%Y-%m-%d}: covered {q} but only {L.short_qty} were short")
            L.short_qty = max(ZERO, L.short_qty - q)
    for L in out.values():
        if L.short_qty > 0:
            L.anomalies.append(f"open SHORT position of {L.short_qty}: short positions are not supported by the risk rules")
    return out


def entries_from_ledgers(ledgers: dict[str, Ledger], include_fees: bool = True) -> list[StockEntry]:
    """Open positions as StockEntry rows (used when StockTrak's own holdings page is unavailable)."""
    return [StockEntry(t, L.company, float(L.quantity), float(L.cost_basis(include_fees)))
            for t, L in sorted(ledgers.items()) if L.is_open]
