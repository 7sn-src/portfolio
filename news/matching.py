"""Deterministic relevance matching. No network, no LLM.

Signals (additive score; an article is relevant when score >= threshold, default 4):
  +4  exchange/cashtag/parenthesised ticker   ($AAPL, NASDAQ: AAPL, "(AAPL)")
  +4  company name in the HEADLINE            (2 if only in summary, +1 if mentioned twice+)
  +2  bare UPPERCASE ticker in headline       (+1 if only in summary)   - never for common-word tickers
  +1  a material-business keyword is present (only on top of another signal)
Anything uncertain falls below the threshold and is skipped.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from models import Match, StockEntry

SUFFIXES = {"inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "plc", "llc",
            "lp", "holdings", "holding", "group", "sa", "nv", "ag", "trust", "common", "stock", "ordinary",
            "shares", "adr", "the"}
GENERIC_WORDS = {"american", "united", "first", "global", "national", "general", "international", "western",
                 "pacific", "atlantic", "southern", "northern", "energy", "financial", "capital", "technologies",
                 "technology", "systems", "software", "health", "bank", "industries", "services", "resources",
                 "partners", "brands", "networks", "communications", "pharmaceuticals", "therapeutics"}
# Names that are also everyday words: only trusted when a ticker tag or material keyword backs them up.
AMBIGUOUS_NAMES = {"target", "block", "gap", "match", "snap", "square", "pool", "ally", "live", "unity",
                   "chase", "best", "ross"}
# Tickers that are ordinary English words/abbreviations: only count with an exchange tag or cashtag.
COMMON_WORD_TICKERS = {"A", "AI", "ALL", "AM", "AN", "ANY", "ARE", "AS", "AT", "BE", "BIG", "BY", "CAN", "CAR",
                       "DO", "EAT", "FAST", "FOR", "FUN", "GO", "GOOD", "HAS", "HE", "HOME", "HOPE", "IT", "KEY",
                       "LOVE", "LOW", "MAN", "ME", "MORE", "NEW", "NOW", "ON", "ONE", "OR", "OUT", "PEAK", "PLAY",
                       "REAL", "RUN", "SEE", "SO", "TECH", "THE", "TO", "TWO", "UP", "US", "WELL", "WIN", "WORK",
                       "YOU", "CASH", "COST", "DAY", "EVER", "FIVE", "FREE", "GAIN", "GOLD", "HEAR", "LIFE",
                       "LIVE", "NEXT", "OPEN", "SAFE", "SAVE", "TRUE", "VIEW", "WAVE", "BEST", "LIKE", "TOP"}

MATERIAL = re.compile(
    r"\b(earnings|revenue|profit|loss(?:es)?|guidance|outlook|forecast|quarterly|results|acquir\w*|acquisition|"
    r"merger|buyout|takeover|lawsuit|sues?|sued|settlement|probe|investigation|recall|fda|approval|approves?|"
    r"sec|dividend|buyback|repurchase|ceo|cfo|chief executive|resigns?|steps down|layoffs?|bankruptcy|"
    r"downgrad\w*|upgrad\w*|price target|shares|stock|ipo|antitrust|fined?|subpoena|contract|partnership)\b", re.I)

# (category, headline regex) - only assigned when the headline itself is explicit.
CATEGORIES = [
    ("Earnings", re.compile(r"\b(earnings|quarterly results|q[1-4] (results|revenue)|revenue (beat|miss)|eps)\b", re.I)),
    ("Acquisition", re.compile(r"\b(acquir\w+|acquisition|merger|takeover|buyout)\b", re.I)),
    ("Legal/Regulatory", re.compile(r"\b(lawsuit|sues?|sued|settlement|antitrust|probe|investigation|subpoena|fda)\b", re.I)),
    ("Leadership", re.compile(r"\b(ceo|cfo|chief executive|resigns?|steps down|appoints?)\b", re.I)),
    ("Dividend/Buyback", re.compile(r"\b(dividend|buyback|repurchase)\b", re.I)),
    ("Analyst Rating", re.compile(r"\b(downgrad\w+|upgrad\w+|price target)\b", re.I)),
]


_EARNINGS_ITEM = re.compile(r"\bItem 2\.02\b", re.I)  # Form 8-K "Results of Operations and Financial Condition"


def is_earnings(category: str | None, headline: str | None = "", summary: str | None = "") -> bool:
    """Earnings news: an article categorised Earnings, or an SEC 8-K that reports Item 2.02 (the earnings-release item;
    the headline names only the first item, the summary lists them all, so both are checked)."""
    return category == "Earnings" or bool(_EARNINGS_ITEM.search(f"{headline or ''} {summary or ''}"))


def classify(headline: str) -> str | None:
    for name, rx in CATEGORIES:
        if rx.search(headline or ""):
            return name
    return None


def company_aliases(name: str | None) -> tuple[list[str], bool]:
    """Distinctive name aliases for a company and whether the alias is an ambiguous everyday word."""
    if not name:
        return [], False
    n = re.sub(r"\([^)]*\)", " ", name)
    n = re.sub(r"\b(class|cl)\s+[A-Z]\b", " ", n, flags=re.I)
    n = re.sub(r"[,.]", " ", n)
    tokens = [t for t in re.split(r"\s+", n.strip()) if t]
    while tokens and tokens[0].lower() == "the":
        tokens.pop(0)
    while tokens and tokens[-1].lower() in SUFFIXES:
        tokens.pop()
    if not tokens:
        return [], False
    alias = " ".join(tokens)
    if len(tokens) == 1:
        w = tokens[0]
        if len(w) < 4 or w.lower() in GENERIC_WORDS:
            return [], False
        return [alias], w.lower() in AMBIGUOUS_NAMES
    return [alias], False


@dataclass
class _Profile:
    ticker: str
    name_res: list[re.Pattern] = field(default_factory=list)
    ambiguous: bool = False
    tag_re: re.Pattern | None = None
    bare_re: re.Pattern | None = None


def _profile(entry: dict | StockEntry) -> _Profile:
    t = entry["ticker"] if isinstance(entry, dict) else entry.ticker
    name = entry.get("company_name") if isinstance(entry, dict) else entry.name
    variants = {t, t.replace("-", "."), t.replace("-", "/")}
    alt = "|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True))
    aliases, ambiguous = company_aliases(name)
    p = _Profile(ticker=t, ambiguous=ambiguous)
    for a in aliases:
        body = r"\s+".join(re.escape(w) for w in a.split())
        flags = re.I if " " in a else 0  # single words must be capitalised as written
        p.name_res.append(re.compile(rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])", flags))
    tags = [rf"\${alt}(?![A-Za-z0-9])",
            rf"(?:NASDAQ|NYSE|NYSEARCA|NYSEAMERICAN|AMEX|OTC[A-Z]*|TSX|LSE)\s*:\s*(?:{alt})(?![A-Za-z0-9])"]
    if t not in COMMON_WORD_TICKERS and len(t) >= 2:
        tags.append(rf"\((?:{alt})\)")
        p.bare_re = re.compile(rf"(?<![A-Za-z0-9$.\-/])(?:{alt})(?![A-Za-z0-9\-])")
    p.tag_re = re.compile("|".join(tags))
    return p


class Matcher:
    def __init__(self, stocks: list[dict], threshold: int = 4, max_tickers_without_headline: int = 3):
        self.threshold = threshold
        self.max_summary_only = max_tickers_without_headline
        self.profiles = [_profile(s) for s in stocks]

    def match(self, headline: str, summary: str = "", explicit: tuple[str, ...] = ()) -> list[Match]:
        headline, summary = headline or "", summary or ""
        results: list[tuple[Match, bool]] = []
        for p in self.profiles:
            if p.ticker in explicit:
                results.append((Match(p.ticker, 10, ("explicit-source",)), True))
                continue
            score, reasons, in_headline = self._score(p, headline, summary)
            if score >= self.threshold:
                results.append((Match(p.ticker, score, tuple(reasons)), in_headline))
        # Roundups that name many tracked stocks only in the body are incidental mentions.
        summary_only = [m for m, h in results if not h and m.ticker not in explicit]
        if len(summary_only) > self.max_summary_only:
            drop = {m.ticker for m in summary_only}
            results = [(m, h) for m, h in results if m.ticker not in drop]
        return sorted((m for m, _h in results), key=lambda m: (-m.score, m.ticker))

    @staticmethod
    def _score(p: _Profile, headline: str, summary: str) -> tuple[int, list[str], bool]:
        score, reasons, in_headline = 0, [], False
        material = bool(MATERIAL.search(headline) or MATERIAL.search(summary))
        tag_h, tag_s = p.tag_re.search(headline), p.tag_re.search(summary)
        strong = bool(tag_h or tag_s)
        if strong:
            score += 4
            reasons.append("ticker-tag")
            in_headline = in_headline or bool(tag_h)
        name_h = any(r.search(headline) for r in p.name_res)
        name_n = sum(len(r.findall(summary)) for r in p.name_res)
        name_pts = 0
        if name_h:
            name_pts, reasons_name = 4, "name-in-headline"
        elif name_n:
            name_pts, reasons_name = 2 + (1 if name_n >= 2 else 0), "name-in-summary"
        if name_pts and p.ambiguous and not strong and not material:
            name_pts = 0  # everyday word with no corroboration
        if name_pts:
            score += name_pts
            reasons.append(reasons_name)
            in_headline = in_headline or name_h
        if p.bare_re:
            if p.bare_re.search(headline):
                score += 2
                reasons.append("ticker-in-headline")
                in_headline = True
            elif p.bare_re.search(summary):
                score += 1
                reasons.append("ticker-in-summary")
        if score and material:
            score += 1
            reasons.append("material-keyword")
        return score, reasons, in_headline
