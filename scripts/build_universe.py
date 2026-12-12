"""Refresh data/universe.txt: the list of symbols the top-gainers scanner walks through.

    python scripts/build_universe.py                 # S&P 500 (from the public datasets/s-and-p-500-companies repo)
    python scripts/build_universe.py --extra FILE    # also keep every symbol listed in FILE (one per line / comma separated)

Symbols you added by hand BELOW the line '# --- my additions ---' in universe.txt are always preserved.
Finnhub's free plan allows ~60 quote calls/minute, so a universe much larger than ~600 symbols takes too long to
cycle through to catch an early move: prefer a curated list of liquid names plus the small caps you care about.
"""
from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import urllib.request
from pathlib import Path

URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
MARK = "# --- my additions ---"
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def fetch_sp500() -> list[str]:
    req = urllib.request.Request(URL, headers={"User-Agent": "stocktrak-bot-universe/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = csv.DictReader(io.StringIO(r.read().decode("utf-8-sig")))
        return [row["Symbol"].strip().upper() for row in rows if row.get("Symbol")]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/universe.txt")
    ap.add_argument("--extra", help="file with additional symbols to include")
    a = ap.parse_args()
    out = Path(a.out)
    mine: list[str] = []
    if out.exists() and MARK in out.read_text(encoding="utf-8"):
        tail = out.read_text(encoding="utf-8").split(MARK, 1)[1]
        mine = [t for t in re.split(r"[\s,]+", re.sub(r"#.*", "", tail)) if t]
    if a.extra:
        mine += [t for t in re.split(r"[\s,]+", re.sub(r"#.*", "", Path(a.extra).read_text(encoding="utf-8"))) if t]
    try:
        base = fetch_sp500()
    except Exception as e:  # noqa: BLE001
        print(f"Could not download the S&P 500 list: {e}", file=sys.stderr)
        return 1
    base = [s for s in dict.fromkeys(base) if SYMBOL.match(s)]
    mine = [s.upper() for s in dict.fromkeys(mine) if SYMBOL.match(s.upper()) and s.upper() not in set(base)]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("# Symbols scanned for top-gainer alerts (S&P 500 + your additions). One per line.\n"
                   + "\n".join(base) + f"\n\n{MARK}\n# add small caps / momentum names here, one per line; they survive refreshes\n"
                   + "\n".join(mine) + ("\n" if mine else ""), encoding="utf-8")
    print(f"Wrote {len(base)} S&P 500 symbols + {len(mine)} of yours to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
