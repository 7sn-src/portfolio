"""AI provider-chain tests. Every HTTP exchange is a mock (a scripted transport); nothing here proves a provider's live
behaviour - run `python bot.py --check-ai` on the server for that."""
import asyncio
import contextlib
import io
import json
import logging
import time
import unittest
from datetime import datetime, timedelta, timezone

from ai.client import AIChain, AIError, NUDGE, OpenAICompatClient, probe
from ai.keys import KeyPool
from ai.parsing import ParseError, extract_json, parse_advice
from ai.service import AIService
from config import AIConfig, AIProviderConfig, Config
from delivery import deliver_batch
from news.fetch import TransportError
from tests.helpers import NOW, tmpdb
from tests.test_core import GOOD

T = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
ADV = '{"action":"HOLD","confidence":"medium","reason":"Dip looks like market noise; no company-specific bad news."}'
NEWS = ('{"language":"en","headline_en":"","summary":"Micron beat estimates and raised guidance for next quarter.",'
        '"sentiment":"bullish","impact_pct":3.2}')
KEY_A, KEY_B, KEY_C = "SECRETKEY-AAAA-1111", "SECRETKEY-BBBB-2222", "SECRETKEY-CCCC-3333"


def reply(text):
    return 200, {}, json.dumps({"model": "m", "choices": [{"message": {"content": text}}]}).encode()


def err(code, headers=None, message="x"):
    return code, {k.lower(): v for k, v in (headers or {}).items()}, json.dumps({"error": {"code": code, "message": message}}).encode()


class Script:
    """Fake transport for ONE provider: scripted replies in order; records every request body."""

    def __init__(self, *replies, default=None):
        self.replies, self.bodies, self.default = list(replies), [], default if default is not None else reply(ADV)

    def __call__(self, url, headers, body, timeout):
        self.bodies.append(json.loads(body))
        r = self.replies.pop(0) if self.replies else self.default
        if isinstance(r, Exception):
            raise r
        return r


class Mono:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def provider(name, tr, key, clock=lambda: T, **kw):
    return OpenAICompatClient(KeyPool([key], clock=clock), models=kw.pop("models", ("m1",)), base_url=f"https://{name}.test/v1",
                              transport=tr, clock=clock, name=name, timeout=kw.pop("timeout", 5.0), **kw)


def chain(*clients, mono=None, **kw):
    return AIChain(clients, mono=mono or Mono(), **kw)


class Fallback(unittest.IsolatedAsyncioTestCase):
    async def test_primary_times_out_then_fallback_answers(self):
        a, b = Script(TransportError("timeout")), Script(reply(ADV))
        out = await chain(provider("groq", a, KEY_A), provider("gemini", b, KEY_B)).ask("s", "u", parse=parse_advice)
        self.assertEqual((out.result.action, out.completion.provider), ("HOLD", "gemini"))
        self.assertEqual(out.tried, ["groq: timeout"])
        self.assertEqual((len(a.bodies), len(b.bodies)), (1, 1))

    async def test_rate_limit_and_server_errors_fall_through(self):
        for first, label in ((err(429, {"Retry-After": "30"}), "groq: rate_limited HTTP 429"), (err(503), "groq: http_5xx HTTP 503"),
                             ((200, {}, b'{"choices": []}'), "groq: malformed")):
            out = await chain(provider("groq", Script(first), KEY_A), provider("gemini", Script(reply(ADV)), KEY_B)).ask("s", "u", parse=parse_advice)
            self.assertEqual((out.completion.provider, out.tried), ("gemini", [label]))

    async def test_chain_order_is_the_configured_order(self):
        a, b, c = Script(), Script(), Script()
        out = await chain(provider("p1", a, KEY_A), provider("p2", b, KEY_B), provider("p3", c, KEY_C)).ask("s", "u", parse=parse_advice)
        self.assertEqual((out.completion.provider, len(b.bodies), len(c.bodies)), ("p1", 0, 0))  # the primary answers; the rest are not touched

    async def test_all_providers_failing_raises_with_every_reason(self):
        ch = chain(provider("groq", Script(err(500)), KEY_A), provider("gemini", Script(TransportError("connection")), KEY_B),
                   provider("openrouter", Script(err(429)), KEY_C))
        with self.assertRaises(AIError) as cm:
            await ch.ask("s", "u", parse=parse_advice)
        self.assertEqual(cm.exception.tried, ["groq: http_5xx HTTP 500", "gemini: connection", "openrouter: rate_limited HTTP 429"])
        for k in (KEY_A, KEY_B, KEY_C):
            self.assertNotIn(k, str(cm.exception))

    async def test_provider_without_a_key_is_not_in_the_chain(self):
        cfg = Config.load({**GOOD, "GROQ_API_KEY": "gsk_abcdefghijklmnop", "AI_PROVIDERS": "groq,gemini,openrouter"}, use_dotenv=False).ai
        self.assertEqual([p.name for p in cfg.provider_list()], ["groq"])


