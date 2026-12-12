"""Runtime reload (/reload): re-read `.env`, stocks data, risk rules, AI chain, market data, sources and scheduler timing
WITHOUT restarting the bot.

How it stays safe (every point is covered by tests/test_reload.py):
  * Two phases. PREPARE parses and validates everything into temporary objects (a new Config, a new AI chain, a new market
    data client, the parsed universe / SEC map / sector map ...). Nothing running is touched. Only when EVERY step prepared
    cleanly does COMMIT swap the new objects in, in one synchronous block (no `await`, so no other task sees a half state).
    If a step fails in PREPARE, or anything raises during COMMIT, the old state keeps running (COMMIT is rolled back).
  * Values that cannot change while the bot runs (Discord token, server id, database path, switching the risk / gainers
    monitors on or off) keep their running value and are reported as "needs a restart".
  * No secret is ever returned, logged or shown: only variable NAMES, counts and "changed" flags. Error text is scrubbed.
  * One entry point, `reload_all(services)`; one small step function per component, registered in `STEPS` - adding a reload
    target means writing one `async def step_xxx(ctx) -> Prepared` and adding it to the list.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import traceback
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Awaitable, Callable

from dotenv import dotenv_values, find_dotenv

from config import Config, ConfigError

log = logging.getLogger("reload")
_MISSING = object()


class ReloadError(Exception):
    """A step could not prepare its part. The message is shown to the admin, so it must never contain a secret value."""


# ----------------------------------------------------------------------------------------------------------- .env helpers
def find_env_file() -> Path | None:
    """The same `.env` Config.load() uses (searched from this file's folder, i.e. the project root)."""
    found = find_dotenv()
    return Path(found) if found else None


def read_env_file(path: Path | str | None) -> dict[str, str]:
    if not path or not Path(path).is_file():
        return {}
    return {k: (v or "") for k, v in dotenv_values(path, encoding="utf-8-sig").items() if k}


def env_file_keys(path: Path | str | None = None) -> set[str]:
    """Names defined in `.env` right now (recorded at startup so /reload can tell which process variables came from it)."""
    return set(read_env_file(path or find_env_file()))


def merged_env(file_vals: dict[str, str], old_keys: set[str]) -> dict[str, str]:
    """The environment the new Config is built from: the process environment WITHOUT what the old `.env` had put there,
    plus the `.env` as it is now. `.env` wins (override), and a variable deleted from `.env` really disappears."""
    env = {k: v for k, v in os.environ.items() if k not in old_keys}
    env.update(file_vals)
    return env


# ----------------------------------------------------------------------------------------------------------- swap journal
class Swap:
    """Records every change made during COMMIT so a failure part-way can be undone completely."""

    def __init__(self) -> None:
        self._journal: list[Callable[[], None]] = []

    def set(self, obj, attr: str, value) -> None:
        if obj is None:
            return
        old = getattr(obj, attr, _MISSING)
        setattr(obj, attr, value)
        self._journal.append(lambda: delattr(obj, attr) if old is _MISSING else setattr(obj, attr, old))

    def env(self, key: str, value: str | None) -> None:
        old = os.environ.get(key)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
        self._journal.append(lambda: os.environ.pop(key, None) if old is None else os.environ.__setitem__(key, old))

    def call(self, do: Callable[[], None], undo: Callable[[], None]) -> None:
        do()
        self._journal.append(undo)

    def undo(self) -> None:
        for fn in reversed(self._journal):
            try:
                fn()
            except Exception:  # noqa: BLE001 - keep rolling back the rest
                log.exception("Reload rollback step failed")
        self._journal.clear()


# ----------------------------------------------------------------------------------------------------------- model
@dataclass
class Prepared:
    summary: str  # one line for the reply, e.g. "42 tracked, universe 503"
    apply: Callable[[Swap], None] | None = None  # runs in COMMIT only; must not await, must use the Swap for every change
    warnings: list[str] = field(default_factory=list)


@dataclass
class StepResult:
    name: str
    ok: bool
    summary: str
    warnings: list[str] = field(default_factory=list)


@dataclass
class ReloadReport:
    ok: bool = False
    committed: bool = False
    seconds: float = 0.0
    steps: list[StepResult] = field(default_factory=list)
    restart_needed: list[str] = field(default_factory=list)
    busy: bool = False

    @property
    def failures(self) -> list[StepResult]:
        return [s for s in self.steps if not s.ok]

    def render(self) -> str:
        if self.busy:
            return "⚠️ A reload is already running; try again in a moment."
        head = (f"✅ Reload complete ({self.seconds:.1f}s)" if self.ok else
                f"❌ Reload failed ({self.seconds:.1f}s): nothing was changed, the previous state is still running.")
        lines = [head]
        for s in self.steps:
            lines.append(f"{'' if s.ok else '✗ '}{s.name}: {s.summary}")
            lines += [f"  ⚠ {w}" for w in s.warnings]
        if self.restart_needed:
            lines.append("Needs a restart (kept the running value): " + ", ".join(self.restart_needed))
        lines.append("Failures: " + ("none" if not self.failures else "; ".join(f"{s.name} ({s.summary})" for s in self.failures)))
        return "\n".join(lines)


@dataclass
class Ctx:
    services: object
    old: Config
    env_file: Path | None
    scrub: Callable[[str], str]
    new: Config | None = None
    restart_needed: list[str] = field(default_factory=list)

    def get(self, name: str):
        return getattr(self.services, name, None)


def _dur(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}h" if s >= 3600 and s % 3600 == 0 else f"{s // 60}m" if s >= 60 and s % 60 == 0 else f"{s}s"


def _names(names: list[str], cap: int = 8) -> str:
    return ", ".join(names[:cap]) + (f" +{len(names) - cap} more" if len(names) > cap else "")


# ----------------------------------------------------------------------------------------------------------- steps
async def step_config(ctx: Ctx) -> Prepared:
    """.env -> new Config -> every object that keeps a config copy (and the process environment, log level, redaction)."""
    s, old = ctx.services, ctx.old
    old_keys: set[str] = set(getattr(s, "env_keys", None) or ())
    file_vals = await asyncio.to_thread(read_env_file, ctx.env_file)
    if not file_vals and old_keys:  # started from a .env that is now gone or empty: refuse rather than wipe the configuration
        raise ReloadError("the .env file is missing or empty (the bot was started with one); nothing was changed")
    env = merged_env(file_vals, old_keys)
    try:
        new = await asyncio.to_thread(Config.load, env, False)
    except ConfigError as e:  # ConfigError messages name variables, never values
        raise ReloadError(f"the new .env is invalid: {e}") from None

    restart = [name for name, differs in (
        ("DISCORD_BOT_TOKEN", new.token != old.token), ("DISCORD_GUILD_ID / AUTHORIZED_GUILD_ID", new.guild_id != old.guild_id),
        ("DATABASE_PATH", new.db_path != old.db_path), ("RISK_ENABLED", new.risk.enabled != old.risk.enabled),
        ("GAINERS_ENABLED", new.gainers.enabled != old.gainers.enabled)) if differs]
    ctx.restart_needed = restart
    # what cannot change while running keeps its running value, so the live config always matches the live objects
    new = replace(new, token=old.token, guild_id=old.guild_id, db_path=old.db_path,
                  risk=replace(new.risk, enabled=old.risk.enabled), gainers=replace(new.gainers, enabled=old.gainers.enabled))
    ctx.new = new

    changed = sorted(k for k in set(file_vals) | old_keys if env.get(k) != os.environ.get(k))
    warnings = []
    if not file_vals:
        warnings.append("no .env file: re-validated the process environment only")
    if new.ai.note:
        warnings.append(new.ai.note)
    summary = f"{len(file_vals)} vars ({len(changed)} changed" + (f": {_names(changed)}" if changed else "") + ")"

    def apply(sw: Swap) -> None:
        sw.set(s, "cfg", new)
        sw.set(ctx.get("sender"), "cfg", new)
        sched = ctx.get("scheduler")
        sw.set(sched, "cfg", new)
        sw.set(getattr(sched, "adapters", {}).get("sec") if sched else None, "cfg", new)
        sw.set(ctx.get("security"), "cfg", new)
        risk, gainers = ctx.get("risk"), ctx.get("gainers")
        sw.set(risk, "cfg", new)
        sw.set(risk, "r", new.risk)
        sw.set(gainers, "cfg", new)
        sw.set(gainers, "g", new.gainers)
        sw.set(ctx.get("digest"), "cfg", new)
        sw.set(getattr(ctx.get("ai"), "context", None), "cfg", new)  # competition dates etc. for the advice context
        fetcher = ctx.get("fetcher")
        sw.set(fetcher, "user_agent", new.user_agent)
        sw.set(fetcher, "timeout", new.http_timeout)
        sw.set(fetcher, "retries", max(1, new.http_retries))
        for k in old_keys - set(file_vals):  # deleted from .env: gone from the process too
            sw.env(k, None)
        for k, v in file_vals.items():
            sw.env(k, v)
        sw.set(s, "env_keys", set(file_vals))
        root = logging.getLogger()
        prev_level = root.level
        sw.call(lambda: root.setLevel(new.log_level), lambda: root.setLevel(prev_level))
        secrets = tuple(dict.fromkeys((*new.secrets(), *old.secrets())))  # old ones stay masked too
        for handler in root.handlers:
            for flt in handler.filters:
                if hasattr(flt, "set_secrets"):
                    before = tuple(flt.secrets)
                    sw.call(lambda f=flt, v=secrets: f.set_secrets(*v), lambda f=flt, b=before: f.set_secrets(*b))

    return Prepared(summary, apply, warnings)


def _read_universe(path: Path) -> list[str]:
    from gainers.providers import SYMBOL_RE
    if not path.is_file():
        return []
    syms: list[str] = []
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            syms += line.split("#")[0].replace(",", " ").split()
    return [t.upper() for t in dict.fromkeys(syms) if SYMBOL_RE.match(t.upper())]


def _read_sec_map(path: Path) -> dict | None:
    from news.feeds import FeedParseError
    from news.sec import SecCikMap
    if not path.is_file():
        return None
    try:
        return SecCikMap.parse(path.read_bytes())
    except FeedParseError as e:
        raise ReloadError(f"{path.name} is damaged ({e})") from None


def _read_sector_map(path: Path) -> dict[str, str]:
    """Strict on purpose: the running loader silently ignores a damaged file, a reload must say so instead."""
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise ReloadError(f"{path.name} is not valid JSON ({type(e).__name__})") from None
    if not isinstance(raw, dict):
        raise ReloadError(f'{path.name} must be a JSON object like {{"AAPL": "Technology"}}')
    return {str(k).upper(): str(v) for k, v in raw.items() if not str(k).startswith("_")}


async def step_stocks(ctx: Ctx) -> Prepared:
    """Tracked tickers (SQLite), gainers universe file, SEC ticker->CIK map, risk sector map + the caches built from them."""
    s, new = ctx.services, ctx.new
    db = ctx.get("db")
    stocks = await asyncio.to_thread(db.list_stocks) if db else []
    held = await asyncio.to_thread(db.portfolio_tickers) if db else set()
    universe = await asyncio.to_thread(_read_universe, Path(new.gainers.universe_file))
    cik_map = await asyncio.to_thread(_read_sec_map, Path(new.db_path).parent / "sec_company_tickers.json")
    sectors = await asyncio.to_thread(_read_sector_map, Path(new.risk.sector_map_file))
    warnings = []
    if cik_map is None and new.enable_sec:
        warnings.append("data/sec_company_tickers.json not found: it is downloaded on demand")

    def apply(sw: Swap) -> None:
        sched = ctx.get("scheduler")
        ciks = getattr(getattr(sched, "adapters", {}).get("sec"), "ciks", None) if sched else None
        if ciks is not None and cik_map is not None:
            sw.set(ciks, "_map", cik_map)
            sw.set(ciks, "_loaded_at", time.time())
        sw.set(ctx.get("risk"), "_map_cache", None)  # sector map is re-read on its next use
        gainers = ctx.get("gainers")
        sw.set(gainers, "_scan_pos", 0)  # the universe may have changed: scan it from the start
        sw.set(gainers, "_assets", {})

    return Prepared(f"{len(stocks)} tracked ({len(held)} held), universe {len(universe)} symbols, "
                    f"SEC map {len(cik_map) if cik_map else 'not on disk'}, sector map {len(sectors)} entries", apply, warnings)


async def step_risk_rules(ctx: Ctx) -> Prepared:
    """Sector lists and the aggressive stop-loss sell trigger (module-level state in risk.rules)."""
    risk = ctx.get("risk")
    if risk is None:
        return Prepared("not enabled")
    from risk import rules
    r, o = ctx.new.risk, ctx.old.risk
    snap_strategy, snap_rule = dict(rules.SECTOR_STRATEGY), rules.RULES[rules.AGGRESSIVE]
    try:  # dry run on the module state, restored right away (synchronous: nothing else can observe it)
        rules.configure(r.aggressive_sectors, r.conservative_sectors, r.aggressive_stop_sell)
    except ValueError as e:
        raise ReloadError(f"invalid risk settings: {e}") from None
    finally:
        rules.SECTOR_STRATEGY.clear()
        rules.SECTOR_STRATEGY.update(snap_strategy)
        rules.RULES[rules.AGGRESSIVE] = snap_rule
    changed = (r.aggressive_sectors, r.conservative_sectors, r.aggressive_stop_sell) != (o.aggressive_sectors, o.conservative_sectors, o.aggressive_stop_sell)

    def apply(sw: Swap) -> None:
        sw.call(lambda: rules.configure(r.aggressive_sectors, r.conservative_sectors, r.aggressive_stop_sell),
                lambda: rules.configure(o.aggressive_sectors, o.conservative_sectors, o.aggressive_stop_sell))

    return Prepared(f"{len(r.aggressive_sectors)} aggressive + {len(r.conservative_sectors)} conservative sectors, "
                    f"aggressive stop-loss sell at {r.aggressive_stop_sell}% ({'changed' if changed else 'unchanged'})", apply)


async def step_ai(ctx: Ctx) -> Prepared:
    """AI provider chain: keys, models, order, timeouts, budgets. Rebuilt only when its settings changed."""
    from ai.service import AIService
    s, old, new = ctx.services, ctx.old.ai, ctx.new.ai
    current = ctx.get("ai")
    if new == old and (current is not None) == new.enabled:
        names = [p.name for p in new.provider_list()]
        return Prepared("unchanged" if new.enabled else "off")
    svc = AIService(new, ctx.get("db")) if new.enabled else None
    if svc is not None:
        from ai.context import AdviceContext
        svc.context = AdviceContext(ctx.new, ctx.get("db"), ctx.get("provider"))
    chain = [p.name for p in new.provider_list()]

    def apply(sw: Swap) -> None:
        sw.set(s, "ai", svc)
        sw.set(ctx.get("scheduler"), "enrich", svc.enrich_article if svc else None)
        sw.set(ctx.get("risk"), "advisor", svc)
        sw.set(ctx.get("digest"), "ai", svc)

    if not svc:
        return Prepared("off", apply)
    fallbacks = len(chain) - 1
    return Prepared(f"chain {' -> '.join(chain)}: primary {chain[0]} + {fallbacks} fallback{'s' if fallbacks != 1 else ''} "
                    f"(configuration only; /ai status shows live health)", apply)


def _market_fields(c: Config) -> tuple:
    return (c.finnhub_api_key, c.finnhub_api_keys, c.finnhub_base_url, c.finnhub_calls_per_minute, c.finnhub_delayed,
            c.finnhub_quote_ttl, c.gainers.provider)


async def step_market(ctx: Ctx) -> Prepared:
    """Market-data client shared by the risk and gainers monitors (Finnhub keys, rate budget, quote cache)."""
    if ctx.get("provider") is None:
        return Prepared("not enabled")
    if _market_fields(ctx.old) == _market_fields(ctx.new):
        return Prepared("unchanged (cache and rate budget kept)")
    from gainers.providers import ProviderError, build_provider
    try:
        prov = build_provider(ctx.new, ctx.get("fetcher"), store=ctx.get("db"))
    except (ProviderError, ValueError) as e:
        raise ReloadError(f"market data settings rejected: {e}") from None

    def apply(sw: Swap) -> None:
        sw.set(ctx.services, "provider", prov)
        sw.set(ctx.get("risk"), "provider", prov)
        sw.set(ctx.get("gainers"), "provider", prov)
        sw.set(ctx.get("digest"), "provider", prov)
        sw.set(getattr(ctx.get("ai"), "context", None), "provider", prov)

    keys = getattr(prov, "keys", None)
    return Prepared(f"{prov.info.name} client rebuilt" + (f" ({len(keys)} key(s))" if keys is not None else ""), apply)


async def step_digest(ctx: Ctx) -> Prepared:
    """Global market-close digests: channel, regions, delay, roll-up. Hot: the digest loop is woken and re-reads the config.
    Needs the market-data client (Finnhub): if the key was only added after start, a restart is needed."""
    svc = ctx.get("digest")
    old, new = ctx.old.digest, ctx.new.digest
    if svc is None:
        return Prepared("not available")
    warnings: list[str] = []
    if new.enabled and ctx.get("provider") is None:
        ctx.restart_needed.append("market-data client (the digests need it; a Finnhub key was added after start)")
        warnings.append("digests stay idle until the next restart (no market-data client is running)")
    if new.enabled and new.channel_id != old.channel_id:
        sender = ctx.get("sender")
        try:
            await sender.channel(new.channel_id)
        except Exception as e:  # noqa: BLE001 - the digest retries; a wrong channel must not block a reload
            warnings.append(f"digest channel {new.channel_id} is unusable now: {ctx.scrub(str(e))[:120]}")

    def apply(sw: Swap) -> None:
        sw.call(svc.poke, lambda: None)  # runs after the config swap

    if not new.enabled:
        return Prepared("off (GLOBAL_DIGEST_CHANNEL_ID is empty)" if old != new else "off", apply, warnings)
    return Prepared(f"{len(new.regions)} region(s): {', '.join(new.regions)}; roll-up {'on' if new.rollup else 'off'}"
                    + (" (changed)" if old != new else " (unchanged)"), apply, warnings)


def _stocktrak_fields(c: Config) -> tuple:
    return (c.stocktrak_mode, c.stocktrak_portfolio_url, c.stocktrak_watchlist_url, c.stocktrak_transactions_url,
            c.stocktrak_profile_dir, c.stocktrak_headless, str(c.csv_dir), c.stocktrak_timezone, c.risk.cost_method, c.risk.include_fees)


async def step_sources(ctx: Ctx) -> Prepared:
    """StockTrak adapter and the news sources (feeds, SEC, Yahoo) - the source list itself is rebuilt on every news cycle."""
    from news.sec import placeholder_contact
    from news.sources import build_sources
    from stocktrak.browser import build_adapter
    new = ctx.new
    db = ctx.get("db")
    tickers = [r["ticker"] for r in (await asyncio.to_thread(db.list_stocks) if db else [])]
    n_sources = len(build_sources(new, tickers))
    warnings = []
    if new.enable_sec and placeholder_contact(new.sec_user_agent):
        warnings.append("SEC_USER_AGENT / HTTP_CONTACT has no real contact email: SEC polls will be refused")
    adapter_changed = _stocktrak_fields(ctx.old) != _stocktrak_fields(new)
    adapter = build_adapter(new) if adapter_changed else None

    def apply(sw: Swap) -> None:
        if adapter is not None:
            sw.set(ctx.get("scheduler"), "adapter", adapter)

    return Prepared(f"{n_sources} news sources, StockTrak adapter {'rebuilt' if adapter_changed else 'unchanged'} ({new.stocktrak_mode})",
                    apply, warnings)


def _intervals(cfg: Config, services) -> dict[str, float]:
    out = {"sync": cfg.sync_interval, "news": cfg.news_interval}
    if getattr(services, "risk", None) is not None:
        out.update({"risk poll": cfg.risk.poll_interval, "risk sync": cfg.risk.sync_interval})
    if getattr(services, "gainers", None) is not None:
        out["gainers poll"] = cfg.gainers.poll_interval
    return out


async def step_scheduler(ctx: Ctx) -> Prepared:
    """Loop timing. The scheduler's sleeping loops are woken to re-read their interval (no cancelled cycle, no duplicate job);
    the risk and gainers poll loops are woken the same way (a running cycle finishes first; a failure backoff is kept)."""
    before, after = _intervals(ctx.old, ctx.services), _intervals(ctx.new, ctx.services)
    changed = {k: (before[k], v) for k, v in after.items() if before.get(k) != v}

    def apply(sw: Swap) -> None:
        sched = ctx.get("scheduler")
        if sched is not None and any(k in changed for k in ("sync", "news")):
            sw.call(sched.reschedule, lambda: None)  # runs after the config swap, so loops see the new intervals
        for name, key in (("risk", "risk poll"), ("gainers", "gainers poll")):
            mon = ctx.get(name)
            if mon is not None and key in changed and hasattr(mon, "reschedule"):
                sw.call(mon.reschedule, lambda: None)

    detail = ", ".join(f"{k} {_dur(a)}->{_dur(b)}" for k, (a, b) in changed.items())
    return Prepared(f"{len(changed)} job(s) rescheduled ({detail})" if changed else f"{len(after)} jobs, no interval changed", apply)


STEPS: list[tuple[str, Callable[[Ctx], Awaitable[Prepared]]]] = [
    (".env", step_config), ("Stocks", step_stocks), ("Risk rules", step_risk_rules), ("AI", step_ai),
    ("Market data", step_market), ("Digest", step_digest), ("Sources", step_sources), ("Scheduler", step_scheduler),
]


# ----------------------------------------------------------------------------------------------------------- entry point
async def reload_all(services, *, env_file: Path | str | None = None) -> ReloadReport:
    """Reload everything at runtime. Never raises: any failure leaves the old state running and is reported."""
    lock = getattr(services, "reload_lock", None)
    if lock is None:
        lock = services.reload_lock = asyncio.Lock()
    if lock.locked():
        return ReloadReport(busy=True)
    async with lock:
        t0 = time.monotonic()
        old: Config = services.cfg
        found = Path(env_file) if env_file else find_env_file()

        def scrub(text: str) -> str:
            for sec in (*old.secrets(), *(ctx.new.secrets() if ctx.new else ())):
                if sec and len(sec) >= 8:
                    text = text.replace(sec, "***")
            return text

        ctx = Ctx(services, old, found, scrub)
        report = ReloadReport()
        prepared: list[Prepared] = []
        for name, step in STEPS:
            if name != ".env" and ctx.new is None:
                report.steps.append(StepResult(name, False, "skipped (the .env step failed)"))
                continue
            try:
                p = await step(ctx)
            except ReloadError as e:
                msg = scrub(str(e))
                log.error("Reload step %s failed: %s", name, msg)
                report.steps.append(StepResult(name, False, msg))
                continue
            except Exception as e:  # noqa: BLE001 - never crash the bot
                log.error("Reload step %s crashed:\n%s", name, scrub(traceback.format_exc()))  # scrubbed here, not only by the log filter
                report.steps.append(StepResult(name, False, f"unexpected {type(e).__name__} (see the log)"))
                continue
            prepared.append(p)
            report.steps.append(StepResult(name, True, p.summary, p.warnings))
        report.restart_needed = list(ctx.restart_needed)
        if report.failures:  # PREPARE failed somewhere: nothing was touched
            report.seconds = time.monotonic() - t0
            log.error("Reload aborted, old state kept: %s", scrub("; ".join(f"{s.name}: {s.summary}" for s in report.failures)))
            return report
        sw = Swap()
        try:  # COMMIT: synchronous, journaled, all-or-nothing
            for p in prepared:
                if p.apply:
                    p.apply(sw)
        except Exception as e:  # noqa: BLE001
            sw.undo()
            log.error("Reload commit failed; rolled back to the previous state:\n%s", scrub(traceback.format_exc()))
            report.steps.append(StepResult("Commit", False, f"rolled back ({type(e).__name__}: {scrub(str(e))[:120]})"))
            report.seconds = time.monotonic() - t0
            return report
        report.ok = report.committed = True
        report.seconds = time.monotonic() - t0
        for s in report.steps:
            log.info("Reload %s: %s", s.name, scrub(s.summary))
        if report.restart_needed:
            log.warning("Reload: these settings need a restart and kept their running value: %s", ", ".join(report.restart_needed))
        return report
