"""AI provider chain: several hosted, OpenAI-compatible providers behind ONE interface (`AIChain.ask`).

What happens to ONE AI call:
  * The providers are tried in order (AI_PROVIDERS, default groq -> gemini -> openrouter). A provider without an API key is
    not part of the chain. Each provider gets at most AI_PROVIDER_TIMEOUT_SECONDS per HTTP attempt; the whole chain shares
    one deadline (AI_TIMEOUT_SECONDS), so a slow primary can never hold an alert or a news message for long.
  * Timeout / HTTP 429 / 5xx / empty or unparseable reply  ->  the next provider. A reply that cannot be parsed is retried
    ONCE on the same provider with a short "reply with only valid JSON" nudge before falling through.
  * JSON mode (`response_format: json_object`) and provider extras (e.g. `reasoning_effort`) are sent when configured; if a
    model refuses them (HTTP 400/422) the request is repeated without them and that model is remembered as "plain".
  * HTTP 429: the provider rests until its limit resets (Retry-After / reset header / retryDelay, else AI_COOLDOWN_SECONDS),
    so a limited provider is not hammered every cycle. Two timeouts / 5xx in a row rest it for 30 s.
  * Within one provider: key-level problems (401, 402/403 budget) switch to the next key; model-level problems switch to the
    next model in that provider's list. At most `max_attempts` HTTP calls per provider per call.
Nothing here retries in the background; the caller decides what a failure means (for this bot: "skip the AI part").
Secrets never leave this module: every message is scrubbed, labels say "key #2", never the key.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Sequence

from ai.keys import KeyPool
from ai.parsing import ParseError
from news.fetch import TransportError, parse_retry_after
from text import utcnow

log = logging.getLogger("ai")

Transport = Callable[[str, dict, bytes, float], "tuple[int, dict, bytes]"]
NUDGE = ("Your previous reply could not be parsed. Reply again with ONLY one valid JSON object: "
         "no markdown, no code fences, no commentary.")
FAIL_COOLDOWN, FAIL_STREAK = 30.0, 2  # a provider that times out / errors twice in a row rests this long (seconds)
MAX_COOLDOWN = 86400.0
_GRACE = 0.25  # the socket's own timeout fires first; asyncio.wait_for around the worker thread is only a backstop


class AIError(Exception):
    """category: no_key | auth | quota | rate_limited | timeout | connection | http_4xx | http_5xx | malformed |
    budget | paused | error"""

    def __init__(self, message: str, category: str = "error", status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.category, self.status, self.retry_after = category, status, retry_after
        self.tried: list[str] = []  # AIChain: one entry per provider, e.g. "groq: timeout"


@dataclass(frozen=True)
class Completion:
    text: str
    model: str  # the model that was requested (the router may report a different concrete one; see `served_by`)
    key_label: str  # "key #2" - never the key itself
    served_by: str = ""
    provider: str = ""


@dataclass
class Outcome:
    """What `AIChain.ask` returns: the parsed result (when a parser was given), who answered, who failed on the way."""
    result: object
    completion: Completion
    tried: list[str] = field(default_factory=list)  # providers that failed first, with the reason
    elapsed: float = 0.0
    nudged: bool = False  # the answer needed the "only valid JSON" retry


def urllib_post(url: str, headers: dict, body: bytes, timeout: float, max_bytes: int = 1_000_000) -> tuple[int, dict, bytes]:
    """One HTTP POST. Returns (status, lower-cased headers, body). Network problems raise TransportError."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise TransportError("too_large", "response exceeds size limit")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, raw
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(8000)
        except Exception:  # noqa: BLE001
            raw = b""
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, raw
    except TransportError:
        raise
    except TimeoutError as e:
        raise TransportError("timeout", "socket timeout") from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):
            raise TransportError("timeout", "connect timeout") from e
        raise TransportError("connection", type(e.reason).__name__) from e
    except (OSError, ValueError) as e:
        raise TransportError("connection", type(e).__name__) from e


def urllib_get(url: str, headers: dict, timeout: float) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read(200_000)
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, b""
    except TimeoutError as e:
        raise TransportError("timeout", "socket timeout") from e
    except urllib.error.URLError as e:
        raise TransportError("timeout" if isinstance(e.reason, TimeoutError) else "connection", type(e.reason).__name__) from e
    except (OSError, ValueError) as e:
        raise TransportError("connection", type(e).__name__) from e


def _json(body: bytes):
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None


