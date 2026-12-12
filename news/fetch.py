"""Resilient HTTP fetching (stdlib transport, async interface).

Why urllib instead of aiohttp: the previous code used ``resp.content.read(n)``, which in aiohttp returns
*up to* n bytes (typically only the first buffered chunk), silently truncating large feeds. This layer
always reads the whole body, checks it against Content-Length, decodes gzip/deflate itself, and is
testable against a local HTTP server without third-party packages.
"""
from __future__ import annotations

import asyncio
import http.client
import logging
import random
import socket
import ssl
import time
import urllib.error
import urllib.request
import urllib.robotparser
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable
from urllib.parse import urlsplit

log = logging.getLogger("fetch")

TRANSIENT_KINDS = {"timeout", "connection", "truncated"}
SAFE_HEADERS = ("content-type", "content-encoding", "content-length", "retry-after", "server", "etag",
                "last-modified", "date")  # never print cookies / authorization / set-cookie


class FetchError(Exception):
    """category: timeout|connection|truncated|empty|rate_limited|http_403|http_4xx|http_5xx|decode|
    too_large|config|robots|unknown_ticker|cik_map|error"""

    def __init__(self, message: str, category: str = "error", status: int | None = None,
                 retry_after: float | None = None, transient: bool = False):
        super().__init__(message)
        self.category, self.status, self.retry_after, self.transient = category, status, retry_after, transient


class TransportError(Exception):
    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind


