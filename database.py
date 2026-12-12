"""SQLite persistence. One connection guarded by an RLock; every write is a transaction.

Versioning: PRAGMA user_version + the ordered MIGRATIONS list. To change the schema,
append a new script - never edit an existing one.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Iterator

from models import StockEntry, normalize_ticker
from text import iso, iso_us, parse_iso, utcnow

MIGRATIONS = ["""
CREATE TABLE stocks(
  ticker TEXT PRIMARY KEY, company_name TEXT,
  in_portfolio INTEGER NOT NULL DEFAULT 0, in_watchlist INTEGER NOT NULL DEFAULT 0,
  imported INTEGER NOT NULL DEFAULT 0, manual INTEGER NOT NULL DEFAULT 0,
  disabled INTEGER NOT NULL DEFAULT 0, quantity REAL, avg_price REAL,
  first_seen TEXT NOT NULL, last_updated TEXT NOT NULL);
CREATE INDEX idx_stocks_tracked ON stocks(disabled, in_portfolio, in_watchlist, manual);
CREATE TABLE news_articles(
  id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL UNIQUE, headline TEXT NOT NULL,
  summary TEXT, publisher TEXT, published_at TEXT, tickers TEXT NOT NULL, category TEXT,
  content_hash TEXT NOT NULL, first_seen TEXT NOT NULL);
CREATE INDEX idx_news_hash ON news_articles(content_hash);
CREATE INDEX idx_news_seen ON news_articles(first_seen);
CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sync_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, started_at TEXT NOT NULL,
  ok INTEGER NOT NULL, count INTEGER, detail TEXT);
CREATE INDEX idx_sync_kind ON sync_history(kind, ok, id);
CREATE TABLE delivery_history(
  article_id INTEGER PRIMARY KEY REFERENCES news_articles(id), status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, message_id TEXT, last_error TEXT,
  next_attempt_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX idx_delivery_due ON delivery_history(status, next_attempt_at);
CREATE TABLE source_state(
  name TEXT PRIMARY KEY, etag TEXT, last_modified TEXT, last_ok TEXT, last_error TEXT,
  last_error_at TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0, next_poll_at TEXT);
""", """
ALTER TABLE source_state ADD COLUMN last_error_category TEXT;
ALTER TABLE source_state ADD COLUMN last_http_status INTEGER;
ALTER TABLE source_state ADD COLUMN last_article_at TEXT;
ALTER TABLE source_state ADD COLUMN degraded INTEGER NOT NULL DEFAULT 0;
""", """
CREATE TABLE price_observations(
  symbol TEXT NOT NULL, ts TEXT NOT NULL, price TEXT NOT NULL, session TEXT NOT NULL,
  trading_date TEXT NOT NULL, volume INTEGER, PRIMARY KEY(symbol, ts));
CREATE INDEX idx_obs_ts ON price_observations(ts);
CREATE TABLE gainer_cooldowns(
  symbol TEXT PRIMARY KEY, last_alert_at TEXT NOT NULL, last_alert_price TEXT NOT NULL,
  last_alert_quote_ts TEXT NOT NULL);
CREATE TABLE gainer_alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, company TEXT, price TEXT NOT NULL,
  ref_price TEXT NOT NULL, change_5m TEXT NOT NULL, daily_change TEXT, volume INTEGER, volume_note TEXT,
  exchange TEXT, session TEXT NOT NULL, quote_ts TEXT NOT NULL, ref_ts TEXT NOT NULL,
  window_seconds INTEGER NOT NULL, source TEXT NOT NULL, freshness TEXT NOT NULL, detected_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, message_id TEXT,
  last_error TEXT, next_attempt_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX idx_gainer_due ON gainer_alerts(status, next_attempt_at);
CREATE INDEX idx_gainer_symbol ON gainer_alerts(symbol, detected_at);
""", """
CREATE TABLE security_guilds(
  guild_id TEXT PRIMARY KEY, name TEXT, member_count INTEGER, owner_id TEXT, first_detected_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  present INTEGER NOT NULL DEFAULT 1, alert_status TEXT NOT NULL DEFAULT 'needed', alert_message_id TEXT,
  alerted_at TEXT, alert_error TEXT, alert_attempts INTEGER NOT NULL DEFAULT 0, action_taken TEXT,
  resolved_at TEXT, resolved_by TEXT);
CREATE TABLE security_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, event TEXT NOT NULL, guild_id TEXT, actor_id TEXT,
  detail TEXT);
CREATE TABLE risk_positions(
  position_key TEXT PRIMARY KEY, ticker TEXT NOT NULL, company TEXT, quantity TEXT, avg_cost TEXT, sector_raw TEXT,
  import_price TEXT, currency TEXT, reported_return_pct TEXT, source TEXT, active INTEGER NOT NULL DEFAULT 1,
  first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX idx_rpos_ticker ON risk_positions(ticker);
CREATE TABLE risk_snapshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT, taken_at TEXT NOT NULL, position_key TEXT NOT NULL, ticker TEXT NOT NULL,
  quantity TEXT, avg_cost TEXT);
CREATE INDEX idx_rsnap ON risk_snapshots(taken_at);
CREATE TABLE risk_overrides(
  ticker TEXT PRIMARY KEY, strategy TEXT NOT NULL, sector TEXT, set_by TEXT, set_at TEXT NOT NULL);
CREATE TABLE risk_state(
  position_key TEXT PRIMARY KEY, strategy TEXT, take_level INTEGER NOT NULL DEFAULT 0,
  stop_level INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending', detail TEXT, state TEXT,
  last_return TEXT, last_price TEXT, last_price_ts TEXT, last_eval_at TEXT, last_alert_at TEXT, last_alert_state TEXT);
CREATE TABLE risk_alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, position_key TEXT NOT NULL, ticker TEXT NOT NULL, side TEXT NOT NULL,
  kind TEXT NOT NULL, level INTEGER NOT NULL, strategy TEXT NOT NULL, sector TEXT, company TEXT, quantity TEXT,
  avg_cost TEXT, price TEXT NOT NULL, return_pct TEXT NOT NULL, assess_threshold TEXT NOT NULL,
  sell_threshold TEXT NOT NULL, price_ts TEXT NOT NULL, freshness TEXT NOT NULL, currency TEXT, note TEXT,
  channel_id TEXT NOT NULL, detected_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0, message_id TEXT, last_error TEXT, next_attempt_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX idx_ralert_due ON risk_alerts(status, next_attempt_at);
