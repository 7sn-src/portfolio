"""Display text for AI results (pure functions: no Discord import, unit-tested)."""
from __future__ import annotations

from ai.parsing import Advice, NewsRead

MARKER = {"bullish": "🟢 BULLISH", "bearish": "🔴 BEARISH", "neutral": "⚪ NEUTRAL"}
ACTION_ICON = {"SELL": "🔴", "HOLD": "🟡", "TRIM": "🟠"}
ADVICE_DISCLAIMER = "AI opinion only - not financial advice. Your own rules decide; the bot never trades."


def impact_text(pct: float) -> str:
    return f"Impact score: ~{pct:g}%"


def news_line(read: NewsRead) -> str:
    return f"{MARKER[read.sentiment]} · {impact_text(read.impact_pct)}"


def advice_text(advice: Advice) -> str:
    horizon = {"days": "next few days", "weeks": "weeks", "to_the_end": "until the competition ends"}.get(advice.time_horizon or "")
    extra = ""
    if advice.risk_note:
        extra += f"\n⚠️ {advice.risk_note}"
    if horizon:
        extra += f"\n🕒 Horizon: {horizon}"
    return (f"{ACTION_ICON[advice.action]} **{advice.action}** · confidence **{advice.confidence}**\n"
            f"{advice.reason}{extra}\n_{ADVICE_DISCLAIMER}_")


DIGEST_DISCLAIMER = "AI opinion on numbers the bot computed - advice, not a prediction. Proxy ETFs are not the local indices."
TONE_ICON = {"risk_on": "🟢 risk-on", "risk_off": "🔴 risk-off", "mixed": "🟡 mixed", "unclear": "⚪ unclear"}
DIRECTION_TEXT = {"positive": "supportive for the US open", "negative": "a headwind for the US open",
                  "neutral": "little effect on the US open", "unclear": "unclear effect on the US open"}


def digest_ai_text(read) -> str:
    out = f"{TONE_ICON[read.tone]} · US: {DIRECTION_TEXT[read.us_direction]} · confidence **{read.confidence}**\n{read.summary}"
    if read.us_themes:
        out += f"\n**Themes:** {read.us_themes}"
    if read.watch:
        out += f"\n**Watch at the open:** {read.watch}"
    return out + f"\n_{DIGEST_DISCLAIMER}_"
