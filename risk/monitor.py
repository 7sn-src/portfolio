"""Portfolio risk monitor: StockTrak positions (imported on a slower cadence, session reused) + fresh market prices
(every poll) -> unrealized return vs cost basis -> sector strategy -> deduplicated ASSESSMENT / THRESHOLD alerts.
Monitoring and notifications only: nothing here can place an order."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable

from config import Config
from database import Database
from gainers.market import session_at
from gainers.providers import MarketDataProvider, ProviderError, Quote
from risk.rules import configure as configure_rules
from risk.rules import RULES, decide, load_sector_map, map_finnhub_industry, normalize_sector, unrealized_return
from stocktrak.reconcile import build_positions
from text import iso, parse_iso, utcnow

log = logging.getLogger("risk")
Sender = Callable[[dict], Awaitable[str | None]]


def D(v) -> Decimal | None:
    try:
        d = Decimal(str(v))
        return d if d.is_finite() else None
    except (InvalidOperation, TypeError):
        return None


@dataclass
class PosEval:
    ticker: str
    key: str
    status: str  # ok | unclassified | missing_cost | no_price | stale | closed
    detail: str = ""
    strategy: str | None = None
    sector: str | None = None
    sector_source: str = ""
    ret: Decimal | None = None
    price: Decimal | None = None
    price_ts: datetime | None = None
    state: str = "normal"
    alert_created: bool = False


@dataclass
class RiskCycle:
    session: str = ""
    skipped: str = ""
    positions: int = 0
    evaluated: int = 0
    alerts: int = 0
    unclassified: int = 0
    stale: int = 0
    missing: int = 0
    error: str | None = None
    error_category: str | None = None


def classify_position(pos: dict, overrides: dict, sector_map: dict, profiles: dict | None = None) -> dict:
    """Strategy source priority: manual override > StockTrak-exported sector > user sector-map file > Finnhub industry
    (mapped only when unambiguous)."""
    t = pos["ticker"]
    if t in overrides:
        o = overrides[t]
        return {"strategy": o["strategy"], "sector": o["sector"] or f"Manual ({o['strategy']})", "source": "manual override",
                "reason": ""}
    reasons = []
    for raw, src in ((pos.get("sector_raw"), "StockTrak export"), (sector_map.get(t), "sector map file")):
        res = normalize_sector(raw)
        if res.strategy:
            return {"strategy": res.strategy, "sector": res.sector, "source": src, "reason": ""}
        if raw:
            reasons.append(res.reason)
    prof = (profiles or {}).get(t)
    if prof and prof.get("industry"):
        res = map_finnhub_industry(prof["industry"])
        if res.strategy:
            return {"strategy": res.strategy, "sector": res.sector, "source": f"Finnhub industry '{prof['industry']}' (mapped)", "reason": ""}
        reasons.append(res.reason)
    return {"strategy": None, "sector": None, "source": "",
            "reason": "; ".join(reasons) or "no sector data (StockTrak export, sector map file, Finnhub profile)"}


async def ingest_result(db: Database, r, result, now: datetime) -> dict:
    """Persist new transactions (never overwriting history), then rebuild positions from the FULL stored history,
    reconciled against what StockTrak displays. Shared by the live monitor and `--sync-once`."""
    if result.transactions:
        counts = await asyncio.to_thread(db.txn_save, result.transactions, now)
        log.info("Transactions imported: %s", counts)
    for issue in result.issues:
        await asyncio.to_thread(db.issue_add, "import", None, issue, now)
    txns = await asyncio.to_thread(db.txn_list)
    displayed = result.holdings if result.holdings_known else None
    entries, meta, recon = await asyncio.to_thread(
        lambda: build_positions(displayed, txns, method=r.cost_method, include_fees=r.include_fees,
                                preference=r.cost_preference, tol_pct=r.recon_tolerance_pct))
    info = await asyncio.to_thread(db.risk_apply_positions, entries, now, result.source, meta)
    await asyncio.to_thread(db.recon_replace, recon, now)
    flagged = [x["ticker"] for x in recon if x["status"] not in ("reconciled", "transactions_only")]
    log.info("Risk positions updated: %s; reconciliation flags: %s", info, flagged or "none")
    return info


class RiskMonitor:
    def __init__(self, cfg: Config, db: Database, provider: MarketDataProvider, scheduler, send: Sender | None, *,
                 clock: Callable[[], datetime] = utcnow, sleep=asyncio.sleep, advisor=None):
        self.cfg, self.r, self.db, self.provider, self.scheduler, self.send = cfg, cfg.risk, db, provider, scheduler, send
        self.clock, self.sleep = clock, sleep
        self._wake = asyncio.Event()
        self.advisor = advisor  # optional AIService: a second opinion that is only DISPLAYED; it cannot touch rules or state
        configure_rules(self.r.aggressive_sectors, self.r.conservative_sectors, self.r.aggressive_stop_sell)
        self._lock, self._deliver_lock, self._sync_lock = asyncio.Lock(), asyncio.Lock(), asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self._map_cache: tuple[float, dict] | None = None
        if scheduler is not None:
            scheduler.import_hooks.append(self.ingest_import)  # every successful StockTrak import updates positions

    # ------------------------------------------------------------ classification
    def sector_map(self) -> dict[str, str]:
        import os
        path = self.r.sector_map_file
        try:
            m = os.path.getmtime(path)
        except OSError:
            return {}
        if self._map_cache is None or self._map_cache[0] != m:
            self._map_cache = (m, load_sector_map(path))
        return self._map_cache[1]

    def classify(self, pos: dict, overrides: dict, sector_map: dict, profiles: dict | None = None) -> dict:
        return classify_position(pos, overrides, sector_map, profiles)

    def import_discrepancy(self, pos: dict) -> str | None:
        """Compare StockTrak's reported unrealized % with ours using the SAME import-time price and cost basis."""
        rep, ip, cost = D(pos.get("reported_return_pct")), D(pos.get("import_price")), D(pos.get("avg_cost"))
        if rep is None or ip is None or cost is None or cost <= 0 or ip <= 0:
            return None
        local = unrealized_return(ip, cost)
        if abs(local - rep) > self.r.discrepancy_pct:
            return f"StockTrak reports {rep:+.2f}% but cost basis {cost} and its price {ip} give {local:+.2f}% - verify the cost-basis definition"
        return None

    def cost_label(self, pos: dict) -> str:
        cs, m = pos.get("cost_source"), pos.get("cost_method") or "average"
        recon = {"reconciled": "reconciled with StockTrak", "cost_differs": "differs from StockTrak's displayed average",
                 "qty_mismatch": "quantity mismatch - StockTrak figures used", "no_transactions": "no transactions to verify",
                 "transactions_only": "no displayed holdings to compare"}.get(pos.get("recon_status") or "", "")
        fees = ", incl. fees" if self.r.include_fees else ""
        base = {"transactions": f"StockTrak transactions, locally calculated ({m} cost{fees})",
                "stocktrak_display": "StockTrak displayed average cost (not verified against transactions)",
                "transactions_only": f"StockTrak transactions only ({m} cost{fees})"}.get(cs or "", "StockTrak import")
        return base + (f" - {recon}" if recon else "")

    @staticmethod
    def _pnl(price: Decimal, cost: Decimal, qty) -> str | None:
        q = D(qty)
        return None if q is None else str((price - cost) * q)

    def session_ok(self, name: str) -> bool:
        return name == "regular" or (self.r.extended_hours and name in ("pre", "after"))

    def _freshness(self, session: str) -> str:
        info = self.provider.info
        return ("" if info.realtime else "Delayed - ") + info.freshness + (" - extended hours" if session in ("pre", "after") else "")

    # --------------------------------------------------------------- evaluation
    def _evaluate_all(self, now: datetime, positions: list[dict], quotes: dict[str, Quote], res: RiskCycle) -> list[PosEval]:
        overrides, smap, states = self.db.risk_overrides(), self.sector_map(), self.db.risk_states()
        profiles = {p["ticker"]: self.db.get_profile_any_age(p["ticker"]) for p in positions}
        out = []
        for pos in positions:
            ev = self._evaluate(pos, quotes.get(pos["ticker"]), now, overrides, smap, states.get(pos["position_key"]) or
                                self.db.risk_state(pos["position_key"]), profiles)
            out.append(ev)
            res.evaluated += ev.status == "ok"
            res.unclassified += ev.status == "unclassified"
            res.stale += ev.status in ("stale", "no_price")
            res.missing += ev.status == "missing_cost"
            res.alerts += ev.alert_created
        return out

    def _evaluate(self, pos: dict, q: Quote | None, now: datetime, overrides: dict, smap: dict, st: dict,
                  profiles: dict | None = None) -> PosEval:
        key, t = pos["position_key"], pos["ticker"]
        cls = self.classify(pos, overrides, smap, profiles)
        ev = PosEval(t, key, "ok", strategy=cls["strategy"], sector=cls["sector"], sector_source=cls["source"])
        base = {"last_eval_at": iso(now)}
        cost = D(pos.get("avg_cost"))
        if cost is None or cost <= 0:
            ev.status, ev.detail = "missing_cost", "average cost basis missing or not positive - cannot compute a return"
            self.db.risk_commit(key, {**base, "status": ev.status, "detail": ev.detail}, None, now)
            return ev
        reason = None
        if q is None:
            ev.status, reason = "no_price", "no price returned by the market-data source"
        elif q.price is None or not q.price.is_finite() or q.price <= 0:
            ev.status, reason = "no_price", "invalid price"
        elif q.ts > now + timedelta(seconds=10):
            ev.status, reason = "no_price", "price timestamp is in the future"
        elif (now - q.ts).total_seconds() > self.r.max_price_age:
            ev.status, reason = "stale", f"price is {int((now - q.ts).total_seconds())}s old (limit {self.r.max_price_age}s)"
        elif not self.session_ok(session_at(q.ts).name):
            ev.status, reason = "stale", "price was not observed in a monitored trading session"
        if reason:
            ev.detail = reason  # outage/stale data: state and alert levels are left untouched (not a recovery)
            self.db.risk_commit(key, {**base, "status": ev.status, "detail": reason}, None, now)
            return ev
        ev.price, ev.price_ts = q.price, q.ts
        ev.ret = unrealized_return(q.price, cost)
        common = {**base, "detail": None, "last_return": str(ev.ret), "last_price": str(q.price), "last_price_ts": iso(q.ts)}
        if cls["strategy"] is None:
            ev.status, ev.detail = "unclassified", cls["reason"]
            self.db.risk_commit(key, {**common, "status": "unclassified", "detail": cls["reason"], "strategy": None}, None, now)
            return ev
        take, stop = (st.get("take_level") or 0), (st.get("stop_level") or 0)
        if st.get("strategy") != cls["strategy"]:
            take = stop = 0  # new rule set (first evaluation or manual reclassification): evaluate afresh
        last_alert = parse_iso(st["last_alert_at"]) if st.get("last_alert_at") else None
        d = decide(RULES[cls["strategy"]], ev.ret, take, stop, now, last_alert, self.r.rearm_buffer, self.r.reminder_seconds)
        ev.state = d.state
        state = {**common, "status": "ok", "strategy": cls["strategy"], "take_level": d.take_level,
                 "stop_level": d.stop_level, "state": d.state}
        alert = None
        if d.alert:
            a = d.alert
            note = self.import_discrepancy(pos)
            alert = {"ticker": t, "side": a["side"], "kind": a["kind"], "level": a["level"], "strategy": cls["strategy"],
                     "sector": cls["sector"], "company": pos.get("company"), "quantity": pos.get("quantity"),
                     "avg_cost": pos.get("avg_cost"), "price": str(q.price), "return_pct": str(ev.ret),
                     "assess_threshold": a["assess_threshold"], "sell_threshold": a["sell_threshold"],
                     "price_ts": iso(q.ts), "freshness": self._freshness(session_at(q.ts).name),
                     "currency": pos.get("currency") or "USD", "note": note,
                     "cost_source": self.cost_label(pos), "price_source": self.provider.info.name,
                     "pnl": self._pnl(q.price, cost, pos.get("quantity")),
                     "channel_id": str(self.r.take_profit_channel_id if a["side"] == "take_profit" else self.r.stop_loss_channel_id)}
            state.update(last_alert_at=iso(now), last_alert_state=d.state)
            ev.alert_created = True
        self.db.risk_commit(key, state, alert, now)
        return ev

    # ------------------------------------------------------------------- cycle
    async def run_cycle(self) -> RiskCycle | None:
        if self._lock.locked():
            return None
        async with self._lock:
            now = self.clock()
            res = RiskCycle(session=(sess := session_at(now)).name)
            await self._set("risk.session", sess.name)
            positions = await asyncio.to_thread(self.db.risk_positions)
            res.positions = len(positions)
            if not positions:
                res.skipped = "no active positions (run /risk sync)"
            elif not self.session_ok(sess.name):
                res.skipped = f"market {sess.label}" + (f" ({sess.reason})" if sess.reason else "")
            else:
                try:
                    await self._ensure_profiles(positions)
                    quotes = await self.provider.quotes(sorted({p["ticker"] for p in positions}))
                    await asyncio.to_thread(self._evaluate_all, now, positions, quotes, res)
                except ProviderError as e:
                    res.error, res.error_category = str(e), e.category
                    await self._failure(now, str(e), e.category, e.status, e.retry_after)
                except Exception as e:  # noqa: BLE001
                    log.exception("Unexpected risk-monitor failure")
                    res.error, res.error_category = f"Unexpected {type(e).__name__}", "error"
                    await self._failure(now, res.error, "error", None, None)
                else:
                    for k, v in (("risk.last_poll", iso(now)), ("risk.failures", "0")):
                        await self._set(k, v)
            return res

    async def _ensure_profiles(self, positions: list[dict]) -> None:
        """Fetch (and persistently cache) the Finnhub profile of positions whose sector is otherwise unknown."""
        if not hasattr(self.provider, "profile"):
            return
        overrides, smap = await asyncio.to_thread(self.db.risk_overrides), self.sector_map()
        for p in positions:
            if self.classify(p, overrides, smap)["strategy"] is None and \
                    await asyncio.to_thread(self.db.get_profile_any_age, p["ticker"]) is None:
                try:
                    await self.provider.profile(p["ticker"])
                except ProviderError as e:
                    if e.category in ("auth", "plan", "rate_limited", "budget"):
                        break  # no point trying the remaining tickers now
                except Exception:  # noqa: BLE001
                    log.exception("Profile lookup failed for %s", p["ticker"])

    async def _set(self, k: str, v: str) -> None:
        await asyncio.to_thread(self.db.set_setting, k, v)

    async def _failure(self, now, msg, category, status, retry_after) -> None:
        n = int(await asyncio.to_thread(self.db.get_setting, "risk.failures", "0") or 0) + 1
        for k, v in (("risk.failures", str(n)), ("risk.last_error", f"[{category}{f' HTTP {status}' if status else ''}] {msg}"[:300]),
                     ("risk.last_error_at", iso(now)), ("risk.retry_after", str(retry_after or 0))):
            await self._set(k, v)
        log.warning("Price-source failure #%d [%s]: %s", n, category, msg)

    # --------------------------------------------------------------- StockTrak
    async def ingest_import(self, result) -> None:
        await ingest_result(self.db, self.r, result, self.clock())
        await self._set("risk.last_import", iso(self.clock()))

    async def sync(self):
        """Refresh holdings through the existing StockTrak adapter (positions are ingested by the import hook)."""
        async with self._sync_lock:
            out = await self.scheduler.run_sync()
            await self._set("risk.last_sync_ok" if out.ok else "risk.last_sync_error",
                            iso(self.clock()) if out.ok else out.message[:300])
            return out

    # ---------------------------------------------------------------- delivery
    async def deliver(self) -> dict:
        if self.send is None or self._deliver_lock.locked():
            return {"sent": 0, "failed": 0}
        async with self._deliver_lock:
            out, now = {"sent": 0, "failed": 0}, self.clock()
            alerts = await asyncio.to_thread(self.db.risk_due_alerts, 10, now)
            # AI second opinions for the whole batch run at the same time: a slow AI delays the batch once, not once per alert
            payloads = await asyncio.gather(*(self._with_advice(a) for a in alerts))
            for a, payload in zip(alerts, payloads):
                try:
                    mid = await self.send(payload)
                except Exception as e:  # noqa: BLE001
                    await asyncio.to_thread(self.db.risk_alert_failed, a["id"], f"{type(e).__name__}: {e}", self.r.max_attempts, now)
                    out["failed"] += 1
                else:  # delivered only once Discord returned a message id
                    await asyncio.to_thread(self.db.risk_alert_sent, a["id"], mid, now)
                    out["sent"] += 1
            return out

    async def _with_advice(self, alert: dict) -> dict:
        """The alert as it will be sent: unchanged unless the AI answered in time. The stored alert row, the risk state and
        the rules are never modified by this step, and a failure here can only mean 'no AI section'."""
        if self.advisor is None:
            return alert
        try:
            advice = await self.advisor.advise_alert(alert)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("AI advice step failed; sending the alert without it")
            return alert
        return {**alert, "ai_advice": advice.as_dict()} if advice else alert

    # ------------------------------------------------------------------- loops
    def reschedule(self) -> None:
        """Called by /reload after the config swap: a sleeping poll loop re-reads self.r.poll_interval now (no new task)."""
        self._wake.set()

    async def _nap(self, delay: float, normal: bool) -> None:
        """Sleep `delay` s. Woken by reschedule(): a normal wait is re-measured against the NEW interval; a backoff wait is kept."""
        start = time.monotonic()
        remaining = delay
        while remaining > 0:
            self._wake.clear()
            sleeper, waiter = asyncio.ensure_future(self.sleep(remaining)), asyncio.ensure_future(self._wake.wait())
            try:
                done, _ = await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in (sleeper, waiter):
                    t.cancel()
            if sleeper in done:
                sleeper.result()  # re-raise what the sleep raised (e.g. cancellation)
                return
            elapsed = time.monotonic() - start
            remaining = (self.r.poll_interval if normal else delay) - elapsed

    async def _poll_loop(self) -> None:
        while True:
            delay = base = self.r.poll_interval
            try:
                res = await self.run_cycle()
                await self.deliver()
                if res and res.error:
                    fails = int(self.db.get_setting("risk.failures", "1") or 1)
                    delay = max(min(self.r.poll_interval * 2 ** min(fails, 5), 600),
                                float(self.db.get_setting("risk.retry_after", "0") or 0))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Risk poll loop crashed; continuing")
            await self._nap(delay, delay == base)

    async def _sync_loop(self) -> None:
        await self.sleep(5)
        while True:
            try:
                await self.sync()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Risk sync loop crashed; continuing")
            await self.sleep(self.r.sync_interval)

    async def _retry_loop(self) -> None:
        while True:
            try:
                await self.deliver()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Risk delivery loop crashed; continuing")
            await self.sleep(15)

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(f(), name=n) for n, f in
                       (("risk-poll", self._poll_loop), ("risk-sync", self._sync_loop), ("risk-retry", self._retry_loop))]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
