"""Turn a model's reply into validated, display-safe values. Anything that does not validate is rejected (ParseError):
the caller then simply shows no AI section. Model text is UNTRUSTED (it may echo a poisoned headline), so it is
reduced to plain text: no links, no markdown links, no @mentions, no control characters, hard length limits."""
from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass

MAX_IMPACT = 25.0  # an "impact score" above this is not credible for a single headline: clamp, do not trust


class ParseError(ValueError):
    pass


_THINK = re.compile(r"<think>.*?(</think>|$)", re.S | re.I)
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)
_URL = re.compile(r"(https?://|www\.)\S+", re.I)
_MDLINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_TAGS = re.compile(r"<[^>]{0,200}>")
_CTRL = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
_SMART = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})


def clean_text(value, limit: int) -> str:
    s = value if isinstance(value, str) else ""
    s = _MDLINK.sub(r"\1", s)
    s = _URL.sub("", s)
    s = _TAGS.sub("", s)
    s = _CTRL.sub(" ", s).replace("@", "")
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    return s


def _loads(candidate: str):
    """json.loads with two cheap repairs for common model slips: trailing commas, then typographic quotes."""
    try:
        return json.loads(candidate)
    except ValueError:
        pass
    fixed = _TRAILING_COMMA.sub(r"\1", candidate)
    for attempt in (fixed, fixed.translate(_SMART)):
        try:
            return json.loads(attempt)
        except ValueError:
            continue
    raise ValueError("not JSON")


def extract_json(text: str) -> dict:
    """First JSON object in the reply (tolerates code fences, reasoning blocks and chatter around it)."""
    s = _THINK.sub("", text or "")
    fenced = _FENCE.search(s)
    if fenced:
        s = fenced.group(1)
    start = s.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(s)):
            ch = s[i]
            if in_str:
                esc = (ch == "\\") and not esc
                if ch == '"' and not esc:
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        doc = _loads(s[start:i + 1])
                    except ValueError:
                        break
                    if isinstance(doc, dict):
                        return doc
                    break
        start = s.find("{", start + 1)
    raise ParseError("no JSON object in the reply")


# ------------------------------------------------------------------ stop-loss / stop-gain second opinion
ACTIONS = ("SELL", "HOLD", "TRIM")
CONFIDENCE = {"LOW": "LOW", "MEDIUM": "MEDIUM", "MED": "MEDIUM", "MODERATE": "MEDIUM", "HIGH": "HIGH"}


@dataclass(frozen=True)
class Advice:
    action: str  # SELL | HOLD | TRIM
    confidence: str  # LOW | MEDIUM | HIGH
    reason: str
    risk_note: str | None = None  # optional: what would change the view / event to watch
    time_horizon: str | None = None  # optional: days | weeks | to_the_end

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Advice":  # tolerant: rows stored before the optional fields existed have neither
        return cls(d["action"], d["confidence"], d["reason"], d.get("risk_note") or None, d.get("time_horizon") or None)


HORIZONS = {"days": "days", "day": "days", "short": "days", "weeks": "weeks", "week": "weeks", "to_the_end": "to_the_end",
            "to the end": "to_the_end", "end": "to_the_end", "until_end": "to_the_end", "competition_end": "to_the_end"}


def parse_advice(text: str) -> Advice:
    doc = extract_json(text)
    m = re.match(r"\s*(SELL|HOLD|TRIM)\b", str(doc.get("action", "")).upper())
    if not m:
        raise ParseError("action must be SELL, HOLD or TRIM")
    conf = CONFIDENCE.get(str(doc.get("confidence", "")).strip().upper())
    if not conf:
        raise ParseError("confidence must be LOW, MEDIUM or HIGH")
    reason = clean_text(doc.get("reason"), 220)
    if len(reason) < 5:
        raise ParseError("reason is missing")
    note = clean_text(doc.get("risk_note"), 140) or None  # optional fields: missing or junk is simply dropped, never an error
    horizon = HORIZONS.get(str(doc.get("time_horizon", "")).strip().lower().replace("-", "_"))
    return Advice(m.group(1), conf, reason, note, horizon)


# ------------------------------------------------------------------------------------------ smarter news
SENTIMENTS = {"bullish": "bullish", "positive": "bullish", "bearish": "bearish", "negative": "bearish",
              "neutral": "neutral", "mixed": "neutral"}
