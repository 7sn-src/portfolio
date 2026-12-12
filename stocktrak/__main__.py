"""python -m stocktrak scan | export   (see stocktrak/scan.py and stocktrak/export.py)"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path


def build_start_urls(cfg, extra: list[str]) -> list[str]:
    from stocktrak.export import DEFAULT_URLS

    urls = list(extra) or [cfg.stocktrak_portfolio_url or DEFAULT_URLS["portfolio"], cfg.stocktrak_transactions_url or DEFAULT_URLS["transactions"],
                           cfg.competition.ranking_url or DEFAULT_URLS["ranking"]] + ([cfg.stocktrak_watchlist_url] if cfg.stocktrak_watchlist_url else [])
    return list(dict.fromkeys(urls))


def main(argv: list[str] | None = None, cfg=None, out=print) -> int:
    ap = argparse.ArgumentParser(prog="python -m stocktrak")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="read-only scan of the site structure -> scan_report.md + scan.json (+zip)")
    s.add_argument("--start", action="append", default=[], help="start URL (repeatable); default: portfolio, transactions, ranking pages")
    s.add_argument("--max-pages", type=int, default=25)
    s.add_argument("--depth", type=int, default=2)
    s.add_argument("--delay", type=float, default=2.0, help="seconds between page loads (minimum 1.0)")
    s.add_argument("--redact", action="append", default=[], help="text to blank out everywhere (your name, school, account name)")
    s.add_argument("--raw-samples", action="store_true", help="keep real values in sample rows (default: format-preserving masks)")
    s.add_argument("--save-html", action="store_true", help="also save each page's full HTML (contains your account data)")
    s.add_argument("--headed", action="store_true", help="show the browser so you can watch")
    e = sub.add_parser("export", help="download the transaction history / ranking export through your logged-in session")
    e.add_argument("targets", nargs="*", choices=["transactions", "ranking", "portfolio"], default=[])
    e.add_argument("--import", dest="do_import", action="store_true", help="also store the files in the database")
    e.add_argument("--headed", action="store_true")
    a = ap.parse_args(argv)
    if cfg is None:
        from config import Config, ConfigError
        try:
            cfg = Config.load()
        except ConfigError as err:
            print(err, file=sys.stderr)
            return 2
    if a.cmd == "scan":
        from stocktrak import scan
        opts = scan.ScanOptions(start_urls=build_start_urls(cfg, a.start), max_pages=max(1, a.max_pages), max_depth=max(0, a.depth), delay=max(1.0, a.delay),
                                redact_names=tuple(a.redact), raw_samples=a.raw_samples, save_html=a.save_html, headed=a.headed)
        out("Read-only scan: it loads pages and reads their structure; it never clicks, submits, downloads or reads cookies.")
        report = asyncio.run(scan.run_scan(cfg, opts, out))
        files = scan.write_report(report, Path(cfg.db_path).parent / "stocktrak_scan" / datetime.now().strftime("%Y%m%d-%H%M%S"))
        out(f"\nScanned {len(report['pages'])} page(s); {len(report.get('network', []))} API endpoint(s) seen.")
        out(f"Report: {files['markdown']}\nArchive: {files['zip']}\nValues are masked, but review the report for anything personal before sharing it.")
        return 1 if report.get("stopped") else 0
    from stocktrak.export import export_targets
    names = a.targets or ["transactions", "ranking"]
    res = asyncio.run(export_targets(cfg, names, a.do_import, a.headed, out))
    return 0 if all(isinstance(v, Path) for v in res.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