def _error_parts(doc) -> tuple[str, dict]:
    if isinstance(doc, list) and doc:  # Gemini's OpenAI endpoint sometimes wraps an error in a one-element array
        doc = doc[0]
    err = doc.get("error") if isinstance(doc, dict) else None
    if not isinstance(err, dict):
        return "", {}
    meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
    return str(err.get("message") or "")[:300], meta


def _retry_delay(doc) -> float | None:
    """Gemini puts 'retryDelay': '34s' inside error.details."""
    if isinstance(doc, list) and doc:
        doc = doc[0]
    err = doc.get("error") if isinstance(doc, dict) else None
    for d in (err.get("details") if isinstance(err, dict) and isinstance(err.get("details"), list) else []):
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)s\s*", str(d.get("retryDelay", ""))) if isinstance(d, dict) else None
        if m:
            return float(m.group(1))
    return None


def _reset_wait(hdrs: dict, message: str, now: datetime, doc=None, default: float = 60.0) -> float:
    """Seconds until a 429 clears, from the response itself. Daily limits wait for midnight UTC."""
    reset = (hdrs.get("x-ratelimit-reset") or "").strip()
    if reset.isdigit():  # OpenRouter sends epoch milliseconds
        v = int(reset)
        return max(1.0, (v / 1000 if v > 10 ** 11 else v) - now.timestamp())
    ra = parse_retry_after(hdrs.get("retry-after"))
    if ra is not None:
        return max(1.0, ra)
    rd = _retry_delay(doc)
    if rd is not None:
        return max(1.0, rd)
    if re.search(r"per[- ]?day|daily", message, re.I):
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return max(1.0, (midnight - now).total_seconds())
    return default


def _content(doc) -> tuple[str, str]:
    """(text, concrete model name) from a chat-completions document; ('', '') when there is no usable text."""
    if not isinstance(doc, dict):
        return "", ""
    choices = doc.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return "", ""
    msg = choices[0].get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):  # some providers return content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    text = content.strip() if isinstance(content, str) else ""
    if not text and isinstance(msg, dict) and isinstance(msg.get("reasoning"), str):
        text = msg["reasoning"].strip()  # reasoning models can leave `content` empty; the parser looks for the JSON in it
    return text, str(doc.get("model") or "")[:80]


