"""Offline public HTTP cooldown tests."""

import io
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from request_limits import RequestCooldown, RequestLimits
from strategy_v82 import BinancePublic


class RequestLimitTests(unittest.TestCase):
    def setUp(self):
        self.time = 120000
        self.guard = RequestLimits(lambda: self.time)

    def test_retry_after_formats_and_fallback(self):
        cases = [(429, "180", 180), (418, "bad", 120), (429, "NaN", 60),
                 (503, None, 5), (429, formatdate(420, usegmt=True), 300)]
        for status, retry, delay in cases:
            with self.subTest(status=status, retry=retry):
                guard = RequestLimits(lambda: self.time)
                guard.observe({} if retry is None else {"Retry-After": retry}, status)
                self.assertEqual(guard.snapshot()["cooldownUntil"], self.time + delay * 1000)
                with self.assertRaises(RequestCooldown):
                    guard.check()
                self.time += delay * 1000
                guard.check()
                self.time = 120000

    def test_parallel_success_does_not_cancel_ban_and_restart_restores_it(self):
        self.guard.observe({"retry-after": "3600"}, 418)
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda _: self.guard.observe({}), range(40)))
        restarted = RequestLimits(lambda: self.time)
        restarted.restore(self.guard.snapshot())
        with self.assertRaises(RequestCooldown):
            restarted.check()
        self.assertEqual(restarted.snapshot()["cooldownUntil"], 3720000)
        self.time = 3720000
        restarted.observe({})
        restarted.check()
        self.assertEqual(restarted.snapshot()["failures"], 0)

    def test_weight_headers_limit_and_minute_reset(self):
        self.guard.observe({"X-MBX-USED-WEIGHT-1M": "799"}, data={"rateLimits": [
            dict(rateLimitType="REQUEST_WEIGHT", interval="MINUTE", intervalNum=1, limit=1000)]})
        self.guard.check()
        self.guard.observe({"X-MBX-USED-WEIGHT-1M": "800"})
        self.guard.observe({"X-MBX-USED-WEIGHT-1M": "700"})
        with self.assertRaises(RequestCooldown):
            self.guard.check()
        self.assertEqual(self.guard.snapshot()["usedWeight1m"], 800)
        self.time = 181000
        self.guard.observe({"X-MBX-USED-WEIGHT-1M": "5"})
        self.guard.check()
        self.assertEqual(self.guard.snapshot()["usedWeight1m"], 5)
        self.guard.observe({"X-MBX-USED-WEIGHT-1M": "invalid"})

    def test_exponential_failures_and_success_recovery(self):
        for expected in (180000, 240000, 360000):
            self.guard.observe({}, 429)
            self.assertEqual(self.guard.snapshot()["cooldownUntil"], expected)
        self.time = 360000
        self.guard.observe({})
        self.guard.observe({}, 429)
        self.assertEqual(self.guard.snapshot()["cooldownUntil"], 420000)

    def test_http_rejection_blocks_queued_requests_without_retrying(self):
        c = BinancePublic(clock=lambda: self.time)
        error = HTTPError("https://fapi.binance.com", 429, "limited", {"Retry-After": "300"}, io.BytesIO())
        try:
            with patch("strategy_v82.urlopen", side_effect=error) as send:
                with self.assertRaises(HTTPError):
                    c.http_get("time", {})
                with self.assertRaises(RequestCooldown):
                    c.bundle({str(i): ("time", {}) for i in range(30)})
                self.assertEqual(send.call_count, 1)
                self.assertTrue(error.fp.closed)
        finally:
            c.close()

    def test_success_observes_headers_and_allows_only_get(self):
        class Response(io.BytesIO):
            headers = {"X-MBX-USED-WEIGHT-1M": "2000"}
        c = BinancePublic(clock=lambda: self.time)
        try:
            with patch("strategy_v82.urlopen", return_value=Response(b'{"serverTime":120000}')) as send:
                self.assertEqual(c.http_get("time", {}), {"serverTime": 120000})
                self.assertEqual(send.call_args[0][0].get_method(), "GET")
                with self.assertRaises(RequestCooldown):
                    c.http_get("time", {})
                with self.assertRaises(ValueError):
                    c.http_get("order", {})
                self.assertEqual(send.call_count, 1)
        finally:
            c.close()

    def test_network_failure_and_stop_do_not_continue_requests(self):
        c = BinancePublic(clock=lambda: self.time)
        try:
            with patch("strategy_v82.urlopen", side_effect=URLError("offline")) as send:
                with self.assertRaises(URLError):
                    c.http_get("time", {})
                self.assertEqual(c.limits.snapshot()["cooldownUntil"], 125000)
                c.stopped = lambda: True
                with self.assertRaisesRegex(RuntimeError, "stopping"):
                    c.http_get("time", {})
                self.assertEqual(send.call_count, 1)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
