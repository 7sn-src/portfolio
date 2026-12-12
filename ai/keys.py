"""API-key lists with automatic fail-over. Used for both OpenRouter and Finnhub.

Secrets never leave this module: `status()`, `repr()` and every label only say "key #2", never the value.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Callable, Iterable

from text import utcnow

_SPLIT = re.compile(r"[,;\s]+")
_PLACEHOLDER = re.compile(r"put-your|your[_-]?key|changeme|xxxx", re.I)


def parse_keys(*raw: str | None) -> tuple[str, ...]:
    """'k1, k2;k3' (any number of variables) -> ('k1','k2','k3'). Order is kept (first = preferred), duplicates,
    surrounding quotes and obvious placeholders are dropped."""
    out: list[str] = []
    for chunk in raw:
        for part in _SPLIT.split(chunk or ""):
            part = part.strip().strip("'\"")
            part = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*=", "", part)  # tolerate a pasted "NAME=" prefix (real keys never contain "=")
            if part and not _PLACEHOLDER.search(part) and part not in out:
                out.append(part)
    return tuple(out)


class KeyPool:
    """Ordered keys. `pick()` returns the first key that is not cooling down.

    A key is parked (`cool`) when the provider rejects it or rate-limits it, and comes back by itself afterwards.
    `keep_one=True` never parks the last usable key (the legacy single-key behaviour of the Finnhub client: it keeps
    trying and reports the error instead of going silent).
    """

    def __init__(self, keys: Iterable[str], *, keep_one: bool = False, clock: Callable[[], datetime] = utcnow):
        self._keys = tuple(keys)
        self.keep_one, self.clock = keep_one, clock
        self._until: dict[int, datetime] = {}
        self._reason: dict[int, str] = {}

    def __len__(self) -> int:
        return len(self._keys)

    def __repr__(self) -> str:  # never show key material
        return f"KeyPool({len(self._keys)} key(s))"

    def secret(self, index: int) -> str:
        """The key value itself - only for building the request header. Never log or display it."""
        return self._keys[index]

    def label(self, index: int) -> str:
        return f"key #{index + 1}"

    def _cooling(self, i: int, now: datetime) -> bool:
        until = self._until.get(i)
        if until is None:
            return False
        if now >= until:
            self._until.pop(i, None)
            self._reason.pop(i, None)
            return False
        return True

    def available(self, exclude: Iterable[int] = ()) -> list[int]:
        now, skip = self.clock(), set(exclude)
        return [i for i in range(len(self._keys)) if i not in skip and not self._cooling(i, now)]

    def pick(self, exclude: Iterable[int] = ()) -> tuple[int, str] | None:
        free = self.available(exclude)
        return (free[0], self._keys[free[0]]) if free else None

    def has_available(self) -> bool:
        return bool(self.available())

    def cool(self, index: int, seconds: float, reason: str) -> bool:
        """Park a key for `seconds`. Returns False (and does nothing) when keep_one would leave no usable key."""
        return self.cool_until(index, self.clock() + timedelta(seconds=max(1.0, seconds)), reason)

    def cool_until(self, index: int, until: datetime, reason: str) -> bool:
        if self.keep_one and self.available() == [index]:
            return False
        self._until[index] = until
        self._reason[index] = reason[:120]
        return True

    def clear(self, index: int) -> None:
        self._until.pop(index, None)
        self._reason.pop(index, None)

    def scrub(self, text: str) -> str:
        """Mask every key value in `text` (defence in depth for anything that might be logged or shown)."""
        for k in self._keys:
            if k:
                text = text.replace(k, "***")
        return text

    def status(self) -> list[dict]:
        now = self.clock()
        out = []
        for i in range(len(self._keys)):
            cooling = self._cooling(i, now)
            out.append({"key": self.label(i), "state": "cooling" if cooling else "ready",
                        "until": self._until[i] if cooling else None, "reason": self._reason.get(i, "") if cooling else ""})
        return out
