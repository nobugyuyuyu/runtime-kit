"""Offline unit tests for binance_live.py and live_v91.py (zero real network calls)."""

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

import binance_live as bl
import feishu_card
import live_v91 as lv
import strategy_v82 as v
from test_strategy_v82 import NOW, FakeCollector, I, bar, quote


class FakeBinanceLiveClient:
    """In-memory mock of BinanceLiveClient recording every exchange operation."""

    def __init__(self, wallet=500.0, margin=500.0, positions=None, open_orders=None, open_algos=None, fail_stop=False):
        self.wallet = wallet
        self.margin = margin
        self.positions = dict(positions or {})
        self.open_orders = list(open_orders or [])
        self.open_algos = list(open_algos or [])
        self.fail_stop = fail_stop
        self.calls = []
        self._oid = 1000
        self.user_trades = {}

    def get_account(self):
        return dict(totalWalletBalance=str(self.wallet), totalMarginBalance=str(self.margin),
                    availableBalance=str(self.wallet), canTrade=True)

    def get_positions(self):
        return copy.deepcopy(self.positions)

    def get_open_orders(self, symbol=None):
        return [o for o in self.open_orders if symbol is None or o["symbol"] == symbol]

    def get_open_algo_orders(self, symbol=None):
        return [o for o in self.open_algos if symbol is None or o["symbol"] == symbol]

    def get_user_trades(self, symbol, start_time=None, limit=50):
        return list(self.user_trades.get(symbol, []))

    def ensure_isolated_and_leverage(self, symbol, leverage):
        self.calls.append(("ISOLATED_LEV", symbol, leverage))
        return dict(symbol=symbol, leverage=leverage)

    def place_market_order(self, symbol, order_side, qty, step, reduce_only=False, client_order_id=None):
        self._oid += 1
        self.calls.append(("MARKET", symbol, order_side, float(bl.format_step(qty, step)), reduce_only))
        q_float = float(bl.format_step(qty, step))
        if reduce_only:
            self.positions.pop(symbol, None)
            return dict(orderId=self._oid, executedQty=str(q_float), avgPrice="100.0")
        signed_amt = q_float if order_side == "BUY" else -q_float
        self.positions[symbol] = dict(symbol=symbol, positionAmt=str(signed_amt), entryPrice="100.25", unRealizedProfit="0")
        return dict(orderId=self._oid, executedQty=str(q_float), avgPrice="100.25")

    def place_stop_market(self, symbol, position_side, stop_price, tick, client_order_id=None):
        self.calls.append(("PLACE_STOP", symbol, position_side, float(bl.format_stop_price(stop_price, position_side, tick))))
        if self.fail_stop:
            raise bl.BinanceAPIError(400, -2021, "Order would immediately trigger")
        self._oid += 1
        sp = float(bl.format_stop_price(stop_price, position_side, tick))
        order = dict(symbol=symbol, orderId=str(self._oid), type="STOP_MARKET", stopPrice=str(sp))
        self.open_orders.append(order)
        return dict(kind="ORDER", orderId=str(self._oid), stopPrice=sp, raw=order)

    def cancel_stop(self, symbol, stop_ref):
        self.calls.append(("CANCEL_STOP", symbol, stop_ref.get("orderId")))
        self.open_orders = [o for o in self.open_orders if str(o.get("orderId")) != str(stop_ref.get("orderId"))]
        self.open_algos = [o for o in self.open_algos if str(o.get("algoId")) != str(stop_ref.get("orderId"))]

    def cancel_all_symbol_stops(self, symbol):
        self.calls.append(("CANCEL_ALL", symbol))
        self.open_orders = [o for o in self.open_orders if o.get("symbol") != symbol]
        self.open_algos = [o for o in self.open_algos if o.get("symbol") != symbol]


class BinanceLiveClientTests(unittest.TestCase):
    def test_decimal_precision_and_no_scientific_notation(self):
        self.assertEqual(bl.format_step(0.0001239, 0.00001), "0.00012")
        self.assertEqual(bl.format_step(1234.99, 1), "1234")
        self.assertEqual(bl.format_stop_price(96.267, "LONG", 0.01), "96.26")
        self.assertEqual(bl.format_stop_price(104.121, "SHORT", 0.01), "104.13")

    def test_forbidden_endpoints_blocked(self):
        client = bl.BinanceLiveClient("k", "s", transport=lambda m, u, h: (200, b"{}"))
        for method, path in (("POST", "/sapi/v1/capital/withdraw/apply"),
                             ("POST", "/sapi/v1/asset/transfer"),
                             ("POST", "/api/v3/order")):
            with self.assertRaisesRegex(ValueError, "Forbidden"):
                client.request(method, path)

    def test_credential_file_security_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "creds.json"
            p.write_text(json.dumps({"api_key": "abc", "api_secret": "xyz"}))
            os.chmod(p, 0o644)
            with self.assertRaisesRegex(ValueError, "world-readable"):
                bl.load_credentials(p)
            os.chmod(p, 0o600)
            self.assertEqual(bl.load_credentials(p), ("abc", "xyz"))
            link = Path(tmp) / "link.json"
            link.symlink_to(p)
            with self.assertRaisesRegex(ValueError, "symlink"):
                bl.load_credentials(link)

    def test_stop_market_falls_back_to_algo_order_on_4120(self):
        seen = []
        def transport(method, url, headers):
            seen.append((method, url))
            if "/fapi/v1/order?" in url:
                return 400, json.dumps({"code": -4120, "msg": "Use Algo Order API"}).encode()
            if "/fapi/v1/algoOrder?" in url:
                return 200, json.dumps({"algoId": 998877}).encode()
            raise AssertionError("Unexpected URL " + url)
        client = bl.BinanceLiveClient("k", "s", clock=lambda: NOW, transport=transport)
        ref = client.place_stop_market("TEST0USDT", "LONG", 96.26, 0.01)
        self.assertEqual(ref["kind"], "ALGO")
        self.assertEqual(ref["orderId"], "998877")
        self.assertEqual(len(seen), 2)