_ENGLISH = {"en", "eng", "english", "en-us", "en-gb"}


@dataclass(frozen=True)
class NewsRead:
    sentiment: str  # bullish | bearish | neutral
    impact_pct: float  # impact SCORE (magnitude, 0-25): how much the news could matter - NOT a price prediction
    summary: str
    language: str = "en"
    headline_en: str | None = None  # only set when the original was not English

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "NewsRead":
        return cls(d["sentiment"], float(d["impact_pct"]), d["summary"], d.get("language") or "en", d.get("headline_en"))


def _impact(v) -> float:
    if isinstance(v, bool):
        raise ParseError("impact_pct must be a number")
    if isinstance(v, str):
        m = re.search(r"-?\d+(?:\.\d+)?", v)
        if not m:
            raise ParseError("impact_pct must be a number")
        v = float(m.group())
    if not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ParseError("impact_pct must be a finite number")
    return round(min(abs(float(v)), MAX_IMPACT), 1)


def parse_news(text: str) -> NewsRead:
    doc = extract_json(text)
    sentiment = SENTIMENTS.get(str(doc.get("sentiment", "")).strip().lower())
    if not sentiment:
        raise ParseError("sentiment must be bullish, bearish or neutral")
    impact = _impact(doc.get("impact_pct"))
    summary = clean_text(doc.get("summary"), 450)
    if len(summary) < 10:
        raise ParseError("summary is missing")
    lang = clean_text(doc.get("language"), 20).lower() or "en"
    headline = clean_text(doc.get("headline_en"), 200)
    translated = lang not in _ENGLISH and len(headline) >= 5
    return NewsRead(sentiment, impact, summary, lang, headline if translated else None)


# ------------------------------------------------------------------------------------ global digest: spillover view
TONES = {"risk_on": "risk_on", "risk-on": "risk_on", "risk off": "risk_off", "risk_off": "risk_off", "risk-off": "risk_off",
         "risk on": "risk_on", "mixed": "mixed", "unclear": "unclear"}
DIRECTIONS = {"positive": "positive", "bullish": "positive", "up": "positive", "negative": "negative", "bearish": "negative",
              "down": "negative", "neutral": "neutral", "flat": "neutral", "unclear": "unclear", "unknown": "unclear"}
_NUM = re.compile(r"[+-]?\d+(?:[.,]\d+)?\s?(?:%|bps?|basis points|percent)", re.I)
_SENT = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class DigestRead:
    tone: str  # risk_on | risk_off | mixed | unclear
    summary: str
    us_direction: str  # positive | negative | neutral | unclear
    us_themes: str
    confidence: str
    watch: str

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "DigestRead":
        return cls(d["tone"], d["summary"], d["us_direction"], d.get("us_themes", ""), d["confidence"], d.get("watch", ""))


def _norm_num(tok: str) -> str:
    m = re.search(r"\d+(?:[.,]\d+)?", tok)
    return f"{float(m.group().replace(',', '.')):g}" if m else tok


def scrub_numbers(text: str, allowed: set[str]) -> str:
    """The AI interprets numbers, it is never a source of them: drop every sentence that quotes a percentage / bp figure which is
    not one of the numbers the bot supplied (`allowed`, as normalised strings such as '1.2')."""
    keep = [sent for sent in _SENT.split(text) if all(_norm_num(t) in allowed for t in _NUM.findall(sent))]
    return " ".join(keep).strip()


def make_digest_parser(allowed: set[str]):
    def parse_digest(text: str) -> DigestRead:
        doc = extract_json(text)
        tone = TONES.get(str(doc.get("tone", "")).strip().lower())
        direction = DIRECTIONS.get(str(doc.get("us_direction", "")).strip().lower())
        conf = CONFIDENCE.get(str(doc.get("confidence", "")).strip().upper())
        if not (tone and direction and conf):
            raise ParseError("tone, us_direction and confidence must use the documented values")
        field_limits = {"summary": 300, "us_themes": 180, "watch": 160}
        out = {k: scrub_numbers(clean_text(doc.get(k), lim), allowed) for k, lim in field_limits.items()}
        if len(out["summary"]) < 10:
            raise ParseError("summary is missing")
        return DigestRead(tone, out["summary"], direction, out["us_themes"], conf, out["watch"])
    return parse_digest