class OpenAICompatClient:
    """ONE provider (any OpenAI chat-completions endpoint): its keys, its models, its error handling."""

    def __init__(self, keys: KeyPool, *, models: Sequence[str], base_url: str, timeout: float = 7.0, max_attempts: int = 3,
                 transport: Transport | None = None, clock: Callable[[], datetime] = utcnow, name: str = "provider",
                 json_mode: bool = True, extra_body: dict | None = None, cooldown_seconds: float = 60.0):
        self.keys, self.models, self.base = keys, tuple(models), base_url.rstrip("/")
        self.name, self.json_mode, self.extra_body = name, json_mode, dict(extra_body or {})
        self.timeout, self.max_attempts, self.cooldown_seconds = timeout, max(1, max_attempts), cooldown_seconds
        self.transport, self.clock = transport or urllib_post, clock
        self.last_error: str | None = None
        self.last_error_at: datetime | None = None
        self.last_ok_at: datetime | None = None
        self._plain: set[str] = set()  # models that refused response_format / extras: asked without them from now on

    def _fail(self, err: AIError) -> AIError:
        self.last_error, self.last_error_at = f"[{err.category}{f' HTTP {err.status}' if err.status else ''}] {err}"[:300], self.clock()
        return err

    def _headers(self, key: str) -> dict:
        h = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json",
             "User-Agent": "TradeQuest/1.0"}
        if self.name == "openrouter":
            h["X-Title"] = "TradeQuest"
        return h

    async def complete(self, system: str, user: str, *, max_tokens: int = 350,
                       on_attempt: Callable[[], Awaitable[None]] | None = None,
                       extra_messages: Sequence[dict] | None = None, remaining: Callable[[], float] | None = None) -> Completion:
        url = f"{self.base}/chat/completions"
        last: AIError | None = None
        model_i = 0
        for _ in range(self.max_attempts):
            pick = self.keys.pick()
            if pick is None:
                raise self._fail(last or AIError(f"no usable {self.name} key (all keys are cooling down)", "no_key"))
            idx, key = pick
            label, model = self.keys.label(idx), self.models[min(model_i, len(self.models) - 1)]
            limit = self.timeout
            if remaining is not None:  # the chain's shared deadline
                limit = min(limit, remaining())
                if limit < 0.4:
                    raise self._fail(last or AIError(f"{self.name}: no time left", "timeout"))
            payload: dict = {"model": model, "temperature": 0.2, "max_tokens": max_tokens,
                             "messages": [{"role": "system", "content": system}, {"role": "user", "content": user},
                                          *(extra_messages or ())]}
            optional = model not in self._plain and (self.json_mode or bool(self.extra_body))
            if optional:
                if self.json_mode:
                    payload["response_format"] = {"type": "json_object"}
                payload.update(self.extra_body)
            body = json.dumps(payload).encode()
            if on_attempt:
                await on_attempt()  # counted BEFORE sending: a failed call may still use up free-tier quota
            try:
                status, hdrs, raw = await asyncio.wait_for(
                    asyncio.to_thread(self.transport, url, self._headers(key), body, limit), limit + _GRACE)
            except asyncio.TimeoutError:
                last, model_i = AIError(f"{self.name}: no answer within {limit:g}s", "timeout"), model_i + 1
                if model_i >= len(self.models):
                    break
                continue
            except TransportError as e:
                last = AIError(f"{self.name}: {e.kind}", "timeout" if e.kind == "timeout" else "connection")
                model_i += 1
                if model_i >= len(self.models):
                    break
                continue
            doc = _json(raw)
            message, meta = _error_parts(doc)
            code = status
            if status == 200 and message:  # providers can report a failure inside a 200 reply
                err = doc["error"] if isinstance(doc, dict) else {}
                code = int(err["code"]) if str(err.get("code", "")).isdigit() else 502
            now = self.clock()
            key_problem = False
            if code == 200:
                text, served = _content(doc)
                if text:
                    self.keys.clear(idx)
                    self.last_ok_at = now
                    return Completion(text, model, label, served, self.name)
                last, model_i = AIError(f"{self.name}: empty reply from {model}", "malformed"), model_i + 1
            elif code == 401:
                key_problem = True
                self.keys.cool(idx, 3600, "rejected (HTTP 401)")
                last = AIError(f"{self.name} {label} was rejected (HTTP 401): check its API key", "auth", 401)
            elif code == 402 or (code == 403 and meta.get("limit_source")):
                key_problem = True
                resets = meta.get("resets_at")
                try:
                    until = datetime.fromisoformat(str(resets).replace("Z", "+00:00")) if resets else None
                except ValueError:
                    until = None
                if until is None or until <= now:
                    until = now + timedelta(hours=1)
                last = AIError(f"{self.name} {label}: out of credit or over its budget for {model} (HTTP {code})", "quota", code)
                if model_i < len(self.models) - 1:
                    model_i += 1  # a paid model needs credit; the next model in the list (e.g. a free one) may not
                else:  # nothing cheaper left to fall back to: park this key until its limit resets
                    self.keys.cool_until(idx, min(until, now + timedelta(days=1)), f"credit/budget limit (HTTP {code})")
            elif code == 429:
                wait = min(_reset_wait(hdrs, message, now, doc, self.cooldown_seconds), MAX_COOLDOWN)
                key_problem = True
                self.keys.cool(idx, wait, "rate limited (HTTP 429)")
                last = AIError(f"{self.name} {label}: rate limited (HTTP 429); retry in {int(wait)}s", "rate_limited", 429, wait)
                model_i += 1
            elif code in (400, 404, 422):
                if code != 404 and optional and model not in self._plain:
                    self._plain.add(model)  # maybe it only dislikes response_format / the extras: ask again without them
                    last = AIError(f"{self.name}: {model} refused the optional request fields (HTTP {code}); retrying without them", "http_4xx", code)
                    log.info("AI %s: %s", self.name, self.keys.scrub(str(last)))
                    continue
                last, model_i = AIError(f"{self.name}: model {model} unavailable or request refused (HTTP {code})", "http_4xx", code), model_i + 1
            elif code >= 500 or code == 408:
                last, model_i = AIError(f"{self.name}: provider error (HTTP {code})", "http_5xx", code), model_i + 1
            else:
                last, model_i = AIError(f"{self.name}: unexpected HTTP {code}", "error", code), model_i + 1
            log.debug("AI attempt failed: %s", self.keys.scrub(str(last)))
            if model_i >= len(self.models) and (not key_problem or not self.keys.has_available()):
                break  # every model of this provider was tried: let the chain move on instead of repeating the last one
        raise self._fail(last or AIError(f"{self.name}: no attempt was made", "error"))

    def scrub(self, text: str) -> str:
        return self.keys.scrub(text)