class JsonHandling(unittest.IsolatedAsyncioTestCase):
    async def test_fenced_trailing_comma_and_chatter_are_repaired_without_a_second_call(self):
        for text in ("Sure!\n```json\n" + ADV[:-1] + ",}\n```\nHope that helps", "<think>hmm {x}</think>" + ADV, "Here: " + ADV + " (end)"):
            a = Script(reply(text))
            out = await chain(provider("groq", a, KEY_A)).ask("s", "u", parse=parse_advice)
            self.assertEqual((out.result.action, len(a.bodies), out.nudged), ("HOLD", 1, False))
        self.assertEqual(extract_json('{“action”: “SELL”}'), {"action": "SELL"})  # typographic quotes
        with self.assertRaises(ParseError):
            extract_json("no object here")

    async def test_unparseable_reply_gets_one_json_nudge_on_the_same_provider(self):
        a, b = Script(reply("I would hold, honestly."), reply(ADV)), Script()
        out = await chain(provider("groq", a, KEY_A), provider("gemini", b, KEY_B)).ask("s", "u", parse=parse_advice)
        self.assertEqual((out.completion.provider, out.nudged, len(a.bodies), len(b.bodies)), ("groq", True, 2, 0))
        retry = a.bodies[1]["messages"]
        self.assertEqual((retry[-1]["role"], retry[-1]["content"], retry[-2]["role"]), ("user", NUDGE, "assistant"))
        self.assertIn("JSON", NUDGE)

    async def test_still_unparseable_after_the_nudge_falls_through_to_the_next_provider(self):
        a, b = Script(reply("nope"), reply("still nope")), Script(reply(ADV))
        out = await chain(provider("groq", a, KEY_A), provider("gemini", b, KEY_B)).ask("s", "u", parse=parse_advice)
        self.assertEqual((out.completion.provider, len(a.bodies), len(b.bodies)), ("gemini", 2, 1))  # nudged ONCE, not forever
        self.assertTrue(out.tried[0].startswith("groq: unparseable reply"))

    async def test_json_mode_is_requested_and_dropped_when_a_model_refuses_it(self):
        a = Script(err(400, message="response_format unsupported"), reply(ADV), reply(ADV))
        cl = provider("groq", a, KEY_A, json_mode=True, extra_body={"reasoning_effort": "low"})
        ch = chain(cl)
        await ch.ask("s", "u", parse=parse_advice)
        first, second = a.bodies
        self.assertEqual(first["response_format"], {"type": "json_object"})
        self.assertEqual(first["reasoning_effort"], "low")
        self.assertNotIn("response_format", second)
        self.assertNotIn("reasoning_effort", second)
        await ch.ask("s", "u", parse=parse_advice)
        self.assertNotIn("response_format", a.bodies[2])  # remembered: not asked again for that model


