# Changelog

Feature levels of the bot, as they were introduced.

## v6 - trader-grade AI prompts and global market-close digests
- Prompts (`PROMPT_VERSION` 2026-12-12.1, logged on every AI line): a shared compact PLAYBOOK (~440 tokens) in the advice, news and
  digest prompts; anchored examples; injection hardening (all external text quoted as data). Advice now also gets PUBLIC context:
  days left and phase (from `COMPETITION_END_DATE`, never hard-coded), US market state, today's change of the stock / sector ETF /
  SPY, the latest global-digest summary, and the public leaderboard gap rounded to 0.5 point (the only ranking data used). Optional
  `risk_note` and `time_horizon` in the advice. The news prompt still does not say held vs watched (privacy).
- Global market-close digests, one per region (Oceania, Asia, Europe, Africa, South America), DST-aware, weekends and holidays
  skipped (coarse calendar, documented in `digest/calendar.py`). Numbers are US-listed proxy-ETF changes, shown only when the quote
  was traded after the region's close, else n/a. AI spillover view never supplies figures (invented numbers are dropped).
  `GLOBAL_DIGEST_CHANNEL_ID` (empty = off), per-region switches, optional morning roll-up, `/global digest REGION`, `/reload` step.
- New table `global_digests` (migration), `AI_DIGEST_ENABLED`, `AI_DIGEST_DAILY_CAP`. `.env.example` added.
- `tests/test_prompts.py`, `tests/test_digest.py`, `scripts/ai_prompt_lab.py`.

## v5 - `/reload` and a reliable AI provider chain
- `/reload` (authorized user only, ephemeral reply): reloads `.env` (with override), config, stocks data (tracked tickers, gainers
  universe, SEC ticker map, sector map and their caches), risk rules, the AI chain, the Finnhub client, the StockTrak adapter and
  scheduler timing without restarting. Everything is validated first and swapped in all at once; any failure keeps the old state
  running and is reported (a failing commit is rolled back). No secret is ever shown or logged. Still needs a restart: Discord
  token, server ID, database path, switching the risk / gainers monitors on or off. New `reloader.py`, `discord_app/reload_commands.py`.
- AI reliability: the single OpenRouter client is replaced by a provider chain (`AI_PROVIDERS`, default Groq -> Gemini ->
  OpenRouter `:free`; any OpenAI-compatible provider can be added in `.env`). Timeout, HTTP 429, 5xx or an unparseable reply fall
  through to the next provider; JSON mode where supported, a tolerant parser and one "reply with only valid JSON" retry; per-provider
  timeout (`AI_PROVIDER_TIMEOUT_SECONDS`, 7 s) inside one shared deadline (`AI_TIMEOUT_SECONDS`, 20 s); a provider rests after a 429.
  Fixes the old outer timeout that cut the first attempt off at the same moment it expired, so fail-over never ran.
- `/reload` also wakes a sleeping risk / gainers poll loop when its poll interval changed, so the new interval applies at once
  (same task, no duplicate; a running cycle finishes first and a failure backoff is kept).
- One log line per AI call (provider used, fallbacks and reasons, no secrets); `/ai status` shows each provider;
  `python bot.py --check-ai` now tests host reachability from the server and times a real request.
- Slash-command handlers follow the reloaded config; scheduler intervals are read live (`Scheduler.reschedule()`).
- Gemini preset sends `reasoning_effort: low` (Gemini 3 models think at medium by default, which is slow).
- New settings in `.env.example`, `scripts/configure_env.py` (key checks for every provider) and the README. Defaults changed:
  `AI_TIMEOUT_SECONDS` 15 -> 20 (whole chain), `AI_DAILY_REQUEST_BUDGET` 40 -> 300 (all providers together).

## v4 - AI assistant and multiple API keys
- Optional OpenRouter AI (off without a key; advice only): SELL / HOLD / TRIM second opinion on stop-loss, stop-gain and
  reminder alerts; translation, summary, bullish/bearish/neutral marker and impact score on important news.
- Private position details are never sent; a failing AI never changes or delays alerts and news.
- Several keys for OpenRouter (`OPENROUTER_API_KEYS`) and Finnhub (`FINNHUB_API_KEYS`) with automatic fail-over.
- `/ai status`, `python bot.py --check-ai`; new `ai_results` / `ai_usage` tables (migration 8).
- Added the missing `.gitignore` and `.env.example`.
- `EARNINGS_CHANNEL_ID`: earnings news (earnings headlines and 8-K Item 2.02 filings) is posted in its own channel; other
  news stays in the news channel. `/help` now lists `/ai status` and mentions the earnings channel.
- Alert/news messages are leaner: removed the "Position data", "Suggested action", "Price source" fields, the
  "Monitoring only" footer and the AI impact/estimate notes. Times are now Discord relative timestamps ("5 minutes ago",
  exact time on hover) and "Data freshness" shows how long ago the price/quote was taken (risk and gainer alerts, news "Published").

## v3 - Competition intelligence
- `python -m competition`: ranking snapshots, analytics, 10/90 cash rule, trade tracker, HTML/CSV/XLSX reports.
- `python -m stocktrak scan | export` for inspecting StockTrak pages and downloading exports.

## v2 - Finnhub and transaction intelligence
- Finnhub replaces the previous market-data provider.
- StockTrak transaction import, cost-basis calculation (average / FIFO) and reconciliation.
- `/portfolio` and `/api` commands.

## v1.3 - Server security and risk management
- Unauthorized-server detection with a review button.
- Take-profit / stop-loss alerts per strategy (`/risk` commands).

## v1.2 - Top-gainer alerts
- Spike alerts (rolling window) sent to a separate channel; `/gainers` commands.

## v1.1 - Feed fetching and health
- Hardened HTTP fetch layer, strict feed parsing, SEC EDGAR adapter, per-source health reporting.

## v1.0 - Initial release
- StockTrak holdings/watchlist import, news polling, relevance matching, Discord delivery.
