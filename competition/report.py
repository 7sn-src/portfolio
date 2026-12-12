"""Dashboard (self-contained HTML + inline SVG), CSV and optional Excel reports for the competition.

All figures come from stored snapshots/transactions through the pure modules in this package. Anything unavailable is shown as
"n/a" with the reason listed in "Data & limitations": nothing is estimated silently."""
from __future__ import annotations

import csv
import html
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from competition.analytics import Analysis, Competitor, analyze, build_history, leaderboard_long
from competition.cash import CashReport, cash_report
from competition.risk_view import build_risk_rows
from competition.trades import TradeAnalysis, analyze_trades
from database import Database
from risk.rules import RULES, pct_text
from text import fmt_bahrain, utcnow


@dataclass
class ReportData:
    generated_at: datetime
    us_name: str
    start: str
    end: str
    analysis: Analysis
    hist: dict
    cash: CashReport
    trades: TradeAnalysis
    risk: dict
    txns: list
    imports: list
    limitations: list[str] = field(default_factory=list)


def cash_from_ranking_raw(raw) -> Decimal | None:
    """Market Value of a stored ranking row (kept verbatim in `raw`), or None if the export has no such column."""
    import json
    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except ValueError:
        return None
    for k, v in data.items():
        if "".join(ch for ch in k.lower() if ch.isalnum()) in ("marketvalue", "positionsvalue", "investedvalue"):
            from stocktrak.transactions import dec
            return dec(v)
    return None


def collect(db: Database, cfg, now: datetime | None = None) -> ReportData:
    comp, now = cfg.competition, now or utcnow()
    rows = db.ranking_rows()
    A = analyze(rows, comp.us_name, comp.start_date)
    hist = build_history(rows, comp.start_date)
    txns = db.txn_list()
    T = analyze_trades(txns, cfg.risk.cost_method, cfg.risk.include_fees)
    us_values = {}
    if A.us:
        for day, users in hist.items():
            r = users.get(A.us.user_key)
            if r and r["value"] is not None:
                us_values[day] = Decimal(str(r["value"]))
    imported = {d: Decimal(r["cash"]) for d, r in db.cash_all().items()}
    # The ranking page lists "Market Value" (long equities) next to "Portfolio Value", so cash = portfolio value - market value.
    # (Verified on a real dashboard: 4,053,816.48 - 3,825,372.58 = 228,443.90 = the displayed Cash Balance.) An explicit cash import wins.
    if A.us:
        for day, users in hist.items():
            r = users.get(A.us.user_key)
            if r and day not in imported and r["value"] is not None:
                mv = cash_from_ranking_raw(r.get("raw"))
                if mv is not None:
                    imported[day] = Decimal(str(r["value"])) - mv
    cash = cash_report(us_values, imported, txns, comp.starting_cash, start=date.fromisoformat(comp.start_date),
                       end=date.fromisoformat(comp.end_date) if comp.end_date else None, limit=comp.cash_limit_pct, warn=comp.cash_warn_pct)
    risk = build_risk_rows(db, cfg.risk.sector_map_file)
    D = ReportData(now, comp.us_name, comp.start_date, comp.end_date, A, hist, cash, T, risk, txns, db.import_log(10))
    D.limitations = limitations(D)
    return D