class RateLimitCooldown(unittest.IsolatedAsyncioTestCase):
    async def test_429_parks_the_provider_until_the_limit_resets(self):
        mono = Mono()
        wall = lambda: T + timedelta(seconds=mono.t)  # the key pool's own cooldown must see time pass as well
        a, b = Script(err(429, {"Retry-After": "120"})), Script()
        ch = chain(provider("groq", a, KEY_A, clock=wall), provider("gemini", b, KEY_B, clock=wall), mono=mono)
        out1 = await ch.ask("s", "u", parse=parse_advice)
        self.assertEqual(out1.completion.provider, "gemini")
        out2 = await ch.ask("s", "u", parse=parse_advice)  # groq is resting: no request is even sent to it
        self.assertEqual((out2.completion.provider, len(a.bodies)), ("gemini", 1))
        self.assertTrue(out2.tried[0].startswith("groq: skipped, rate limited"))
        st = {s["provider"]: s for s in ch.status()}
        self.assertEqual((st["groq"]["state"], st["gemini"]["state"]), ("cooling", "ready"))
        mono.t += 121
        out3 = await ch.ask("s", "u", parse=parse_advice)  # limit reset: the primary is used again
        self.assertEqual((out3.completion.provider, len(a.bodies)), ("groq", 2))

    async def test_429_without_a_hint_uses_the_default_cooldown(self):
        mono = Mono()
        a = Script(err(429))
        ch = chain(provider("groq", a, KEY_A), provider("gemini", Script(), KEY_B), mono=mono, cooldown_seconds=45)
        await ch.ask("s", "u", parse=parse_advice)
        self.assertEqual(ch.status()[0]["cooling_seconds"], 60)  # client default (AI_COOLDOWN_SECONDS is wired through from_config)
        cfg = AIConfig(enabled=True, providers=(AIProviderConfig("groq", "https://x.test/v1", ("m",), (KEY_A,)),), cooldown_seconds=45)
        self.assertEqual(AIChain.from_config(cfg).clients[0].cooldown_seconds, 45)

    async def test_all_providers_cooling_makes_no_request_and_is_not_a_failure(self):
        mono = Mono()
        a, b = Script(err(429, {"Retry-After": "300"})), Script(err(429, {"Retry-After": "300"}))
        ch = chain(provider("groq", a, KEY_A), provider("gemini", b, KEY_B), mono=mono)
        with self.assertRaises(AIError):
            await ch.ask("s", "u", parse=parse_advice)
        self.assertFalse(ch.available())
        with self.assertRaises(AIError) as cm:
            await ch.ask("s", "u", parse=parse_advice)
        self.assertEqual((cm.exception.category, len(a.bodies), len(b.bodies)), ("no_key", 1, 1))

    async def test_provider_that_keeps_timing_out_rests_briefly_when_there_is_a_fallback(self):
        mono = Mono()
        a = Script(TransportError("timeout"), TransportError("timeout"))
        ch = chain(provider("groq", a, KEY_A), provider("gemini", Script(), KEY_B), mono=mono)
        for _ in range(3):
            await ch.ask("s", "u", parse=parse_advice)
        self.assertEqual(len(a.bodies), 2)  # the third call skipped the sick primary instead of waiting another timeout


class Bounded(unittest.IsolatedAsyncioTestCase):
    async def test_slow_primary_cannot_hold_the_call_longer_than_its_own_timeout(self):
        def slow(url, headers, body, timeout):
            time.sleep(1.2)
            return reply(ADV)

        ch = AIChain([provider("groq", slow, KEY_A, timeout=0.3), provider("gemini", Script(), KEY_B)], total_timeout=5.0)
        t0 = time.monotonic()
        out = await ch.ask("s", "u", parse=parse_advice)
        self.assertEqual(out.completion.provider, "gemini")
        self.assertLess(time.monotonic() - t0, 1.0)

    async def test_whole_chain_shares_one_deadline(self):
        def slow(url, headers, body, timeout):
            time.sleep(1.0)
            return reply(ADV)

        ch = AIChain([provider(n, slow, k, timeout=5.0) for n, k in (("a", KEY_A), ("b", KEY_B), ("c", KEY_C))], total_timeout=0.6)
        t0 = time.monotonic()
        with self.assertRaises(AIError):
            await ch.ask("s", "u", parse=parse_advice)
        self.assertLess(time.monotonic() - t0, 1.5)  # not 3 x 5 s


