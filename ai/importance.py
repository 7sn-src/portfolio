"""Which news is "important enough" to spend a free AI request on. Deterministic, no network, no AI.

  +3  category Earnings / Acquisition / Legal-Regulatory / SEC Filing
  +2  category Leadership / Dividend-Buyback / Analyst Rating
  +2  the article matches a stock you HOLD (portfolio) rather than only watch
  +1  the headline contains a material-business keyword (earnings, guidance, lawsuit, FDA, merger ...)
AI_NEWS_MIN_IMPORTANCE (default 3) is the minimum total. So: anything notable about a stock you hold qualifies; for a
stock you only watch, only the high-impact categories do.
"""
from __future__ import annotations

from news.matching import MATERIAL

HIGH = {"Earnings", "Acquisition", "Legal/Regulatory", "SEC Filing"}
MEDIUM = {"Leadership", "Dividend/Buyback", "Analyst Rating"}


def importance(article: dict, held: set[str]) -> int:
    score = 0
    cat = article.get("category")
    score += 3 if cat in HIGH else 2 if cat in MEDIUM else 0
    if any(t in held for t in (article.get("tickers") or [])):
        score += 2
    if MATERIAL.search(article.get("headline") or ""):
        score += 1
    return score