""", """
CREATE TABLE company_profiles(
  ticker TEXT PRIMARY KEY, name TEXT, exchange TEXT, industry TEXT, currency TEXT, country TEXT,
  fetched_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'finnhub');
CREATE TABLE transactions(
  id TEXT PRIMARY KEY, ticker TEXT NOT NULL, company TEXT, type TEXT NOT NULL, quantity TEXT NOT NULL, price TEXT NOT NULL,
  fees TEXT NOT NULL DEFAULT '0', total TEXT, executed_at TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL,
  id_synthetic INTEGER NOT NULL DEFAULT 0, imported_at TEXT NOT NULL, raw TEXT);
CREATE INDEX idx_txn_ticker ON transactions(ticker, executed_at, seq);
CREATE TABLE import_issues(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, kind TEXT NOT NULL, ticker TEXT, detail TEXT);
CREATE TABLE reconciliation(
  ticker TEXT PRIMARY KEY, checked_at TEXT NOT NULL, status TEXT NOT NULL, detail TEXT, st_qty TEXT, st_avg TEXT,
  local_qty TEXT, local_avg TEXT, cost_source TEXT);
ALTER TABLE risk_positions ADD COLUMN cost_source TEXT;
ALTER TABLE risk_positions ADD COLUMN cost_method TEXT;
ALTER TABLE risk_positions ADD COLUMN recon_status TEXT;
ALTER TABLE risk_positions ADD COLUMN recon_detail TEXT;
ALTER TABLE risk_positions ADD COLUMN fees TEXT;
ALTER TABLE risk_positions ADD COLUMN realized_pnl TEXT;
ALTER TABLE risk_positions ADD COLUMN total_cost TEXT;
ALTER TABLE risk_positions ADD COLUMN entry_price TEXT;
ALTER TABLE risk_alerts ADD COLUMN cost_source TEXT;
ALTER TABLE risk_alerts ADD COLUMN price_source TEXT;
ALTER TABLE risk_alerts ADD COLUMN pnl TEXT;
""", """
CREATE TABLE ranking_snapshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot_date TEXT NOT NULL, user_key TEXT NOT NULL, user_id TEXT, username TEXT NOT NULL,
  value TEXT, rank INTEGER, rank_derived INTEGER NOT NULL DEFAULT 0, pct_return TEXT, sharpe TEXT, trades_made INTEGER,
  alpha TEXT, beta TEXT, is_active INTEGER, created_raw TEXT, captured_at TEXT NOT NULL, source_file TEXT, file_sha1 TEXT,
  row_hash TEXT NOT NULL UNIQUE, raw TEXT);
CREATE INDEX idx_rank_date ON ranking_snapshots(snapshot_date, user_key);
CREATE TABLE competition_imports(
  id INTEGER PRIMARY KEY AUTOINCREMENT, imported_at TEXT NOT NULL, kind TEXT NOT NULL, source_file TEXT, file_sha1 TEXT,
  rows_read INTEGER, rows_new INTEGER, detail TEXT);
CREATE TABLE cash_history(
  date TEXT PRIMARY KEY, cash TEXT NOT NULL, source TEXT NOT NULL, imported_at TEXT NOT NULL);
""", """
ALTER TABLE gainer_alerts ADD COLUMN kind TEXT NOT NULL DEFAULT 'spike';
ALTER TABLE gainer_alerts ADD COLUMN tier TEXT;
ALTER TABLE gainer_alerts ADD COLUMN rank INTEGER;
ALTER TABLE gainer_alerts ADD COLUMN scanned INTEGER;
CREATE TABLE gainer_daily_state(
  symbol TEXT NOT NULL, trading_date TEXT NOT NULL, tier TEXT NOT NULL, alerted INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL, PRIMARY KEY(symbol, trading_date));
""", """
CREATE TABLE ai_results(
  kind TEXT NOT NULL, ref_id INTEGER NOT NULL, status TEXT NOT NULL, model TEXT, payload TEXT, error TEXT,
  created_at TEXT NOT NULL, PRIMARY KEY(kind, ref_id));
CREATE TABLE ai_usage(
  day TEXT NOT NULL, kind TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, kind));
""", """
CREATE TABLE global_digests(
  region TEXT PRIMARY KEY, session_date TEXT NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL,
  tone TEXT, payload TEXT NOT NULL, message_id TEXT);