class DeliveryNeverWaits(unittest.IsolatedAsyncioTestCase):
    def svc(self, *clients, **cfgkw):
        cfg = AIConfig(enabled=True, api_keys=("KEYAAAAAAAA",), timeout=3.0, **cfgkw)
        return AIService(cfg, tmpdb()[0], AIChain(clients, total_timeout=3.0, mono=Mono()), clock=lambda: T, mono=Mono())

    async def test_every_provider_down_still_delivers_the_article_without_ai(self):
        db, _ = tmpdb()
        db.add_article(url="https://x.test/1", headline="Micron earnings beat", summary="s", publisher="P", published_at=NOW,
                       tickers=["MU"], category="Earnings", content_hash="h1", now=NOW)
        s = self.svc(provider("groq", Script(default=err(500)), KEY_A), provider("gemini", Script(default=TransportError("connection")), KEY_B),
                     provider("openrouter", Script(default=err(429)), KEY_C))
        s.db = db
        sent = []

        async def send(row):
            sent.append(row)
            return "m1"

        with self.assertLogs("ai", "WARNING") as logs:
            res = await deliver_batch(db, send, delay=0, now=NOW, enrich=s.enrich_article)
        self.assertEqual((res["sent"], len(sent), "ai" in sent[0]), (1, 1, False))
        line = [m for m in logs.output if "unavailable" in m][0]
        for reason in ("groq: http_5xx HTTP 500", "gemini: connection", "openrouter: rate_limited HTTP 429"):
            self.assertIn(reason, line)  # which providers failed and why, on one line

    async def test_alert_advice_returns_none_when_everything_fails(self):
        s = self.svc(provider("groq", Script(default=reply("no json at all")), KEY_A))
        self.assertIsNone(await s.advise_alert({"id": 1, "ticker": "MU"}))

    async def test_one_line_per_call_names_the_provider_that_answered(self):
        s = self.svc(provider("groq", Script(TransportError("timeout")), KEY_A), provider("gemini", Script(), KEY_B))
        with self.assertLogs("ai", "INFO") as logs:
            self.assertEqual((await s.advise_alert({"id": 5, "ticker": "MU"})).action, "HOLD")
        ok = [m for m in logs.output if "AI advice ok" in m]
        self.assertEqual(len(ok), 1)
        self.assertIn("provider=gemini", ok[0])
        self.assertIn("groq: timeout", ok[0])


class NoSecrets(unittest.IsolatedAsyncioTestCase):
    async def test_no_key_appears_in_logs_errors_status_or_repr(self):
        a = Script(err(401), err(500), TransportError("connection"))
        ch = chain(provider("groq", a, KEY_A), provider("gemini", Script(err(429, {"Retry-After": "9"}), reply("junk"), reply("junk")), KEY_B),
                   provider("openrouter", Script(), KEY_C))
        cfg = AIConfig(enabled=True, api_keys=(KEY_A,), timeout=5.0)
        s = AIService(cfg, tmpdb()[0], ch, clock=lambda: T, mono=Mono())
        with self.assertLogs(level=logging.DEBUG) as logs:
            await s.advise_alert({"id": 1, "ticker": "MU"})
            await s.advise_alert({"id": 2, "ticker": "MU"})
            text = "\n".join(logs.output) + "\n".join(await s.status_lines()) + repr(ch.status()) + repr(ch) + repr(ch.clients[0].keys)
        for k in (KEY_A, KEY_B, KEY_C):
            self.assertNotIn(k, text)
        self.assertEqual(ch.scrub(f"x {KEY_B} y"), "x *** y")

    def test_config_repr_and_secrets(self):
        env = {**GOOD, "GROQ_API_KEY": KEY_A, "GEMINI_API_KEY": KEY_B, "OPENROUTER_API_KEY": KEY_C}
        c = Config.load(env, use_dotenv=False)
        for k in (KEY_A, KEY_B, KEY_C):
            self.assertNotIn(k, repr(c) + repr(c.ai))
            self.assertIn(k, c.secrets())  # for the log redactor
        self.assertEqual([p.name for p in c.ai.provider_list()], ["groq", "gemini", "openrouter"])


