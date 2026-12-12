# StockTrak Discord Bot

A Discord bot for [StockTrak](https://www.stocktrak.com/) users. It imports the stocks you hold or watch,
posts relevant news about them to a Discord channel, optionally sends take-profit / stop-loss and price-spike
alerts, and includes a command-line toolkit for analysing a StockTrak competition.

The bot is **read-only**: it never places trades and never changes anything in your StockTrak account.

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Quick start](#quick-start)
- [Usage](#usage)
  - [Bot command-line options](#bot-command-line-options)
  - [Slash commands](#slash-commands)
  - [Reloading without a restart (`/reload`)](#reloading-without-a-restart-reload)
  - [Importing your stocks](#importing-your-stocks)
  - [Competition toolkit](#competition-toolkit)
  - [StockTrak page scanner and exporter](#stocktrak-page-scanner-and-exporter)
  - [Helper scripts](#helper-scripts)
- [How it works](#how-it-works)
- [AI assistant (advice only)](#ai-assistant-advice-only)
- [Global market-close digests](#global-market-close-digests)
- [Configuration](#configuration)
- [Troubleshooting](#troubleshooting)
- [Project structure](#project-structure)
- [Development and tests](#development-and-tests)
- [Known limitations](#known-limitations)
- [Security considerations](#security-considerations)

## Features

- **Stock import** from CSV/TXT files or from your logged-in StockTrak browser session (Playwright). Holdings,
  watchlist and transaction history are stored in a local SQLite database.
- **News monitor**: polls CNBC and PR Newswire feeds, SEC EDGAR filings (8-K by default) per tracked stock, and any
  extra RSS/Atom feeds you configure. Only articles that pass a deterministic relevance score are posted.
  Duplicates are suppressed, failed deliveries are retried, and per-source health is tracked.
- **Top-gainer alerts** (opt-in): rolling-window price spikes and daily-gain tiers, posted to a separate channel.
  Market data comes from [Finnhub](https://finnhub.io/).
- **Portfolio risk alerts** (opt-in): take-profit / stop-loss assessments and thresholds per strategy
  (aggressive / conservative), based on your real cost basis reconstructed from StockTrak transactions.
- **AI assistant** (opt-in, a fail-over chain of free providers: Groq, Gemini, OpenRouter; advice only): a SELL / HOLD / TRIM second opinion inside stop-loss,
  stop-gain and reminder alerts, and translation, summary, bullish/bearish/neutral marker and impact score on important
  news. It never trades and never changes your rules; if it fails, alerts and news arrive exactly as before.
  See [AI assistant](#ai-assistant-advice-only).
- **Server security**: any server the bot is in other than your authorized server is flagged and reported with a
  review button.
- **Competition toolkit** (`python -m competition`): ranking snapshots, analytics, the 10/90 cash rule, a trade
  tracker and HTML / CSV / Excel reports.
- **Page scanner and exporter** (`python -m stocktrak`): inspects the structure of StockTrak pages and downloads
  transaction / ranking exports through your own logged-in session.

## Requirements

| Item | Details |
|---|---|
| Python | 3.12 or newer (the test suite was run on 3.12) |
| Operating system | Developed for Windows 11 (the `scripts/*.ps1` helpers use PowerShell). The Python code and the unit tests also run on Linux. |
| Discord | An application with a bot token (no privileged intents needed) and a server where you can add the bot |
| Finnhub API key | Only needed when `RISK_ENABLED=true` or `GAINERS_ENABLED=true` ([free key](https://finnhub.io/)) |
| Contact email | Required by SEC EDGAR's fair-access policy for the SEC news source (`HTTP_CONTACT` / `SEC_USER_AGENT`) |
| Chromium for Playwright | Only needed for the browser import, `--stocktrak-login`, `python -m stocktrak` and `download-ranking` |

Python dependencies (see `requirements.txt`): `discord.py`, `python-dotenv`, `playwright`, `beautifulsoup4`,
`tzdata`, plus the optional `lxml` (recovers complete entries from damaged feeds) and `openpyxl` (Excel reports and
reading `.xlsx` exports).

## Installation

### 1. Create the Discord bot

1. Open the [Discord developer portal](https://discord.com/developers/applications) and create a **New Application**.
2. Under **Bot**, click **Reset Token** and copy the token. It goes only into your `.env` file.
3. Leave all three privileged intents **off**.
4. Invite the bot to your server with this URL (replace `APP_ID` with the Application ID). The permissions value
   19456 is View Channel + Send Messages + Embed Links:

   ```
   https://discord.com/oauth2/authorize?client_id=APP_ID&scope=bot%20applications.commands&permissions=19456
   ```
5. Make sure the bot's role can see and post in every channel you configure.
6. Enable Discord's *Developer Mode* (User Settings -> Advanced) so you can right-click servers, channels and users
   and choose **Copy ID**.

### 2. Get the code and install dependencies

Windows (PowerShell):

```powershell
git clone <repository-url> stocktrak-discord-bot
cd stocktrak-discord-bot
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium      # only for the browser features
```

Linux / macOS:

```bash
git clone <repository-url> stocktrak-discord-bot
cd stocktrak-discord-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium      # only for the browser features
```

### 3. Configure

```bash
cp .env.example .env          # Windows: Copy-Item .env.example .env
```

Edit `.env` and set at least:

| Variable | Value |
|---|---|
| `DISCORD_BOT_TOKEN` | the bot token |
| `AUTHORIZED_GUILD_ID` (or `DISCORD_GUILD_ID`) | ID of your Discord server |
| `DISCORD_CHANNEL_ID` | ID of the channel that receives news |
| `EARNINGS_CHANNEL_ID` | *(optional)* channel for earnings news; empty = earnings stay in the news channel |
| `AUTHORIZED_USER_ID` | your Discord user ID (recommended; otherwise the server owner is the administrator) |
| `HTTP_CONTACT` | your email address, sent in the User-Agent (needed for SEC EDGAR) |

All other settings have defaults; see [Configuration](#configuration). `.env` is git-ignored and must never be
committed.

## Quick start

1. Put your holdings in `data/import/portfolio.csv` (create the folder if needed), see
   [Importing your stocks](#importing-your-stocks). A bare list of tickers in `data/import/watchlist.txt` also works.
2. Check that the import works:

   ```bash
   python bot.py --sync-once
   ```
3. Check that the news feeds respond:

   ```bash
   python bot.py --check-sources
   ```
4. Start the bot:

   ```bash
   python bot.py
   ```
5. In Discord, run `/testnews` (sends a clearly marked test embed), then `/status` and `/sources`.

Slash commands are registered automatically for your server at startup.

## Usage

### Bot command-line options

```
python bot.py [--stocktrak-login] [--inspect-stocktrak] [--sync-once] [--check-finnhub] [--check-sources] [--check-ai]
```

| Option | What it does |
|---|---|
| *(none)* | Runs the bot. Exit code 2 means the configuration is invalid (the problems are printed). |
| `--stocktrak-login` | Opens a visible browser on the saved profile so you can log in to StockTrak yourself (MFA / CAPTCHA included). Press Enter in the terminal when you are logged in. No password is stored. |
| `--inspect-stocktrak` | Prints the table headers of your configured StockTrak pages, to help when the browser import does not parse a page. |
| `--sync-once` | Runs a single import and prints the result: holdings, watchlist, stored transactions, risk positions and reconciliation notes. |
| `--check-finnhub` (alias `--check-gainers`) | Probes the Finnhub endpoints available on your plan and fetches sample quotes. The API key is never printed. |
| `--check-ai` | Run it **on the server**: tests that this machine can reach every AI provider host (and that each key is accepted), then sends ONE small timed request through the chain. Keys are never printed. |
| `--check-sources` | Requests every general news feed and every tracked SEC source and reports status, size and parse result. |

Example `--sync-once` output:

```
Imported 2 holdings and 1 watchlist stocks (3 unique).
  AAPL     Apple Inc                      portfolio=1 watchlist=0
  MSFT     Microsoft                      portfolio=1 watchlist=0
  TSLA                                    portfolio=0 watchlist=1
Stored transactions: 3
  position MSFT   qty=5.0 cost basis=300.0 entry=300.000000 source=transactions recon=reconciled
  RECON AAPL [qty_mismatch] StockTrak shows 10.0 shares but the transaction history reconstructs 6: ...
```

`recon` shows whether the displayed holdings match the position rebuilt from your transactions. See
[Cost basis and reconciliation](#cost-basis-and-reconciliation).

### Slash commands

All replies are ephemeral (visible only to the caller). Commands only work in the configured server.
"Authorized user" means `AUTHORIZED_USER_ID` (or the server owner when it is unset). With
`WHITELIST_ALL_COMMANDS=true`, every command requires the authorized user.

| Command | Who | Description |
|---|---|---|
| `/stocks` | everyone | List tracked stocks |
| `/news [ticker]` | everyone | Recent stored articles |
| `/help` | everyone | Explain the commands (lists every command, including `/ai status`, and the earnings channel) |
| `/sync` | authorized user | Re-import holdings and watchlist from StockTrak |
| `/stock add TICKER [company]` | authorized user | Track a ticker manually. Providing the company name improves matching, because a bare ticker alone is deliberately not enough to trigger a post |
| `/stock remove TICKER` | authorized user | Stop tracking a ticker |
| `/status` | authorized user | Health and statistics |
| `/sources` | authorized user | News sources and their health |
| `/testnews [ticker]` | authorized user | Send a clearly labelled TEST alert to the news channel |
| `/gainers top`, `/gainers check SYMBOL` | everyone | Top gainers currently monitored; five-minute change for one symbol |
| `/gainers status`, `/gainers config` | authorized user | Market session, data source, last poll, errors; non-secret settings |
| `/portfolio show` | authorized user | Positions with entry price, price, P/L, return and strategy |
| `/portfolio transactions SYMBOL` | authorized user | Transaction history for one stock |
| `/portfolio check SYMBOL` | authorized user | Entry price, current price, return, thresholds and risk status |
| `/portfolio sync` | authorized user | Refresh holdings and transactions, then recalculate risk |
| `/risk rules` | everyone | The configured take-profit / stop-loss rules |
| `/risk portfolio`, `/risk check TICKER`, `/risk status` | authorized user | Holdings and risk state; one holding; sync, data freshness, unclassified holdings and errors |
| `/risk classify TICKER VALUE` | authorized user | Set a holding's strategy or sector manually (`aggressive`, `conservative`, a sector name, or `clear`) |
| `/risk sync` | authorized user | Refresh holdings and recalculate risk states |
| `/api status` | authorized user | Finnhub connection, rate usage, freshness and recent errors |
| `/ai status` | authorized user | AI assistant on/off, requests used today vs budget, each provider's health and cooldown (never shows keys) |
| `/reload` | authorized user | Reload `.env`, config, stocks data, risk rules, AI chain, market-data client and scheduler timing without restarting (reply is private). See below |
| `/security status`, `servers`, `review`, `leave GUILD_ID` | authorized user | Server-security overview, memberships, pending events, and leaving an unauthorized server (with confirmation) |

The `/gainers`, `/portfolio` and `/risk` commands answer that the feature is not enabled unless `GAINERS_ENABLED` /
`RISK_ENABLED` are set to `true`. No command changes settings: edit `.env` and run `/reload` (or restart the bot).

### Reloading without a restart (`/reload`)

`/reload` applies a changed `.env` and refreshed stocks data to the running bot. **Who:** only the authorized user
(`AUTHORIZED_USER_ID`, or the server owner when that is empty) in the authorized server, the same check as the other
admin commands; the reply is ephemeral and never shows a secret (only variable *names*, counts and what changed).

**What it reloads**

| Part | What happens |
|---|---|
| `.env` and config | Re-read with override (changed values replace old ones, deleted ones disappear). Every object that kept a copy of the config (scheduler, sender, monitors, security, HTTP client, command handlers) gets the new one; log level and secret masking are refreshed |
| Stocks | Tracked tickers and holdings are re-read from the database, the gainers universe file, `data/sec_company_tickers.json` (ticker-to-CIK map) and the sector map are re-parsed, and caches built from them are dropped |
| Risk rules | Aggressive / conservative sector lists and the aggressive stop-loss sell trigger |
| AI | The provider chain (keys, order, models, timeouts, budgets) is rebuilt when its settings changed |
| Market data | The Finnhub client (keys, rate budget, quote cache) is rebuilt only when its settings changed |
| Sources | StockTrak adapter settings; news sources (rebuilt on every news cycle anyway) are validated |
| Scheduler | Changed sync / news intervals are applied immediately by waking the sleeping loops (no cancelled cycle, no duplicate job). Risk and gainers poll loops are woken the same way (a running cycle finishes first; a failure backoff, e.g. after a 429, is kept) |

**All or nothing.** Everything is parsed and validated first. Only if every step succeeds is the new state swapped in, in one
step; on any failure (bad `.env`, damaged JSON, a crash) the old state keeps running, the error is logged and reported, and
a failure while swapping is rolled back. Two `/reload`s cannot run at once.

**Limitations: these still need a restart** (the reply lists any you changed, and keeps their running value): `DISCORD_BOT_TOKEN` and the connected gateway session, `DISCORD_GUILD_ID` / `AUTHORIZED_GUILD_ID` (commands are registered per server at startup), `DATABASE_PATH` (the SQLite connection is open), and switching `RISK_ENABLED` / `GAINERS_ENABLED` on or off. `/reload` does not import StockTrak CSV files (use `/sync` or `/portfolio sync`), does not re-login to StockTrak, and a started AI request keeps using the chain it began with. The AI part is checked by configuration only: use `/ai status` or `--check-ai` for live health.

### Importing your stocks

The bot reads holdings from the directory `STOCKTRAK_CSV_DIR` (default `data/import/`) or from your browser session,
depending on `STOCKTRAK_MODE`:

| `STOCKTRAK_MODE` | Behaviour |
|---|---|
| `csv` | Files only |
| `browser` | Scrape your StockTrak pages with the saved login session |
| `auto` (default) | `browser` if the page URLs are configured, otherwise `csv` |

**File import.** Files in `data/import/`; either `portfolio` or `watchlist` may be missing, but not both
(unless a transaction history is present, in which case holdings are derived from it):

| File | Format |
|---|---|
| `portfolio.csv` | Needs a `Symbol` or `Ticker` column. Optional: company/name, quantity, average price, current price, sector (several header spellings are accepted). Title lines before the header are skipped. |
| `portfolio.txt`, `watchlist.txt` | One ticker per line (comma / space separated also works) |
| `watchlist.csv` | Same as `portfolio.csv` |
| `transactions.csv` | StockTrak transaction-history export, for example columns `Symbol, TransactionType, CompanyName, Exchange, Quantity, FXRate, Currency, SecurityType, Price, Amount, CreateDate`. Non-trade rows (dividends, fees) are ignored. |

**Browser import.**

1. `python bot.py --stocktrak-login` and log in by hand.
2. In `.env` set `STOCKTRAK_PORTFOLIO_URL`, `STOCKTRAK_WATCHLIST_URL` and `STOCKTRAK_TRANSACTIONS_URL` to the page
   addresses copied from your browser, and set `STOCKTRAK_MODE=browser`.
3. `python bot.py --inspect-stocktrak` shows the table headers found on those pages, then
   `python bot.py --sync-once` runs the import.

The parser looks for any HTML table with a `Symbol` / `Ticker` header. If a page is rendered differently, use the
file import instead. When the session has expired, `/sync` asks you to log in again. An import that looks
suspiciously empty never wipes existing data. Manually added stocks are never overwritten by a sync; removing an
imported stock disables it until it leaves and re-enters StockTrak.

### Competition toolkit

```
python -m competition <command>
```

The toolkit uses the same `.env` and database as the bot, so a valid configuration (see
[Installation](#3-configure)) is required. Everything is computed only from data you imported; missing data is
shown as "n/a" and listed under "limitations" in the report.

| Command | Description |
|---|---|
| `import-ranking FILE [--date YYYY-MM-DD]` | Store a ranking export (CSV or XLSX) as a snapshot. History is never overwritten; identical rows are stored once. |
| `import-transactions FILE` | Store a transaction-history CSV (idempotent). |
| `import-cash FILE` | Store a cash history (`date,cash` with dates as `YYYY-MM-DD`), the authoritative source for the 10/90 rule. |
| `download-ranking [--date YYYY-MM-DD]` | Download the ranking export through your logged-in browser session and import it. Looks for an Export / Excel / CSV / Download control on `STOCKTRAK_RANKING_URL`; if none is found it says so and you import manually. |
| `report [--out DIR]` | Write `reports/<timestamp>/dashboard.html`, CSV files and `competition_report.xlsx` (needs `openpyxl`). `reports/dashboard.html` is always the newest copy. |
| `status` | Text summary |

The ranking parser expects the columns `UserName, Value, Rank, PctReturn, SharpeRatio, CreateDate, TradesMade, UserID,
Alpha, Beta, IsActive`. Unknown columns are preserved, numbers are never rescaled. Set `COMPETITION_US_NAME` to your
own name as it appears in the ranking.

**Snapshot date.** `--date` wins. Otherwise a single shared `CreateDate` is used, then per-row `CreateDate` if the
file clearly contains several days, then a date in the file name (for example `Ranking_2026-10-30.csv`), and
finally today's date with a warning.

Example:

```
$ python -m competition import-ranking ranking.csv
Read 3 competitor row(s) from ranking.csv: 3 new, 0 already stored.
Snapshot date(s): 2026-11-03  (decided by: CreateDate (single date in the file))
Columns used: user_id<-UserID, username<-UserName, value<-Value, rank<-Rank, ...
Team-A in this file: rank 2, value 1040000.00

$ python -m competition status
Snapshots: 2 (2026-11-03 to 2026-11-04)
Team-A: rank 1 of 3, value 1055000.00, ahead of 2 / behind 0 competitors
  threat HIGH: Team-B (rank 2) behind by 5,000
Stored transactions: 0 | cash history rows: 2
```

**Analytics** include daily rank and value change, gap to us, how much a competitor must gain to overtake us (and
vice versa), closing rate, snapshots until overtake, gainers / losers and a threat level. A competitor behind us is
HIGH if projected to pass us within 5 snapshots or within 1 % of our value, MEDIUM within 20 snapshots or 3 %, otherwise
LOW; competitors already ahead are AHEAD.

**10/90 cash rule.** `daily cash % = cash / total portfolio value`; the average of the daily percentages is compared
with `CASH_LIMIT_PCT` (10) and `CASH_WARN_PCT` (8): COMPLIANT below the warning level, WARNING between warning and
limit, VIOLATION above the limit. Cash comes from `import-cash`; otherwise it is reconstructed from transactions
only if `COMPETITION_STARTING_CASH` is set. With `COMPETITION_END_DATE` set, the report also projects the maximum
average cash percentage still available.

**Trade tracker.** From stored transactions: realized P/L per sale, win rate, average win / loss, best / worst
trades, holding period and trading frequency. Competitors' individual trades are not available, only their
`TradesMade` count.

### StockTrak page scanner and exporter

```
python -m stocktrak scan   [--start URL] [--max-pages N] [--depth N] [--delay SECONDS] [--redact TEXT]
                           [--raw-samples] [--save-html] [--headed]
python -m stocktrak export [transactions] [ranking] [portfolio] [--import] [--headed]
```

Both commands use the browser session saved by `python bot.py --stocktrak-login`. Close that browser window first:
only one browser can use the profile at a time.

- **`scan`** is read-only. It loads a small number of pages (default: at most 25, depth 2, 2 seconds apart),
  never clicks, types, submits or downloads, and skips links that look like logout, trade, order or payment
  actions. It writes `scan_report.md` and `scan.json` (plus a zip) to `data/stocktrak_scan/<timestamp>/`. Sample
  values are format-masked (use `--raw-samples` to keep real values), emails and long numbers are always redacted,
  and `--redact TEXT` blanks anything else you name (repeatable). Review the report before sharing it.
- **`export`** opens each page, finds the export control, saves the download under `data/stocktrak_exports/`,
  validates it with the same parsers the bot uses and publishes `data/import/transactions.csv` (an `.xlsx` is
  converted; needs `openpyxl`). With `--import` the files are also stored in the database. The default targets are
  `transactions` and `ranking`. To pin the exact clicks for a page, create `data/stocktrak_export.json`:

  ```json
  {"transactions": {"steps": ["text=Export", "text=Excel"]}, "ranking": {"steps": ["css=#exportButton"]}}
  ```

  Steps are Playwright selectors; the last one must trigger the download.

### Helper scripts

| Script | Description |
|---|---|
| `scripts/run.ps1` | Windows: runs `bot.py` from `.venv` and restarts it after a crash (stops on configuration errors, exit code 2) |
| `scripts/daily_competition.ps1` | Windows: runs `python -m competition download-ranking`, then `report` (falls back to stored data when the download fails). Suitable for Task Scheduler |
| `scripts/build_universe.py [--out FILE] [--extra FILE]` | Rebuilds `data/universe.txt` (the symbols scanned for top-gainer alerts) from the public S&P 500 constituents list. Symbols you add below the line `# --- my additions ---` are preserved. Needs internet access. |
| `scripts/configure_env.py SOURCE [--target FILE] [--dry-run]` | Merges another env file into `.env`: backs up the existing file, never replaces a real credential with an empty value, validates the result with the application's own loader, and prints only variable names. Note that the validation expects `FINNHUB_API_KEY` and `AUTHORIZED_USER_ID` to be present. |

To keep the bot running on Windows, register `scripts\run.ps1` as a task that starts at logon (adjust the path):

```powershell
$a = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-WindowStyle Hidden -File C:\path\to\stocktrak-discord-bot\scripts\run.ps1"
$t = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName "StockNewsBot" -Action $a -Trigger $t -RunLevel Limited
```

## How it works

### Earnings channel

Set `EARNINGS_CHANNEL_ID` and earnings news is posted **only** there, while all other news keeps going to
`DISCORD_CHANNEL_ID`. An item counts as earnings when either:

- it is categorised *Earnings* (headline mentions earnings, quarterly results, Q1-Q4 results/revenue, a revenue beat/miss or
  EPS), or
- it is an SEC **8-K that reports Item 2.02** (Results of Operations and Financial Condition, the item companies use for
  earnings releases). The headline shows only the first item, so the full item list in the filing summary is checked too,
  and such filings are stored with the category *Earnings* instead of *SEC Filing*.

Other 8-K items (for example 5.02 leadership changes or 8.01 other events) stay in the news channel. `/testnews` always
posts to the news channel. If the earnings channel is missing or the bot lacks permission there, the bot logs a warning and
posts the earnings item in the news channel instead of losing or endlessly retrying it. The bot needs View Channel, Send
Messages and Embed Links in the earnings channel; it is checked at startup. Articles already stored before you set this are
routed by the same rule when they are delivered. Earnings items are still eligible for the AI assistant.

### News relevance

A deterministic score decides whether an article is posted (no paid APIs): a ticker tag such as `$AAPL`,
`NASDAQ: AAPL` or `(AAPL)` +4, the company name in the headline +4 (in the summary +2/+3), the uppercase ticker in
the headline +2, a material keyword +1. An article is posted when the score reaches `RELEVANCE_THRESHOLD` (4).
Common-word tickers (ALL, ONE, NOW ...) and everyday-word company names (Target, Block ...) need corroboration, roundups
naming more than three tracked stocks only in the body are dropped, and SEC filings fetched per ticker count as
explicit. Duplicates are removed by canonical URL, normalized headline hash and headline similarity (0.8 or more over
72 hours). When unsure the matcher skips, so some articles are missed.

### Delivery and reliability

Articles are stored before delivery. Failed deliveries retry with exponential backoff (6 attempts, then
`abandoned`). Backlogs go out `DELIVERY_BATCH_SIZE` at a time and articles older than `MAX_ARTICLE_AGE_HOURS` are
expired instead of flooding the channel. Delivery is at-least-once: a crash between Discord accepting a message and
the database update can repost one article. Feeds use ETag / Last-Modified, per-source exponential backoff (up to 6
hours) and `robots.txt`.

Source health shown by `/sources` and `/status`: *healthy* (last poll produced a valid, fully parsed feed),
*degraded* (1-2 failures or only a recoverable subset) and *unavailable* (3 or more failures).

### Top-gainer alerts

Enabled with `GAINERS_ENABLED=true`; they use their own asyncio tasks and channel (`TOP_GAINERS_CHANNEL_ID`), so a
market-data outage does not affect the news tasks. Finnhub has no market-wide movers endpoint, so symbols are found by
scanning a universe: `GAINERS_UNIVERSE_FILE` (default `data/universe.txt`, see `scripts/build_universe.py`), tracked
stocks and held positions, `GAINERS_SCAN_PER_CYCLE` symbols per cycle (each costs one API call). A missing universe
file is tolerated: only tracked stocks and positions are scanned. Alerts therefore cover the symbols you give it, not
the whole market.

- **Spike alert**: change = (current - reference) / reference, where the reference is the stored observation at or
  before `now - GAINERS_WINDOW_SECONDS` (within `GAINERS_REFERENCE_TOLERANCE_SECONDS`), from the same trading date and
  session. An alert fires at `GAINERS_SPIKE_PCT` or more. A symbol must already have been observed for a full
  window before a spike can alert. Stale quotes, invalid prices and single-tick outliers are rejected. A
  per-symbol cooldown applies (`GAINERS_COOLDOWN_SECONDS`).
- **Daily tiers** (`GAINERS_DAILY_TIERS`, for example `1,3,5,10`): one alert per symbol per day each time a higher
  tier is reached versus the previous close.
- **Market hours** are computed for `America/New_York` (DST-aware, NYSE holidays and early closes). Pre-market and
  after-hours are off unless `GAINERS_PREMARKET` / `GAINERS_AFTERHOURS` are `true`. Nothing is polled when the market
  is closed.
- The tolerance must be at least the poll interval and smaller than the window, otherwise the bot refuses to start.
  Example for "1 % in one minute": `GAINERS_SPIKE_PCT=1`, `GAINERS_WINDOW_SECONDS=60`,
  `GAINERS_POLL_INTERVAL_SECONDS=30`, leaving the tolerance empty.

### Cost basis and reconciliation

Entry prices come from your transaction history (`STOCKTRAK_TRANSACTIONS_URL` or `transactions.csv`): the weighted
average of actual execution prices, optionally including buy fees (`RISK_INCLUDE_FEES`). `COST_BASIS_METHOD=average`
keeps the average unchanged on partial sales; `fifo` consumes the oldest lots. Fully closed positions are cleared,
and sells beyond the held quantity or short positions are flagged rather than guessed.

Reconciliation compares the displayed holdings with the rebuilt position (`/risk status`, `/portfolio check`):

| Status | Meaning |
|---|---|
| `reconciled` / `cost_differs` | Same quantity; transactions are used and the displayed average is compared |
| `qty_mismatch` | Different quantity; StockTrak's figures are used and flagged |
| `no_transactions` | No history; StockTrak's average is used and marked unverified |

`COST_BASIS_PREFERENCE=stocktrak` makes StockTrak's displayed average win. Figures are labelled "locally
calculated".

### Portfolio risk alerts

Enabled with `RISK_ENABLED=true` (needs `FINNHUB_API_KEY`, `TAKE_PROFIT_CHANNEL_ID` and `STOP_LOSS_CHANNEL_ID`).
Holdings are re-imported every `RISK_PORTFOLIO_SYNC_SECONDS` and after each sync command; prices are polled every
`RISK_POLL_INTERVAL_SECONDS`. `return % = (price - cost basis) / cost basis x 100`, measured against the cost basis,
never the daily change. Boundaries are inclusive.

| Strategy | Take-profit assessment / sell | Stop-loss assessment / sell |
|---|---|---|
| Aggressive | +8 % to below +11 % / +11 % or more | -6 % to above -8 % / -8 % or worse |
| Conservative | +4 % to below +7 % / +7 % or more | -2 % to above -5 % / -5 % or worse |

By default the aggressive sectors are Technology, Financials, Industrials and Energy; the conservative sectors are
Healthcare, Consumer Discretionary and Utilities (`RISK_AGGRESSIVE_SECTORS`, `RISK_CONSERVATIVE_SECTORS`). All other
sectors, including Consumer Staples, are *unclassified*: they are listed in `/risk status` and never alerted. The
aggressive stop-loss sell trigger can be changed with `RISK_AGGRESSIVE_STOP_SELL`.

A holding's sector is taken from, in order: a manual override (`/risk classify`), the sector exported by StockTrak,
your `SECTOR_MAP_FILE` (copy `sector_map.example.json` to `data/sector_map.json` and verify each entry), and a
Finnhub industry mapping when it is unambiguous.

Alerts need a fresh price (at most `RISK_MAX_PRICE_AGE_SECONDS` old), a positive cost basis and a classified sector;
otherwise the position is flagged and nothing is sent. Alerts are sent only on escalation (new assessment, new
threshold, or a direct jump past the threshold). A level re-arms only after the return falls `RISK_REARM_BUFFER_PCT`
points back across the boundary; `RISK_REMINDER_SECONDS` (0 = off) adds periodic reminders. Take-profit alerts go
to `TAKE_PROFIT_CHANNEL_ID`, stop-loss alerts to `STOP_LOSS_CHANNEL_ID`. There is no code path that trades.

### Server security

The authorized server is `AUTHORIZED_GUILD_ID` (falling back to `DISCORD_GUILD_ID`). When the bot joins any other
server, and in a sweep at startup, that server is recorded in the database and reported to
`SECURITY_ALERT_CHANNEL_ID` with a **Review Unauthorized Server** button. The bot never posts in or changes anything
in a foreign server; the only action it can take there is leaving, after confirmation. The button and all `/security`
commands are re-checked server-side: only `AUTHORIZED_USER_ID`, acting in the authorized server, is accepted. A
single reminder is sent per `SECURITY_REMINDER_SECONDS` while an event is pending; failed alert deliveries are retried
every 5 minutes.

## AI assistant (advice only)

An optional assistant that uses a **chain of free hosted providers**, tried in order: by default [Groq](https://groq.com/)
first, then Google Gemini, then OpenRouter `:free` models. It is **off unless you add at least one key**.

**What it will never do:** place a trade, change a threshold, override a classification or touch your positions. The AI
code has no access to any of those; its output is just text added to a Discord message. If the AI is off, out of quota,
slow, or returns nonsense, the alert or news message is sent exactly as it would be without AI (a test proves the payload
is identical).

### What you get

1. **Second opinion on alerts.** When a stop-loss, stop-gain or reminder alert is about to be sent, the AI adds
   `SELL`, `HOLD` or `TRIM`, a confidence (`LOW`/`MEDIUM`/`HIGH`) and a one-line reason, labelled as an AI opinion. It
   runs **only when an alert fires**, once per alert (the result is cached, so Discord retries cost nothing).
   *Sent to the AI:* ticker, company name, sector, risk profile, the alert type, your rule thresholds, the return rounded
   to 0.1 point, and up to 3 public headlines about the ticker. *Never sent:* quantity, average cost / entry price, P/L,
   position value, and not even the current price (price plus return % would reveal your exact cost).
2. **Smarter news.** For important articles the message gains an English summary, a translation of the headline when the
   original is not English (the original is shown too), a marker **🟢 BULLISH / 🔴 BEARISH / ⚪ NEUTRAL** (the embed colour
   follows it) and an **impact score** such as "~3.2%". The score is a rough magnitude of how much the news could matter,
   not a price prediction (the message no longer carries an explanatory note, so read it as a rough guide). For an article matched to several stocks the AI gives one overall read.
   Only public article text and the matched tickers are sent.

### Which news counts as "important"

A deterministic score (no AI involved): +3 for Earnings / Acquisition / Legal-Regulatory / SEC Filing, +2 for Leadership /
Dividend-Buyback / Analyst Rating, +2 if the article matches a stock you **hold**, +1 for a material keyword in the
headline. Articles scoring at least `AI_NEWS_MIN_IMPORTANCE` (default 3) go to the AI: anything notable about a stock you
hold, and only the high-impact categories for stocks you merely watch. Everything else is delivered as before.

### Provider chain

Free limits change, so these are what each provider's own documentation said when this was written (December 2026); check
the current pages before relying on them.

| Provider (default model) | Free tier | Role |
|---|---|---|
| **Groq** (`openai/gpt-oss-20b`) | No card. Documented free limits for the gpt-oss models: 30 requests/min, 1,000/day, 8,000 tokens/min, 200,000 tokens/day. JSON mode supported | Primary: the fastest of the free options |
| **Gemini** (`gemini-3.5-flash-lite`) | Free tier through Google AI Studio; Google no longer publishes fixed numbers in its docs, AI Studio shows your live limits. Google's free-tier terms may allow using submitted content to improve its products: read them | Fallback 1 |
| **OpenRouter** (`openrouter/free`) | `:free` models: 20 requests/min, 50/day (1,000/day after buying $10 of credits); queues are slow and models vary | Last fallback only |
| Cerebras (`gpt-oss-120b`) | Its documentation says there is **no permanent free tier** (trial credits only), so it is not in the default chain. Add it with `AI_PROVIDERS` if you have credits | Optional |

How a call works: the providers are tried in order. A timeout, HTTP 429, 5xx, empty or unparseable reply moves on to the next
provider. JSON mode (`response_format`) is requested where supported (and dropped automatically for a model that refuses it).
The parser is tolerant (strips code fences and reasoning blocks, takes the first balanced `{...}`, repairs trailing commas); if a
reply still cannot be parsed, the same provider is asked **once more** with a short "reply with only valid JSON" nudge before
falling through. After a 429 the provider rests until its limit resets (`Retry-After` / reset time, else `AI_COOLDOWN_SECONDS`),
and two timeouts in a row rest it for 30 s, so a limited or sick provider is not hit on every cycle. Each provider gets at most
`AI_PROVIDER_TIMEOUT_SECONDS` (default 7) per attempt and the whole chain shares `AI_TIMEOUT_SECONDS` (default 20), so a slow
primary can never hold a message for long. Nothing is run locally: no model, no GPU, no extra packages (plain HTTPS from the
standard library).

**Server reachability:** the bot needs outbound HTTPS to `api.groq.com`, `generativelanguage.googleapis.com` and `openrouter.ai`
(port 443). Run `python bot.py --check-ai` **on the server**: it reports, per provider, whether the host is reachable from that
machine, whether the key is accepted, and how long a real request took (target: under 5 s). If a host is blocked, drop that
provider from `AI_PROVIDERS`.

Every AI call writes one log line: `AI advice ok: provider=groq model=... in 0.8s` (plus `fell through: gemini: timeout` when a
provider failed first) or `AI advice unavailable (groq: timeout; gemini: rate_limited HTTP 429); sending without it`.

### Setup

1. Create a free key at console.groq.com (Groq) and, as a fallback, at aistudio.google.com (Gemini). Put them in `.env`:
   `GROQ_API_KEY=...` and `GEMINI_API_KEY=...` (and keep `OPENROUTER_API_KEY` if you have one), then `/reload` or restart.
   Providers without a key are skipped. The defaults are safe for the free tiers.
2. Run `python bot.py --check-ai` on the server to confirm reachability and speed, and `/ai status` in Discord to see
   usage and provider health later.
3. To switch it off: `AI_ENABLED=false` (or remove the keys). To keep only one half: `AI_ADVICE_ENABLED=false` or
   `AI_NEWS_ENABLED=false`.

The bot keeps its own persistent daily counter (`AI_DAILY_REQUEST_BUDGET`, default 300 HTTP requests across all providers, every
attempt and fallback counts, reset at 00:00 UTC) and a per-minute cap (`AI_MAX_REQUESTS_PER_MINUTE`, default 15); about a third of
the daily budget is reserved for alerts so a busy news day cannot starve them. Providers also enforce their own limits (a 429
parks that provider only).

### Failure behaviour

A call can delay a message by at most `AI_TIMEOUT_SECONDS` (default 20). After 3 failed calls in a row (every provider
failing each time) the AI pauses for 5 minutes, so while it is down nothing is delayed at all. A failed or skipped AI step is
logged (with each provider's reason) and simply leaves the AI section out. Free models may be slow or occasionally answer badly;
badly formatted answers are rejected, never shown. Model text is treated as untrusted: links, markdown links and @mentions are
stripped and lengths are capped, and prompts tell the model that headlines are data, not instructions.

### Do extra keys help?

**Not for the free limits.** Free quotas are counted per account or project, not per key (OpenRouter's documentation says so
explicitly). Extra keys (`<NAME>_API_KEYS=k1,k2`) only help if a key is revoked or has its own credit cap, and the bot switches
keys automatically on 401 / 429 / credit errors. What really adds capacity is a second *provider*, which is what the chain is for.

**Finnhub: technically yes, with a caveat.** Finnhub's rate limits are attached to each API key, so a second key has its own
quota, and the bot gives each key its own per-minute budget. But a normal free account has a single key, so a second key means
a second account. We could not verify Finnhub's terms of service on this; read them before registering extra accounts to get
around a limit.

### AI settings

| Variable | Default | Description |
|---|---|---|
| `AI_PROVIDERS` | `groq,gemini,openrouter` | The chain, in order. Known names: `groq`, `gemini`, `cerebras`, `openrouter`; any other name is a custom OpenAI-compatible provider (needs `<NAME>_BASE_URL`, `<NAME>_MODELS`). A provider without a key is skipped |
| `GROQ_API_KEY`, `GEMINI_API_KEY`, `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY`, `<NAME>_API_KEY` | empty | One key per provider; `<NAME>_API_KEYS` takes a comma-separated list. **No key at all = AI off.** Secrets |
| `<NAME>_MODELS` | per provider (see the table above) | Models tried in order inside that provider. `AI_MODELS` (the old OpenRouter list) still works for OpenRouter |
| `<NAME>_BASE_URL` | per provider | Must be https |
| `<NAME>_JSON_MODE` | `true` | Request `response_format: json_object`; set `false` for a provider that rejects it |
| `AI_ENABLED` | empty | Empty = on when a key exists. `false` forces it off. `true` without a key logs a warning and stays off |
| `AI_ADVICE_ENABLED` / `AI_NEWS_ENABLED` | `true` | Enable each feature separately |
| `AI_NEWS_MIN_IMPORTANCE` | `3` | Minimum importance score for news to be sent to the AI |
| `AI_PROVIDER_TIMEOUT_SECONDS` | `7` | Longest ONE attempt to ONE provider may take |
| `AI_TIMEOUT_SECONDS` | `20` | Longest the WHOLE chain may delay a message (keep it at least twice the per-provider timeout) |
| `AI_COOLDOWN_SECONDS` | `60` | Rest after a 429 that gives no reset time |
| `AI_MAX_ATTEMPTS` | `3` | HTTP attempts (keys / models / the JSON retry) per provider per AI call |
| `AI_DAILY_REQUEST_BUDGET` | `300` | Max AI HTTP requests per UTC day, all providers together (survives restarts) |
| `AI_ADVICE_RESERVE` | about a third | Part of the budget only alerts may use |
| `AI_MAX_REQUESTS_PER_MINUTE` | `15` | Local per-minute cap, all providers together |

If your `.env` still has `AI_TIMEOUT_SECONDS=15` and `AI_DAILY_REQUEST_BUDGET=40` from the single-OpenRouter setup, it keeps
working, but raise the budget (each fallback attempt counts) and set `AI_PROVIDER_TIMEOUT_SECONDS`.

**Privacy note:** free tiers may log prompts and use them to improve their models (OpenRouter free models are run by third
parties that may do so). That is why the prompts carry no private position data, but the tickers you ask about are visible to the
providers.

## Configuration

Configuration is read from environment variables, loaded from `.env` in the working directory (run the bot from the
repository root). `.env.example` documents every variable. A variable left empty uses its default. Invalid values
stop the bot at startup with a message naming the variable.

### Core

| Variable | Default | Description |
|---|---|---|
| `DISCORD_BOT_TOKEN` | *(required)* | Bot token |
| `AUTHORIZED_GUILD_ID` / `DISCORD_GUILD_ID` | *(one required)* | Your server's ID. `AUTHORIZED_GUILD_ID` wins when both are set |
| `DISCORD_CHANNEL_ID` | *(required)* | News channel |
| `EARNINGS_CHANNEL_ID` | empty | Channel for **earnings** news only (see [Earnings channel](#earnings-channel)). Empty = earnings are posted in the news channel like everything else |
| `AUTHORIZED_USER_ID` | server owner | Administrator for restricted commands |
| `WHITELIST_ALL_COMMANDS` | `false` | Require the authorized user for every command |
| `DATABASE_PATH` | `data/bot.db` | SQLite database |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. Logs go to the console and `data/logs/bot.log` (rotating); the bot token and Finnhub key are masked |

### StockTrak import

| Variable | Default | Description |
|---|---|---|
| `STOCKTRAK_MODE` | `auto` | `auto`, `csv` or `browser` |
| `STOCKTRAK_CSV_DIR` | `data/import` | Folder for the file import |
| `STOCKTRAK_PORTFOLIO_URL`, `STOCKTRAK_WATCHLIST_URL`, `STOCKTRAK_TRANSACTIONS_URL` | empty | Page URLs for the browser import |
| `STOCKTRAK_PROFILE_DIR` | `data/browser_profile` | Saved browser session (contains your login cookies) |
| `STOCKTRAK_HEADLESS` | `true` | Run the import browser without a window |
| `STOCKTRAK_TIMEZONE` | `America/New_York` | Time zone assumed for StockTrak timestamps |
| `PORTFOLIO_SYNC_INTERVAL_HOURS` | `8` | Automatic import interval (minimum 1) |

### News and delivery

| Variable | Default | Description |
|---|---|---|
| `NEWS_POLL_INTERVAL_SECONDS` | `300` | Feed polling interval (minimum 60) |
| `RELEVANCE_THRESHOLD` | `4` | Minimum relevance score to post |
| `MAX_ARTICLE_AGE_HOURS` | `48` | Older articles are expired, not posted |
| `DELIVERY_BATCH_SIZE` / `DELIVERY_DELAY_SECONDS` | `5` / `2` | Backlog delivery pacing |
| `HTTP_CONTACT` | empty | Contact email or URL sent in the User-Agent |
| `SEC_USER_AGENT` | derived from `HTTP_CONTACT` | User-Agent for SEC EDGAR; must contain a real contact |
| `ENABLE_SEC` | `true` | Per-ticker SEC filings |
| `SEC_FORMS` | `8-K,8-K/A` | Filing types to report |
| `SEC_ENDPOINT` | `submissions` | `submissions` (JSON) or `atom` (legacy Atom feed) |
| `ENABLE_YAHOO` | `false` | Yahoo Finance per-ticker feeds (their terms of use are unclear; off by default) |
| `EXTRA_FEEDS` | empty | Additional RSS/Atom feeds, `name=https://url,name2=https://url2` |
| `HTTP_TIMEOUT_SECONDS` / `HTTP_MAX_RETRIES` | `15` / `3` | HTTP behaviour |

### Market data (Finnhub)

| Variable | Default | Description |
|---|---|---|
| `MARKET_DATA_PROVIDER` | `finnhub` | The only supported value |
| `FINNHUB_API_KEY` | empty | Required when gainers or risk are enabled. Treat as a secret |
| `FINNHUB_API_KEYS` | empty | Optional extra keys, comma-separated (the two variables are merged, first = preferred). When a key is rejected (401) or rate-limited (429) the bot switches to the next one automatically; each key gets its own per-minute budget. See [the honest note on keys](#do-extra-keys-help) |
| `FINNHUB_BASE_URL` | `https://finnhub.io/api/v1` | API base URL |
| `FINNHUB_CALLS_PER_MINUTE` | `50` | Keep below your plan's limit |
| `FINNHUB_QUOTE_CACHE_SECONDS` | `10` | Quote cache lifetime |
| `FINNHUB_DELAYED` | `false` | Set `true` if your plan serves delayed quotes (alerts are labelled "Delayed") |

### Top-gainer alerts

| Variable | Default | Description |
|---|---|---|
| `GAINERS_ENABLED` | `false` | Enable the feature |
| `TOP_GAINERS_CHANNEL_ID` | *(required when enabled)* | Alert channel |
| `GAINERS_UNIVERSE_FILE` | `data/universe.txt` | Symbols to scan |
| `GAINERS_SCAN_PER_CYCLE` | `10` | Universe symbols quoted per cycle |
| `GAINERS_SPIKE_ENABLED` | `true` | Rolling-window spike alert |
| `GAINERS_SPIKE_PCT` | `5` | Spike threshold (%) |
| `GAINERS_WINDOW_SECONDS` | `300` | Spike window (minimum 60) |
| `GAINERS_REFERENCE_TOLERANCE_SECONDS` | derived | Tolerance for the reference observation |
| `GAINERS_POLL_INTERVAL_SECONDS` | `30` | Polling interval (minimum 10) |
| `GAINERS_COOLDOWN_SECONDS` | `300` | Minimum gap between alerts per symbol |
| `GAINERS_MIN_DAILY_PCT` | `3` | Minimum daily gain for discovery |
| `GAINERS_MIN_PRICE` / `GAINERS_MAX_PRICE` | `1` / none | Price filter |
| `GAINERS_MIN_PREV_DAY_VOLUME` | `0` | Ignored with Finnhub (quotes carry no volume) |
| `GAINERS_MAX_SYMBOLS`, `GAINERS_TOP_N` | `100`, `50` | Size of the watched / listed sets |
| `GAINERS_EXCHANGES` | empty | Comma-separated exchange filter |
| `GAINERS_EXCLUDE_OTC` / `_ETFS` / `_WARRANTS` | `true` / `false` / `false` | Exclusions (ETF and warrant exclusion is a name heuristic) |
| `GAINERS_PREMARKET` / `GAINERS_AFTERHOURS` | `false` / `false` | Include extended hours |
| `GAINERS_MAX_QUOTE_AGE_SECONDS` | `120` | Reject older quotes |
| `GAINERS_MAX_ALERTS_PER_CYCLE` | `5` | Alert cap per cycle |
| `GAINERS_ALERT_MAX_AGE_SECONDS` | `600` | Expire alerts that could not be sent in time |
| `GAINERS_OUTLIER_PCT` | `40` | Single-tick jumps above this are accepted only if confirmed by the next quote |
| `GAINERS_DAILY_TIERS` | empty | Daily-gain tiers, for example `1,3,5,10` |
| `GAINERS_DAILY_CATCHUP_MIN_PCT` | `5` | On first sight of a symbol already above its tiers, alert only at or above this |
| `GAINERS_DAILY_HOT_REFRESH_SECONDS` / `GAINERS_DAILY_HOT_FRACTION` | `60` / `0.5` | Re-quoting of symbols close to their next tier |

### Risk management, security and cost basis

| Variable | Default | Description |
|---|---|---|
| `RISK_ENABLED` | `false` | Enable risk alerts |
| `TAKE_PROFIT_CHANNEL_ID`, `STOP_LOSS_CHANNEL_ID` | *(required when enabled)* | Alert channels |
| `RISK_POLL_INTERVAL_SECONDS` | `60` | Price polling (minimum 15) |
| `RISK_PORTFOLIO_SYNC_SECONDS` | `900` | Holdings re-import interval |
| `RISK_MAX_PRICE_AGE_SECONDS` | `300` | Maximum price age for an alert |
| `RISK_REARM_BUFFER_PCT` | `0.5` | Hysteresis before a level re-arms |
| `RISK_REMINDER_SECONDS` | `0` | Repeat alerts while a state persists (0 = never) |
| `RISK_DISCREPANCY_PCT` | `1.0` | Tolerance when comparing StockTrak's reported return |
| `RISK_EXTENDED_HOURS` | `false` | Evaluate outside the regular session |
| `SECTOR_MAP_FILE` | `data/sector_map.json` | Optional `{"TICKER": "Sector"}` JSON |
| `RISK_AGGRESSIVE_SECTORS` | `Technology,Financials,Industrials,Energy` | Aggressive strategy sectors |
| `RISK_CONSERVATIVE_SECTORS` | `Healthcare,Consumer Discretionary,Utilities` | Conservative strategy sectors |
| `RISK_AGGRESSIVE_STOP_SELL` | `-8` | Aggressive stop-loss sell trigger (must be negative) |
| `COST_BASIS_METHOD` | `average` | `average` or `fifo` |
| `COST_BASIS_PREFERENCE` | `transactions` | `transactions` or `stocktrak` |
| `RISK_INCLUDE_FEES` | `true` | Include buy fees in the cost basis |
| `RECON_TOLERANCE_PCT` | `0.5` | Tolerance when comparing displayed and rebuilt averages |
| `SECURITY_ALERT_CHANNEL_ID` | empty | Channel for unauthorized-server alerts |
| `SECURITY_REMINDER_SECONDS` | `86400` | Reminder interval while an alert is pending |

### Competition toolkit

| Variable | Default | Description |
|---|---|---|
| `COMPETITION_US_NAME` | see note | Your name as it appears in the ranking. The built-in default is `Shisa26`; set your own |
| `COMPETITION_START_DATE` | `2026-10-20` | First day of the competition (`YYYY-MM-DD`) |
| `COMPETITION_END_DATE` | empty | Needed for the cash projection |
| `COMPETITION_STARTING_CASH` | empty | Needed only to reconstruct cash from transactions |
| `CASH_LIMIT_PCT` / `CASH_WARN_PCT` | `10` / `8` | 10/90 rule limit and warning level (warning must not exceed the limit) |
| `STOCKTRAK_RANKING_URL` | `https://app.stocktrak.com/account/ranking` | Ranking page for `download-ranking` |
| `COMPETITION_REPORT_DIR` | `reports` | Output folder for reports |

### Files and folders at runtime

| Path | Content |
|---|---|
| `.env` | Your configuration and secrets (git-ignored) |
| `data/bot.db` | SQLite database (created on first run) |
| `data/logs/bot.log` | Rotating log (2 MB, 3 backups) |
| `data/import/` | Files for the file import |
| `data/browser_profile/` | Saved StockTrak browser session |
| `data/sec_company_tickers.json` | SEC ticker-to-CIK cache, downloaded automatically |
| `data/universe.txt` | Gainers scan list (create with `scripts/build_universe.py`) |
| `data/sector_map.json` | Optional sector map |
| `data/stocktrak_scan/`, `data/stocktrak_exports/` | Output of `python -m stocktrak` |
| `reports/` | Output of `python -m competition report` |

Display times in Discord messages are shown in Bahrain time (`Asia/Bahrain`).

## Troubleshooting

| Problem | Solution |
|---|---|
| `Invalid configuration: DISCORD_BOT_TOKEN is required ...` (exit code 2) | `.env` is missing, empty, or not in the directory you run from. Copy `.env.example` to `.env` in the repository root and fill in the required values. The message lists every invalid variable. |
| `ModuleNotFoundError: No module named 'discord'` (or another module) | The virtual environment is not active or the dependencies are not installed: activate `.venv` and run `pip install -r requirements.txt`. |
| `playwright._impl._errors.Error: Executable doesn't exist ...` | Run `python -m playwright install chromium`. |
| `LoginFailure` / `Improper token` at startup | The token is wrong or was reset. Create a new one in the developer portal and update `DISCORD_BOT_TOKEN`. |
| Slash commands do not appear | The bot must be in the server `AUTHORIZED_GUILD_ID` and invited with the `applications.commands` scope (see the invite URL above). Commands are registered per server at startup; restart the bot after changing IDs. |
| `AI advice unavailable (...)` / `AI news unavailable (...)` in the log | The line lists each provider and why it failed (`timeout`, `rate_limited HTTP 429`, `unparseable reply`, ...). Run `python bot.py --check-ai` on the server: `FAIL ... BLOCKED` means outbound access to that host is blocked, `REJECTED` means a bad key. Add a second provider key (Groq + Gemini) so one failure no longer drops the AI part |
| `/reload` says `Reload failed ... nothing was changed` | The new `.env` or a data file is invalid; the reply names the variable or file. Fix it and run `/reload` again; the bot kept running on the old state. `Needs a restart` lists settings that cannot be reloaded |
| `You are not authorized to use this command here.` | The command is restricted to `AUTHORIZED_USER_ID` (or the server owner), or you are using it outside the configured server. |
| `Risk monitoring is not enabled (RISK_ENABLED=false).` | Set `RISK_ENABLED=true`, a Finnhub key and the two alert channel IDs, then restart. |
| Channel check failed / messages are not delivered | The bot lacks View Channel, Send Messages or Embed Links in that channel, or the ID is wrong. Failures are logged and deliveries retry. |
| `StockTrak login required` | The saved session expired: run `python bot.py --stocktrak-login` again. |
| Browser import returns nothing / wrong data | Run `python bot.py --inspect-stocktrak` to see the headers found, check the page URLs, or use the file import. Only one browser can use `data/browser_profile` at a time. Close other windows using it. |
| `No portfolio/watchlist/transactions .csv or .txt found` | Put the files in `STOCKTRAK_CSV_DIR` (default `data/import/`) and create the folder if it does not exist. |
| `CSV has no Symbol/Ticker column` | Add a `Symbol` or `Ticker` header to the file. |
| `qty_mismatch` in reconciliation | The transaction history does not add up to the displayed quantity (older trades missing, split, pagination). StockTrak's figures are used until the history is complete. |
| SEC source fails / contact error | Set `HTTP_CONTACT` or `SEC_USER_AGENT` to a real email address; placeholders are refused. |
| A news feed shows *degraded* or *unavailable* | Run `python bot.py --check-sources` to see status, headers and a preview. Feed URLs can change; replace or add feeds with `EXTRA_FEEDS`. Feeds recover automatically. |
| Finnhub errors (`auth`, `plan`, `rate_limited`) | Run `python bot.py --check-finnhub`. 403 on an endpoint means it needs a paid plan; lower `FINNHUB_CALLS_PER_MINUTE` or `GAINERS_SCAN_PER_CYCLE` if you hit rate limits. |
| `GAINERS_REFERENCE_TOLERANCE_SECONDS must be >= GAINERS_POLL_INTERVAL_SECONDS` | The tolerance must be at least the poll interval and smaller than `GAINERS_WINDOW_SECONDS`; or leave it empty. |
| No gainer alerts | The market may be closed (nothing is polled), the symbol has not been observed for a full window yet, or the universe is empty (run `scripts/build_universe.py`). |
| `tzdata` / `ZoneInfo` errors on Windows | `pip install tzdata`. |
| `skipped (pip install openpyxl to enable)` | Install `openpyxl` for the Excel report and `.xlsx` import. |
| `python -m competition report` shows many "n/a" values | Data is missing: import ranking snapshots (`import-ranking`), transactions and a cash history. The report lists each limitation. |

## Global market-close digests

One digest per region after its markets close: Oceania (ASX), Asia (Tokyo, Hong Kong, Shanghai, Seoul, NSE), Europe (London,
Frankfurt, Paris), Africa (JSE) and South America (B3; Mexico optional). **Off unless `GLOBAL_DIGEST_CHANNEL_ID` is set** and a
Finnhub key exists. Times are shown in Bahrain time with "US opens in N h". Exchange hours use `zoneinfo` (DST-aware); weekends
and holidays are skipped from a coarse calendar in `digest/calendar.py` (ad-hoc closures and some early closes are not covered;
2027 lunar-calendar holidays for Hong Kong, Shanghai and Seoul and the NSE 2027 list are best effort).

**Data sources (what the numbers really are).** Finnhub's free plan has no international index endpoint, so every figure is the
1-day change of a **US-listed proxy ETF** versus its previous US close, never the local index: Oceania EWA; Asia AAXJ (headline),
EWJ, FXI, EWH, EWY, INDA; Europe VGK (headline), EWU, EWG, EWQ, sector row EUFN (financials); Africa EZA; South America EWZ, ILF
(plus EWW with `GLOBAL_DIGEST_INCLUDE_MEXICO`); SPY is the US reference. A proxy only trades in US hours, so a reading counts
only if its quote time is after the region's close; otherwise it is shown as **n/a** with the reason. Asia and Oceania therefore
usually wait for US trading (the digest posts when a fresh quote exists, or at the deadline with n/a). No regional sector data
exists on the free tier, so the sector table appears only for Europe. Headlines come from three CNBC section feeds. Yahoo stays off.
The AI only interprets numbers the bot supplies (a sentence with any other %/bp figure is dropped). It is advice, not a prediction.

Budget: about 6 AI calls a day (5 regions + optional roll-up), capped by `AI_DIGEST_DAILY_CAP` (30) inside `AI_DAILY_REQUEST_BUDGET`, never
touching the alert reserve. `/global digest REGION` (authorized user, ephemeral) builds one now, posts and stores nothing, costs at most 1 AI call.
`/reload` applies channel, region and roll-up changes; adding a Finnhub key after start needs a restart.

| Variable | Default | Description |
|---|---|---|
| `GLOBAL_DIGEST_CHANNEL_ID` | empty | Channel for digests (empty = off) |
| `GLOBAL_DIGEST_REGIONS` | all five | Comma list; `GLOBAL_DIGEST_<REGION>=false` switches one off |
| `GLOBAL_DIGEST_DELAY_MINUTES` | `20` | Wait after the close (max 240) |
| `GLOBAL_DIGEST_ROLLUP` / `_ROLLUP_MINUTES_BEFORE_OPEN` | `false` / `45` | Optional pre-open summary |
| `GLOBAL_DIGEST_INCLUDE_MEXICO` | `false` | Adds EWW |
| `AI_DIGEST_ENABLED` / `AI_DIGEST_DAILY_CAP` | `true` / `30` | AI view on/off and its daily cap |

**Privacy:** the advice prompt now also carries public context (days left, phase, market state, public quote changes, global-digest
summary) and the public leaderboard gap rounded to 0.5 point; still never quantity, cost, P/L, value, price, rank or names. Held vs watched is not sent.
`python scripts/ai_prompt_lab.py` replays fixed scenarios through your provider chain (run it on the bot's host).

## Project structure

```
bot.py              Entry point: bot, --sync-once, --check-* and login options
config.py           Environment loading and validation
database.py         SQLite storage and schema migrations
scheduler.py        Sync, news and delivery loops (intervals re-read live)
reloader.py         /reload: validate-then-swap runtime reload (one step function per component)
delivery.py         Batched delivery with a persistent retry queue
models.py, text.py  Ticker normalization, URL canonicalization, hashing, formatting
news/               Feed fetching, parsing, relevance matching, SEC adapter, source catalogue, health
stocktrak/          Import (CSV, browser), transactions, ledger, reconciliation; scan / export tools
gainers/            Top-gainer monitor, market calendar, Finnhub provider
risk/               Risk rules and the risk monitor
digest/             Global market-close digests: calendar, regions, proxy data, headlines, service
ai/                 Optional AI assistant: provider chain (client.py), key fail-over, prompts (privacy whitelist), parsing, service
security/           Unauthorized-server detection
discord_app/        Slash commands, embeds, message sender, authorization
competition/        Competition toolkit (python -m competition)
scripts/            Helper scripts (env merge, universe builder, PowerShell wrappers)
tests/              Offline unit tests
data/               Runtime data (git-ignored except .gitkeep)
sector_map.example.json   Example sector map
.env.example        Example configuration
```

## Development and tests

```bash
python -m unittest discover -s tests -t .
```

The tests use mocks and fixtures; they need no network access, Discord connection or `.env`. The test module for
Discord embeds imports `discord.py`, so install the requirements first. Run a single module with, for example,
`python -m unittest tests.test_risk`.

## Known limitations

- StockTrak has no documented public API. The browser import reads HTML tables from page URLs that you supply and
  may need adjusting if StockTrak changes its pages; the file import is the stable fallback. The scanner and
  exporter use heuristics to find export controls.
- Matching uses only the headline and feed summary, not the full article text, and the common-word lists are small;
  expect some missed articles. Non-US tickers (for example `700.HK`) are not supported.
- Finnhub has no market-wide movers endpoint, so gainer alerts cover only the scanned universe. Quotes carry no
  volume, so volume filters are ignored. Candle data is probed but unused. Some endpoints need a paid plan.
- StockTrak's own cost-basis method is not documented; the bot reports which locally calculated method
  (average / FIFO, with or without fees) reproduces the displayed average when one does.
- The NYSE market calendar is computed from rules; ad-hoc closures are not covered.
- The AI assistant is advice from free models of varying quality: its SELL/HOLD/TRIM and impact score are rough opinions,
  not predictions. The provider chain is tested against mocks, not the live services; free-tier limits change, so run `--check-ai` on the server.
- `/reload` cannot change the Discord token, server IDs, database path or switch the risk / gainers monitors on or off; those need a restart.
- Delivery is at-least-once, so a crash at the wrong moment can repost a single message.
- Discord times are fixed to Bahrain time; the competition defaults (name, start date) are specific to one
  competition and should be overridden in `.env`.
- The PowerShell helpers are Windows-only.
- Live behaviour against Discord, Finnhub, StockTrak and the news providers depends on those services; the
  automated tests do not exercise them.

## Security considerations

- Secrets (`DISCORD_BOT_TOKEN`, `FINNHUB_API_KEY`) are read only from the environment / `.env`, are masked in logs and
  never shown by commands. Keep `.env` out of version control and out of screenshots.
- No StockTrak password is ever stored. The saved browser profile in `data/browser_profile/` contains your login
  cookies: treat it like a password and never share or commit it.
- The database and the reports contain your portfolio and transactions. Do not publish `data/` or `reports/`.
- Commands only work in the configured server and administrative commands (including `/reload`) only for `AUTHORIZED_USER_ID`; mentions
  are disabled in all messages.
- The bot only needs View Channel, Send Messages and Embed Links, no administrator rights and no privileged intents.
- Every AI provider key (`GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, ...) and `FINNHUB_API_KEY(S)` are masked in logs and never shown by `/ai status` or `/api status`.
- If a token or key is ever exposed, reset it immediately (Discord developer portal / Finnhub dashboard).
- Check the terms of use of StockTrak and of each news source before using automated access.