"""]

TRACKED = "(in_portfolio=1 OR in_watchlist=1 OR manual=1) AND disabled=0"


class EmptyImportError(RuntimeError):
    """An import returned nothing although stocks were previously imported (likely a scrape failure)."""


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _migrate(self) -> None:
        with self._lock:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
                self._conn.executescript("BEGIN;" + script + f"PRAGMA user_version={i};COMMIT;")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _all(self, sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(args)).fetchall()

    def _one(self, sql: str, args: Iterable = ()):
        with self._lock:
            return self._conn.execute(sql, tuple(args)).fetchone()

    # ---------------------------------------------------------------- settings
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        r = self._one("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r else default

    def set_setting(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # ------------------------------------------------------------------ stocks
    def apply_import(self, holdings: Iterable[StockEntry], watchlist: Iterable[StockEntry],
                     now: datetime | None = None, allow_empty: bool = False) -> dict:
        """Apply a SUCCESSFUL import. Rows are never deleted; stocks that disappeared from
        StockTrak just lose their imported flags (manual tracking is untouched)."""
        ts = iso(now or utcnow())
        port = {e.ticker: e for e in holdings}
        watch = {e.ticker: e for e in watchlist}
        union = set(port) | set(watch)
        with self.tx() as c:
            previous = [r["ticker"] for r in c.execute("SELECT ticker FROM stocks WHERE imported=1")]
            if not union and previous and not allow_empty:
                raise EmptyImportError("Import returned no stocks but stocks were imported before; "
                                       "keeping existing data (use allow_empty to override).")
            for t in union:
                p, w = port.get(t), watch.get(t)
                name = (p.name if p and p.name else None) or (w.name if w and w.name else None)
                qty, avg = (p.quantity, p.avg_price) if p else (None, None)
                if c.execute("SELECT 1 FROM stocks WHERE ticker=?", (t,)).fetchone():
                    c.execute("UPDATE stocks SET company_name=COALESCE(?,company_name), in_portfolio=?, "
                              "in_watchlist=?, imported=1, quantity=?, avg_price=?, last_updated=? "
                              "WHERE ticker=?", (name, int(p is not None), int(w is not None), qty, avg, ts, t))
                else:
                    c.execute("INSERT INTO stocks(ticker,company_name,in_portfolio,in_watchlist,imported,"
                              "quantity,avg_price,first_seen,last_updated) VALUES(?,?,?,?,1,?,?,?,?)",
                              (t, name, int(p is not None), int(w is not None), qty, avg, ts, ts))
            for t in previous:
                if t not in union:  # also clears a user 'disabled' so a future re-add tracks again
                    c.execute("UPDATE stocks SET in_portfolio=0,in_watchlist=0,imported=0,disabled=0,"
                              "last_updated=? WHERE ticker=?", (ts, t))
        return {"portfolio": len(port), "watchlist": len(watch), "total": len(union)}

    def add_manual(self, ticker: str, name: str | None = None, now: datetime | None = None) -> str:
        t = normalize_ticker(ticker)
        if not t:
            raise ValueError(f"Invalid ticker: {ticker!r}")
        ts = iso(now or utcnow())
        with self.tx() as c:
            if c.execute("SELECT 1 FROM stocks WHERE ticker=?", (t,)).fetchone():
                c.execute("UPDATE stocks SET manual=1, disabled=0, company_name=COALESCE(?,company_name), "
                          "last_updated=? WHERE ticker=?", (name, ts, t))
            else:
                c.execute("INSERT INTO stocks(ticker,company_name,manual,first_seen,last_updated) "
                          "VALUES(?,?,1,?,?)", (t, name, ts, ts))
        return t

    def remove_stock(self, ticker: str, now: datetime | None = None) -> str:
        """Returns 'removed' (manual only), 'disabled' (imported stock suppressed) or 'unknown'."""
        t = normalize_ticker(ticker)
        r = self._one("SELECT * FROM stocks WHERE ticker=?", (t,)) if t else None
        if not r:
            return "unknown"
        ts = iso(now or utcnow())
        with self.tx() as c:
            if r["in_portfolio"] or r["in_watchlist"]:
                c.execute("UPDATE stocks SET manual=0, disabled=1, last_updated=? WHERE ticker=?", (ts, t))
                return "disabled"
            c.execute("UPDATE stocks SET manual=0, last_updated=? WHERE ticker=?", (ts, t))
            return "removed"

    def list_stocks(self, tracked_only: bool = True) -> list[dict]:
        where = f"WHERE {TRACKED}" if tracked_only else ""
        return [dict(r) for r in self._all(f"SELECT * FROM stocks {where} ORDER BY ticker")]

    def names_for(self, tickers: Iterable[str]) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for t in tickers:
            r = self._one("SELECT company_name FROM stocks WHERE ticker=?", (t,))
            out[t] = r["company_name"] if r else None
        return out

    # ------------------------------------------------------------ sync history
    def record_sync(self, kind: str, ok: bool, count: int | None = None, detail: str = "",
                    now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO sync_history(kind,started_at,ok,count,detail) VALUES(?,?,?,?,?)",
                      (kind, iso(now or utcnow()), int(ok), count, detail[:500]))

    def last_sync(self, kind: str = "stocktrak", ok_only: bool = True) -> dict | None:
        sql = "SELECT * FROM sync_history WHERE kind=?" + (" AND ok=1" if ok_only else "") + " ORDER BY id DESC LIMIT 1"
        r = self._one(sql, (kind,))
        return dict(r) if r else None

    # ---------------------------------------------------------------- articles
    def add_article(self, *, url: str, headline: str, summary: str, publisher: str,
                    published_at: datetime | None, tickers: list[str], category: str | None,
                    content_hash: str, now: datetime | None = None) -> int | None:
        """Insert article + a pending delivery row atomically. None if URL/hash already known."""
        ts = iso(now or utcnow())
        with self.tx() as c:
            if c.execute("SELECT 1 FROM news_articles WHERE url=? OR content_hash=?", (url, content_hash)).fetchone():
                return None
            cur = c.execute(
                "INSERT INTO news_articles(url,headline,summary,publisher,published_at,tickers,category,"
                "content_hash,first_seen) VALUES(?,?,?,?,?,?,?,?,?)",
                (url, headline, summary, publisher, iso(published_at) if published_at else None,
                 json.dumps(sorted(tickers)), category, content_hash, ts))
            aid = cur.lastrowid
            c.execute("INSERT INTO delivery_history(article_id,status,next_attempt_at,updated_at) "
                      "VALUES(?,'pending',?,?)", (aid, ts, ts))
            return aid

    def recent_headlines(self, since: datetime) -> list[tuple[str, str]]:
        return [(r["content_hash"], r["headline"]) for r in
                self._all("SELECT content_hash, headline FROM news_articles WHERE first_seen>=?", (iso(since),))]

    def url_known(self, url: str) -> bool:
        return self._one("SELECT 1 FROM news_articles WHERE url=?", (url,)) is not None

    @staticmethod
    def _article(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["tickers"] = json.loads(d["tickers"])
        return d

    def recent_articles(self, ticker: str | None = None, limit: int = 8) -> list[dict]:
        if ticker:
            rows = self._all("SELECT * FROM news_articles WHERE tickers LIKE ? ORDER BY id DESC LIMIT ?",
                             (f'%"{ticker}"%', limit))
        else:
            rows = self._all("SELECT * FROM news_articles ORDER BY id DESC LIMIT ?", (limit,))
        return [self._article(r) for r in rows]

    # ---------------------------------------------------------------- delivery
    def due_deliveries(self, limit: int, now: datetime | None = None) -> list[dict]:
        rows = self._all(
            "SELECT a.*, d.attempts FROM delivery_history d JOIN news_articles a ON a.id=d.article_id "
            "WHERE d.status IN ('pending','failed') AND d.next_attempt_at<=? ORDER BY a.id LIMIT ?",
            (iso(now or utcnow()), limit))
        return [self._article(r) for r in rows]

    def mark_sent(self, article_id: int, message_id: str | None, now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE delivery_history SET status='sent', message_id=?, attempts=attempts+1, "
                      "last_error=NULL, updated_at=? WHERE article_id=?",
                      (message_id, iso(now or utcnow()), article_id))

    def mark_failed(self, article_id: int, error: str, max_attempts: int = 6,
                    now: datetime | None = None) -> str:
        now = now or utcnow()
        with self.tx() as c:
            attempts = c.execute("SELECT attempts FROM delivery_history WHERE article_id=?",
                                 (article_id,)).fetchone()["attempts"] + 1
            status = "abandoned" if attempts >= max_attempts else "failed"
            nxt = now + timedelta(seconds=min(60 * 2 ** (attempts - 1), 3600))
            c.execute("UPDATE delivery_history SET status=?, attempts=?, last_error=?, next_attempt_at=?, "
                      "updated_at=? WHERE article_id=?", (status, attempts, error[:300], iso(nxt), iso(now), article_id))
        return status

    def mark_expired(self, article_id: int, now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE delivery_history SET status='expired', updated_at=? WHERE article_id=?",
                      (iso(now or utcnow()), article_id))

    def delivery_counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self._all("SELECT status, COUNT(*) n FROM delivery_history GROUP BY status")}

    def delivery_status(self, article_id: int) -> dict | None:
        r = self._one("SELECT * FROM delivery_history WHERE article_id=?", (article_id,))
        return dict(r) if r else None

    # ----------------------------------------------------------- source health
    def get_source_state(self, name: str) -> dict:
        r = self._one("SELECT * FROM source_state WHERE name=?", (name,))
        return dict(r) if r else {"name": name, "etag": None, "last_modified": None, "last_ok": None,
                                  "last_error": None, "consecutive_failures": 0, "next_poll_at": None}

    def source_ok(self, name: str, etag: str | None, last_modified: str | None, next_poll: datetime,
                  now: datetime | None = None, keep_validators: bool = False, *, degraded: bool = False,
                  category: str | None = None, http_status: int | None = None,
                  latest_article_at: datetime | None = None, detail: str = "") -> None:
        """Record a poll that produced a valid feed (degraded=True: only a recoverable subset of it)."""
        with self.tx() as c:
            old = c.execute("SELECT etag,last_modified FROM source_state WHERE name=?", (name,)).fetchone()
            if keep_validators and old:
                etag, last_modified = etag or old["etag"], last_modified or old["last_modified"]
            c.execute(
                "INSERT INTO source_state(name,etag,last_modified,last_ok,consecutive_failures,next_poll_at,"
                "last_error,last_error_category,last_http_status,last_article_at,degraded) "
                "VALUES(?,?,?,?,0,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET etag=excluded.etag, "
                "last_modified=excluded.last_modified, last_ok=excluded.last_ok, consecutive_failures=0, "
                "next_poll_at=excluded.next_poll_at, last_error=excluded.last_error, "
                "last_error_category=excluded.last_error_category, last_http_status=excluded.last_http_status, "
                "last_article_at=COALESCE(excluded.last_article_at, last_article_at), degraded=excluded.degraded",
                (name, etag, last_modified, iso(now or utcnow()), iso(next_poll),
                 detail[:300] if degraded else None, category if degraded else None, http_status,
                 iso(latest_article_at) if latest_article_at else None, int(degraded)))

    def source_failed(self, name: str, error: str, delay_seconds: float, now: datetime | None = None, *,
                      category: str | None = None, http_status: int | None = None) -> int:
        now = now or utcnow()
        with self.tx() as c:
            c.execute(
                "INSERT INTO source_state(name,last_error,last_error_at,consecutive_failures,next_poll_at,"
                "last_error_category,last_http_status) VALUES(?,?,?,1,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                "last_error=excluded.last_error, last_error_at=excluded.last_error_at, "
                "consecutive_failures=consecutive_failures+1, next_poll_at=excluded.next_poll_at, "
                "last_error_category=excluded.last_error_category, last_http_status=excluded.last_http_status",
                (name, error[:300], iso(now), iso(now + timedelta(seconds=delay_seconds)), category, http_status))
            return c.execute("SELECT consecutive_failures n FROM source_state WHERE name=?", (name,)).fetchone()["n"]

    def source_states(self) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM source_state ORDER BY name")]

    # ------------------------------------------------- top gainers: observations
    def add_observation(self, symbol: str, ts: datetime, price, session: str, trading_date: str,
                        volume: int | None = None) -> bool:
        with self.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO price_observations(symbol,ts,price,session,trading_date,volume) "
                            "VALUES(?,?,?,?,?,?)", (symbol, iso_us(ts), str(price), session, trading_date, volume))
            return cur.rowcount == 1

    def last_observation(self, symbol: str) -> dict | None:
        r = self._one("SELECT * FROM price_observations WHERE symbol=? ORDER BY ts DESC LIMIT 1", (symbol,))
        return dict(r) if r else None

    def reference_observation(self, symbol: str, target: datetime, tolerance_s: float, trading_date: str,
                              session: str) -> dict | None:
        """Closest observation AT OR BEFORE `target` (no older than target-tolerance), same trading session."""
        r = self._one("SELECT * FROM price_observations WHERE symbol=? AND ts<=? AND ts>=? AND trading_date=? "
                      "AND session=? ORDER BY ts DESC LIMIT 1",
                      (symbol, iso_us(target), iso_us(target - timedelta(seconds=tolerance_s)), trading_date, session))
        return dict(r) if r else None

    def first_observation_ts(self, symbol: str) -> str | None:
        r = self._one("SELECT MIN(ts) m FROM price_observations WHERE symbol=?", (symbol,))
        return r["m"] if r else None

    def recent_symbols(self, since: datetime) -> list[str]:
        return [r["symbol"] for r in self._all(
            "SELECT symbol, MAX(ts) m FROM price_observations WHERE ts>=? GROUP BY symbol ORDER BY m DESC", (iso_us(since),))]

    def prune_observations(self, before: datetime) -> int:
        with self.tx() as c:
            return c.execute("DELETE FROM price_observations WHERE ts<?", (iso_us(before),)).rowcount

    def observation_count(self) -> int:
        return self._one("SELECT COUNT(*) n FROM price_observations")["n"]

    # ----------------------------------------------- top gainers: cooldown + alerts
    @staticmethod
    def _suppression(c, symbol: str, now: datetime, cooldown_s: float, ref_ts: datetime | None,
                     tolerance_s: float) -> str | None:
        r = c.execute("SELECT * FROM gainer_cooldowns WHERE symbol=?", (symbol,)).fetchone()
        if not r:
            return None
        if (now - parse_iso(r["last_alert_at"])).total_seconds() < cooldown_s:
            return "cooldown"
        # a new spike must be measured from a price at/after the previously alerted quote, otherwise it is the same rise
        if ref_ts is not None and ref_ts < parse_iso(r["last_alert_quote_ts"]) - timedelta(seconds=tolerance_s):
            return "same_spike"
        return None

    def alert_suppressed(self, symbol: str, now: datetime, cooldown_s: float, ref_ts: datetime | None = None,
                         tolerance_s: float = 0) -> str | None:
        with self._lock:
            return self._suppression(self._conn, symbol, now, cooldown_s, ref_ts, tolerance_s)

    def create_gainer_alert(self, a: dict, cooldown_s: float, tolerance_s: float, now: datetime) -> int | None:
        """Atomically re-check suppression, then persist the PENDING alert and the cooldown. None if suppressed."""
        with self.tx() as c:
            if self._suppression(c, a["symbol"], now, cooldown_s, a["ref_ts"], tolerance_s):
                return None
            ts = iso(now)
            cur = c.execute(
                "INSERT INTO gainer_alerts(symbol,company,price,ref_price,change_5m,daily_change,volume,volume_note,"
                "exchange,session,quote_ts,ref_ts,window_seconds,source,freshness,detected_at,next_attempt_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (a["symbol"], a.get("company"), str(a["price"]), str(a["ref_price"]), str(a["change_5m"]),
                 None if a.get("daily_change") is None else str(a["daily_change"]), a.get("volume"), a.get("volume_note"),
                 a.get("exchange"), a["session"], iso_us(a["quote_ts"]), iso_us(a["ref_ts"]), a["window_seconds"],
                 a["source"], a["freshness"], ts, ts, ts))
            c.execute("INSERT INTO gainer_cooldowns(symbol,last_alert_at,last_alert_price,last_alert_quote_ts) "
                      "VALUES(?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET last_alert_at=excluded.last_alert_at, "
                      "last_alert_price=excluded.last_alert_price, last_alert_quote_ts=excluded.last_alert_quote_ts",
                      (a["symbol"], ts, str(a["price"]), iso_us(a["quote_ts"])))
            return cur.lastrowid

    # ------------------------------------------------- daily-gain tiers (up X% on the day)
    def daily_tier_state(self, trading_date: str) -> dict[str, Decimal]:
        """symbol -> highest tier already handled today (alerted OR silently baselined)."""
        return {r["symbol"]: Decimal(r["tier"]) for r in self._all(
            "SELECT symbol, tier FROM gainer_daily_state WHERE trading_date=?", (trading_date,))}

    def baseline_daily_tier(self, symbol: str, trading_date: str, tier, now: datetime) -> None:
        """Remember a tier WITHOUT alerting (symbol was already above it when first seen)."""
        with self.tx() as c:
            c.execute("INSERT INTO gainer_daily_state(symbol,trading_date,tier,alerted,updated_at) VALUES(?,?,?,0,?) "
                      "ON CONFLICT(symbol,trading_date) DO UPDATE SET tier=excluded.tier, updated_at=excluded.updated_at "
                      "WHERE CAST(excluded.tier AS REAL) > CAST(gainer_daily_state.tier AS REAL)",
                      (symbol, trading_date, str(tier), iso(now)))

    def create_daily_alert(self, a: dict, now: datetime) -> int | None:
        """Atomically: only if a['tier'] is higher than the tier already handled today, persist the PENDING alert
        and advance the state. None if that tier (or a higher one) was already handled."""
        with self.tx() as c:
            r = c.execute("SELECT tier FROM gainer_daily_state WHERE symbol=? AND trading_date=?",
                          (a["symbol"], a["trading_date"])).fetchone()
            if r and Decimal(r["tier"]) >= Decimal(str(a["tier"])):
                return None
            ts = iso(now)
            cur = c.execute(
                "INSERT INTO gainer_alerts(symbol,company,price,ref_price,change_5m,daily_change,volume,volume_note,"
                "exchange,session,quote_ts,ref_ts,window_seconds,source,freshness,detected_at,next_attempt_at,updated_at,"
                "kind,tier,rank,scanned) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (a["symbol"], a.get("company"), str(a["price"]), str(a["ref_price"]), str(a["daily_change"]),
                 str(a["daily_change"]), None, a.get("volume_note"), a.get("exchange"), a["session"],
                 iso_us(a["quote_ts"]), iso_us(a["quote_ts"]), 0, a["source"], a["freshness"], ts, ts, ts,
                 "daily", str(a["tier"]), a.get("rank"), a.get("scanned")))
            c.execute("INSERT INTO gainer_daily_state(symbol,trading_date,tier,alerted,updated_at) VALUES(?,?,?,1,?) "
                      "ON CONFLICT(symbol,trading_date) DO UPDATE SET tier=excluded.tier, alerted=1, "
                      "updated_at=excluded.updated_at", (a["symbol"], a["trading_date"], str(a["tier"]), ts))
            return cur.lastrowid

    def prune_daily_state(self, keep_from_date: str) -> int:
        with self.tx() as c:
            return c.execute("DELETE FROM gainer_daily_state WHERE trading_date<?", (keep_from_date,)).rowcount

    def due_gainer_alerts(self, limit: int, now: datetime | None = None) -> list[dict]:
        return [dict(r) for r in self._all(
            "SELECT * FROM gainer_alerts WHERE status IN ('pending','failed') AND next_attempt_at<=? ORDER BY id LIMIT ?",
            (iso(now or utcnow()), limit))]

    def gainer_sent(self, alert_id: int, message_id: str | None, now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE gainer_alerts SET status='sent', message_id=?, attempts=attempts+1, last_error=NULL, "
                      "updated_at=? WHERE id=?", (message_id, iso(now or utcnow()), alert_id))

    def gainer_failed(self, alert_id: int, error: str, max_attempts: int = 5, now: datetime | None = None) -> str:
        now = now or utcnow()
        with self.tx() as c:
            n = c.execute("SELECT attempts FROM gainer_alerts WHERE id=?", (alert_id,)).fetchone()["attempts"] + 1
            status = "abandoned" if n >= max_attempts else "failed"
            nxt = now + timedelta(seconds=min(5 * 2 ** (n - 1), 60))  # alerts are time-sensitive: short backoff
            c.execute("UPDATE gainer_alerts SET status=?, attempts=?, last_error=?, next_attempt_at=?, updated_at=? "
                      "WHERE id=?", (status, n, error[:300], iso(nxt), iso(now), alert_id))
        return status

    def gainer_expired(self, alert_id: int, now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE gainer_alerts SET status='expired', updated_at=? WHERE id=?",
                      (iso(now or utcnow()), alert_id))

    def gainer_alert(self, alert_id: int) -> dict | None:
        r = self._one("SELECT * FROM gainer_alerts WHERE id=?", (alert_id,))
        return dict(r) if r else None

    def recent_gainer_alerts(self, limit: int = 5) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM gainer_alerts ORDER BY id DESC LIMIT ?", (limit,))]

    # ------------------------------------------------------------ security
    def security_log_add(self, event: str, guild_id: int | str | None = None, actor_id: int | str | None = None,
                         detail: str = "", now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO security_log(ts,event,guild_id,actor_id,detail) VALUES(?,?,?,?,?)",
                      (iso(now or utcnow()), event, None if guild_id is None else str(guild_id),
                       None if actor_id is None else str(actor_id), detail[:500]))

    def security_recent_log(self, limit: int = 8) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM security_log ORDER BY id DESC LIMIT ?", (limit,))]

    def security_guild(self, guild_id: int | str) -> dict | None:
        r = self._one("SELECT * FROM security_guilds WHERE guild_id=?", (str(guild_id),))
        return dict(r) if r else None

    def security_guilds(self, where: str = "1=1") -> list[dict]:
        return [dict(r) for r in self._all(f"SELECT * FROM security_guilds WHERE {where} ORDER BY first_detected_at DESC")]

    def security_save_guild(self, guild_id: int | str, fields: dict, now: datetime | None = None) -> None:
        """Insert or update selected columns of one flagged guild."""
        ts = iso(now or utcnow())
        gid = str(guild_id)
        with self.tx() as c:
            if c.execute("SELECT 1 FROM security_guilds WHERE guild_id=?", (gid,)).fetchone():
                if fields:
                    cols = ", ".join(f"{k}=?" for k in fields)
                    c.execute(f"UPDATE security_guilds SET {cols} WHERE guild_id=?", (*fields.values(), gid))
            else:
                base = {"guild_id": gid, "first_detected_at": ts, "last_seen_at": ts, "source": "join", **fields}
                c.execute(f"INSERT INTO security_guilds({', '.join(base)}) VALUES({', '.join('?' * len(base))})",
                          tuple(base.values()))

    # ---------------------------------------------------------------- risk
    def risk_apply_positions(self, entries: Iterable[StockEntry], now: datetime | None = None,
                             source: str = "", meta: dict | None = None) -> dict:
        """Apply a SUCCESSFUL import of held positions. Missing positions become inactive (never deleted) and their
        alert levels are cleared; a failed import never reaches this method. `meta[ticker]` carries cost-basis provenance
        (cost_source, cost_method, recon_status, recon_detail, fees, realized_pnl, total_cost, entry_price)."""
        ts = iso(now or utcnow())
        meta = meta or {}
        held = {}
        for e in entries:
            if e.quantity is not None and e.quantity <= 0:
                continue
            held[f"default:{e.ticker}"] = e  # StockTrak exposes aggregate positions: one key per ticker
        mcols = ("cost_source", "cost_method", "recon_status", "recon_detail", "fees", "realized_pnl", "total_cost", "entry_price")
        with self.tx() as c:
            for key, e in held.items():
                m = meta.get(e.ticker, {})
                mvals = tuple(None if m.get(k) is None else str(m[k]) for k in mcols)
                vals = (e.name, None if e.quantity is None else repr(e.quantity),
                        None if e.avg_price is None else repr(e.avg_price), e.sector,
                        None if e.market_price is None else repr(e.market_price), e.currency,
                        None if e.reported_return_pct is None else repr(e.reported_return_pct), source, ts, ts)
                if c.execute("SELECT 1 FROM risk_positions WHERE position_key=?", (key,)).fetchone():
                    c.execute("UPDATE risk_positions SET company=?,quantity=?,avg_cost=?,sector_raw=?,import_price=?,"
                              "currency=?,reported_return_pct=?,source=?,active=1,last_seen=?,updated_at=?, "
                              + ",".join(f"{k}=?" for k in mcols) + " WHERE position_key=?", (*vals, *mvals, key))
                else:
                    c.execute("INSERT INTO risk_positions(position_key,ticker,company,quantity,avg_cost,sector_raw,"
                              "import_price,currency,reported_return_pct,source,active,last_seen,updated_at,first_seen,"
                              + ",".join(mcols) + ") VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?,?," + ",".join("?" * len(mcols)) + ")",
                              (key, e.ticker, *vals, ts, *mvals))
                c.execute("INSERT INTO risk_snapshots(taken_at,position_key,ticker,quantity,avg_cost) VALUES(?,?,?,?,?)",
                          (ts, key, e.ticker, vals[1], vals[2]))
            closed = 0
            for r in c.execute("SELECT position_key FROM risk_positions WHERE active=1").fetchall():
                if r["position_key"] not in held:
                    c.execute("UPDATE risk_positions SET active=0, updated_at=? WHERE position_key=?", (ts, r["position_key"]))
                    c.execute("UPDATE risk_state SET take_level=0, stop_level=0, status='closed', state='normal', "
                              "last_alert_state=NULL WHERE position_key=?", (r["position_key"],))
                    closed += 1
            c.execute("DELETE FROM risk_snapshots WHERE taken_at<?", (iso((now or utcnow()) - timedelta(days=30)),))
        return {"positions": len(held), "closed": closed}

    def risk_positions(self, active_only: bool = True) -> list[dict]:
        where = "WHERE active=1" if active_only else ""
        return [dict(r) for r in self._all(f"SELECT * FROM risk_positions {where} ORDER BY ticker")]

    def risk_state(self, key: str) -> dict:
        r = self._one("SELECT * FROM risk_state WHERE position_key=?", (key,))
        return dict(r) if r else {"position_key": key, "strategy": None, "take_level": 0, "stop_level": 0,
                                  "status": "pending", "state": None}

    def risk_states(self) -> dict[str, dict]:
        return {r["position_key"]: dict(r) for r in self._all("SELECT * FROM risk_state")}

    def risk_overrides(self) -> dict[str, dict]:
        return {r["ticker"]: dict(r) for r in self._all("SELECT * FROM risk_overrides")}

    def risk_set_override(self, ticker: str, strategy: str, sector: str | None, set_by: str,
                          now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO risk_overrides(ticker,strategy,sector,set_by,set_at) VALUES(?,?,?,?,?) "
                      "ON CONFLICT(ticker) DO UPDATE SET strategy=excluded.strategy, sector=excluded.sector, "
                      "set_by=excluded.set_by, set_at=excluded.set_at", (ticker, strategy, sector, set_by, iso(now or utcnow())))

    def risk_clear_override(self, ticker: str) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM risk_overrides WHERE ticker=?", (ticker,)).rowcount > 0

    def risk_commit(self, key: str, state: dict, alert: dict | None = None, now: datetime | None = None) -> int | None:
        """Atomically save the evaluated state (levels etc.) and, if any, the pending alert it produced."""
        ts = iso(now or utcnow())
        with self.tx() as c:
            fields = {**state, "position_key": key}
            if c.execute("SELECT 1 FROM risk_state WHERE position_key=?", (key,)).fetchone():
                sets = ", ".join(f"{k}=?" for k in state)
                if state:
                    c.execute(f"UPDATE risk_state SET {sets} WHERE position_key=?", (*state.values(), key))
            else:
                c.execute(f"INSERT INTO risk_state({', '.join(fields)}) VALUES({', '.join('?' * len(fields))})",
                          tuple(fields.values()))
            if alert is None:
                return None
            cols = {**alert, "position_key": key, "detected_at": ts, "next_attempt_at": ts, "updated_at": ts}
            cur = c.execute(f"INSERT INTO risk_alerts({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                            tuple(cols.values()))
            return cur.lastrowid

    def risk_due_alerts(self, limit: int, now: datetime | None = None) -> list[dict]:
        return [dict(r) for r in self._all(
            "SELECT * FROM risk_alerts WHERE status IN ('pending','failed') AND next_attempt_at<=? ORDER BY id LIMIT ?",
            (iso(now or utcnow()), limit))]

    def risk_alert_sent(self, alert_id: int, message_id: str | None, now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE risk_alerts SET status='sent', message_id=?, attempts=attempts+1, last_error=NULL, "
                      "updated_at=? WHERE id=?", (message_id, iso(now or utcnow()), alert_id))

    def risk_alert_failed(self, alert_id: int, error: str, max_attempts: int = 10, now: datetime | None = None) -> str:
        """Retry with backoff (10s..5min). When finally abandoned, re-arm the level so a later poll alerts again
        with fresh data (a lost alert must not silently suppress the position's future alerts)."""
        now = now or utcnow()
        with self.tx() as c:
            a = c.execute("SELECT * FROM risk_alerts WHERE id=?", (alert_id,)).fetchone()
            n = a["attempts"] + 1
            status = "abandoned" if n >= max_attempts else "failed"
            nxt = now + timedelta(seconds=min(10 * 2 ** (n - 1), 300))
            c.execute("UPDATE risk_alerts SET status=?, attempts=?, last_error=?, next_attempt_at=?, updated_at=? "
                      "WHERE id=?", (status, n, error[:300], iso(nxt), iso(now), alert_id))
            if status == "abandoned":
                col = "take_level" if a["side"] == "take_profit" else "stop_level"
                c.execute(f"UPDATE risk_state SET {col}=0, last_alert_state=NULL WHERE position_key=?", (a["position_key"],))
        return status

    def risk_recent_alerts(self, limit: int = 10) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM risk_alerts ORDER BY id DESC LIMIT ?", (limit,))]

    # ------------------------------------------------------------------ AI
    def ai_get(self, kind: str, ref_id: int) -> dict | None:
        """Cached AI result for one alert/article: {status: ok|failed, payload: dict|None, model, error}."""
        r = self._one("SELECT * FROM ai_results WHERE kind=? AND ref_id=?", (kind, ref_id))
        if r is None:
            return None
        d = dict(r)
        d["payload"] = json.loads(d["payload"]) if d["payload"] else None
        return d

    def ai_put(self, kind: str, ref_id: int, status: str, payload: dict | None = None, model: str | None = None,
               error: str | None = None, now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO ai_results(kind,ref_id,status,model,payload,error,created_at) VALUES(?,?,?,?,?,?,?) "
                      "ON CONFLICT(kind,ref_id) DO UPDATE SET status=excluded.status, model=excluded.model, "
                      "payload=excluded.payload, error=excluded.error, created_at=excluded.created_at",
                      (kind, ref_id, status, model, json.dumps(payload) if payload is not None else None,
                       (error or "")[:300] or None, iso(now or utcnow())))

    def ai_usage(self, day: str) -> dict[str, int]:
        """HTTP requests sent to the AI provider on this UTC day, by purpose (advice / news)."""
        return {r["kind"]: r["requests"] for r in self._all("SELECT kind, requests FROM ai_usage WHERE day=?", (day,))}

    # ------------------------------------------------------------------ global digests (latest per region)
    def digest_put(self, region: str, session_date: str, status: str, payload: dict, tone: str | None = None,
                   message_id: str | None = None, now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO global_digests(region,session_date,created_at,status,tone,payload,message_id) VALUES(?,?,?,?,?,?,?) "
                      "ON CONFLICT(region) DO UPDATE SET session_date=excluded.session_date, created_at=excluded.created_at, "
                      "status=excluded.status, tone=excluded.tone, payload=excluded.payload, message_id=excluded.message_id",
                      (region, session_date, iso(now or utcnow()), status, tone, json.dumps(payload), message_id))

    def digest_get(self, region: str) -> dict | None:
        r = self._one("SELECT * FROM global_digests WHERE region=?", (region,))
        if r is None:
            return None
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        return d

    def digest_all(self) -> list[dict]:
        out = []
        for r in self._all("SELECT * FROM global_digests ORDER BY region"):
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(d)
        return out

    def ai_usage_add(self, day: str, kind: str, n: int = 1) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO ai_usage(day,kind,requests) VALUES(?,?,?) "
                      "ON CONFLICT(day,kind) DO UPDATE SET requests=requests+excluded.requests", (day, kind, n))
            c.execute("DELETE FROM ai_usage WHERE day < date(?, '-30 days')", (day,))

    def portfolio_tickers(self) -> set[str]:
        """Tickers currently held (imported portfolio), as opposed to merely watched."""
        return {r["ticker"] for r in self._all("SELECT ticker FROM stocks WHERE in_portfolio=1 AND disabled=0")}

    # ----------------------------------------------------------- profiles
    def get_profile(self, ticker: str, max_age_seconds: float = 30 * 86400) -> dict | None:
        r = self._one("SELECT * FROM company_profiles WHERE ticker=?", (ticker,))
        if not r or (utcnow() - parse_iso(r["fetched_at"])).total_seconds() > max_age_seconds:
            return None
        return {k: r[k] for k in ("name", "exchange", "industry", "currency", "country")}

    def get_profile_any_age(self, ticker: str) -> dict | None:
        r = self._one("SELECT * FROM company_profiles WHERE ticker=?", (ticker,))
        return {k: r[k] for k in ("name", "exchange", "industry", "currency", "country")} if r else None

    def save_profile(self, ticker: str, prof: dict, now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO company_profiles(ticker,name,exchange,industry,currency,country,fetched_at) "
                      "VALUES(?,?,?,?,?,?,?) ON CONFLICT(ticker) DO UPDATE SET name=excluded.name, exchange=excluded.exchange, "
                      "industry=excluded.industry, currency=excluded.currency, country=excluded.country, "
                      "fetched_at=excluded.fetched_at",
                      (ticker, prof.get("name"), prof.get("exchange"), prof.get("industry"), prof.get("currency"),
                       prof.get("country"), iso(now or utcnow())))

    # -------------------------------------------------------- transactions
    def issue_add(self, kind: str, ticker: str | None, detail: str, now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO import_issues(ts,kind,ticker,detail) VALUES(?,?,?,?)",
                      (iso(now or utcnow()), kind, ticker, detail[:500]))

    def issues_recent(self, limit: int = 10) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM import_issues ORDER BY id DESC LIMIT ?", (limit,))]

    def txn_save(self, txns: Iterable[dict], now: datetime | None = None) -> dict:
        """Idempotent import. An existing id is NEVER overwritten: a differing re-import is recorded as a conflict."""
        ts = iso(now or utcnow())
        new = same = conflicts = 0
        with self.tx() as c:
            for t in txns:
                row = c.execute("SELECT * FROM transactions WHERE id=?", (t["id"],)).fetchone()
                fields = (t["type"], str(t["quantity"]), str(t["price"]), str(t.get("fees") or 0), iso(t["executed_at"]))
                if row is None:
                    c.execute("INSERT INTO transactions(id,ticker,company,type,quantity,price,fees,total,executed_at,seq,source,"
                              "id_synthetic,imported_at,raw) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (t["id"], t["ticker"], t.get("company"), t["type"], str(t["quantity"]), str(t["price"]),
                               str(t.get("fees") or 0), None if t.get("total") is None else str(t["total"]),
                               iso(t["executed_at"]), t.get("seq", 0), t["source"], int(bool(t.get("id_synthetic"))), ts,
                               (t.get("raw") or "")[:1000]))
                    new += 1
                elif (row["type"], row["quantity"], row["price"], row["fees"], row["executed_at"]) == fields:
                    same += 1
                else:
                    conflicts += 1
                    c.execute("INSERT INTO import_issues(ts,kind,ticker,detail) VALUES(?,?,?,?)",
                              (ts, "transaction_conflict", t["ticker"],
                               f"id {t['id']}: stored {tuple(row)[3:7]} differs from re-import {fields}; original kept"))
        return {"new": new, "unchanged": same, "conflicts": conflicts}

    def txn_list(self, ticker: str | None = None) -> list[dict]:
        """Chronological (executed_at, then import sequence)."""
        where, args = ("WHERE ticker=?", (ticker,)) if ticker else ("", ())
        return [dict(r) for r in self._all(f"SELECT * FROM transactions {where} ORDER BY executed_at, seq, id", args)]

    def txn_count(self) -> int:
        return self._one("SELECT COUNT(*) n FROM transactions")["n"]

    # ------------------------------------------------------ reconciliation
    def recon_replace(self, rows: Iterable[dict], now: datetime | None = None) -> None:
        ts = iso(now or utcnow())
        with self.tx() as c:
            c.execute("DELETE FROM reconciliation")
            for r in rows:
                c.execute("INSERT INTO reconciliation(ticker,checked_at,status,detail,st_qty,st_avg,local_qty,local_avg,cost_source) "
                          "VALUES(?,?,?,?,?,?,?,?,?)", (r["ticker"], ts, r["status"], r.get("detail"),
                                                        *(None if r.get(k) is None else str(r[k]) for k in ("st_qty", "st_avg", "local_qty", "local_avg")),
                                                        r.get("cost_source")))

    def recon_all(self) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM reconciliation ORDER BY ticker")]

    # ----------------------------------------------------------- competition
    def ranking_add(self, rows: Iterable[dict], now: datetime | None = None) -> dict:
        """Idempotent: an identical row (same date, user and figures) is stored once; changed figures for the same day are
        kept as an additional capture (history is never overwritten)."""
        ts = iso_us(now or utcnow())
        new = dup = 0
        with self.tx() as c:
            for r in rows:
                cur = c.execute(
                    "INSERT OR IGNORE INTO ranking_snapshots(snapshot_date,user_key,user_id,username,value,rank,rank_derived,pct_return,"
                    "sharpe,trades_made,alpha,beta,is_active,created_raw,captured_at,source_file,file_sha1,row_hash,raw) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (r["snapshot_date"], r["user_key"], r.get("user_id"), r["username"],
                     None if r.get("value") is None else str(r["value"]), r.get("rank"), int(bool(r.get("rank_derived"))),
                     None if r.get("pct_return") is None else str(r["pct_return"]),
                     None if r.get("sharpe") is None else str(r["sharpe"]), r.get("trades_made"),
                     None if r.get("alpha") is None else str(r["alpha"]), None if r.get("beta") is None else str(r["beta"]),
                     None if r.get("is_active") is None else int(bool(r["is_active"])), r.get("created_raw"),
                     iso_us(r.get("captured_at") or (now or utcnow())), r.get("source_file"), r.get("file_sha1"),
                     r["row_hash"], r.get("raw")))
                new += cur.rowcount
                dup += 1 - cur.rowcount
        return {"new": new, "duplicate": dup}

    def ranking_rows(self) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM ranking_snapshots ORDER BY snapshot_date, user_key, captured_at, id")]

    def import_log_add(self, kind: str, source_file: str | None, sha1: str | None, rows_read: int, rows_new: int,
                       detail: str = "", now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO competition_imports(imported_at,kind,source_file,file_sha1,rows_read,rows_new,detail) "
                      "VALUES(?,?,?,?,?,?,?)", (iso(now or utcnow()), kind, source_file, sha1, rows_read, rows_new, detail[:500]))

    def import_log(self, limit: int = 20) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM competition_imports ORDER BY id DESC LIMIT ?", (limit,))]

    def cash_set(self, entries: Iterable[tuple[str, object]], source: str, now: datetime | None = None) -> int:
        n = 0
        with self.tx() as c:
            for day, cash in entries:
                c.execute("INSERT INTO cash_history(date,cash,source,imported_at) VALUES(?,?,?,?) ON CONFLICT(date) DO UPDATE SET "
                          "cash=excluded.cash, source=excluded.source, imported_at=excluded.imported_at",
                          (day, str(cash), source, iso(now or utcnow())))
                n += 1
        return n

    def cash_all(self) -> dict[str, dict]:
        return {r["date"]: dict(r) for r in self._all("SELECT * FROM cash_history ORDER BY date")}
