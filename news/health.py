"""Feed health classification and formatting (pure functions)."""
from __future__ import annotations

from datetime import datetime

from text import fmt_bahrain, parse_iso

ICON = {"healthy": "🟢", "degraded": "🟡", "unavailable": "🔴", "pending": "⚪"}
ORDER = {"unavailable": 0, "degraded": 1, "pending": 2, "healthy": 3}


def source_status(st: dict) -> str:
    """HTTP 200 alone never means healthy: a source is healthy only after a valid, fully parsed feed."""
    fails = st.get("consecutive_failures") or 0
    if fails >= 3:
        return "unavailable"
    if fails >= 1 or st.get("degraded"):
        return "degraded"
    return "healthy" if st.get("last_ok") else "pending"


def _t(v: str | None) -> str:
    return fmt_bahrain(parse_iso(v)) if v else "never"


def format_source_line(name: str, st: dict | None) -> str:
    st = st or {"consecutive_failures": 0}
    status = source_status(st)
    parts = [f"{ICON[status]} `{name}` {status}", f"ok {_t(st.get('last_ok'))}", f"article {_t(st.get('last_article_at'))}",
             f"fails {st.get('consecutive_failures') or 0}"]
    if st.get("last_error_category"):
        parts.append(f"error {st['last_error_category']}")
    if st.get("last_http_status"):
        parts.append(f"HTTP {st['last_http_status']}")
    if status in ("degraded", "unavailable") and st.get("next_poll_at"):
        parts.append(f"retry {_t(st['next_poll_at'])}")
    return " | ".join(parts)
