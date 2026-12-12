"""Text, URL, hashing and time helpers."""
from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

try:
    from zoneinfo import ZoneInfo

    BAHRAIN = ZoneInfo("Asia/Bahrain")
except Exception:  # tzdata missing (common on Windows without the tzdata package)
    BAHRAIN = timezone(timedelta(hours=3), "AST")


def fmt_price(value) -> str:
    """$21.00 / $0.2105 - whole cents shown as cents, fractional cents preserved."""
    from decimal import Decimal
    d = Decimal(str(value))
    return f"${d:,.2f}" if d == d.quantize(Decimal("0.01")) else f"${d.normalize():,f}"


def window_label(seconds: int) -> str:
    if seconds % 60:
        return f"{seconds} seconds"
    n = seconds // 60
    return "one minute" if n == 1 else "five minutes" if n == 5 else f"{n} minutes"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def iso_us(dt: datetime) -> str:
    """Microsecond-precision UTC timestamp (sortable as text) for price observations."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def to_bahrain(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BAHRAIN)


def discord_ago(dt: datetime) -> str:
    """Discord relative timestamp: rendered by the client as '5 minutes ago' (hover shows the exact date and time)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return f"<t:{int(dt.timestamp())}:R>"


def fmt_bahrain(dt: datetime) -> str:
    return to_bahrain(dt).strftime("%Y-%m-%d %H:%M") + " AST"


class _Stripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def strip_html(s: str | None) -> str:
    if not s:
        return ""
    p = _Stripper()
    try:
        p.feed(s)
        p.close()
        text = " ".join(p.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_for_discord(s: str | None) -> str:
    """Neutralise mentions (@everyone, @here, <@id>, <@&id>) and control characters."""
    if not s:
        return ""
    s = _CTRL.sub("", s)
    return s.replace("@", "@\u200b")


def truncate(s: str, limit: int) -> str:
    s = s or ""
    return s if len(s) <= limit else s[: max(0, limit - 1)].rstrip() + "…"


_TRACKING = {"fbclid", "gclid", "ocid", "cmpid", "cmp", "guccounter", "mc_cid", "mc_eid", "ref", "src", "taid"}


def canonical_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return None
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        return None
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    q = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=False)
               if not k.lower().startswith("utm_") and k.lower() not in _TRACKING)
    path = p.path.rstrip("/") or "/"
    return urlunsplit(("https", host, path, urlencode(q), ""))


def headline_tokens(headline: str) -> list[str]:
    h = unicodedata.normalize("NFKC", headline or "").lower()
    # drop a trailing " - Publisher" / " | Publisher" suffix added by syndicators
    parts = re.split(r"\s+[-|–—]\s+", h)
    if len(parts) >= 2 and len(parts[-1].split()) <= 3:
        h = " ".join(parts[:-1])
    return re.findall(r"[a-z0-9]+", h)


def headline_hash(headline: str) -> str:
    return hashlib.sha256(" ".join(headline_tokens(headline)).encode()).hexdigest()


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)