@dataclass
class FetchResult:
    status: int
    body: bytes = b""
    etag: str | None = None
    last_modified: str | None = None
    content_type: str = ""
    attempts: int = 1


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def urllib_transport(url: str, headers: dict, timeout: float, max_bytes: int) -> tuple[int, dict, bytes]:
    """One HTTP GET. Returns (status, lower-cased headers, RAW body). Redirects are followed by urllib."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            chunks, total = [], 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise TransportError("too_large", "response exceeds size limit")
                chunks.append(chunk)
            body = b"".join(chunks)
            declared = hdrs.get("content-length")
            if declared and declared.isdigit() and "chunked" not in hdrs.get("transfer-encoding", "").lower() \
                    and len(body) < int(declared):
                # http.client does not raise for short non-chunked reads read in pieces: check it ourselves
                raise TransportError("truncated", f"got {len(body)} of {declared} bytes")
            return resp.status, hdrs, body
    except urllib.error.HTTPError as e:  # 3xx-5xx that were not followed
        hdrs = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
        try:
            body = e.read(2000)
        except Exception:  # noqa: BLE001
            body = b""
        return e.code, hdrs, body
    except TransportError:
        raise
    except http.client.IncompleteRead as e:
        raise TransportError("truncated", f"incomplete read ({len(e.partial)} bytes)") from e
    except (socket.timeout, TimeoutError) as e:
        raise TransportError("timeout", "socket timeout") from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise TransportError("timeout", "connect timeout") from e
        raise TransportError("connection", type(e.reason).__name__) from e
    except (ConnectionError, http.client.HTTPException, ssl.SSLError, OSError) as e:
        raise TransportError("connection", type(e).__name__) from e


def decode_body(body: bytes, headers: dict, max_bytes: int) -> bytes:
    enc = headers.get("content-encoding", "").strip().lower()
    if enc in ("", "identity"):
        return body
    if enc in ("gzip", "x-gzip"):
        attempts = [16 + zlib.MAX_WBITS]
    elif enc == "deflate":
        attempts = [zlib.MAX_WBITS, -zlib.MAX_WBITS]
    else:
        raise FetchError(f"unsupported Content-Encoding {enc!r}", "decode")
    last: Exception | None = None
    for wbits in attempts:
        d = zlib.decompressobj(wbits)
        try:
            out = d.decompress(body, max_bytes + 1)
        except zlib.error as e:
            last = e
            continue
        if len(out) > max_bytes:
            raise FetchError("decompressed response too large", "too_large")
        if not d.eof:
            raise FetchError("compressed stream ended early", "truncated", transient=True)
        return out
    raise FetchError(f"could not decompress ({last})", "decode")


class HttpFetcher:
    def __init__(self, user_agent: str, *, timeout: float = 15.0, total_timeout: float = 45.0,
                 max_bytes: int = 5_000_000, retries: int = 3, backoff_base: float = 1.0,
                 max_retry_after: float = 60.0, default_min_interval: float = 0.5,
                 host_min_interval: dict[str, float] | None = None, transport: Callable | None = None,
                 sleep=asyncio.sleep, rng: Callable[[], float] = random.random):
        self.user_agent, self.timeout, self.total_timeout = user_agent, timeout, total_timeout
        self.max_bytes, self.retries, self.backoff_base = max_bytes, max(1, retries), backoff_base
        self.max_retry_after, self.default_min_interval = max_retry_after, default_min_interval
        self.host_min_interval = {"www.sec.gov": 0.2, "data.sec.gov": 0.2, **(host_min_interval or {})}
        self.transport, self.sleep, self.rng = transport or urllib_transport, sleep, rng
        self._locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}

    async def fetch(self, url: str, etag: str | None = None, last_modified: str | None = None,
                    user_agent: str | None = None, accept: str | None = None,
                    extra_headers: dict | None = None, retry_rate_limited: bool = True) -> FetchResult:
        # extra_headers may hold API keys: never logged. retry_rate_limited=False raises a 429 at once instead of waiting
        # and retrying (the Finnhub client uses it when it has another API key to switch to).
        host = urlsplit(url).netloc.lower()
        headers = {"User-Agent": user_agent or self.user_agent, "Accept-Encoding": "gzip, deflate",
                   "Accept": accept or "application/rss+xml, application/atom+xml, application/xml, "
                                       "text/xml, application/json;q=0.9, */*;q=0.5"}
        headers.update(extra_headers or {})
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        async with self._locks.setdefault(host, asyncio.Lock()):  # one in-flight request per host
            for attempt in range(1, self.retries + 1):
                await self._pace(host)
                try:
                    res = await self._once(url, headers)
                except FetchError as e:
                    if not e.transient or attempt >= self.retries or (e.category == "rate_limited" and not retry_rate_limited):
                        raise
                    delay = self._delay(e, attempt)
                    if delay is None:  # Retry-After is longer than we are willing to block: let the scheduler back off
                        raise
                    log.warning("Transient %s fetching %s (attempt %d/%d); retrying in %.1fs",
                                e.category, url, attempt, self.retries, delay)
                    await self.sleep(delay)
                    continue
                res.attempts = attempt
                return res
        raise AssertionError("unreachable")

    def _delay(self, e: FetchError, attempt: int) -> float | None:
        if e.retry_after is not None:
            return None if e.retry_after > self.max_retry_after else e.retry_after
        return self.backoff_base * 2 ** (attempt - 1) * (0.5 + self.rng())  # exponential backoff + jitter

    async def _pace(self, host: str) -> None:
        interval = self.host_min_interval.get(host, self.default_min_interval)
        wait = self._last.get(host, 0.0) + interval - time.monotonic()
        if wait > 0:
            await self.sleep(wait)
        self._last[host] = time.monotonic()

    async def _once(self, url: str, headers: dict) -> FetchResult:
        try:
            status, hdrs, raw = await asyncio.wait_for(
                asyncio.to_thread(self.transport, url, headers, self.timeout, self.max_bytes), self.total_timeout)
        except asyncio.TimeoutError:
            raise FetchError(f"timed out after {self.total_timeout:.0f}s", "timeout", transient=True) from None
        except TransportError as e:
            raise FetchError(f"{e.kind}: {e}", e.kind, transient=e.kind in TRANSIENT_KINDS) from None
        finally:
            self._last[urlsplit(url).netloc.lower()] = time.monotonic()
        if status == 304:
            return FetchResult(304, etag=headers.get("If-None-Match"), last_modified=headers.get("If-Modified-Since"))
        if status == 429:
            raise FetchError("rate limited (HTTP 429)", "rate_limited", 429,
                             parse_retry_after(hdrs.get("retry-after")), transient=True)
        if status == 403:
            raise FetchError("forbidden (HTTP 403) - check User-Agent/contact and provider policy", "http_403", 403)
        if status >= 500:
            raise FetchError(f"server error (HTTP {status})", "http_5xx", status,
                             parse_retry_after(hdrs.get("retry-after")), transient=True)
        if status != 200:
            raise FetchError(f"unexpected HTTP {status}", "http_4xx" if status >= 400 else "error", status)
        body = decode_body(raw, hdrs, self.max_bytes)
        if not body.strip():
            raise FetchError("empty response body", "empty", 200, transient=True)
        return FetchResult(200, body, hdrs.get("etag"), hdrs.get("last-modified"), hdrs.get("content-type", ""))

    async def close(self) -> None:  # kept for interface compatibility
        return None


async def diagnose_url(fetcher: HttpFetcher, url: str, user_agent: str | None = None) -> dict:
    """Single un-retried request for investigation: status, safe headers, lengths, truncated preview."""
    headers = {"User-Agent": user_agent or fetcher.user_agent, "Accept-Encoding": "gzip, deflate", "Accept": "*/*"}
    out: dict = {"url": url}
    try:
        status, hdrs, raw = await asyncio.wait_for(
            asyncio.to_thread(fetcher.transport, url, headers, fetcher.timeout, fetcher.max_bytes), fetcher.total_timeout)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{getattr(e, 'kind', type(e).__name__)}: {e}"
        return out
    out.update(status=status, headers={k: hdrs[k] for k in SAFE_HEADERS if k in hdrs}, raw_bytes=len(raw))
    try:
        body = decode_body(raw, hdrs, fetcher.max_bytes)
    except FetchError as e:
        out["decode_error"] = str(e)
        body = raw
    out["decoded_bytes"] = len(body)
    out["preview"] = body[:200].decode("utf-8", "replace").encode("unicode_escape").decode("ascii")
    return out


class RobotsGuard:
    """Respects robots.txt per host (cached 24h). Fails open if robots.txt is unreachable."""

    def __init__(self, fetcher, user_agent: str, ttl: float = 86400):
        self.fetcher, self.user_agent, self.ttl = fetcher, user_agent, ttl
        self._cache: dict[str, tuple[float, urllib.robotparser.RobotFileParser | None]] = {}

    async def allowed(self, url: str) -> bool:
        p = urlsplit(url)
        host = f"{p.scheme}://{p.netloc}"
        hit = self._cache.get(host)
        if not hit or time.monotonic() - hit[0] > self.ttl:
            parser = None
            try:
                res = await self.fetcher.fetch(f"{host}/robots.txt", accept="text/plain,*/*;q=0.5")
                if res.status == 200:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse(res.body.decode("utf-8", "replace").splitlines())
            except Exception:  # noqa: BLE001
                parser = None
            hit = (time.monotonic(), parser)
            self._cache[host] = hit
        return True if hit[1] is None else hit[1].can_fetch(self.user_agent, url)
