"""Rate limiting for the public try endpoint.

The try endpoint spends the owner's Ollama Cloud allowance, so it is capped
three ways: per visitor, per hour across everyone, and per day across
everyone. The daily ceiling is the one that actually protects the bill — the
others just stop one person monopolising the thing.

Counters are in memory. A Sprite that goes cold forgets them, which is
acceptable here: a cold Sprite has by definition not been serving anyone, and
the daily ceiling is deliberately low enough that losing it costs little.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field

HOUR = 3600.0
DAY = 86400.0


@dataclass
class Decision:
    allowed: bool
    reason: str = ""
    retry_after: int = 0


@dataclass
class RateLimiter:
    per_ip_per_hour: int
    global_per_hour: int
    global_per_day: int

    _by_ip: dict[str, deque[float]] = field(default_factory=dict)
    _global: deque[float] = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @staticmethod
    def _trim(stamps: deque[float], window: float, now: float) -> None:
        while stamps and now - stamps[0] > window:
            stamps.popleft()

    def check(self, ip: str) -> Decision:
        now = time.time()
        with self._lock:
            self._trim(self._global, DAY, now)

            within_day = len(self._global)
            within_hour = sum(1 for t in self._global if now - t <= HOUR)

            if within_day >= self.global_per_day:
                oldest = self._global[0]
                return Decision(False, "Quarry has hit its daily free-try limit. "
                                       "It resets on a rolling 24-hour window.",
                                int(DAY - (now - oldest)) + 1)
            if within_hour >= self.global_per_hour:
                return Decision(False, "Quarry is busy — too many tries in the last hour. "
                                       "Give it a few minutes.", 300)

            stamps = self._by_ip.setdefault(ip, deque())
            self._trim(stamps, HOUR, now)
            if len(stamps) >= self.per_ip_per_hour:
                return Decision(False, f"You've used your {self.per_ip_per_hour} free tries "
                                       "for this hour.", int(HOUR - (now - stamps[0])) + 1)
        return Decision(True)

    def record(self, ip: str) -> None:
        now = time.time()
        with self._lock:
            self._by_ip.setdefault(ip, deque()).append(now)
            self._global.append(now)
            # Stop the per-IP map growing without bound on a long-lived Sprite.
            if len(self._by_ip) > 5000:
                for key in [k for k, v in self._by_ip.items() if not v or now - v[-1] > HOUR]:
                    self._by_ip.pop(key, None)

    def snapshot(self) -> dict[str, int]:
        now = time.time()
        with self._lock:
            self._trim(self._global, DAY, now)
            return {
                "tries_last_hour": sum(1 for t in self._global if now - t <= HOUR),
                "tries_last_day": len(self._global),
                "hourly_cap": self.global_per_hour,
                "daily_cap": self.global_per_day,
            }


def client_ip(headers, fallback: str = "unknown") -> str:
    """Best-effort client address.

    Behind Cloudflare and Fly's proxy the socket address is a proxy, so prefer
    the forwarding headers. These are spoofable, which is why they only shape
    the per-visitor limit — the global caps are what actually bound the spend.
    """
    for name in ("cf-connecting-ip", "fly-client-ip", "x-real-ip"):
        value = headers.get(name)
        if value:
            return value.strip()[:64]
    forwarded = headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return fallback