def limitations(D: ReportData) -> list[str]:
    L, A = [], D.analysis
    L += A.notes
    if A.dates and A.first_date > D.start:
        L.append(f"No ranking snapshot exists before {A.first_date} (the competition start used is {D.start}). Earlier days were never captured and cannot be "
                 "reconstructed from the files imported so far: they are left empty, not estimated. A daily snapshot should be kept going forward.")
    if A.dates:
        from competition.cash import trading_days
        expected = {d.isoformat() for d in trading_days(date.fromisoformat(max(D.start, A.first_date)), date.fromisoformat(A.latest_date))}
        missing = sorted(expected - set(A.dates))
        if missing:
            L.append(f"{len(missing)} trading day(s) between {A.first_date} and {A.latest_date} have no snapshot: {', '.join(missing[:8])}{' ...' if len(missing) > 8 else ''}")
        derived = sum(1 for users in D.hist.values() for r in users.values() if r["rank_derived"])
        if derived:
            L.append(f"{derived} ranking row(s) had no Rank in the export: the rank was derived from Value and is marked as derived.")
        for field_, label in (("sharpe", "Sharpe ratio"), ("alpha", "Alpha"), ("beta", "Beta")):
            n = sum(1 for c in A.everyone if getattr(c, field_) is None)
            if n:
                L.append(f"{label} is not available for {n} of {len(A.everyone)} competitors.")
    L.append("Competitor trades: only the number of trades (TradesMade) is available from the ranking export; individual competitor trades are private "
             "and are not accessed.")
    L += D.cash.assumptions
    if D.cash.missing_dates:
        L.append(f"Cash % could not be computed for {len(D.cash.missing_dates)} trading day(s) ({D.cash.days_computed} of {D.cash.days_expected} covered).")
    if not D.txns:
        L.append("No StockTrak transactions are stored: trade performance, reconstructed cash and entry prices are unavailable. Import transactions.csv.")
    L += [f"Trade history: {a}" for a in D.trades.anomalies[:5]]
    held = D.risk["aggressive"] + D.risk["conservative"] + D.risk["unclassified"]
    if held and not any(r["current_price"] for r in held):
        L.append("No market prices are stored for the holdings yet (they are written by the running bot's risk monitor): unrealized P/L and risk status show n/a.")
    if D.risk["unclassified"]:
        L.append("Unclassified holdings need review (sector outside the configured lists): " + ", ".join(r["ticker"] for r in D.risk["unclassified"]))
    return L


# ----------------------------------------------------------------------------------------------------------------- tables
def _s(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, Decimal):
        return format(v, "f") if v == v.to_integral() else format(v.normalize(), "f")
    if isinstance(v, datetime):
        return v.isoformat(timespec="seconds")
    return str(v)


def tables(D: ReportData) -> dict[str, list[dict]]:
    A, T, C = D.analysis, D.trades, D.cash
    t: dict[str, list[dict]] = {}
    t["ranking_history"] = leaderboard_long(D.hist)
    dates = list(D.hist)
    names = {c.user_key: c.username for c in A.everyone}
    for day in dates:
        for k, r in D.hist[day].items():
            names.setdefault(k, r["username"])
    order = [c.user_key for c in A.everyone] + [k for k in names if k not in {c.user_key for c in A.everyone}]
    t["rank_pivot"] = [{"username": names[k], **{d: (D.hist[d].get(k) or {}).get("rank") for d in dates}} for k in order]
    t["value_pivot"] = [{"username": names[k], **{d: (D.hist[d].get(k) or {}).get("value") for d in dates}} for k in order]
    t["competitor_metrics"] = [{k: v for k, v in asdict(c).items() if k != "notes"} for c in A.everyone]
    t["cash_daily"] = [{"date": x.date, "portfolio_value": x.value, "cash": x.cash, "cash_pct": x.pct, "cash_source": x.cash_source} for x in C.days]
    t["trades"] = [{"when_utc": r.when, "ticker": r.ticker, "side": r.side, "quantity": r.quantity, "price": r.price, "fees": r.fees,
                    "cash_impact": r.cash_impact, "cost_of_shares_sold": r.cost, "realized_pnl": r.pnl, "realized_pct": r.pct,
                    "holding_days": r.holding_days, "note": r.note} for r in T.rows]
    t["trade_summary"] = [{"metric": k, "value": v} for k, v in {
        "cost method": T.method, "fees in cost": T.include_fees, "number of trades": T.n_trades, "sells analysed": len(T.sells),
        "total realized profit": T.total_profit, "total realized loss": T.total_loss, "net realized P/L": T.net,
        "realized % on cost of shares sold": T.realized_pct_on_cost, "wins": T.wins, "losses": T.losses, "break-even": T.breakeven,
        "win rate %": T.win_rate, "average winning trade": T.avg_win, "average losing trade": T.avg_loss,
        "average holding period (days)": T.avg_holding_days, "active trading days": T.active_days,
        "trades per active day": T.trades_per_active_day, "trades per week": T.trades_per_week, "net cash flow of all trades": T.net_cash_flow}.items()]
    t["risk_dashboard"] = [{"bucket": b, **r} for b in ("aggressive", "conservative", "unclassified", "considered") for r in D.risk[b]]
    t["transactions"] = [{k: r[k] for k in ("executed_at", "ticker", "company", "type", "quantity", "price", "fees", "total", "source", "id")} for r in D.txns]
    t["limitations"] = [{"note": n} for n in D.limitations]
    return t