class OpenRouterClient(OpenAICompatClient):
    """The original single-provider client (kept for compatibility): OpenRouter, no JSON mode unless asked for."""

    def __init__(self, keys: KeyPool, *, models: Sequence[str], base_url: str = "https://openrouter.ai/api/v1",
                 timeout: float = 15.0, max_attempts: int = 3, transport: Transport | None = None,
                 clock: Callable[[], datetime] = utcnow, **kw):
        kw.setdefault("name", "openrouter")
        kw.setdefault("json_mode", False)
        super().__init__(keys, models=tuple(models) or ("openrouter/free",), base_url=base_url, timeout=timeout,
                         max_attempts=max_attempts, transport=transport, clock=clock, **kw)


class AIChain:
    """Providers tried in order behind one interface. See the module docstring for the rules."""

    def __init__(self, clients: Sequence[OpenAICompatClient], *, total_timeout: float = 20.0, cooldown_seconds: float = 60.0,
                 mono: Callable[[], float] = time.monotonic, nudge: bool = True):
        self.clients = tuple(clients)
        self.total_timeout, self.cooldown_seconds, self.mono, self.nudge = total_timeout, cooldown_seconds, mono, nudge
        self._until: dict[str, float] = {}
        self._why: dict[str, str] = {}
        self._streak: dict[str, int] = {}
        self.last_error: str | None = None
        self.last_ok_provider: str | None = None

    @classmethod
    def from_config(cls, ai_cfg, *, clock: Callable[[], datetime] = utcnow, mono: Callable[[], float] = time.monotonic) -> "AIChain":
        clients = [OpenAICompatClient(KeyPool(p.api_keys, clock=clock), models=p.models, base_url=p.base_url,
                                      timeout=ai_cfg.provider_timeout, max_attempts=ai_cfg.max_attempts, clock=clock,
                                      name=p.name, json_mode=p.json_mode, extra_body=p.extra_body,
                                      cooldown_seconds=ai_cfg.cooldown_seconds) for p in ai_cfg.provider_list()]
        return cls(clients, total_timeout=ai_cfg.timeout, cooldown_seconds=ai_cfg.cooldown_seconds, mono=mono)

    # ------------------------------------------------------------------ health
    def _rest(self, cl: OpenAICompatClient) -> tuple[float, str]:
        """(seconds the provider still rests, why); (0, '') when it can be used."""
        left = self._until.get(cl.name, 0.0) - self.mono()
        if left > 0:
            return left, self._why.get(cl.name, "cooling down")
        self._until.pop(cl.name, None)
        self._why.pop(cl.name, None)
        if not cl.keys.has_available():
            return 1.0, "all its API keys are cooling down"
        return 0.0, ""

    def available(self) -> bool:
        return any(not self._rest(c)[0] for c in self.clients)

    def _cool(self, name: str, seconds: float, why: str) -> None:
        self._until[name] = self.mono() + min(max(1.0, seconds), MAX_COOLDOWN)
        self._why[name] = why

    def _failed(self, cl: OpenAICompatClient, e: AIError) -> None:
        name = cl.name
        if e.category == "rate_limited":
            self._cool(name, e.retry_after or self.cooldown_seconds, "rate limited (HTTP 429)")
            self._streak[name] = 0
        elif e.category in ("timeout", "connection", "http_5xx"):
            self._streak[name] = self._streak.get(name, 0) + 1
            if self._streak[name] >= FAIL_STREAK and len(self.clients) > 1:  # a lone provider keeps being tried (like KeyPool keep_one)
                self._cool(name, FAIL_COOLDOWN, f"{e.category} twice in a row")
                self._streak[name] = 0

    def scrub(self, text: str) -> str:
        for c in self.clients:
            text = c.scrub(text)
        return text

    def status(self) -> list[dict]:
        out = []
        for c in self.clients:
            left, why = self._rest(c)
            ks = c.keys.status()
            out.append({"provider": c.name, "models": list(c.models), "keys": len(ks), "keys_ready": sum(k["state"] == "ready" for k in ks),
                        "state": "cooling" if left else "ready", "cooling_seconds": int(left), "reason": why,
                        "last_error": c.last_error, "json_mode": c.json_mode})
        return out

    @staticmethod
    def _why_text(e: AIError) -> str:
        return f"{e.category}{f' HTTP {e.status}' if e.status else ''}"

    # -------------------------------------------------------------------- calls
    async def ask(self, system: str, user: str, *, parse: Callable[[str], object] | None = None, max_tokens: int = 350,
                  on_attempt: Callable[[], Awaitable[None]] | None = None, total_timeout: float | None = None) -> Outcome:
        """Try every provider in order; return the first usable answer. Raises AIError (with `.tried`) when none works."""
        t0 = self.mono()
        deadline = t0 + (self.total_timeout if total_timeout is None else total_timeout)
        left = lambda: deadline - self.mono()  # noqa: E731
        tried: list[str] = []
        attempted, last_cat = 0, "error"
        for cl in self.clients:
            rest, why = self._rest(cl)
            if rest:
                tried.append(f"{cl.name}: skipped, {why} ({int(rest)}s)")
                continue
            if left() < 0.5:
                tried.append(f"{cl.name}: skipped, out of time")
                continue
            attempted += 1
            try:
                comp = await cl.complete(system, user, max_tokens=max_tokens, on_attempt=on_attempt, remaining=left)
            except AIError as e:
                last_cat = e.category
                self._failed(cl, e)
                tried.append(f"{cl.name}: {self._why_text(e)}")
                continue
            self._streak[cl.name] = 0
            if parse is None:
                return self._ok(cl, comp, comp, tried, t0, False)
            try:
                return self._ok(cl, comp, parse(comp.text), tried, t0, False)
            except ParseError as pe:
                first = str(pe)
            if self.nudge and left() >= 1.0:  # one short retry: "reply with only valid JSON"
                try:
                    msgs = [{"role": "assistant", "content": comp.text[:600]}, {"role": "user", "content": NUDGE}]
                    comp2 = await cl.complete(system, user, max_tokens=max_tokens, on_attempt=on_attempt,
                                              extra_messages=msgs, remaining=left)
                    return self._ok(cl, comp2, parse(comp2.text), tried, t0, True)
                except AIError as e:
                    self._failed(cl, e)
                    tried.append(f"{cl.name}: unparseable reply, nudge failed ({self._why_text(e)})")
                    last_cat = "malformed"
                    continue
                except ParseError as pe2:
                    first = str(pe2)
            tried.append(f"{cl.name}: unparseable reply ({first})")
            last_cat = "malformed"
        err = AIError("; ".join(tried) if tried else "no AI provider is configured",
                      last_cat if attempted else "no_key")
        err.tried = tried
        self.last_error = self.scrub(str(err))[:300]
        raise err

    def _ok(self, cl: OpenAICompatClient, comp: Completion, result, tried: list[str], t0: float, nudged: bool) -> Outcome:
        self.last_ok_provider = cl.name
        return Outcome(result, comp, tried, self.mono() - t0, nudged)

    async def complete(self, system: str, user: str, *, max_tokens: int = 350,
                       on_attempt: Callable[[], Awaitable[None]] | None = None) -> Completion:
        """Plain text from the first provider that answers (no parsing)."""
        return (await self.ask(system, user, max_tokens=max_tokens, on_attempt=on_attempt)).completion


