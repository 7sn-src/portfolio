"""Ingest raw articles: age filter -> dedup -> relevance -> store + queue delivery."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from database import Database
from models import RawArticle
from news.matching import Matcher, classify, is_earnings
from text import canonical_url, headline_hash, headline_tokens, jaccard, utcnow


@dataclass
class IngestStats:
    seen: int = 0
    invalid: int = 0
    stale: int = 0
    duplicate: int = 0
    irrelevant: int = 0
    stored: int = 0


def ingest(db: Database, matcher: Matcher, articles: list[RawArticle], *, now: datetime | None = None,
           max_age_hours: int = 48, near_dup: float = 0.8) -> IngestStats:
    now = now or utcnow()
    stats = IngestStats()
    recent = [(h, set(headline_tokens(t))) for h, t in db.recent_headlines(now - timedelta(hours=72))]
    seen_hashes = {h for h, _ in recent}
    for art in articles:
        stats.seen += 1
        url = canonical_url(art.url)
        if not url or not art.headline.strip():
            stats.invalid += 1
            continue
        if art.published_at and now - art.published_at > timedelta(hours=max_age_hours):
            stats.stale += 1
            continue
        chash = headline_hash(art.headline)
        toks = set(headline_tokens(art.headline))
        if chash in seen_hashes or db.url_known(url) or any(jaccard(toks, t) >= near_dup for _, t in recent):
            stats.duplicate += 1
            continue
        matches = matcher.match(art.headline, art.summary, art.explicit_tickers)
        if not matches:
            stats.irrelevant += 1
            continue
        category = art.category or classify(art.headline)
        if is_earnings(category, art.headline, art.summary):
            category = "Earnings"  # e.g. an 8-K with Item 2.02: routed to the earnings channel
        aid = db.add_article(url=url, headline=art.headline.strip(), summary=art.summary, publisher=art.publisher,
                             published_at=art.published_at, tickers=[m.ticker for m in matches],
                             category=category, content_hash=chash, now=now)
        if aid is None:
            stats.duplicate += 1
            continue
        stats.stored += 1
        seen_hashes.add(chash)
        recent.append((chash, toks))
    return stats
