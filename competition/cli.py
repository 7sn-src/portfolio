"""python -m competition <command>

  import-ranking FILE [--date YYYY-MM-DD]   store a ranking export (CSV/XLSX) as a snapshot (history is never overwritten)
  import-transactions FILE                   store a StockTrak transaction-history CSV (idempotent)
  import-cash FILE                           store a cash history (CSV: date, cash) used for the 10/90 rule
  download-ranking [--date YYYY-MM-DD]       try to download + import the ranking export through your logged-in browser session
  report [--out DIR]                         write dashboard.html + CSV (+ Excel) reports
  status                                     one-screen text summary
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import shutil
import sys
from datetime import date
from pathlib import Path

from competition import ranking as rk
from competition.analytics import analyze
from database import Database
from stocktrak.transactions import TxnParseError, dec, parse_csv
from text import utcnow

CASH_DATE = {"date", "day", "asof", "snapshotdate"}
CASH_VAL = {"cash", "cashbalance", "balance", "cashvalue", "availablecash"}


def import_ranking(db: Database, cfg, path: Path, override: date | None, out=print) -> dict:
    parsed, sha1 = rk.parse_file(path)
    dates, how, warns = rk.resolve_dates(parsed, override=override, filename=path.name, today=utcnow().astimezone(rk.NY).date())
    rows = rk.to_db_rows(parsed, dates, source_file=path.name, sha1=sha1)
    res = db.ranking_add(rows)
    db.import_log_add("ranking", path.name, sha1, len(rows), res["new"], f"dates via {how}")
    raw_dir = Path(cfg.db_path).parent / "competition" / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    keep = raw_dir / f"{sha1[:10]}_{path.name}"
    if not keep.exists():
        shutil.copy2(path, keep)  # the ORIGINAL file is preserved untouched
    days = sorted({r["snapshot_date"] for r in rows})
    out(f"Read {len(rows)} competitor row(s) from {path.name}: {res['new']} new, {res['duplicate']} already stored.")
    out(f"Snapshot date(s): {', '.join(days[:6])}{' ...' if len(days) > 6 else ''}  (decided by: {how})")
    out(f"Columns used: {', '.join(f'{k}<-{v}' for k, v in parsed.columns.items())}")
    if parsed.unmapped:
        out(f"Columns kept only in the raw record: {', '.join(parsed.unmapped)}")
    for w in warns + parsed.issues[:10]:
        out(f"  note: {w}")
    us = [r for r in rows if r["username"].strip().lower() == cfg.competition.us_name.lower()]
    out(f"{cfg.competition.us_name} in this file: " + (f"rank {us[0]['rank']}, value {us[0]['value']}" if us else "NOT FOUND (check COMPETITION_US_NAME)"))
    return {**res, "days": days, "rows": len(rows)}


def import_transactions(db: Database, cfg, path: Path, out=print) -> dict:
    p = parse_csv(path.read_text(encoding="utf-8-sig"), "csv", cfg.stocktrak_timezone)
    res = db.txn_save(p.rows)
    db.import_log_add("transactions", path.name, None, len(p.rows), res["new"], f"conflicts={res['conflicts']}")
    out(f"Read {len(p.rows)} trade row(s): {res['new']} new, {res['unchanged']} already stored, {res['conflicts']} conflicts (originals kept).")
    for i in p.issues[:10]:
        out(f"  note: {i}")
    return res


def import_cash(db: Database, path: Path, out=print) -> int:
    rows = [r for r in csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))) if any(c.strip() for c in r)]
    norm = lambda h: "".join(ch for ch in h.lower() if ch.isalnum())  # noqa: E731
    for i, r in enumerate(rows):
        di = next((k for k, h in enumerate(r) if norm(h) in CASH_DATE), None)
        ci = next((k for k, h in enumerate(r) if norm(h) in CASH_VAL), None)
        if di is not None and ci is not None:
            entries, bad = [], 0
            for rr in rows[i + 1:]:
                v = dec(rr[ci]) if len(rr) > ci else None
                try:
                    d = date.fromisoformat(rr[di].strip()[:10]) if len(rr) > di else None
                except ValueError:
                    d = None
                if d is None or v is None:
                    bad += 1
                    continue
                entries.append((d.isoformat(), v))
            n = db.cash_set(entries, f"file:{path.name}")
            db.import_log_add("cash", path.name, None, len(entries) + bad, n, f"unreadable rows: {bad}")
            print(f"Stored {n} daily cash balance(s); {bad} unreadable row(s) skipped.")
            return n
    raise SystemExit("cash file needs a header with a date column (date) and a cash column (cash / cash balance), dates as YYYY-MM-DD")


def status(db: Database, cfg, out=print) -> None:
    c = cfg.competition
    A = analyze(db.ranking_rows(), c.us_name, c.start_date)
    out(f"Snapshots: {len(A.dates)}" + (f" ({A.first_date} to {A.latest_date})" if A.dates else ""))
    if A.us:
        out(f"{c.us_name}: rank {A.us.rank} of {len(A.everyone)}, value {A.us.value}, "
            f"ahead of {sum(1 for x in A.competitors if x.status == 'behind')} / behind {sum(1 for x in A.competitors if x.status == 'ahead')} competitors")
        for t in A.threats[:3]:
            out(f"  threat {t.threat_level}: {t.username} (rank {t.rank}) behind by {abs(t.gap_value):,.0f}")
    for n in A.notes:
        out(f"  note: {n}")
    out(f"Stored transactions: {db.txn_count()} | cash history rows: {len(db.cash_all())}")


def main(argv: list[str] | None = None, cfg=None, out=print) -> int:
    ap = argparse.ArgumentParser(prog="python -m competition")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("import-ranking", "import-transactions", "import-cash"):
        s = sub.add_parser(name)
        s.add_argument("file")
        if name == "import-ranking":
            s.add_argument("--date")
    d = sub.add_parser("download-ranking")
    d.add_argument("--date")
    r = sub.add_parser("report")
    r.add_argument("--out")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    if cfg is None:
        from config import Config, ConfigError
        try:
            cfg = Config.load()
        except ConfigError as e:
            print(e, file=sys.stderr)
            return 2
    db = Database(cfg.db_path)
    try:
        override = date.fromisoformat(a.date) if getattr(a, "date", None) else None
        if a.cmd == "import-ranking":
            import_ranking(db, cfg, Path(a.file), override, out)
        elif a.cmd == "import-transactions":
            import_transactions(db, cfg, Path(a.file), out)
        elif a.cmd == "import-cash":
            import_cash(db, Path(a.file), out)
        elif a.cmd == "download-ranking":
            from competition.collect import download_export
            dest = Path(cfg.db_path).parent / "competition" / "downloads"
            path = asyncio.run(download_export(cfg, cfg.competition.ranking_url, dest, "ranking"))
            out(f"Downloaded {path.name}")
            import_ranking(db, cfg, path, override, out)
        elif a.cmd == "report":
            from competition.report import generate
            res = generate(db, cfg, Path(a.out) if a.out else None)
            out(f"Dashboard: {res['dashboard']}\nAlways-current copy: {res['latest']}\nCSV files: {len(res['csv'])} in {res['dir']}")
            out(f"Excel workbook: {res['xlsx'] or 'skipped (pip install openpyxl to enable)'}")
            for n in res["data"].limitations[:6]:
                out(f"  limitation: {n}")
        elif a.cmd == "status":
            status(db, cfg, out)
    except (rk.RankingParseError, TxnParseError, ValueError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001  (browser/auth problems): a clear one-line message, never a traceback with secrets
        print(f"Error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0