def write_csvs(D: ReportData, outdir: Path) -> list[Path]:
    outdir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, rows in tables(D).items():
        p = outdir / f"{name}.csv"
        cols = list(rows[0].keys()) if rows else ["(no data)"]
        for r in rows:
            for k in r:
                if k not in cols:
                    cols.append(k)
        with p.open("w", newline="", encoding="utf-8-sig") as fh:  # BOM so Excel opens UTF-8 correctly
            w = csv.writer(fh)
            w.writerow(cols)
            for r in rows:
                w.writerow([_csv_safe(_s(r.get(c))) for c in cols])
        paths.append(p)
    return paths


def _csv_safe(v: str) -> str:
    """Neutralise spreadsheet formula injection from untrusted text (competitor names)."""
    return "'" + v if v[:1] in ("=", "+", "-", "@") and not _is_number(v) else v


def _is_number(v: str) -> bool:
    try:
        float(v)
        return True
    except ValueError:
        return False


def write_xlsx(D: ReportData, path: Path) -> Path | None:
    try:
        import openpyxl
    except ImportError:
        return None
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in tables(D).items():
        ws = wb.create_sheet(name[:31])
        cols = list(rows[0].keys()) if rows else ["(no data)"]
        for r in rows:
            for k in r:
                if k not in cols:
                    cols.append(k)
        ws.append(cols)
        for r in rows:
            ws.append([_csv_safe(_s(r.get(c))) if not isinstance(r.get(c), (int, float)) else r.get(c) for c in cols])
    wb.save(path)
    return path


# ------------------------------------------------------------------------------------------------------------------- html
class Raw(str):
    """Pre-escaped HTML."""


def esc(v) -> str:
    return v if isinstance(v, Raw) else html.escape(_s(v) if not isinstance(v, str) else v)


def money(v, places=2) -> str:
    if v is None or v == "":
        return "n/a"
    d = Decimal(str(v))
    return f"{'-' if d < 0 else ''}${abs(d):,.{places}f}"


def pct(v, sign=True, places=2) -> str:
    if v is None or v == "":
        return "n/a"
    d = Decimal(str(v))
    return f"{d:+,.{places}f}%" if sign else f"{d:,.{places}f}%"


def num(v, places=2, sign=False) -> str:
    if v is None or v == "":
        return "n/a"
    d = Decimal(str(v))
    return f"{d:+,.{places}f}" if sign else f"{d:,.{places}f}"


def badge(text: str, kind: str) -> Raw:
    return Raw(f'<span class="badge {kind}">{html.escape(text)}</span>')


def table(headers: list[str], rows: list[list], cls: str = "") -> str:
    if not rows:
        return '<p class="muted">No data.</p>'
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="scroll"><table class="{cls}"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


COLORS = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c5)", "var(--c6)"]


