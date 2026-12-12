"""Configuration loading and validation. Secrets only ever come from the environment/.env."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Mapping

from ai.keys import parse_keys


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class GainersConfig:
    enabled: bool = False
    channel_id: int = 0
    provider: str = "finnhub"
    universe_file: str = "data/universe.txt"  # extra symbols to scan (Finnhub has no market-wide movers endpoint)
    scan_per_cycle: int = 10  # universe symbols quoted per cycle (each costs one Finnhub call)
    spike_pct: Decimal = Decimal("5")
    window_seconds: int = 300
    tolerance_seconds: int = 90
    poll_interval: int = 30
    cooldown_seconds: int = 300
    min_daily_pct: Decimal = Decimal("3")
    min_price: Decimal = Decimal("1")
    max_price: Decimal | None = None
    min_prev_day_volume: int = 0
    max_symbols: int = 100
    top_n: int = 50
    exchanges: tuple[str, ...] = ()
    exclude_otc: bool = True
    exclude_etfs: bool = False
    exclude_warrants: bool = False
    premarket: bool = False
    afterhours: bool = False
    max_quote_age: int = 120
    max_alerts_per_cycle: int = 5
    alert_max_age: int = 600
    outlier_pct: Decimal = Decimal("40")
    # --- daily-gain tier alerts (stock is up X% on the DAY vs the previous close; independent of the spike window) ---
    spike_enabled: bool = True  # the rolling-window spike alert (GAINERS_SPIKE_PCT over GAINERS_WINDOW_SECONDS)
    daily_tiers: tuple[Decimal, ...] = ()  # e.g. (1, 3, 5, 10): one alert per symbol per day each time a higher tier is reached
    daily_catchup_min_pct: Decimal = Decimal("5")  # on first sight of a symbol already above its tiers, alert only if >= this
    daily_hot_refresh_seconds: int = 60  # re-quote symbols nearing the next tier at least this often
    daily_hot_fraction: Decimal = Decimal("0.5")  # share of each scan batch reserved for those near-tier symbols


@dataclass(frozen=True)
class RiskConfig:
    enabled: bool = False
    take_profit_channel_id: int = 0
    stop_loss_channel_id: int = 0
    poll_interval: int = 60
    sync_interval: int = 900  # how often holdings are re-imported from StockTrak (not every poll: avoids repeated logins)
    max_price_age: int = 300
    rearm_buffer: Decimal = Decimal("0.5")  # percentage points of hysteresis before a level re-arms
    reminder_seconds: int = 0  # 0 = never repeat an alert while the state persists
    discrepancy_pct: Decimal = Decimal("1.0")
    extended_hours: bool = False
    sector_map_file: str = "data/sector_map.json"
    max_attempts: int = 10
    cost_method: str = "average"  # average | fifo (StockTrak's own method is unverified)
    include_fees: bool = True  # fold buy commissions into the cost basis when the transactions provide them
    cost_preference: str = "transactions"  # transactions | stocktrak
    recon_tolerance_pct: Decimal = Decimal("0.5")
    aggressive_sectors: tuple[str, ...] = ("Technology", "Financials", "Industrials", "Energy")
    conservative_sectors: tuple[str, ...] = ("Healthcare", "Consumer Discretionary", "Utilities")
    aggressive_stop_sell: Decimal = Decimal("-8")  # the aggressive stop-loss SELL trigger (the assessment range starts at -6)


@dataclass(frozen=True)
class CompetitionConfig:
    us_name: str = "Shisa26"
    start_date: str = "2026-10-20"
    end_date: str = ""  # optional: needed for the 10/90 "how much cash can we still hold" projection
    starting_cash: Decimal | None = None  # needed to RECONSTRUCT cash from transactions (never assumed)
    cash_limit_pct: Decimal = Decimal("10")
    cash_warn_pct: Decimal = Decimal("8")
    ranking_url: str = "https://app.stocktrak.com/account/ranking"
    report_dir: str = "reports"


DIGEST_REGION_KEYS = ("oceania", "asia", "europe", "africa", "south_america")


@dataclass(frozen=True)
class DigestConfig:
    """Global market-close digests. Off unless GLOBAL_DIGEST_CHANNEL_ID is set. `regions` is the EFFECTIVE list (named in
    GLOBAL_DIGEST_REGIONS and not switched off with GLOBAL_DIGEST_<REGION>=false). Advice only: it never trades or blocks anything."""
    channel_id: int = 0
    regions: tuple[str, ...] = DIGEST_REGION_KEYS
    delay_minutes: int = 20  # wait after the region's last close before the first data attempt
    rollup: bool = False  # one morning roll-up of all regions shortly before the US open
    rollup_minutes_before_open: int = 45
    include_mexico: bool = False  # add Mexico (BMV, EWW) to the South America digest as an emerging-market proxy

    @property
    def enabled(self) -> bool:
        return self.channel_id > 0 and bool(self.regions)


# Known hosted providers (all speak the OpenAI chat-completions dialect). A provider only joins the chain when it has an
# API key. Any other name in AI_PROVIDERS is a custom provider: set <NAME>_API_KEY, <NAME>_BASE_URL and <NAME>_MODELS.
# Free-tier numbers change: check each provider's current docs (see README "AI assistant").
PROVIDER_PRESETS: dict[str, dict] = {
    "groq": {"base_url": "https://api.groq.com/openai/v1", "models": ("openai/gpt-oss-20b",),
             # gpt-oss are reasoning models: low effort keeps the answer inside the token limit
             "extra_body": {"reasoning_effort": "low", "include_reasoning": False}},
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "models": ("gemini-3.5-flash-lite",),
               # Gemini 3 models think at "medium" by default (slow, eats max_tokens); a 400/422 drops this field safely
               "extra_body": {"reasoning_effort": "low"}},
    "cerebras": {"base_url": "https://api.cerebras.ai/v1", "models": ("gpt-oss-120b",), "extra_body": {}},  # trial credits only
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "models": ("openrouter/free",), "extra_body": {}},
}
DEFAULT_AI_PROVIDERS = ("groq", "gemini", "openrouter")


@dataclass(frozen=True)
class AIProviderConfig:
    """One link of the AI provider chain. `api_keys` are secrets (never in repr/logs)."""
    name: str
    base_url: str
    models: tuple[str, ...]
    api_keys: tuple[str, ...] = field(default=(), repr=False)
    json_mode: bool = True  # ask for response_format={"type": "json_object"}; dropped automatically if the provider refuses it
    extra_body: dict = field(default_factory=dict, compare=False)  # provider-specific request fields (e.g. reasoning_effort)


@dataclass(frozen=True)
class AIConfig:
    """Optional AI assistant: a chain of hosted providers tried in order. `enabled` is the EFFECTIVE state: true only when
    at least one key is set and AI_ENABLED has not been switched off. Advice only: nothing here can trade or change rules.

    `providers` is the chain. For backward compatibility an AIConfig built with only `api_keys` / `models` / `base_url`
    (the old single-OpenRouter settings) behaves as a chain with that one provider."""
    enabled: bool = False
    api_keys: tuple[str, ...] = field(default=(), repr=False)  # legacy single-provider (OpenRouter) keys; secrets
    requested: bool = False  # AI_ENABLED=true was set explicitly
    base_url: str = "https://openrouter.ai/api/v1"
    models: tuple[str, ...] = ("openrouter/free",)  # legacy single-provider models
    advice: bool = True  # second opinion on stop-loss / stop-gain / reminder alerts
    news: bool = True  # translate / summarise / sentiment / impact score for important news
    digest: bool = True  # spillover view in the global market-close digests (one call per digest)
    digest_daily_cap: int = 30  # most requests per UTC day the digests may use (they also stop at the news ceiling)
    news_min_importance: int = 3
    daily_budget: int = 300  # max HTTP requests (all providers together, retries included) per UTC day
    advice_reserve: int = 100  # of the daily budget, kept for alerts: news stops this many requests earlier
    per_minute: int = 15  # local cap on requests per minute, all providers together
    timeout: float = 20.0  # the most the WHOLE chain may delay an alert / news message
    max_attempts: int = 3  # HTTP attempts (keys / models) per provider per AI call
    provider_timeout: float = 7.0  # the most ONE HTTP attempt to one provider may take (so the chain fits `timeout`)
    cooldown_seconds: float = 60.0  # how long a provider rests after a 429 that gave no Retry-After / reset time
    providers: tuple[AIProviderConfig, ...] = ()
    configured: tuple[str, ...] = ()  # names asked for in AI_PROVIDERS (some may have been skipped for lack of a key)

    def provider_list(self) -> tuple[AIProviderConfig, ...]:
        """The effective chain, in order (only providers that have a key)."""
        if self.providers:
            return tuple(p for p in self.providers if p.api_keys)
        if self.api_keys:  # legacy construction: one OpenRouter provider
            return (AIProviderConfig("openrouter", self.base_url, self.models, self.api_keys),)
        return ()

    def all_keys(self) -> tuple[str, ...]:
        """Every API key of every provider (for log redaction)."""
        keys: list[str] = list(self.api_keys)
        for p in self.providers:
            keys += [k for k in p.api_keys if k not in keys]
        return tuple(dict.fromkeys(keys))

    @property
    def note(self) -> str:
        if self.requested and not self.provider_list():
            return "AI_ENABLED=true but no AI provider key is set (GROQ_API_KEY, GEMINI_API_KEY, OPENROUTER_API_KEY ...): the AI assistant stays OFF."
        return ""


@dataclass(frozen=True)
class Config:
    token: str
    guild_id: int
    channel_id: int
    authorized_user_id: int | None
    whitelist_all: bool
    db_path: str
    news_interval: int
    sync_interval: int  # seconds
    log_level: str
    relevance_threshold: int
    max_article_age_hours: int
    delivery_batch_size: int
    delivery_delay: float
    stocktrak_mode: str
    stocktrak_portfolio_url: str
    stocktrak_watchlist_url: str
    stocktrak_profile_dir: Path
    stocktrak_headless: bool
    csv_dir: Path
    sec_user_agent: str
    enable_sec: bool
    enable_yahoo: bool
    extra_feeds: tuple[tuple[str, str], ...]
    http_contact: str = ""
    http_timeout: float = 15.0
    http_retries: int = 3
    sec_forms: tuple[str, ...] = ("8-K", "8-K/A")
    sec_endpoint: str = "submissions"
    gainers: GainersConfig = field(default_factory=GainersConfig)
    competition: CompetitionConfig = field(default_factory=CompetitionConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    security_channel_id: int = 0
    security_reminder_seconds: int = 86400
    finnhub_api_key: str = ""
    finnhub_base_url: str = "https://finnhub.io/api/v1"
    finnhub_calls_per_minute: int = 50
    finnhub_delayed: bool = False
    finnhub_quote_ttl: float = 10.0
    stocktrak_transactions_url: str = ""
    stocktrak_timezone: str = "America/New_York"  # assumed zone of StockTrak transaction timestamps
    earnings_channel_id: int = 0  # 0 = earnings news stays in the main news channel (DISCORD_CHANNEL_ID)
    finnhub_api_keys: tuple[str, ...] = ()  # every configured key, in order of preference (finnhub_api_key = the first)
    ai: AIConfig = field(default_factory=AIConfig)
    digest: DigestConfig = field(default_factory=DigestConfig)

    @property
    def user_agent(self) -> str:
        return f"StockNewsBot/1.1 (+{self.http_contact or 'personal use; set HTTP_CONTACT'})"

    def __repr__(self) -> str:  # never leak the token via logging/tracebacks
        return "Config(<redacted>)"

    def secrets(self) -> tuple[str, ...]:
        """Every secret value this configuration holds (for log redaction). Never print the result."""
        return tuple(dict.fromkeys(x for x in (self.token, self.finnhub_api_key, *self.finnhub_api_keys, *self.ai.all_keys()) if x))

    @classmethod
    def load(cls, env: Mapping[str, str] | None = None, use_dotenv: bool = True) -> "Config":
        if env is None:
            if use_dotenv:
                try:
                    from dotenv import load_dotenv

                    load_dotenv(override=False)
                except ImportError:
                    pass
            env = os.environ
        errors: list[str] = []

        def get(key: str, default: str = "") -> str:
            return (env.get(key) or default).strip()

        def integer(key: str, default: int | None, minimum: int = 0, required: bool = False) -> int | None:
            raw = get(key)
            if not raw:
                if required:
                    errors.append(f"{key} is required")
                return default
            try:
                v = int(raw)
            except ValueError:
                errors.append(f"{key} must be an integer")
                return default
            if v < minimum:
                errors.append(f"{key} must be >= {minimum}")
            return v

        def number(key: str, default: float, minimum: float = 0) -> float:
            raw = get(key)
            if not raw:
                return default
            try:
                v = float(raw)
            except ValueError:
                errors.append(f"{key} must be a number")
                return default
            if v < minimum:
                errors.append(f"{key} must be >= {minimum}")
            return v

        def boolean(key: str, default: bool) -> bool:
            raw = get(key).lower()
            return default if not raw else raw in ("1", "true", "yes", "on")

        token = get("DISCORD_BOT_TOKEN")
        if not token or token.startswith("put-your"):
            errors.append("DISCORD_BOT_TOKEN is required")
        auth_guild = integer("AUTHORIZED_GUILD_ID", None, 1)
        guild = integer("DISCORD_GUILD_ID", 0, 1, required=auth_guild is None)
        if auth_guild:
            guild = auth_guild  # guild_id always means "the authorized server"
        channel = integer("DISCORD_CHANNEL_ID", 0, 1, required=True)
        authorized = integer("AUTHORIZED_USER_ID", None, 1)
        news_i = integer("NEWS_POLL_INTERVAL_SECONDS", 300, 60)
        sync_h = number("PORTFOLIO_SYNC_INTERVAL_HOURS", 8, 1)
        threshold = integer("RELEVANCE_THRESHOLD", 4, 1)
        age = integer("MAX_ARTICLE_AGE_HOURS", 48, 1)
        batch = integer("DELIVERY_BATCH_SIZE", 5, 1)
        delay = number("DELIVERY_DELAY_SECONDS", 2.0, 0)
        mode = get("STOCKTRAK_MODE", "auto").lower()
        if mode not in ("auto", "csv", "browser"):
            errors.append("STOCKTRAK_MODE must be auto, csv or browser")
        level = get("LOG_LEVEL", "INFO").upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            errors.append("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")

        extra: list[tuple[str, str]] = []
        for part in get("EXTRA_FEEDS").split(","):
            if part.strip():
                name, _, url = part.partition("=")
                if name.strip() and url.strip().startswith(("http://", "https://")):
                    extra.append((name.strip(), url.strip()))
                else:
                    errors.append("EXTRA_FEEDS entries must look like name=https://url")

        timeout = number("HTTP_TIMEOUT_SECONDS", 15.0, 1)
        retries = integer("HTTP_MAX_RETRIES", 3, 1)
        endpoint = get("SEC_ENDPOINT", "submissions").lower()
        if endpoint not in ("submissions", "atom"):
            errors.append("SEC_ENDPOINT must be submissions or atom")
        contact = get("HTTP_CONTACT")
        sec_ua = get("SEC_USER_AGENT") or (f"StockNewsBot/1.1 {contact}" if contact else
                                           "StockNewsBot/1.1 (set SEC_USER_AGENT in .env)")
        forms = tuple(f.strip() for f in get("SEC_FORMS", "8-K,8-K/A").split(",") if f.strip())
        def dec(key: str, default: Decimal | None, minimum: Decimal = Decimal(0)) -> Decimal | None:
            raw = get(key)
            if not raw:
                return default
            try:
                v = Decimal(raw)
                if not v.is_finite():
                    raise InvalidOperation
            except InvalidOperation:
                errors.append(f"{key} must be a number")
                return default
            if v < minimum:
                errors.append(f"{key} must be >= {minimum}")
            return v

        g_enabled = boolean("GAINERS_ENABLED", False)
        g_provider = get("MARKET_DATA_PROVIDER", "finnhub").lower()
        fh_keys = parse_keys(get("FINNHUB_API_KEY"), get("FINNHUB_API_KEYS"))  # several keys: fail-over when one is rate-limited
        fh_key = fh_keys[0] if fh_keys else ""
        r_enabled = boolean("RISK_ENABLED", False)
        if g_provider != "finnhub":
            errors.append("MARKET_DATA_PROVIDER must be finnhub (see gainers/providers.py to add others)")
        if (g_enabled or r_enabled) and not fh_keys:
            errors.append("FINNHUB_API_KEY is required when GAINERS_ENABLED or RISK_ENABLED is true")
        fh_base = get("FINNHUB_BASE_URL", "https://finnhub.io/api/v1")
        if not fh_base.startswith(("https://", "http://")):
            errors.append("FINNHUB_BASE_URL must be a URL")
        fh_cpm = integer("FINNHUB_CALLS_PER_MINUTE", 50, 1)
        fh_ttl = number("FINNHUB_QUOTE_CACHE_SECONDS", 10.0, 0)
        tzname = get("STOCKTRAK_TIMEZONE", "America/New_York")
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tzname)
        except Exception:  # noqa: BLE001
            errors.append("STOCKTRAK_TIMEZONE must be a valid IANA timezone (e.g. America/New_York)")
        cost_method = get("COST_BASIS_METHOD", "average").lower()
        cost_pref = get("COST_BASIS_PREFERENCE", "transactions").lower()
        if cost_method not in ("average", "fifo"):
            errors.append("COST_BASIS_METHOD must be average or fifo")
        if cost_pref not in ("transactions", "stocktrak"):
            errors.append("COST_BASIS_PREFERENCE must be transactions or stocktrak")
        g_channel = integer("TOP_GAINERS_CHANNEL_ID", 0, 1, required=g_enabled)
        g_window = integer("GAINERS_WINDOW_SECONDS", 300, 60)
        g_poll = integer("GAINERS_POLL_INTERVAL_SECONDS", 30, 10)
        # reference tolerance default: 90s for the classic 5-minute window, otherwise 1.5x the poll interval
        g_tol = integer("GAINERS_REFERENCE_TOLERANCE_SECONDS", 90 if g_window >= 300 else max(int(g_poll * 1.5), 15), 5)
        if g_tol < g_poll:
            errors.append("GAINERS_REFERENCE_TOLERANCE_SECONDS must be >= GAINERS_POLL_INTERVAL_SECONDS "
                          "(otherwise spikes are missed when no observation falls inside the tolerance)")
        if g_tol >= g_window:
            errors.append("GAINERS_REFERENCE_TOLERANCE_SECONDS must be smaller than GAINERS_WINDOW_SECONDS")
        g_tiers: list[Decimal] = []
        for part in get("GAINERS_DAILY_TIERS").replace(";", ",").split(","):
            if not part.strip():
                continue
            try:
                t = Decimal(part.strip().rstrip("%"))
                if not t.is_finite() or t <= 0:
                    raise InvalidOperation
                g_tiers.append(t)
            except InvalidOperation:
                errors.append(f"GAINERS_DAILY_TIERS entry {part.strip()!r} must be a positive number (e.g. 1,3,5,10)")
        g_tiers = sorted(set(g_tiers))
        if g_enabled and not g_tiers and not boolean("GAINERS_SPIKE_ENABLED", True):
            errors.append("GAINERS_SPIKE_ENABLED=false needs GAINERS_DAILY_TIERS (otherwise nothing would ever alert)")
        gainers = GainersConfig(
            enabled=g_enabled, channel_id=g_channel or 0, provider=g_provider,
            universe_file=get("GAINERS_UNIVERSE_FILE", "data/universe.txt"), scan_per_cycle=integer("GAINERS_SCAN_PER_CYCLE", 10, 1),
            spike_pct=dec("GAINERS_SPIKE_PCT", Decimal("5"), Decimal("0.1")),
            window_seconds=g_window, tolerance_seconds=g_tol, poll_interval=g_poll,
            cooldown_seconds=integer("GAINERS_COOLDOWN_SECONDS", 300, 0),
            min_daily_pct=dec("GAINERS_MIN_DAILY_PCT", Decimal("3")), min_price=dec("GAINERS_MIN_PRICE", Decimal("1")),
            max_price=dec("GAINERS_MAX_PRICE", None), min_prev_day_volume=integer("GAINERS_MIN_PREV_DAY_VOLUME", 0, 0),
            max_symbols=integer("GAINERS_MAX_SYMBOLS", 100, 1), top_n=integer("GAINERS_TOP_N", 50, 1),
            exchanges=tuple(x.strip().upper() for x in get("GAINERS_EXCHANGES").split(",") if x.strip()),
            exclude_otc=boolean("GAINERS_EXCLUDE_OTC", True), exclude_etfs=boolean("GAINERS_EXCLUDE_ETFS", False),
            exclude_warrants=boolean("GAINERS_EXCLUDE_WARRANTS", False), premarket=boolean("GAINERS_PREMARKET", False),
            afterhours=boolean("GAINERS_AFTERHOURS", False), max_quote_age=integer("GAINERS_MAX_QUOTE_AGE_SECONDS", 120, 5),
            max_alerts_per_cycle=integer("GAINERS_MAX_ALERTS_PER_CYCLE", 5, 1),
            alert_max_age=integer("GAINERS_ALERT_MAX_AGE_SECONDS", 600, 30),
            outlier_pct=dec("GAINERS_OUTLIER_PCT", Decimal("40"), Decimal("5")),
            spike_enabled=boolean("GAINERS_SPIKE_ENABLED", True), daily_tiers=tuple(g_tiers),
            daily_catchup_min_pct=dec("GAINERS_DAILY_CATCHUP_MIN_PCT", Decimal("5"), Decimal("0")),
            daily_hot_refresh_seconds=integer("GAINERS_DAILY_HOT_REFRESH_SECONDS", 60, 10),
            daily_hot_fraction=dec("GAINERS_DAILY_HOT_FRACTION", Decimal("0.5"), Decimal("0")))
        tp_channel = integer("TAKE_PROFIT_CHANNEL_ID", 0, 1, required=r_enabled)
        sl_channel = integer("STOP_LOSS_CHANNEL_ID", 0, 1, required=r_enabled)
        agg_sectors = tuple(x.strip() for x in get("RISK_AGGRESSIVE_SECTORS", "Technology,Financials,Industrials,Energy").split(",") if x.strip())
        con_sectors = tuple(x.strip() for x in get("RISK_CONSERVATIVE_SECTORS", "Healthcare,Consumer Discretionary,Utilities").split(",") if x.strip())
        stop_sell = dec("RISK_AGGRESSIVE_STOP_SELL", Decimal("-8"), Decimal("-100"))
        if stop_sell is not None and stop_sell >= 0:
            errors.append("RISK_AGGRESSIVE_STOP_SELL must be negative (e.g. -8)")
        try:
            from risk.rules import configure as _check_sectors, DEFAULT_AGGRESSIVE_STOP_SELL as _d
            _check_sectors(agg_sectors, con_sectors, stop_sell)  # validates the names; the monitor applies it again at startup
            _check_sectors()  # restore defaults: loading a config must not leave global state behind
        except ValueError as e:
            errors.append(f"RISK_*_SECTORS: {e}")
        risk = RiskConfig(
            enabled=r_enabled, take_profit_channel_id=tp_channel or 0, stop_loss_channel_id=sl_channel or 0,
            poll_interval=integer("RISK_POLL_INTERVAL_SECONDS", 60, 15),
            sync_interval=integer("RISK_PORTFOLIO_SYNC_SECONDS", 900, 60),
            max_price_age=integer("RISK_MAX_PRICE_AGE_SECONDS", 300, 5),
            rearm_buffer=dec("RISK_REARM_BUFFER_PCT", Decimal("0.5")),
            reminder_seconds=integer("RISK_REMINDER_SECONDS", 0, 0),
            discrepancy_pct=dec("RISK_DISCREPANCY_PCT", Decimal("1.0")),
            extended_hours=boolean("RISK_EXTENDED_HOURS", False),
            sector_map_file=get("SECTOR_MAP_FILE", "data/sector_map.json"),
            cost_method=cost_method, include_fees=boolean("RISK_INCLUDE_FEES", True), cost_preference=cost_pref,
            recon_tolerance_pct=dec("RECON_TOLERANCE_PCT", Decimal("0.5")),
            aggressive_sectors=agg_sectors, conservative_sectors=con_sectors, aggressive_stop_sell=stop_sell or Decimal("-8"))
        from datetime import date as _date
        c_start, c_end = get("COMPETITION_START_DATE", "2026-10-20"), get("COMPETITION_END_DATE")
        for key, val in (("COMPETITION_START_DATE", c_start), ("COMPETITION_END_DATE", c_end)):
            if val:
                try:
                    _date.fromisoformat(val)
                except ValueError:
                    errors.append(f"{key} must be YYYY-MM-DD")
        c_limit, c_warn = dec("CASH_LIMIT_PCT", Decimal("10"), Decimal("0")), dec("CASH_WARN_PCT", Decimal("8"), Decimal("0"))
        if c_limit is not None and c_warn is not None and c_warn > c_limit:
            errors.append("CASH_WARN_PCT must not exceed CASH_LIMIT_PCT")
        competition = CompetitionConfig(
            us_name=get("COMPETITION_US_NAME", "Shisa26"), start_date=c_start, end_date=c_end,
            starting_cash=dec("COMPETITION_STARTING_CASH", None, Decimal("0")), cash_limit_pct=c_limit or Decimal("10"),
            cash_warn_pct=c_warn or Decimal("8"), ranking_url=get("STOCKTRAK_RANKING_URL", "https://app.stocktrak.com/account/ranking"),
            report_dir=get("COMPETITION_REPORT_DIR", "reports"))
        earnings_channel = integer("EARNINGS_CHANNEL_ID", 0, 1)
        sec_channel = integer("SECURITY_ALERT_CHANNEL_ID", 0, 1)
        sec_reminder = integer("SECURITY_REMINDER_SECONDS", 86400, 60)
        # ---- AI assistant: a chain of hosted providers. Off unless at least one has a key; AI_ENABLED=false switches it off
        ai_flag = get("AI_ENABLED").lower()
        if ai_flag not in ("", "1", "true", "yes", "on", "0", "false", "no", "off"):
            errors.append("AI_ENABLED must be true, false or empty (empty = on when a provider key is set)")
        ai_names = tuple(dict.fromkeys(n for n in re.split(r"[,;\s]+", get("AI_PROVIDERS", ",".join(DEFAULT_AI_PROVIDERS)).lower()) if n))
        if not ai_names or not all(re.fullmatch(r"[a-z][a-z0-9_]{0,19}", n) for n in ai_names):
            errors.append("AI_PROVIDERS must be a comma-separated list of provider names (e.g. groq,gemini,openrouter)")
            ai_names = ()
        model_ok = lambda m: re.fullmatch(r"[A-Za-z0-9._:/~+-]{1,100}", m) is not None  # noqa: E731
        ai_providers: list[AIProviderConfig] = []
        for name in ai_names:
            pre, up = PROVIDER_PRESETS.get(name, {}), name.upper()
            keys = parse_keys(get(f"{up}_API_KEY"), get(f"{up}_API_KEYS"))
            base = get(f"{up}_BASE_URL", pre.get("base_url", "")).rstrip("/")
            raw_models = get(f"{up}_MODELS") or (get("AI_MODELS") if name == "openrouter" else "")  # AI_MODELS: the old OpenRouter list
            models = tuple(m for m in re.split(r"[,;\s]+", raw_models) if m) or tuple(pre.get("models", ()))
            if not keys and not pre and not (base or models):
                continue  # a custom name with nothing configured: not part of the chain, not an error
            if not (base.startswith("https://") or base.startswith(("http://localhost", "http://127.0.0.1"))):
                errors.append(f"{up}_BASE_URL must be an https:// URL" + ("" if pre else f" (custom provider {name} needs it)"))
            if not models or not all(model_ok(m) for m in models):
                errors.append(f"{up}_MODELS must be a comma-separated list of model ids" + ("" if models else f" (custom provider {name} needs it)"))
                models = models or ("?",)
            if keys:  # no key = not part of the chain (not an error: you only configure the providers you use)
                ai_providers.append(AIProviderConfig(name, base, models, keys, json_mode=boolean(f"{up}_JSON_MODE", True),
                                                     extra_body=dict(pre.get("extra_body", {}))))
        ai_budget = integer("AI_DAILY_REQUEST_BUDGET", 300, 1)
        ai_reserve_raw = get("AI_ADVICE_RESERVE")
        ai_reserve = integer("AI_ADVICE_RESERVE", 0, 0) if ai_reserve_raw else ai_budget // 3
        if ai_reserve >= ai_budget:
            errors.append("AI_ADVICE_RESERVE must be smaller than AI_DAILY_REQUEST_BUDGET (use AI_NEWS_ENABLED=false for alerts only)")
        ai_attempts = integer("AI_MAX_ATTEMPTS", 3, 1)
        if ai_attempts > 6:
            errors.append("AI_MAX_ATTEMPTS must be <= 6")
        ai = AIConfig(
            enabled=bool(ai_providers) and ai_flag not in ("0", "false", "no", "off"),
            requested=ai_flag in ("1", "true", "yes", "on"), providers=tuple(ai_providers), configured=ai_names,
            advice=boolean("AI_ADVICE_ENABLED", True), news=boolean("AI_NEWS_ENABLED", True), digest=boolean("AI_DIGEST_ENABLED", True),
            digest_daily_cap=integer("AI_DIGEST_DAILY_CAP", 30, 0) or 0,
            news_min_importance=integer("AI_NEWS_MIN_IMPORTANCE", 3, 0), daily_budget=ai_budget, advice_reserve=ai_reserve,
            per_minute=integer("AI_MAX_REQUESTS_PER_MINUTE", 15, 1), timeout=number("AI_TIMEOUT_SECONDS", 20.0, 3),
            provider_timeout=number("AI_PROVIDER_TIMEOUT_SECONDS", 7.0, 1), cooldown_seconds=number("AI_COOLDOWN_SECONDS", 60.0, 1),
            max_attempts=ai_attempts)
        dg_channel = integer("GLOBAL_DIGEST_CHANNEL_ID", 0, 1)
        dg_listed = tuple(dict.fromkeys(n for n in re.split(r"[,;\s]+", get("GLOBAL_DIGEST_REGIONS", ",".join(DIGEST_REGION_KEYS)).lower()) if n))
        for n in dg_listed:
            if n not in DIGEST_REGION_KEYS:
                errors.append(f"GLOBAL_DIGEST_REGIONS: unknown region '{n}' (use {', '.join(DIGEST_REGION_KEYS)})")
        dg_regions = tuple(n for n in dg_listed if n in DIGEST_REGION_KEYS and boolean(f"GLOBAL_DIGEST_{n.upper()}", True))
        dg_delay, dg_before = integer("GLOBAL_DIGEST_DELAY_MINUTES", 20, 0), integer("GLOBAL_DIGEST_ROLLUP_MINUTES_BEFORE_OPEN", 45, 5)
        if (dg_delay or 0) > 240:
            errors.append("GLOBAL_DIGEST_DELAY_MINUTES must be <= 240")
        if (dg_before or 0) > 600:
            errors.append("GLOBAL_DIGEST_ROLLUP_MINUTES_BEFORE_OPEN must be <= 600")
        if dg_channel and not fh_keys:
            errors.append("GLOBAL_DIGEST_CHANNEL_ID needs FINNHUB_API_KEY (the digests quote US-listed proxy ETFs through Finnhub)")
        digest = DigestConfig(channel_id=dg_channel or 0, regions=dg_regions, delay_minutes=dg_delay or 0,
                              rollup=boolean("GLOBAL_DIGEST_ROLLUP", False), rollup_minutes_before_open=dg_before or 45,
                              include_mexico=boolean("GLOBAL_DIGEST_INCLUDE_MEXICO", False))
        if errors:
            raise ConfigError("Invalid configuration: " + "; ".join(errors))
        return cls(
            token=token, guild_id=guild, channel_id=channel, authorized_user_id=authorized,
            whitelist_all=boolean("WHITELIST_ALL_COMMANDS", False),
            db_path=get("DATABASE_PATH", "data/bot.db"), news_interval=news_i,
            sync_interval=int(sync_h * 3600), log_level=level, relevance_threshold=threshold,
            max_article_age_hours=age, delivery_batch_size=batch, delivery_delay=delay,
            stocktrak_mode=mode, stocktrak_portfolio_url=get("STOCKTRAK_PORTFOLIO_URL"),
            stocktrak_watchlist_url=get("STOCKTRAK_WATCHLIST_URL"),
            stocktrak_profile_dir=Path(get("STOCKTRAK_PROFILE_DIR", "data/browser_profile")),
            stocktrak_headless=boolean("STOCKTRAK_HEADLESS", True),
            csv_dir=Path(get("STOCKTRAK_CSV_DIR", "data/import")),
            sec_user_agent=sec_ua,
            enable_sec=boolean("ENABLE_SEC", True), enable_yahoo=boolean("ENABLE_YAHOO", False),
            extra_feeds=tuple(extra), http_contact=contact, http_timeout=timeout, http_retries=retries,
            sec_forms=forms, sec_endpoint=endpoint, gainers=gainers, risk=risk, competition=competition,
            security_channel_id=sec_channel or 0, security_reminder_seconds=sec_reminder,
            finnhub_api_key=fh_key, finnhub_base_url=fh_base.rstrip("/"), finnhub_calls_per_minute=fh_cpm or 50,
            finnhub_delayed=boolean("FINNHUB_DELAYED", False), finnhub_quote_ttl=fh_ttl,
            stocktrak_transactions_url=get("STOCKTRAK_TRANSACTIONS_URL"), stocktrak_timezone=tzname,
            finnhub_api_keys=fh_keys, ai=ai, earnings_channel_id=earnings_channel or 0, digest=digest,
        )


class LiveConfig:
    """Read-only view that always forwards to `services.cfg`. Slash-command handlers hold this instead of a Config copy, so
    a /reload (which replaces `services.cfg`) is seen by commands that were registered before it."""
    __slots__ = ("_services",)

    def __init__(self, services) -> None:
        object.__setattr__(self, "_services", services)

    def __getattr__(self, name: str):
        return getattr(self._services.cfg, name)

    def __setattr__(self, name: str, value) -> None:
        raise AttributeError("the live configuration is read-only")


def live_cfg(services) -> LiveConfig:
    return LiveConfig(services)
