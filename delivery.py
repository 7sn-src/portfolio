"""Controlled-batch delivery with a persistent retry queue (backed by delivery_history)."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from database import Database
from text import parse_iso, utcnow

Sender = Callable[[dict], Awaitable[str | None]]
Enricher = Callable[[dict], Awaitable[None]]
log = logging.getLogger("delivery")


async def deliver_batch(db: Database, send: Sender, *, batch_size: int = 5, delay: float = 2.0,
                        expire_hours: int | None = 48, max_attempts: int = 6,
                        now: datetime | None = None, enrich: Enricher | None = None) -> dict:
    now = now or utcnow()
    rows = await asyncio.to_thread(db.due_deliveries, batch_size, now)
    result = {"sent": 0, "failed": 0, "expired": 0}

    def expired(row: dict) -> bool:
        ref = parse_iso(row["published_at"] or row["first_seen"])
        return bool(expire_hours) and now - ref > timedelta(hours=expire_hours)

    async def safe_enrich(row: dict) -> None:  # optional AI extras: whatever happens, the article is still sent as before
        try:
            await enrich(row)
        except Exception:  # noqa: BLE001
            row.pop("ai", None)
            log.exception("News enrichment failed; sending the article without it")

    if enrich is not None:  # all articles of the batch are enriched at the same time, so one slow AI call delays only once
        await asyncio.gather(*(safe_enrich(r) for r in rows if not expired(r)))
    for i, row in enumerate(rows):
        if expired(row):
            await asyncio.to_thread(db.mark_expired, row["id"], now)  # avoid flooding after long downtime
            result["expired"] += 1
            continue
        try:
            message_id = await send(row)
        except Exception as e:  # noqa: BLE001 - any send failure is retried later
            await asyncio.to_thread(db.mark_failed, row["id"], f"{type(e).__name__}: {e}", max_attempts, now)
            result["failed"] += 1
        else:
            await asyncio.to_thread(db.mark_sent, row["id"], message_id, now)
            result["sent"] += 1
        if delay and i < len(rows) - 1:
            await asyncio.sleep(delay)
    return result