async def probe(client: OpenAICompatClient, timeout: float = 8.0, get: Callable = urllib_get) -> dict:
    """Reachability of one provider from THIS machine: GET <base>/models (no tokens used). Never raises, never returns a key."""
    t0 = time.monotonic()
    pick = client.keys.pick()
    headers = {"Authorization": f"Bearer {pick[1]}", "Accept": "application/json", "User-Agent": "TradeQuest/1.0"} if pick else {}
    try:
        status, _h, _b = await asyncio.wait_for(asyncio.to_thread(get, f"{client.base}/models", headers, timeout), timeout + 1)
        verdict = {200: "reachable, key accepted", 401: "reachable, but the key was REJECTED", 403: "reachable, but access was refused (key/region?)",
                   429: "reachable (rate limited right now)"}.get(status, f"reachable (HTTP {status})")
        return {"provider": client.name, "ok": status in (200, 429), "status": status, "ms": int((time.monotonic() - t0) * 1000), "detail": verdict}
    except TransportError as e:
        why = "DNS/connection failed: outbound access to this host looks BLOCKED" if e.kind == "connection" else "timed out"
        return {"provider": client.name, "ok": False, "status": None, "ms": int((time.monotonic() - t0) * 1000), "detail": why}
    except asyncio.TimeoutError:
        return {"provider": client.name, "ok": False, "status": None, "ms": int((time.monotonic() - t0) * 1000), "detail": "timed out"}
