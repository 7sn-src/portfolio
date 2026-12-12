"""AI service: the only thing the rest of the bot talks to. ADVICE ONLY, and never allowed to get in the way.

Safety properties (each covered by tests):
  * `advise_alert` / `enrich_article` NEVER raise (except task cancellation): any failure -> they return None / do nothing,
    and the caller sends the alert or news exactly as it would without AI.
  * One AI call can delay a message by at most AI_TIMEOUT_SECONDS (the whole provider chain shares that deadline); after 3
    failures in a row the AI pauses for 5 minutes (zero delay while it is down).
  * Calls happen only when an alert is about to be sent or an important article is about to be delivered - never on a
    timer - and results are cached per alert / article, so Discord retries never cost another request.
  * A persistent per-UTC-day request budget (survives restarts, all providers together) and a per-minute cap keep usage inside
    the free tiers; part of the daily budget is reserved for alerts so a busy news day cannot starve them.
  * Every call logs ONE line with its outcome: which provider answered and which fell through (and why), or why all failed.
    Messages are scrubbed of every API key.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import timezone
from typing import Callable

from ai.client import AIChain, AIError
from ai.importance import importance
from ai.parsing import Advice, NewsRead, ParseError, parse_advice, parse_news
from ai.parsing import make_digest_parser
from ai.prompts import PROMPT_VERSION, advice_prompt, digest_prompt, news_prompt
from config import AIConfig
from text import utcnow

log = logging.getLogger("ai")
BREAKER_FAILURES, BREAKER_SECONDS = 3, 300


class AIService:
    def __init__(self, cfg: AIConfig, db, client=None, *, clock=utcnow, mono: Callable[[], float] = time.monotonic):
        self.cfg, self.db, self.clock, self.mono = cfg, db, clock, mono
        if client is None:  # the provider chain from AI_PROVIDERS
            client = AIChain.from_config(cfg, clock=clock, mono=mono)
        elif not isinstance(client, AIChain):  # a single provider client (tests, scripts): a chain of one
            client = AIChain([client], total_timeout=cfg.timeout, cooldown_seconds=cfg.cooldown_seconds, mono=mono)
        self.client: AIChain = client
        self._recent: deque[float] = deque()
        self._gate = asyncio.Semaphore(3)  # at most 3 AI calls in flight (batches run concurrently; keeps the per-minute cap safe)
        self._fails, self._paused_until = 0, 0.0
        self.counts: dict[str, int] = {}
        self.context = None  # ai.context.AdviceContext (public market / competition context for advice); set by the bot, optional

    # ---------------------------------------------------------------- bookkeeping
    def _day(self) -> str:
        return self.clock().astimezone(timezone.utc).strftime("%Y-%m-%d")

    def _bump(self, name: str) -> None:
        self.counts[name] = self.counts.get(name, 0) + 1

    async def _count_attempt(self, kind: str) -> None:
        self._recent.append(self.mono())
        await asyncio.to_thread(self.db.ai_usage_add, self._day(), kind)

    async def skip_reason(self, kind: str) -> str | None:
        """Why an AI call must not be made right now (None = go ahead)."""
        c = self.cfg
        if not c.enabled or not {"advice": c.advice, "news": c.news, "digest": c.digest}[kind]:
            return "off"
        if self.mono() < self._paused_until:
            return "paused after repeated failures"
        if not self.client.available():
            return "all AI providers are cooling down"
        usage = await asyncio.to_thread(self.db.ai_usage, self._day())
        used = sum(usage.values())
        if used >= (c.daily_budget if kind == "advice" else c.daily_budget - c.advice_reserve):
            return "daily request budget used" if kind == "advice" else "daily budget (alerts keep a reserve) used"
        if kind == "digest" and usage.get("digest", 0) >= c.digest_daily_cap:
            return "daily digest cap used"
        now = self.mono()
        while self._recent and now - self._recent[0] >= 60:
            self._recent.popleft()
        if len(self._recent) >= c.per_minute:
            return "per-minute limit"
        return None

    # ------------------------------------------------------------------ core call
    async def _ask(self, kind: str, ref_id: int, system: str, user: str, parse, max_tokens: int):
        async with self._gate:
            return await self._ask_gated(kind, ref_id, system, user, parse, max_tokens)

    async def _ask_gated(self, kind: str, ref_id: int, system: str, user: str, parse, max_tokens: int):
        reason = await self.skip_reason(kind)
        if reason:
            self._bump(f"{kind}_skipped")
            log.debug("AI %s skipped: %s", kind, reason)
            return None
        try:  # the chain keeps its own deadline (cfg.timeout); wait_for is only the hard backstop
            out = await asyncio.wait_for(
                self.client.ask(system, user, parse=parse, max_tokens=max_tokens, total_timeout=self.cfg.timeout,
                                on_attempt=lambda: self._count_attempt(kind)),
                self.cfg.timeout + 1.0)
            result, comp = out.result, out.completion
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001  - AIError, ParseError, timeout, anything: the AI part is simply dropped
            if isinstance(e, asyncio.TimeoutError):
                msg = f"no answer within {self.cfg.timeout:g}s"
            elif isinstance(e, (AIError, ParseError)):
                msg = self.pool_scrub(str(e))
            else:
                log.exception("Unexpected AI failure (ignored)")
                msg = f"unexpected {type(e).__name__}"
            self._bump(f"{kind}_failed")
            if not (isinstance(e, AIError) and e.category == "no_key"):
                self._fails += 1
                if self._fails >= BREAKER_FAILURES:
                    self._paused_until = self.mono() + BREAKER_SECONDS
                    self._fails = 0
                    log.warning("AI paused for %ds after repeated failures (alerts and news are unaffected)", BREAKER_SECONDS)
            log.warning("AI %s unavailable (%s); sending without it", kind, msg)
            try:
                await asyncio.to_thread(self.db.ai_put, kind, ref_id, "failed", None, None, msg, self.clock())
            except Exception:  # noqa: BLE001
                log.exception("Could not record AI failure")
            return None
        self._fails = 0
        self._bump(f"{kind}_ok")
        log.info("AI %s ok: prompt=%s provider=%s model=%s in %.1fs%s%s", kind, PROMPT_VERSION, comp.provider or "?", comp.served_by or comp.model,
                 out.elapsed, f" (fell through: {self.pool_scrub('; '.join(out.tried))})" if out.tried else "",
                 " [needed the JSON retry]" if out.nudged else "")
        model = f"{comp.provider}:{comp.served_by or comp.model}" if comp.provider else (comp.served_by or comp.model)
        await asyncio.to_thread(self.db.ai_put, kind, ref_id, "ok", result.as_dict(), model, None, self.clock())
        return result

    def pool_scrub(self, text: str) -> str:
        return self.client.scrub(text)

    # ------------------------------------------------------- 1. stop-loss / stop-gain
    async def advise_alert(self, alert: dict) -> Advice | None:
        try:
            if not (self.cfg.enabled and self.cfg.advice) or alert.get("id") is None:
                return None
            cached = await asyncio.to_thread(self.db.ai_get, "advice", alert["id"])
            if cached:
                return Advice.from_dict(cached["payload"]) if cached["status"] == "ok" and cached["payload"] else None
            heads = [a["headline"] for a in await asyncio.to_thread(self.db.recent_articles, alert.get("ticker"), 3)]
            ctx = None
            if self.context is not None:
                try:
                    ctx = await self.context.build(alert)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001  - public context is a bonus, never a reason to drop the advice
                    log.exception("advice context failed (ignored)")
            system, user = advice_prompt(alert, heads, ctx)
            return await self._ask("advice", alert["id"], system, user, parse_advice, 700)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("AI advice failed (ignored)")
            return None

    # -------------------------------------------------------------------- 2. news
    async def enrich_article(self, row: dict) -> None:
        """Adds row['ai'] (a NewsRead dict) when the article is important enough and the AI answered."""
        try:
            if not (self.cfg.enabled and self.cfg.news) or row.get("id") is None:
                return
            cached = await asyncio.to_thread(self.db.ai_get, "news", row["id"])
            if cached:
                if cached["status"] == "ok" and cached["payload"]:
                    row["ai"] = NewsRead.from_dict(cached["payload"]).as_dict()
                return
            held = await asyncio.to_thread(self.db.portfolio_tickers)
            if importance(row, held) < self.cfg.news_min_importance:
                return
            names = await asyncio.to_thread(self.db.names_for, (row.get("tickers") or [])[:3])
            system, user = news_prompt(row, names)
            read = await self._ask("news", row["id"], system, user, parse_news, 900)
            if read:
                row["ai"] = read.as_dict()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("AI news enrichment failed (ignored)")

    # ------------------------------------------------------------------ 3. global digest (spillover view)
    async def digest_view(self, ref_id: int, facts: dict, allowed_numbers: set[str]):
        """DigestRead or None. `ref_id` only labels the failure record. Never raises (except cancellation); a failed or
        skipped AI call just means the digest is posted with its numbers and no AI section."""
        try:
            if not (self.cfg.enabled and self.cfg.digest):
                return None
            system, user = digest_prompt(facts)
            return await self._ask("digest", ref_id, system, user, make_digest_parser(allowed_numbers), 600)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("AI digest failed (ignored)")
            return None

    # --------------------------------------------------------------------- status
    async def status(self) -> dict:
        used = await asyncio.to_thread(self.db.ai_usage, self._day())
        paused = max(0, int(self._paused_until - self.mono()))
        return {"enabled": self.cfg.enabled, "advice": self.cfg.advice, "news": self.cfg.news,
                "providers": self.client.status(), "used_today": used, "budget": self.cfg.daily_budget,
                "news_budget": self.cfg.daily_budget - self.cfg.advice_reserve, "digest": self.cfg.digest,
                "digest_cap": self.cfg.digest_daily_cap, "prompt_version": PROMPT_VERSION, "paused_seconds": paused,
                "last_error": self.client.last_error, "counts": dict(self.counts)}

    async def status_lines(self) -> list[str]:
        s = await self.status()
        if not s["enabled"]:
            return ["AI assistant: OFF (no provider key such as GROQ_API_KEY / GEMINI_API_KEY / OPENROUTER_API_KEY, or AI_ENABLED=false)."]
        used = sum(s["used_today"].values())
        lines = [f"AI assistant: ON - advice {'on' if s['advice'] else 'off'}, news {'on' if s['news'] else 'off'}; "
                 f"provider chain: {' -> '.join(p['provider'] for p in s['providers'])}",
                 f"Requests today (UTC): {used}/{s['budget']} (news stops at {s['news_budget']}; alerts keep the rest) "
                 f"| advice {s['used_today'].get('advice', 0)}, news {s['used_today'].get('news', 0)}, "
                 f"digest {s['used_today'].get('digest', 0)}/{s['digest_cap']} | prompt {s['prompt_version']}"]
        for i, p in enumerate(s["providers"], 1):
            state = f"cooling {p['cooling_seconds']}s ({p['reason']})" if p["state"] == "cooling" else "ready"
            lines.append(f"{i}. {p['provider']}: {state} | keys: {p['keys']} configured, {p['keys_ready']} ready | models: {', '.join(p['models'])}"
                         + ("" if p["json_mode"] else " | JSON mode off"))
        lines.append(f"Since start: {s['counts'] or 'no AI calls yet'}")
        if s["paused_seconds"]:
            lines.append(f"Paused for another {s['paused_seconds']}s after repeated failures (alerts/news are unaffected).")
        if s["last_error"]:
            lines.append(f"Last error: {s['last_error']}")
        return lines
