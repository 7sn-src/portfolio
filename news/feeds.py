"""RSS 2.0 / Atom parsing.

Strict by default: any XML error raises FeedParseError with a category. A *guarded* recovery mode
(`recover=True`, lxml's documented `recover` option) exists only so complete entries survive a feed that is
cut off or has a local defect. Recovery never repairs text with regexes, always drops the entry that was
still open when a truncated document ended, skips entries with nested entries or without title/link, and
the caller must report the feed as degraded, never healthy.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from models import RawArticle
from text import strip_html

TRUNC_MARKERS = ("no element found", "unclosed", "unexpected end", "premature end", "unterminated")
ITEM_TAGS = ("item", "entry")


class FeedParseError(Exception):
    """category: empty | html_block | not_feed | truncated | malformed_xml | malformed_json | unsafe_xml"""

    def __init__(self, message: str, category: str = "malformed_xml", status: int | None = None):
        super().__init__(message)
        self.category, self.status = category, status


@dataclass
class FeedResult:
    articles: list[RawArticle] = field(default_factory=list)
    recovered: bool = False
    error: str | None = None
    category: str | None = None
    skipped: int = 0


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _text(el, *names: str) -> str:
    for ch in el:
        if _local(ch.tag) in names and (ch.text or "").strip():
            return ch.text.strip()
    return ""


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _link(el) -> str:
    for ch in el:
        if _local(ch.tag) != "link":
            continue
        href = ch.attrib.get("href")
        if href and ch.attrib.get("rel", "alternate") == "alternate":
            return href.strip()
        if ch.text and ch.text.strip():
            return ch.text.strip()
    guid = _text(el, "guid")
    return guid if guid.startswith("http") else ""


def _build(el, publisher: str) -> RawArticle | None:
    headline, url = strip_html(_text(el, "title")), _link(el)
    if not headline or not url:
        return None
    return RawArticle(
        url=url, headline=headline,
        summary=strip_html(_text(el, "description", "summary", "content", "encoded")),
        publisher=strip_html(_text(el, "source")) or publisher,
        published_at=parse_date(_text(el, "pubDate", "published", "updated", "date")))


def check_payload(data: bytes, content_type: str = "") -> None:
    """Reject empty bodies and HTML/JSON pages before they reach the XML parser."""
    if not data or not data.strip():
        raise FeedParseError("empty response", "empty")
    head = data.lstrip(b"\xef\xbb\xbf \t\r\n")[:512].lower()
    ct = (content_type or "").lower()
    feed_like = head.startswith((b"<?xml", b"<rss", b"<feed", b"<rdf"))
    if head.startswith((b"<!doctype html", b"<html")) or ("text/html" in ct and not feed_like):
        raise FeedParseError("HTML page returned instead of a feed (block or error page)", "html_block")
    if head.startswith((b"{", b"[")):
        raise FeedParseError("JSON returned instead of RSS/Atom", "not_feed")
    if b"<!DOCTYPE" in data[:4096].upper() and b"<!ENTITY" in data.upper():
        raise FeedParseError("refusing XML with entity declarations", "unsafe_xml")


def _is_truncation(e: ET.ParseError, data: bytes) -> bool:
    msg = str(e).lower()
    line = e.position[0] if getattr(e, "position", None) else 0
    return any(m in msg for m in TRUNC_MARKERS) and line >= data.count(b"\n")  # error at the end of the data


def _recover(data: bytes, publisher: str, drop_last: bool) -> tuple[list[RawArticle], int]:
    try:
        from lxml import etree as LET
    except ImportError:
        return [], 0  # recovery is optional: without lxml the feed is simply reported as failed
    parser = LET.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=False)
    try:
        root = LET.fromstring(data, parser)
    except LET.XMLSyntaxError:
        return [], 0
    if root is None:
        return [], 0
    items = [el for el in root.iter() if _local(el.tag) in ITEM_TAGS]
    if drop_last and items:
        items = items[:-1]  # the entry open at the cut-off point may be incomplete
    out, skipped = [], 0
    for el in items:
        nested = any(_local(d.tag) in ITEM_TAGS for d in el.iterdescendants())
        art = None if nested else _build(el, publisher)
        if art is None:
            skipped += 1
        else:
            out.append(art)
    return out, skipped


def parse_feed_result(data: bytes, default_publisher: str = "", content_type: str = "",
                      recover: bool = False) -> FeedResult:
    check_payload(data, content_type)
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        category = "truncated" if _is_truncation(e, data) else "malformed_xml"
        msg = f"{category}: {e}"
        if not recover:
            raise FeedParseError(msg, category) from e
        arts, skipped = _recover(data, default_publisher, drop_last=category == "truncated")
        if not arts:
            raise FeedParseError(msg + " (no complete entries recoverable)", category) from e
        return FeedResult(arts, True, str(e), category, skipped)
    if _local(root.tag) not in ("rss", "feed", "RDF"):
        raise FeedParseError(f"not an RSS/Atom feed (root <{_local(root.tag)}>)", "not_feed")
    arts = [a for el in root.iter() if _local(el.tag) in ITEM_TAGS if (a := _build(el, default_publisher))]
    return FeedResult(arts)


def parse_feed(data: bytes, default_publisher: str = "", recover: bool = False) -> list[RawArticle]:
    """Compatibility wrapper returning just the articles (strict unless recover=True)."""
    return parse_feed_result(data, default_publisher, recover=recover).articles