class ConfigurableChain(unittest.TestCase):
    def test_order_models_and_custom_provider_are_configuration_only(self):
        env = {**GOOD, "AI_PROVIDERS": "openrouter, myhost ,groq", "GROQ_API_KEY": KEY_A, "OPENROUTER_API_KEY": KEY_C,
               "GROQ_MODELS": "openai/gpt-oss-120b, openai/gpt-oss-20b", "MYHOST_API_KEY": KEY_B,
               "MYHOST_BASE_URL": "https://llm.example.com/v1", "MYHOST_MODELS": "fast-1", "MYHOST_JSON_MODE": "false"}
        ps = Config.load(env, use_dotenv=False).ai.provider_list()
        self.assertEqual([p.name for p in ps], ["openrouter", "myhost", "groq"])
        self.assertEqual(ps[2].models, ("openai/gpt-oss-120b", "openai/gpt-oss-20b"))
        self.assertEqual((ps[1].base_url, ps[1].json_mode, ps[1].extra_body), ("https://llm.example.com/v1", False, {}))
        self.assertEqual(ps[2].extra_body["reasoning_effort"], "low")  # Groq preset keeps gpt-oss answers inside the token limit

    def test_old_openrouter_settings_still_work(self):
        c = Config.load({**GOOD, "OPENROUTER_API_KEY": KEY_C, "AI_MODELS": "a/b:free,c/d:free"}, use_dotenv=False).ai
        self.assertEqual([(p.name, p.models) for p in c.provider_list()], [("openrouter", ("a/b:free", "c/d:free"))])

    def test_defaults_fit_the_target(self):
        a = Config.load({**GOOD, "GROQ_API_KEY": KEY_A}, use_dotenv=False).ai
        self.assertEqual((a.provider_timeout, a.timeout), (7.0, 20.0))
        self.assertLessEqual(a.provider_timeout * 2, a.timeout)  # two providers fit the whole budget


class Reachability(unittest.IsolatedAsyncioTestCase):
    async def test_probe_distinguishes_ok_bad_key_and_blocked_host(self):
        cl = provider("groq", Script(), KEY_A)
        ok = await probe(cl, get=lambda url, h, t: (200, {}, b"{}"))
        bad = await probe(cl, get=lambda url, h, t: (401, {}, b""))

        def blocked(url, h, t):
            raise TransportError("connection", "gaierror")

        down = await probe(cl, get=blocked)
        self.assertEqual((ok["ok"], bad["ok"], down["ok"]), (True, False, False))
        self.assertIn("REJECTED", bad["detail"])
        self.assertIn("BLOCKED", down["detail"])
        self.assertNotIn(KEY_A, repr((ok, bad, down)))

    async def test_check_ai_prints_reachability_and_never_a_key(self):
        from bot import check_ai
        cfg = Config.load({**GOOD, "GROQ_API_KEY": KEY_A, "GEMINI_API_KEY": KEY_B}, use_dotenv=False)
        svc = AIService(cfg.ai, tmpdb()[0], AIChain([provider("groq", Script(), KEY_A), provider("gemini", Script(), KEY_B)], mono=Mono()))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = await check_ai(cfg, service=svc, get=lambda url, h, t: (200, {}, b"{}"))
        out = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("Chain: groq -> gemini", out)
        self.assertIn("Test request OK via groq", out)
        self.assertNotIn(KEY_A, out)
        self.assertNotIn(KEY_B, out)


if __name__ == "__main__":
    unittest.main()
