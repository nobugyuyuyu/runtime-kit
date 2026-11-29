"""Shared, non-blocking cooldown for public HTTP requests (standard library only)."""

import math
import threading
from email.utils import parsedate_to_datetime


class RequestCooldown(RuntimeError):
    pass


class RequestLimits:
    def __init__(self, clock):
        self.clock = clock
        self.lock = threading.Lock()
        self.until = 0
        self.reason = None
        self.failures = 0
        self.weight = 0
        self.minute = None
        self.limit = 2400  # Conservative fallback; exchangeInfo can lower it.

    def restore(self, saved):
        with self.lock:
            until = saved.get("cooldownUntil", 0)
            if isinstance(until, (int, float)) and math.isfinite(until) and until > self.clock():
                self.until = until
                self.reason = saved.get("reason", "RESTORED_COOLDOWN")
                self.failures = min(10, max(0, int(saved.get("failures", 0))))

    def check(self):
        with self.lock:
            if self.clock() < self.until:
                raise RequestCooldown("Public API cooldown until %d (%s)" % (self.until, self.reason))

    def observe(self, headers, status=200, data=None):
        headers = {k.lower(): v for k, v in headers.items()}
        now = self.clock()
        with self.lock:
            minute = int(now // 60000)
            if minute != self.minute:
                self.minute, self.weight = minute, 0
            try:
                self.weight = max(self.weight, int(headers.get("x-mbx-used-weight-1m", 0)))
            except (TypeError, ValueError):
                pass
            if isinstance(data, dict):
                for rule in data.get("rateLimits", []):
                    if (rule.get("rateLimitType") == "REQUEST_WEIGHT" and rule.get("interval") == "MINUTE"
                            and rule.get("intervalNum") == 1):
                        value = rule.get("limit")
                        if isinstance(value, int) and value > 0:
                            self.limit = min(2400, value)
            if status in (418, 429) or status >= 500:
                self.failures = min(self.failures + 1, 10)
                base = 120 if status == 418 else 60 if status == 429 else 5
                delay = min(base * 2 ** (self.failures - 1), 3600)
                retry = headers.get("retry-after")
                if retry is not None:
                    try:
                        seconds = float(retry)
                    except (ValueError, TypeError):
                        try:
                            seconds = parsedate_to_datetime(retry).timestamp() - now / 1000
                        except (ValueError, TypeError, OverflowError):
                            seconds = 0
                    if math.isfinite(seconds):
                        delay = max(delay, seconds)
                self.until = max(self.until, now + delay * 1000)
                self.reason = "HTTP_%d" % status
            elif now >= self.until:
                self.failures = 0
            if self.weight >= self.limit * 0.8:
                boundary = (minute + 1) * 60000 + 1000
                if boundary > self.until:
                    self.until, self.reason = boundary, "WEIGHT_HIGH"

    def snapshot(self):
        with self.lock:
            return dict(cooldownUntil=self.until, reason=self.reason, failures=self.failures,
                        usedWeight1m=self.weight, weightMinute=self.minute, weightLimit=self.limit)
