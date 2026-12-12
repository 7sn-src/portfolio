"""Build the monitored positions by reconciling StockTrak's DISPLAYED holdings with the transaction-derived ledgers.

Policy (never silently overwrites history; every difference is recorded):
  * displayed + ledger, same quantity -> cost basis from TRANSACTIONS (the actual entry prices). Status `reconciled` if
    StockTrak's displayed average matches within tolerance, else `cost_differs` with the likely cause (a different method
    and/or fee treatment that reproduces StockTrak's figure, when one exists).
  * displayed + ledger, different quantity -> history is incomplete: StockTrak's displayed quantity/cost are used and the
    position is flagged `qty_mismatch`.
  * displayed only -> `no_transactions`: StockTrak's displayed average is used but is NOT verified.
  * ledger open but not displayed -> `not_displayed`: not monitored (StockTrak says it is not held).
  * holdings not available (transactions-only import) -> positions come from the ledger (`transactions_only`).
"""
from __future__ import annotations

from decimal import Decimal

from models import StockEntry
from stocktrak.ledger import Ledger, reconstruct

QTY_TOL = Decimal("0.0001")


def _d(x) -> Decimal | None:
    return None if x is None else Decimal(str(x))


def _pct(a: Decimal, b: Decimal) -> Decimal:
    return abs(a - b) / b * 100 if b else Decimal(0)


def identify_cause(st_avg: Decimal, txns: list[dict], ticker: str, tol: Decimal) -> list[str]:
    """Which (method, fees) combinations reproduce StockTrak's displayed average cost for this ticker?"""
    hits = []
    mine = [t for t in txns if t["ticker"] == ticker]
    for method in ("average", "fifo"):
        L = reconstruct(mine, method).get(ticker)
        if not L or not L.is_open:
            continue
        for fees in (False, True):
            v = L.cost_basis(fees)
            if v is not None and _pct(v, st_avg) <= tol:
                hits.append(f"{method} cost, fees {'included' if fees else 'excluded'}")
    return hits


def build_positions(displayed: list[StockEntry] | None, txns: list[dict], *, method: str = "average",
                    include_fees: bool = True, preference: str = "transactions",
                    tol_pct: Decimal = Decimal("0.5")) -> tuple[list[StockEntry], dict, list[dict]]:
    """Returns (entries for risk_apply_positions, per-ticker metadata, reconciliation rows)."""
    ledgers = reconstruct(txns, method)
    shown = {e.ticker: e for e in (displayed or [])}
    entries: list[StockEntry] = []
    meta: dict[str, dict] = {}
    recon: list[dict] = []

    def put(e: StockEntry, qty, cost, **m):
        entries.append(StockEntry(e.ticker, e.name or m.pop("name", None), float(qty) if qty is not None else None,
                                  float(cost) if cost is not None else None, e.sector, e.market_price, e.currency,
                                  e.reported_return_pct))
        meta[e.ticker] = {"cost_method": method, **m}

    tickers = sorted(set(shown) | {t for t, L in ledgers.items() if L.is_open})
    for t in tickers:
        L: Ledger | None = ledgers.get(t)
        e = shown.get(t)
        base = {"ticker": t, "local_qty": None if L is None else L.quantity, "local_avg": None if L is None else L.cost_basis(include_fees)}
        if displayed is None:  # holdings unknown: the ledger is the only source
            assert L is not None
            e0 = StockEntry(t, L.company)
            put(e0, L.quantity, L.cost_basis(include_fees), cost_source="transactions_only", recon_status="transactions_only",
                recon_detail="holdings were not available from StockTrak; derived from the transaction history only",
                fees=L.fees, realized_pnl=L.realized_pnl, total_cost=L.total_cost(include_fees), entry_price=L.avg_entry)
            recon.append({**base, "status": "transactions_only", "detail": "no displayed holdings to compare", "cost_source": "transactions"})
            continue
        if e is None:  # open per transactions, not shown by StockTrak
            recon.append({**base, "status": "not_displayed", "cost_source": None,
                          "detail": f"transactions say {L.quantity} shares are open but StockTrak does not list the position: not monitored"})
            continue
        st_qty, st_avg = _d(e.quantity), _d(e.avg_price)
        base.update(st_qty=st_qty, st_avg=st_avg)
        if L is None or (L.buys == 0 and L.sells == 0):
            put(e, st_qty, st_avg, cost_source="stocktrak_display", recon_status="no_transactions",
                recon_detail="no transaction history for this ticker: StockTrak's displayed average is used and NOT verified",
                total_cost=None if st_qty is None or st_avg is None else st_qty * st_avg, entry_price=st_avg)
            recon.append({**base, "status": "no_transactions", "cost_source": "stocktrak_display",
                          "detail": "displayed average cannot be verified without transactions"})
            continue
        if st_qty is None or abs(st_qty - L.quantity) > QTY_TOL:
            detail = (f"StockTrak shows {st_qty} shares but the transaction history reconstructs {L.quantity}: history is likely "
                      "incomplete (older transactions, split, or a short/other event); StockTrak's figures are used")
            put(e, st_qty, st_avg, cost_source="stocktrak_display", recon_status="qty_mismatch", recon_detail=detail, entry_price=st_avg,
                fees=L.fees, realized_pnl=L.realized_pnl)
            recon.append({**base, "status": "qty_mismatch", "cost_source": "stocktrak_display", "detail": detail})
            continue
        local = L.cost_basis(include_fees)
        local_exfee = L.avg_entry
        status, detail = "reconciled", "quantity and average cost match StockTrak's display"
        if st_avg is not None and local is not None:
            close = _pct(local, st_avg) <= tol_pct or (local_exfee is not None and _pct(local_exfee, st_avg) <= tol_pct)
            if not close:
                causes = identify_cause(st_avg, txns, t, tol_pct)
                status = "cost_differs"
                detail = (f"StockTrak displays an average of {st_avg} but the actual transactions give {local} "
                          f"({method}, fees {'incl.' if include_fees else 'excl.'}, ex-fee entry {local_exfee}). "
                          + (f"StockTrak's figure matches: {'; '.join(causes)}." if causes else "No known method/fee treatment reproduces StockTrak's figure: unresolved."))
        elif st_avg is None:
            status, detail = "no_displayed_cost", "StockTrak did not display an average cost to compare"
        if preference == "stocktrak" and st_avg is not None:
            put(e, st_qty, st_avg, cost_source="stocktrak_display", recon_status=status, recon_detail=detail, entry_price=st_avg,
                fees=L.fees, realized_pnl=L.realized_pnl)
            src = "stocktrak_display"
        else:
            put(e, L.quantity, local, cost_source="transactions", recon_status=status, recon_detail=detail,
                fees=L.fees, realized_pnl=L.realized_pnl, total_cost=L.total_cost(include_fees), entry_price=L.avg_entry)
            src = "transactions"
        recon.append({**base, "status": status, "detail": detail, "cost_source": src})
    return entries, meta, recon