class LiveV91OrchestratorTests(unittest.TestCase):
    def _live_state(self, max_capital=500.0):
        s = lv.new_live_state(NOW - 600000, max_capital=max_capital)
        s["runStatus"] = "RUNNING"
        s["lastScanAt"] = NOW - 60000
        s["markets"]["TEST0USDT"] = dict(instrument=copy.deepcopy(I), lastValidCheck=NOW - 60000, lastEntryCandle=None)
        return s

    def test_live_entry_sets_isolated_leverage_market_and_exchange_stop(self):
        s = self._live_state(max_capital=500.0)
        client = FakeBinanceLiveClient(wallet=2000.0, margin=2000.0)  # Wallet > maxCapital!
        collector = FakeCollector(["TEST0USDT"])
        res = lv.live_scan(s, collector, client, clock=lambda: NOW)
        self.assertEqual(res["summary"]["status"], "ok")
        self.assertIn("TEST0USDT", s["positions"])
        # Verify strict order of operations: ISOLATED+LEV -> MARKET -> PLACE_STOP
        ops = [c[0] for c in client.calls]
        self.assertEqual(ops, ["ISOLATED_LEV", "MARKET", "PLACE_STOP"])
        # Verify maxCapital=500 cap: plannedRisk = 1.5% of 500 = 7.5 U (NOT 1.5% of 2000 = 30 U!)
        open_ev = res["events"][0]
        self.assertAlmostEqual(open_ev["plannedRisk"], 7.5)
        self.assertLessEqual(open_ev["estimatedRiskIncludingCosts"], 7.6)

    def test_emergency_close_triggered_if_protective_stop_fails(self):
        s = self._live_state(max_capital=500.0)
        client = FakeBinanceLiveClient(wallet=500.0, margin=500.0, fail_stop=True)
        collector = FakeCollector(["TEST0USDT"])
        res = lv.live_scan(s, collector, client, clock=lambda: NOW)
        self.assertNotIn("TEST0USDT", s["positions"])
        self.assertNotIn("TEST0USDT", client.positions)
        # Entry MARKET followed by STOP attempts followed by emergency reduceOnly MARKET close!
        market_calls = [c for c in client.calls if c[0] == "MARKET"]
        self.assertEqual(len(market_calls), 2)
        self.assertFalse(market_calls[0][4])  # entry reduceOnly=False
        self.assertTrue(market_calls[1][4])   # emergency close reduceOnly=True
        self.assertTrue(any("emergency-closed" in e["message"] for e in res["summary"]["errors"]))

    def test_manual_position_is_ignored_and_never_touched(self):
        s = self._live_state(max_capital=500.0)
        client = FakeBinanceLiveClient(
            wallet=500.0, margin=500.0,
            positions={"MANUALUSDT": dict(symbol="MANUALUSDT", positionAmt="-100", entryPrice="2.6", unRealizedProfit="-50")},
        )
        collector = FakeCollector(["MANUALUSDT"])
        collector.overrides["MANUALUSDT"] = quote("MANUALUSDT", "LONG")
        lv.live_scan(s, collector, client, clock=lambda: NOW)
        self.assertIn("MANUALUSDT", s["ignoredSymbols"])
        self.assertNotIn("MANUALUSDT", s["positions"])
        self.assertEqual(client.calls, [])

    def test_reconcile_detects_exchange_stop_fill_and_cleans_up(self):
        s = self._live_state(max_capital=500.0)
        client = FakeBinanceLiveClient(wallet=500.0, margin=500.0)
        collector = FakeCollector(["TEST0USDT"])
        lv.live_scan(s, collector, client, clock=lambda: NOW)
        self.assertIn("TEST0USDT", s["positions"])
        # Simulate Binance executing STOP_MARKET externally between scans
        client.positions.pop("TEST0USDT")
        client.user_trades["TEST0USDT"] = [dict(realizedPnl="12.5", commission="0.2", price="108.0")]
        client.calls.clear()
        res = lv.live_scan(s, collector, client, clock=lambda: NOW + 60000)
        self.assertNotIn("TEST0USDT", s["positions"])
        self.assertIn(("CANCEL_ALL", "TEST0USDT"), client.calls)
        close_ev = [e for e in res["events"] if e["type"] == "CLOSE"][0]
        self.assertEqual(close_ev["reason"], "EXCHANGE_STOP_OR_EXTERNAL_CLOSE")
        self.assertAlmostEqual(close_ev["tradePnlIncludingCosts"], 12.3)

    def test_trailing_stop_places_new_stop_before_cancelling_old(self):
        s = self._live_state(max_capital=500.0)
        client = FakeBinanceLiveClient(wallet=500.0, margin=500.0)
        collector = FakeCollector(["TEST0USDT"])
        lv.live_scan(s, collector, client, clock=lambda: NOW)
        old_oid = s["positions"]["TEST0USDT"]["stopOrder"]["orderId"]
        client.calls.clear()
        # Move price +2R (+8+ on 4.01 dist -> 112) so 4*ATR trail activates above entry
        q_up = quote("TEST0USDT", "LONG", timestamp=NOW + 60000)
        q_up.update(bid=112.0, ask=112.01, mark=112.0, atr=1.0)
        collector.overrides["TEST0USDT"] = q_up
        res = lv.live_scan(s, collector, client, clock=lambda: NOW + 60000)
        ops = [c[0] for c in client.calls]
        self.assertEqual(ops, ["PLACE_STOP", "CANCEL_STOP"])
        self.assertEqual(client.calls[1][2], old_oid)
        self.assertTrue(any(e["type"] == "STOP_ADJUSTED" for e in res["events"]))

    def test_trailing_stop_handles_4130_by_cancelling_old_then_placing_new(self):
        s = self._live_state(max_capital=500.0)
        client = FakeBinanceLiveClient(wallet=500.0, margin=500.0)
        collector = FakeCollector(["TEST0USDT"])
        lv.live_scan(s, collector, client, clock=lambda: NOW)
        old_oid = s["positions"]["TEST0USDT"]["stopOrder"]["orderId"]
        client.calls.clear()

        orig_place = client.place_stop_market
        def reject_duplicate_stop(symbol, side, stop_price, tick, client_order_id=None):
            if any(o["symbol"] == symbol for o in client.open_orders):
                client.calls.append(("PLACE_STOP_4130", symbol, side))
                raise bl.BinanceAPIError(400, -4130, "Existing closePosition stop")
            return orig_place(symbol, side, stop_price, tick, client_order_id=client_order_id)
        client.place_stop_market = reject_duplicate_stop

        q_up = quote("TEST0USDT", "LONG", timestamp=NOW + 60000)
        q_up.update(bid=112.0, ask=112.01, mark=112.0, atr=1.0)
        collector.overrides["TEST0USDT"] = q_up
        res = lv.live_scan(s, collector, client, clock=lambda: NOW + 60000)
        self.assertEqual([c[0] for c in client.calls], ["PLACE_STOP_4130", "CANCEL_STOP", "PLACE_STOP"])
        self.assertEqual(client.calls[1][2], old_oid)
        self.assertTrue(s["positions"]["TEST0USDT"]["structureExit"]["stopMoved"])
        self.assertAlmostEqual(s["positions"]["TEST0USDT"]["stop"], 108.0)
        self.assertTrue(any(e["type"] == "STOP_ADJUSTED" for e in res["events"]))

    def test_compounding_mode_when_max_capital_is_none(self):
        s = self._live_state(max_capital=None)
        lv.validate_live_state(s)
        self.assertIsNone(s["maxCapital"])
        client = FakeBinanceLiveClient(wallet=1000.0, margin=1100.0)
        collector = FakeCollector(["TEST0USDT"])
        res = lv.live_scan(s, collector, client, clock=lambda: NOW)
        self.assertEqual(res["summary"]["status"], "ok")
        # Natural compounding uses min(wallet=1000, equity=1100) = 1000 -> plannedRisk = 15.0 U
        self.assertAlmostEqual(res["events"][0]["plannedRisk"], 15.0)
        # In drawdown (wallet=1000, floating=-100 -> equity=900), effective_capital = 900 without double-counting
        self.assertAlmostEqual(lv.effective_capital(s, 1000.0, 900.0), 900.0)

    def test_live_feishu_card_uses_orange_header_and_live_label(self):
        s = self._live_state(max_capital=500.0)
        ev = dict(id="ev-1", accountId=s["accountId"], mode=lv.LIVE_MODE, portfolioVersion=lv.LIVE_VERSION,
                  type="OPEN", time=NOW, symbol="TEST0USDT", side="LONG", leverage=5, qty=1, price=100, fee=0.05, stop=95)
        snap = dict(time=NOW, balance=500.0, equity=500.0, floatingPnl=0.0, margin=20.0, positions=[])
        card = feishu_card.format_cards(ev, snap, 500.0, feishu_card.closing_history([], s["accountId"], NOW))[0]
        self.assertEqual(card["header"]["template"], "orange")
        self.assertIn("LIVE · 实盘", card["header"]["subtitle"]["content"])
        self.assertIn("实盘交易 · TEST0USDT", card["header"]["title"]["content"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
