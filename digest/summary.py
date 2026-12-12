"""Short PUBLIC-ONLY summary of the stored global digests, fed into the advice prompt (e.g. 'Asia: risk-off, AAXJ -0.9%')."""
from __future__ import annotations

from datetime import datetime, timedelta

from text import parse_iso

TONE_WORD = {"risk_on": "risk-on", "risk_off": "risk-off", "mixed": "mixed", "unclear": "unclear"}
MAX_AGE = timedelta(hours=30)


def summary_lines(rows: list[dict], now: datetime, limit: int = 3) -> list[str]:
    out: list[tuple[datetime, str]] = []
    for r in rows:
        try:
            made = parse_iso(r["created_at"])
            p = r["payload"]
            if r.get("status") != "ok" or now - made > MAX_AGE:
                continue
            h = p.get("headline") or {}
            tone = TONE_WORD.get(r.get("tone") or "")
            bits = [p.get("region_label") or r["region"]]
            bits.append(tone or "no AI view")
            name = h.get("symbol") or (h.get("label") or "").split(" ")[0]
            if h.get("pct") is not None and name:
                bits.append(f"{name} {float(h['pct']):+.1f}%")
            out.append((made, ", ".join(bits)))
        except (KeyError, TypeError, ValueError):
            continue
    return [t for _, t in sorted(out, reverse=True)[:limit]]