def line_chart(series: list[tuple[str, list[float | None]]], x_labels: list[str], *, ref_lines: list[tuple[str, float]] = (), invert: bool = False,
               y_fmt=lambda v: f"{v:,.0f}", width: int = 760, height: int = 250) -> str:
    n = len(x_labels)
    if n < 2:
        return '<p class="muted">A chart needs at least two snapshots.</p>'
    vals = [v for _, s in series for v in s if v is not None] + [v for _, v in ref_lines]
    if not vals:
        return '<p class="muted">No data to chart.</p>'
    lo, hi = min(vals), max(vals)
    if hi == lo:
        hi, lo = hi + 1, lo - 1
    pad = (hi - lo) * 0.06
    lo, hi = lo - pad, hi + pad
    L, R, T, B = 64, 12, 10, 26
    W, H = width - L - R, height - T - B
    xs = lambda i: L + W * i / (n - 1)  # noqa: E731
    ys = lambda v: T + H * ((v - lo) / (hi - lo) if invert else (hi - v) / (hi - lo))  # noqa: E731
    out = [f'<svg viewBox="0 0 {width} {height}" role="img" class="chart" xmlns="http://www.w3.org/2000/svg">']
    for frac in (0, 0.5, 1):
        v = lo + (hi - lo) * frac
        y = ys(v)
        out.append(f'<line x1="{L}" x2="{width - R}" y1="{y:.1f}" y2="{y:.1f}" class="grid"/><text x="{L - 6}" y="{y + 4:.1f}" class="axis" text-anchor="end">{html.escape(y_fmt(v))}</text>')
    for i in sorted({0, (n - 1) // 2, n - 1}):
        out.append(f'<text x="{xs(i):.1f}" y="{height - 6}" class="axis" text-anchor="middle">{html.escape(x_labels[i])}</text>')
    for label, v in ref_lines:
        out.append(f'<line x1="{L}" x2="{width - R}" y1="{ys(v):.1f}" y2="{ys(v):.1f}" class="ref"/><text x="{width - R - 2}" y="{ys(v) - 4:.1f}" class="axis" text-anchor="end">{html.escape(label)}</text>')
    legend = []
    for k, (name, s) in enumerate(series):
        color, seg = COLORS[k % len(COLORS)], []
        for i, v in enumerate(s + [None]):
            if v is None:
                if seg:
                    out.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{" ".join(seg)}"/>' if len(seg) > 1 else
                               f'<circle cx="{seg[0].split(",")[0]}" cy="{seg[0].split(",")[1]}" r="3" fill="{color}"/>')
                    seg = []
            else:
                seg.append(f"{xs(i):.1f},{ys(v):.1f}")
        legend.append(f'<span><i style="background:{color}"></i>{html.escape(name)}</span>')
    out.append("</svg>")
    return "".join(out) + f'<div class="legend">{"".join(legend)}</div>'


STATUS_KIND = {"COMPLIANT": "ok", "WARNING": "warn", "VIOLATION": "bad", "UNKNOWN": "muted"}
CSS = """
:root{--bg:#fff;--fg:#1b1f24;--muted:#667085;--card:#f6f8fa;--line:#d0d7de;--ok:#1a7f37;--warn:#9a6700;--bad:#cf222e;--c1:#0969da;--c2:#cf222e;--c3:#1a7f37;--c4:#9a6700;--c5:#8250df;--c6:#57606a}
@media(prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--muted:#8b949e;--card:#161b22;--line:#30363d;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--c1:#58a6ff;--c2:#ff7b72;--c3:#3fb950;--c4:#d29922;--c5:#bc8cff;--c6:#8b949e}}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 system-ui,Segoe UI,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:1180px;margin:0 auto;padding:20px}h1{margin:0 0 4px}h2{margin:34px 0 10px;border-bottom:1px solid var(--line);padding-bottom:6px}h3{margin:20px 0 8px;font-size:15px}
.muted{color:var(--muted)}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.card b{display:block;font-size:20px}.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:5px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child,td:nth-child(2),th:nth-child(2){text-align:left}th{color:var(--muted);font-weight:600;position:sticky;top:0;background:var(--bg)}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-weight:600;font-size:12px;border:1px solid currentColor}.badge.ok{color:var(--ok)}.badge.warn{color:var(--warn)}.badge.bad{color:var(--bad)}.badge.muted{color:var(--muted)}
.chart{width:100%;height:auto;max-width:760px}.grid{stroke:var(--line)}.ref{stroke:var(--bad);stroke-dasharray:5 4}.axis{fill:var(--muted);font-size:11px}
.legend{display:flex;flex-wrap:wrap;gap:12px;margin:4px 0 12px}.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px}
.note{background:var(--card);border-left:4px solid var(--warn);padding:8px 12px;margin:6px 0}ul{padding-left:20px}
"""


def card(label: str, value, sub: str = "") -> str:
    return f'<div class="card"><span class="muted">{esc(label)}</span><b>{esc(value)}</b><span class="muted">{esc(sub)}</span></div>'


def threat_badge(level: str) -> Raw:
    return badge(level, {"HIGH": "bad", "MEDIUM": "warn", "LOW": "ok", "AHEAD": "muted"}.get(level, "muted"))


def render_html(D: ReportData) -> str:
    A, C, T = D.analysis, D.cash, D.trades
    us = A.us
    p: list[str] = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
                    f"<title>{esc(D.us_name)} - competition dashboard</title><style>{CSS}</style></head><body><main>"
                    f"<h1>{esc(D.us_name)} - competition dashboard</h1><p class='muted'>Generated {esc(fmt_bahrain(D.generated_at))} (Asia/Bahrain). "
                    f"Competition start {esc(D.start)}{(' - end ' + esc(D.end)) if D.end else ''}. Snapshots: {len(A.dates)}"
                    f"{(' (' + esc(A.first_date) + ' to ' + esc(A.latest_date) + ')') if A.dates else ''}.</p>"]
    for n in A.notes:
        p.append(f'<div class="note">{esc(n)}</div>')
    # ---- 1 position
    p.append("<h2>1. Our competition position</h2>")
    if us:
        fp = A.first_place
        dist = (fp.value - us.value) if fp and fp.value is not None and us.value is not None and not fp.is_us else None
        move = us.rank_change_since_start
        p.append('<div class="cards">' + card("Current rank", f"#{us.rank}" if us.rank is not None else "n/a", f"of {len(A.everyone)} accounts") +
                 card("Portfolio value", money(us.value)) + card("Percentage return", num(us.pct_return, 4) if us.pct_return is not None else "n/a", "as provided by StockTrak (unit not altered)") +
                 card("Distance from first place", "you are first" if fp and fp.is_us else money(dist), (pct((dist / fp.value * 100), sign=False) + " of first place's value") if dist and fp.value else "") +
                 card("Competitors", len(A.competitors), f"{sum(1 for c in A.competitors if c.status == 'ahead')} ahead / {sum(1 for c in A.competitors if c.status in ('behind', 'level'))} behind") +
                 card(f"Rank movement since {A.first_date}", "n/a" if move is None else (f"+{move} places" if move > 0 else f"{move} places" if move < 0 else "no change"),
                      f"yesterday: {'n/a' if us.rank_change_1d is None else ('+' if us.rank_change_1d > 0 else '') + str(us.rank_change_1d)}") + "</div>")
    else:
        p.append(f'<p class="muted">{esc(D.us_name)} is not in the stored rankings yet.</p>')
    # ---- 2 competitors
    p.append("<h2>2. Competitor intelligence</h2>")
    names = lambda c: c.username  # noqa: E731
    if A.top3:
        p.append("<h3>Top three accounts</h3>" + table(
            ["Rank", "Account", "Value", "% return", "vs us (value)", "We need to gain to pass", "Trades", "Sharpe"],
            [[c.rank, names(c) + (" (us)" if c.is_us else ""), money(c.value), num(c.pct_return, 4), "" if c.is_us else money(c.gap_value, 0) if c.gap_value is not None else "n/a",
              "" if c.is_us else (money(c.we_need_to_pass, 0) + (f" ({pct(c.we_need_to_pass_pct, sign=False)})" if c.we_need_to_pass else "") if c.we_need_to_pass is not None else "n/a"),
              c.trades_made if c.trades_made is not None else "n/a", num(c.sharpe, 3)] for c in A.top3]))
    p.append("<h3>Biggest threats to " + esc(D.us_name) + " (behind us, ranked by how soon they could pass us)</h3>" + table(
        ["Threat", "Rank", "Account", "Value", "Behind us by", "% of our value", "Gap change / snapshot", "Snapshots to overtake", "They must gain", "Trades (change)"],
        [[threat_badge(c.threat_level), c.rank, names(c), money(c.value, 0), money(-c.gap_value, 0), pct(-c.gap_pct_of_our_value, sign=False), num(c.gap_change_per_snapshot, 0, True),
          num(c.snapshots_to_overtake, 1) if c.snapshots_to_overtake is not None else "not closing", f"{money(c.gain_needed_to_overtake, 0)} ({pct(c.gain_needed_to_overtake_pct, sign=False)})",
          f"{c.trades_made if c.trades_made is not None else 'n/a'} ({num(c.trades_change_1d, 0, True)})"] for c in A.threats[:10]]))
    p.append("<h3>Competitors ahead of us</h3>" + table(
        ["Rank", "Account", "Value", "Ahead by", "We need to gain", "Gap change (1 snapshot)", "Snapshots until we pass"],
        [[c.rank, names(c), money(c.value, 0), money(c.gap_value, 0), f"{money(c.we_need_to_pass, 0)} ({pct(c.we_need_to_pass_pct, sign=False)})", num(c.gap_change_1d, 0, True),
          num(c.snapshots_until_we_pass, 1) if c.snapshots_until_we_pass is not None else "not closing"] for c in A.ahead]))
    p.append("<h3>Gaining on us / losing ground (latest change in the gap)</h3>" + table(
        ["Direction", "Account", "Rank", "Gap vs us now", "Gap change"],
        [["gaining", names(c), c.rank, money(c.gap_value, 0), num(c.gap_change_1d, 0, True)] for c in A.gaining[:8]] +
        [["losing", names(c), c.rank, money(c.gap_value, 0), num(c.gap_change_1d, 0, True)] for c in A.losing[:8]]))
    mv = lambda c: c.value_change_1d_pct if c.value_change_1d_pct is not None else c.value_change_since_start_pct  # noqa: E731
    p.append("<h3>Biggest gainers and losers (value change, latest snapshot)</h3>" + table(
        ["", "Account", "Rank", "Value change %", "Rank change"],
        [["gainer", names(c), c.rank, pct(mv(c)), c.rank_change_1d if c.rank_change_1d is not None else "n/a"] for c in A.biggest_gainers] +
        [["loser", names(c), c.rank, pct(mv(c)), c.rank_change_1d if c.rank_change_1d is not None else "n/a"] for c in A.biggest_losers]))
    top = [c for c in A.everyone if not c.is_us][:3]
    ids = ([us] if us else []) + top
    p.append("<h3>Portfolio value over time: us and the top three competitors</h3>" + line_chart(
        [(c.username + (" (us)" if c.is_us else ""), [(float(Decimal(str(D.hist[d][c.user_key]["value"]))) if c.user_key in D.hist[d] and D.hist[d][c.user_key]["value"] is not None else None) for d in A.dates]) for c in ids],
        A.dates, y_fmt=lambda v: f"${v / 1000:,.0f}k"))
    if us:
        p.append("<h3>Our rank over time (higher on the chart = better rank)</h3>" + line_chart(
            [(D.us_name, [(float(D.hist[d][us.user_key]["rank"]) if us.user_key in D.hist[d] and D.hist[d][us.user_key]["rank"] is not None else None) for d in A.dates])],
            A.dates, invert=True, y_fmt=lambda v: f"#{v:,.0f}"))
    p.append("<h3>All competitors: full metrics</h3>" + table(
        ["Rank", "Account", "Value", "% return", "Rank chg (1d)", "Rank chg since start", "Value chg (1d)", "Value chg since start", "Growth / snapshot", "Gap vs us", "Gap chg (1d)", "Trades", "Sharpe", "Alpha", "Beta", "Threat"],
        [[c.rank, names(c) + (" (us)" if c.is_us else ""), money(c.value, 0), num(c.pct_return, 4), num(c.rank_change_1d, 0, True), num(c.rank_change_since_start, 0, True),
          pct(c.value_change_1d_pct), pct(c.value_change_since_start_pct), (pct(c.growth_per_snapshot_pct, places=3) if c.growth_per_snapshot_pct is not None else "n/a"),
          "" if c.is_us else money(c.gap_value, 0) if c.gap_value is not None else "n/a", num(c.gap_change_1d, 0, True), c.trades_made if c.trades_made is not None else "n/a",
          num(c.sharpe, 3), num(c.alpha, 3), num(c.beta, 3), threat_badge(c.threat_level) if not c.is_us else ""] for c in A.everyone]))
    dates = A.dates
    p.append("<h3>Historical leaderboard (rank, with portfolio value in $k)</h3>" + table(
        ["Rank now", "Account"] + dates,
        [[c.rank, c.username + (" (us)" if c.is_us else "")] + [(f"#{D.hist[d][k]['rank']}  ${Decimal(str(D.hist[d][k]['value'])) / 1000:,.0f}k" if k in D.hist[d] and D.hist[d][k]["rank"] is not None and D.hist[d][k]["value"] is not None
                                                                else "-") for d in dates] for c in A.everyone for k in [c.user_key]]))
    # ---- 3 cash
    p.append("<h2>3. Cash rule (10/90)</h2>")
    lat = C.latest
    p.append('<div class="cards">' + card("Current cash % (daily)", pct(lat.pct, sign=False) if lat and lat.pct is not None else "n/a", f"as of {lat.date}" if lat else "") +
             card("Average cash % (rule metric)", pct(C.average_pct, sign=False) if C.average_pct is not None else "n/a", f"{C.days_computed} of {C.days_expected} trading days covered") +
             card("Compliance threshold", f"{C.limit:g}% average", f"warning from {C.warn:g}%") + card("Status", badge(C.status, STATUS_KIND[C.status]), ("within the limit" if C.within_limit else "ABOVE the limit") + (" - warning band" if C.status == "WARNING" else "") if C.within_limit is not None else "") +
             card("Cash available to invest", money(C.cash_available_to_invest) if C.cash_available_to_invest is not None else "n/a", "latest cash balance") +
             card("Cash headroom today at the limit", money(C.headroom_now) if C.headroom_now is not None else "n/a", "limit % x value - cash (negative = above the limit today)") + "</div>")
    if C.allowed_future_avg_pct is not None:
        p.append(f"<p>To finish the period ({C.days_total} trading days, {C.days_future} left) with an average of {esc(pct(C.limit, sign=False))}, the average cash % over the remaining days can be at most "
                 f"<b>{esc(pct(C.allowed_future_avg_pct, sign=False))}</b>" + (f" (about {esc(money(C.allowed_cash_now))} at today's value)" if C.allowed_cash_now is not None else
                 " - <b>not achievable any more, even with no cash at all</b>") + ".</p>")
    elif not D.end:
        p.append("<p class='muted'>Set COMPETITION_END_DATE to project how much cash can still be held while staying compliant.</p>")
    cashdays = [x for x in C.days if x.pct is not None]
    p.append(line_chart([("daily cash %", [float(x.pct) if x.pct is not None else None for x in C.days])], [x.date for x in C.days],
                        ref_lines=[(f"{C.limit:g}% limit", float(C.limit))] + ([("average", float(C.average_pct))] if C.average_pct is not None else []), y_fmt=lambda v: f"{v:.1f}%") if cashdays else
             '<p class="muted">No daily cash percentages could be computed (see Data &amp; limitations).</p>')
    p.append(table(["Date", "Portfolio value", "Cash", "Daily cash %", "Cash source"], [[x.date, money(x.value), money(x.cash), pct(x.pct, sign=False), x.cash_source] for x in C.days]))
    # ---- 4 trades
    p.append("<h2>4. Trading performance</h2>")
    unreal = [r for b in ("aggressive", "conservative", "unclassified") for r in D.risk[b] if r.get("unrealized_pnl") is not None]
    p.append('<div class="cards">' + card("Net realized P/L", money(T.net), f"method: {T.method}{', fees included' if T.include_fees else ''}") + card("Realized profit", money(T.total_profit)) +
             card("Realized loss", money(T.total_loss)) + card("Realized % on cost sold", pct(T.realized_pct_on_cost) if T.realized_pct_on_cost is not None else "n/a") +
             card("Unrealized P/L", money(sum((Decimal(r["unrealized_pnl"]) for r in unreal), Decimal(0))) if unreal else "n/a", f"{len(unreal)} holding(s) with a stored price") +
             card("Win rate", pct(T.win_rate, sign=False) if T.win_rate is not None else "n/a", f"{T.wins} wins / {T.losses} losses / {T.breakeven} even") +
             card("Average win / loss", f"{money(T.avg_win)} / {money(T.avg_loss)}") + card("Average holding period", f"{num(T.avg_holding_days, 1)} days" if T.avg_holding_days is not None else "n/a") +
             card("Trading frequency", f"{num(T.trades_per_active_day, 1)} / active day" if T.trades_per_active_day is not None else "n/a", f"{T.n_trades} trades on {T.active_days} days; {num(T.trades_per_week, 1)} per week") + "</div>")
    tr = lambda r: [r.when.strftime("%Y-%m-%d %H:%M"), r.ticker, num(r.quantity, 0), money(r.price), money(r.pnl), pct(r.pct), num(r.holding_days, 1)]  # noqa: E731
    hdr = ["Sold (UTC)", "Ticker", "Shares", "Sell price", "Realized P/L", "Realized %", "Held (days)"]
    p.append("<h3>Best trades (by P/L)</h3>" + table(hdr, [tr(r) for r in T.best_by_pnl]) + "<h3>Worst trades (by P/L)</h3>" + table(hdr, [tr(r) for r in T.worst_by_pnl]))
    p.append("<h3>Best / worst by realized %</h3>" + table(["", *hdr], [["best", *tr(r)] for r in T.best_by_pct[:3]] + [["worst", *tr(r)] for r in T.worst_by_pct[:3]]))
    p.append("<h3>Realized P/L by stock</h3>" + table(["Ticker", "Realized P/L"], [[k, money(v)] for k, v in sorted(T.by_ticker.items(), key=lambda kv: -kv[1])]))
    p.append("<h3>Every trade (with cash impact)</h3>" + table(["When (UTC)", "Ticker", "Side", "Shares", "Price", "Fees", "Cash impact", "Realized P/L"],
                                                               [[r.when.strftime("%Y-%m-%d %H:%M"), r.ticker, r.side, num(r.quantity, 0), money(r.price), money(r.fees), money(r.cash_impact), money(r.pnl) if r.pnl is not None else ""] for r in reversed(T.rows)]))
    # ---- 5 risk
    p.append("<h2>5. Risk management</h2><p class='muted'>Returns are measured against the entry price (cost basis), not the daily change. An <b>assessment</b> is a warning to review; a <b>sell trigger</b> is the threshold itself.</p>")
    for bucket, title in (("aggressive", "Aggressive holdings (Technology, Financials, Industrials, Energy)"), ("conservative", "Conservative holdings"), ("unclassified", "Unclassified holdings (review needed)")):
        rows = D.risk[bucket]
        sub = ""
        if bucket != "unclassified":
            r = RULES[bucket]
            sub = (f"<p class='muted'>Take profit: assess {esc(pct_text(r.take_assess))} to {esc(pct_text(r.take_sell))}, sell trigger {esc(pct_text(r.take_sell))} or higher. "
                   f"Stop loss: assess {esc(pct_text(r.stop_assess))} to {esc(pct_text(r.stop_sell))}, sell trigger {esc(pct_text(r.stop_sell))} or worse.</p>")
        kind = lambda s: Raw(f'<span class="badge {"bad" if s.startswith("SELL") else "warn" if s.startswith("ASSESS") else "muted" if s in ("UNCLASSIFIED", "NO PRICE", "NO ENTRY PRICE") else "ok"}">{html.escape(s)}</span>')  # noqa: E731
        p.append(f"<h3>{esc(title)}</h3>{sub}" + table(
            ["Ticker", "Company", "Sector", "Class", "Entry price", "Current price", "Unrealized %", "Take-profit assess", "Stop-loss assess", "Status", "Recommended action"],
            [[x["ticker"], x["company"] or "", x["sector"], x["classification"], money(x["entry_price"]), money(x["current_price"]), pct(x["unrealized_return_pct"]),
              x.get("take_profit_assess", "n/a"), x.get("stop_loss_assess", "n/a"), kind(x["status"]), x["action"]] for x in rows]))
    if D.risk["considered"]:
        p.append("<h3>Considered (watchlist, not held)</h3>" + table(["Ticker", "Company", "Sector", "Class", "Take-profit assess / sell", "Stop-loss assess / sell", "Note"],
                 [[x["ticker"], x["company"] or "", x["sector"], x["classification"], f"{x.get('take_profit_assess', 'n/a')} / {x.get('take_profit_sell', 'n/a')}",
                   f"{x.get('stop_loss_assess', 'n/a')} / {x.get('stop_loss_sell', 'n/a')}", x["action"]] for x in D.risk["considered"]]))
    # ---- limitations
    p.append("<h2>Data &amp; limitations</h2><ul>" + "".join(f"<li>{esc(n)}</li>" for n in D.limitations) + "</ul>")
    if D.imports:
        p.append("<h3>Recent imports</h3>" + table(["When (UTC)", "Kind", "File", "Rows read", "New rows", "Detail"], [[i["imported_at"], i["kind"], i["source_file"] or "", i["rows_read"], i["rows_new"], i["detail"] or ""] for i in D.imports]))
    p.append("</main></body></html>")
    return "".join(p)


def generate(db: Database, cfg, outdir: Path | None = None) -> dict:
    D = collect(db, cfg)
    stamp = D.generated_at.strftime("%Y%m%d-%H%M%S")
    base = Path(cfg.competition.report_dir)
    out = Path(outdir) if outdir else base / stamp
    out.mkdir(parents=True, exist_ok=True)
    page = render_html(D)
    (out / "dashboard.html").write_text(page, encoding="utf-8")
    (base / "dashboard.html").write_text(page, encoding="utf-8")  # always-current copy to bookmark
    csvs = write_csvs(D, out)
    xlsx = write_xlsx(D, out / "competition_report.xlsx")
    return {"dir": out, "dashboard": out / "dashboard.html", "latest": base / "dashboard.html", "csv": csvs, "xlsx": xlsx, "data": D}
