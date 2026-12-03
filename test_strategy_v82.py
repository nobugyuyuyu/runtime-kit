"""Offline regression tests; never contact Binance or touch an existing ledger."""

import copy
import json
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import strategy_v82 as v


NOW = 1795870830000
I = dict(step=0.001, minQty=0.001, maxQty=100000, tick=0.01, minNotional=5)


def bar(end, close=100.2, opening=99.5, volume=200):
    return dict(openTime=end - v.BAR + 1, closeTime=end, open=opening,
                high=max(close, opening) + 0.3, low=min(close, opening) - 0.3, close=close, volume=volume)


def quote(symbol="TEST0USDT", side="LONG", timestamp=NOW):
    end = timestamp // v.BAR * v.BAR - 1
    short = side == "SHORT"
    return dict(symbol=symbol, time=timestamp, bid=99.75 if short else 100.21, ask=99.79 if short else 100.25,
                mark=99.77 if short else 100.23, spread=0.0004, atr=1, volumeRatio=2,
                fundingRate=0.0, changePct=-5.0 if short else 5.0,
                ema5=100.5 if short else 99.5, ema15fast=101 if short else 99,
                ema15slow=102 if short else 98, close15=100,
                ema1hfast=101 if short else 99, ema1hslow=102 if short else 98, close1h=100,
                priorHigh=104 if short else 100,
                priorLow=100 if short else 96, candle=bar(end, 99.8 if short else 100.2, 100.5 if short else 99.5),
                pullback=dict(candle=bar(end - v.BAR), priorCandle=bar(end - 2 * v.BAR), ema=99.5), funding=[])


def account(symbols=("TEST0USDT",)):
    s = v.new_state(NOW - 600000)
    s["runStatus"], s["lastScanAt"] = "RUNNING", NOW - 60000
    for name in symbols:
        s["markets"][name] = dict(instrument=copy.deepcopy(I), lastValidCheck=NOW - 60000, lastEntryCandle=None)
    return s


def position(symbol="TEST0USDT", side="LONG", qty=10, distance=10):
    q = quote(symbol, side)
    p = dict(symbol=symbol, side=side, entry=100, stop=100 - v.direction(side) * distance,
             initialDistance=distance, qty=qty, originalQty=qty, leverage=5, tradeNet=-0.5,
             entryType="TREND_BREAKOUT", triggerCloseTime=q["candle"]["closeTime"], openedAt=NOW,
             lastFundingTime=NOW, instrument=copy.deepcopy(I))
    v.initialize_exit(p, q)
    return p


def fixture(side="LONG"):
    s, q, p = account(), quote(side=side), position(side=side)
    s["balance"] = 399.5
    s["positions"][p["symbol"]] = p
    q.update(bid=100, ask=100.01, mark=100, close15=102 if side == "LONG" else 98, ema15fast=100, ema15slow=100)
    p["structureExit"]["bestExecutable"] = 100 if side == "LONG" else 100.01
    p["structureExit"]["level"] = None
    return s, p, q


def apply(s, q):
    s["markets"][q["symbol"]]["lastValidCheck"] = q["time"] - 60000
    v.manage_position(s, q, {q["symbol"]: q})


def contract(symbol, maximum=100000):
    return dict(symbol=symbol, status="TRADING", contractType="PERPETUAL", quoteAsset="USDT",
                marginAsset="USDT", underlyingType="COIN", filters=[
                    dict(filterType="LOT_SIZE", stepSize="0.001", minQty="0.001", maxQty=str(maximum)),
                    dict(filterType="MARKET_LOT_SIZE", stepSize="0.001", minQty="0.001", maxQty=str(maximum)),
                    dict(filterType="PRICE_FILTER", tickSize="0.01"), dict(filterType="MIN_NOTIONAL", notional="5")])


class FakeCollector:
    def __init__(self, names=("TEST0USDT",), maximum=100000):
        self.names, self.maximum, self.calls = names, maximum, []
        self.errors, self.overrides = {}, {}
        self.ranking_error = False

    def universe(self):
        if self.ranking_error:
            raise ValueError("ranking unavailable")
        return dict(time=NOW, contracts={n: contract(n, self.maximum) for n in self.names},
                    members=[dict(symbol=n, quoteVolume=1e7, changePct=5.0) for n in self.names])

    def quote(self, symbol, instrument, p=None):
        self.calls.append(symbol)
        if symbol in self.errors:
            raise ValueError(self.errors[symbol])
        return copy.deepcopy(self.overrides.get(symbol, quote(symbol)))

    def close(self):
        pass


class StrategyTests(unittest.TestCase):
    def assert_caps(self, s, quotes, order, side, symbol="TEST0USDT"):
        after = copy.deepcopy(s)
        after["balance"] -= order["fee"]
        p = position(symbol, side, order["qty"], order["distance"])
        p.update(entry=order["entry"], leverage=order["leverage"], tradeNet=-order["fee"])
        after["positions"][symbol] = p
        t, b = v.totals(after, quotes, NOW), v.budget(after, quotes, NOW)
        for used, limit in ((t["reservedRisk"], b["riskLimit"]), (t["margin"], b["marginLimit"]),
                            (order["estimatedRisk"], b["capital"] * 0.02), (order["margin"], b["capital"] * 0.1)):
            self.assertLessEqual(used, limit + 1e-8)
        for used in b["sameSideUsed"].values():
            self.assertLessEqual(used, b["sameSideRiskLimit"] + 1e-8)

    def test_fresh_paused_400_account_and_profile_validation(self):
        s = v.new_state(NOW)
        b = v.budget(s, {}, NOW)
        self.assertEqual((s["balance"], s["runStatus"], s["positions"]), (400, "PAUSED", {}))
        self.assertEqual([b[k] for k in ("tradeRiskLimit", "riskLimit", "sameSideRiskLimit", "marginLimit")], [8, 32, 24, 160])
        with self.assertRaisesRegex(ValueError, "paused"):
            v.scan(s, None, clock=lambda: NOW)
        for key, value in (("schema", "js-ledger"), ("mode", "LIVE"), ("exitVariant", "v7")):
            bad = copy.deepcopy(s)
            bad[key] = value
            with self.assertRaises(ValueError):
                v.validate_state(bad)
        s["portfolioRules"]["sameSideRisk"] = 1
        with self.assertRaises(ValueError):
            v.validate_state(s)

    def test_symmetric_breakout_and_pullback(self):
        for side in ("LONG", "SHORT"):
            s, q = account(), quote(side=side)
            setup = v.signal_for(s, q, NOW)
            self.assertEqual((setup["side"], setup["entryType"]), (side, "TREND_BREAKOUT"))
            d = v.direction(side)
            b = q["pullback"]["candle"]
            b.update(open=100 + 0.3 * d, close=100, low=99.9, high=100.1 + (0.3 if d > 0 else 0))
            if d < 0:
                b.update(low=99.6, high=100.1)
            q["pullback"]["ema"] = 100
            q["volumeRatio"] = 1.05
            q["priorHigh"], q["priorLow"] = 110, 90
            q["candle"] = bar(q["candle"]["closeTime"], 100 + d * 0.5, 100)
            q.update(bid=100 + d * 0.5 - 0.02, ask=100 + d * 0.5 + 0.02, mark=100 + d * 0.5)
            setup = v.signal_for(s, q, NOW)
            self.assertEqual((setup["side"], setup["entryType"]), (side, "TREND_PULLBACK"))

    def test_entry_gates(self):
        for modify in (
            lambda s, q: q.update(spread=0.002),
            lambda s, q: q.update(volumeRatio=0.9),
            lambda s, q: q.update(ema15fast=98, ema15slow=99),
            lambda s, q: q.update(ema1hfast=98, ema1hslow=99),
            lambda s, q: q.update(changePct=-5.0),
            lambda s, q: q.update(ask=102),
            lambda s, q: q.update(time=NOW - 31000),
            lambda s, q: q["candle"].update(closeTime=NOW),
            lambda s, q: q["candle"].update(closeTime=NOW - 180001),
            lambda s, q: s.update(strategyV7EnabledAt=NOW),
            lambda s, q: s["markets"][q["symbol"]].update(lastEntryCandle=q["candle"]["closeTime"]),
        ):
            s, q = account(), quote()
            modify(s, q)
            self.assertIsNone(v.signal_for(s, q, NOW)["side"])

    def test_random_post_fill_budgets(self):
        rng, accepted = random.Random(82), 0
        for _ in range(300):
            side, s, qs = rng.choice(("LONG", "SHORT")), account(), {}
            for n in range(1, rng.randrange(1, 9)):
                symbol = "TEST%dUSDT" % n
                p = position(symbol, rng.choice(("LONG", "SHORT")), rng.random() * 4 + .05, rng.random() * 2 + .1)
                p["leverage"] = 15
                s["positions"][symbol] = p
                qs[symbol] = dict(quote(symbol), mark=98 + rng.random() * 4)
            q = quote(side=side)
            qs[q["symbol"]] = q
            setup = dict(side=side, stopAnchor=99 if side == "LONG" else 101)
            order = v.size_order(s, q, setup, qs, NOW)
            if order:
                accepted += 1
                self.assert_caps(s, qs, order, side)
        self.assertGreater(accepted, 100)

    def test_opposite_side_cost_shrink_and_no_netting(self):
        for side in ("LONG", "SHORT"):
            s, q = account(), quote(side=side)
            opposite = "SHORT" if side == "LONG" else "LONG"
            # Residual budget < 1.0% (4 U) is rejected as a dust order.
            p = position("TEST1USDT", opposite, 23.999 / 1.16, 1)
            p["leverage"] = 15
            s["positions"][p["symbol"]] = p
            qs = {q["symbol"]: q, p["symbol"]: dict(quote(p["symbol"]), mark=100)}
            setup = dict(side=side, stopAnchor=99 if side == "LONG" else 101)
            self.assertIsNone(v.size_order(s, q, setup, qs, NOW))
            # With >= 1.0% remaining budget, order fills cleanly within all caps and without netting.
            p["qty"] = 19 / 1.16
            order = v.size_order(s, q, setup, qs, NOW)
            self.assertIsNotNone(order)
            self.assertGreaterEqual(order["estimatedRisk"], 4.0)
            self.assert_caps(s, qs, order, side)
            p["qty"] = 24 / 1.16
            self.assertIsNone(v.size_order(s, q, setup, qs, NOW))
        s = account()
        for n, side in enumerate(("LONG", "SHORT"), 1):
            p = position("TEST%dUSDT" % n, side, 16 / 1.16, 1)
            p["leverage"] = 15
            s["positions"][p["symbol"]] = p
        qs = {n: dict(quote(n), mark=100) for n in s["positions"]}
        qs["TEST0USDT"] = quote()
        self.assertIsNone(v.size_order(s, quote(), dict(side="LONG", stopAnchor=99), qs, NOW))

    def test_unknown_and_stale_held_quotes_block_sizing(self):
        s, p, q = fixture()
        other = quote("OTHERUSDT")
        s["markets"]["OTHERUSDT"] = dict(instrument=I)
        for qs in ({}, {q["symbol"]: dict(q, time=NOW - 30001)}):
            self.assertIsNone(v.totals(s, qs, NOW)["equity"])
            self.assertIsNone(v.size_order(s, other, dict(side="LONG", stopAnchor=99), qs, NOW))
        qs = {q["symbol"]: dict(q, mark=98)}
        self.assertAlmostEqual(v.budget(s, qs, NOW)["capital"], s["balance"] - 20)
        qs[q["symbol"]]["mark"] = 105
        self.assertEqual(v.budget(s, qs, NOW)["capital"], s["balance"])

    def test_reserved_risk_released_only_on_real_reduction(self):
        s, p, q = fixture()
        risk = v.risk_of(p)
        p["stop"] = 105
        self.assertEqual(v.risk_of(p), risk)
        v.close_position(s, q, {q["symbol"]: q}, "TEST", .5)
        self.assertEqual(v.risk_of(p), risk / 2)

    def test_stop_trend_and_gap_override_review(self):
        for reason in ("OBSERVED_STOP_BREACH", "CONFIRMED_15M_TREND_LOST", "CHECK_GAP_OVER_3_MINUTES"):
            s, p, q = fixture()
            if reason == "OBSERVED_STOP_BREACH":
                q.update(bid=89, mark=89)
            elif reason == "CONFIRMED_15M_TREND_LOST":
                q["close15"] = 99
            else:
                s["markets"][q["symbol"]]["lastValidCheck"] = NOW - 180001
            v.manage_position(s, q, {q["symbol"]: q})
            self.assertEqual(s["events"][-1]["reason"], reason)
            self.assertFalse(s["positions"])
            self.assertAlmostEqual(s["events"][-1]["price"], q["bid"] * (1 - v.SLIP))

    def test_trailing_after_1r_and_monotonic(self):
        for side in ("LONG", "SHORT"):
            s, p, q = fixture(side)
            # Below 1R (initialDistance=10): favorable move of 4 does NOT activate trailing yet.
            q.update(bid=104 if side == "LONG" else 95.99, ask=104.01 if side == "LONG" else 96,
                     mark=104 if side == "LONG" else 96)
            apply(s, q)
            self.assertEqual(p["stop"], 90 if side == "LONG" else 110)
            self.assertFalse(p["structureExit"]["stopMoved"])
            # Reach >= 1R (favorable move of 10): trailing activates at best -/+ 3.5*ATR.
            q.update(bid=110 if side == "LONG" else 89.99, ask=110.01 if side == "LONG" else 90,
                     mark=110 if side == "LONG" else 90)
            apply(s, q)
            self.assertEqual(p["stop"], 106.5 if side == "LONG" else 93.5)
            self.assertTrue(p["structureExit"]["stopMoved"])
            self.assertGreater(v.expected_net_at_stop(p, p["stop"]), 0)
            old = p["stop"]
            q["atr"] = 4
            apply(s, q)
            self.assertEqual(p["stop"], old)
        s, p, q = fixture()
        q.update(bid=100.1, ask=100.11, mark=100.1)
        apply(s, q)
        self.assertEqual(p["stop"], 90)

    def test_crossed_new_protection_uses_current_fill_not_stop(self):
        s, p, q = fixture()
        p["structureExit"]["bestExecutable"] = 112
        # New trail is 3.5 ATR: proposed stop 112-3.5=108.5; mark 108 crosses it immediately.
        q.update(bid=108, ask=108.01, mark=108)
        apply(s, q)
        self.assertEqual(s["events"][-1]["reason"], "OBSERVED_DYNAMIC_PROTECTION_BREACH")
        self.assertAlmostEqual(s["events"][-1]["price"], 108 * .9997)

    def test_structure_half_once_and_dust_not_consumed(self):
        # V8.8: structure partials disabled for both sides (hold winners / avoid chop cuts).
        s, p, q = fixture("LONG")
        d = v.direction("LONG")
        p["structureExit"]["level"] = dict(price=100 - 2 * d, pivotCloseTime=0)
        q["time"] += v.BAR
        q["candle"] = bar(q["candle"]["closeTime"] + v.BAR, 100 - 4 * d)
        apply(s, q)
        apply(s, q)
        self.assertEqual(p["qty"], 10)
        self.assertFalse(p["structureExit"]["partialTaken"])
        self.assertFalse(any(e["type"] == "PARTIAL_CLOSE" for e in s["events"]))
        s2, p2, q2 = fixture("SHORT")
        d2 = v.direction("SHORT")
        p2["structureExit"]["level"] = dict(price=100 - 2 * d2, pivotCloseTime=0)
        q2["time"] += v.BAR
        q2["candle"] = bar(q2["candle"]["closeTime"] + v.BAR, 100 - 4 * d2)
        apply(s2, q2)
        self.assertEqual(p2["qty"], 10)
        self.assertFalse(p2["structureExit"]["partialTaken"])
        s, p, q = fixture()
        p["qty"], p["instrument"]["step"], p["instrument"]["minQty"] = 1, 1, 1
        self.assertFalse(v.close_position(s, q, {q["symbol"]: q}, "TEST", .5))
        self.assertFalse(p["structureExit"]["partialTaken"])

    def stalled(self, side="LONG"):
        s, p, q = fixture(side)
        d = v.direction(side)
        end = q["candle"]["closeTime"] + 5 * v.BAR
        bars = [bar(end - 2 * v.BAR, 100, 100, 100), bar(end - v.BAR, 100, 100, 80), bar(end, 100 - 4 * d, 100, 50)]
        bars[0].update(high=102, low=98)
        bars[1].update(high=101, low=99)
        bars[2].update(high=101 if d > 0 else 104.5, low=95.5 if d > 0 else 99)
        q.update(time=end + 1001, candle=bars[2], pullback=dict(candle=bars[1], priorCandle=bars[0]),
                 bid=100 - 4 * d, ask=100 - 4 * d + .01, mark=100 - 4 * d)
        p["structureExit"]["breakoutLevel"] = 100 - .5 * d
        return s, p, q

    def test_low_efficiency_requires_all_conditions(self):
        # V8.8: stalled-breakout no longer triggers a structure partial.
        s, p, q = self.stalled("LONG")
        apply(s, q)
        self.assertEqual(p["qty"], 10)
        self.assertFalse(any(e["type"] == "PARTIAL_CLOSE" for e in s["events"]))
        s_s, p_s, q_s = self.stalled("SHORT")
        apply(s_s, q_s)
        self.assertEqual(p_s["qty"], 10)
        self.assertFalse(p_s["structureExit"]["partialTaken"])
        for modify in (
            lambda p, q: p.update(entryType="TREND_PULLBACK"),
            lambda p, q: p.update(openedAt=q["time"] - 600000),
            lambda p, q: q["candle"].update(high=103),
            lambda p, q: q["candle"].update(volume=150),
            lambda p, q: p["structureExit"].update(breakoutLevel=95),
            lambda p, q: p.update(openedAt=q["pullback"]["candle"]["openTime"] + 1),
        ):
            s, p, q = self.stalled()
            modify(p, q)
            apply(s, q)
            self.assertEqual(p["qty"], 10)

    def test_history_first_observation_and_causal_pivot(self):
        q, history = quote(), {}
        v.ingest_bars(history, q)
        original = copy.deepcopy(q["candle"])
        q["candle"]["close"] += .1
        v.ingest_bars(history, q)
        self.assertEqual(history["bars"][str(original["closeTime"])] , original)
        self.assertEqual(history["revisions"], 1)
        q["time"] = q["candle"]["closeTime"]
        with self.assertRaises(ValueError):
            v.ingest_bars(history, q)
        bars = [bar((n + 1) * v.BAR - 1) for n in range(3)]
        bars[1]["low"] = 98
        store = dict(bars={str(b["closeTime"]): b for b in bars})
        self.assertIsNone(v.confirmed_pivot(store, "LONG", bars[2]["closeTime"]))
        self.assertEqual(v.confirmed_pivot(store, "LONG", bars[2]["closeTime"] + 1)["price"], 98)
        bars[2]["closeTime"] += v.BAR
        self.assertIsNone(v.confirmed_pivot(store, "LONG", bars[2]["closeTime"] + 1))

    def test_funding_partial_full_accounting_and_idempotence(self):
        for side in ("LONG", "SHORT"):
            s, p, q = fixture(side)
            qs = {q["symbol"]: q}
            v.close_position(s, q, qs, "TEST_HALF", .5)
            before = s["balance"]
            q["time"] += 60000
            q["funding"] = [dict(symbol=q["symbol"], fundingTime=NOW + 1, markPrice=100, fundingRate=.001)]
            v.settle_funding(s, q, qs)
            v.settle_funding(s, q, qs)
            self.assertAlmostEqual(s["balance"] - before, -.5 * v.direction(side))
            v.close_position(s, q, qs, "TEST_FULL")
            self.assertAlmostEqual(s["balance"] - 400, s["events"][-1]["tradePnlIncludingCosts"])
        s, p, q = fixture()
        q["time"] += 60000
        q["funding"] = [dict(symbol=q["symbol"], fundingTime=NOW + 1, markPrice=100, fundingRate=.001),
                        dict(symbol=q["symbol"], fundingTime=NOW + 2, markPrice=0, fundingRate=.001)]
        before = copy.deepcopy(s)
        with self.assertRaises(ValueError):
            v.settle_funding(s, q, {q["symbol"]: q})
        self.assertEqual(s, before)

    def test_daily_and_cooldown(self):
        s, p, q = fixture()
        s["daily"] = dict(date=v.local_time(NOW)[:10], startEquity=400, halted=False)
        q["mark"] = 93
        v.daily_guard(s, {q["symbol"]: q}, NOW)
        self.assertTrue(s["pendingDailyLiquidation"])
        self.assertTrue(s["daily"]["halted"])
        tomorrow = NOW + 86400000
        q.update(time=tomorrow, mark=100)
        v.daily_guard(s, {q["symbol"]: q}, tomorrow)
        self.assertTrue(s["pendingDailyLiquidation"])
        s["positions"].clear()
        s["pendingDailyLiquidation"] = False
        v.daily_guard(s, {}, tomorrow + 86400000)
        self.assertFalse(s["daily"]["halted"])
        s = account()
        for _ in range(4):
            p, q = position(), quote()
            # V8.9: cooldownMs=0 and symbolCooldownMs=0 leave cooldown timers at 0,
            # while daily 15% halt remains enforced above.
            q.update(bid=97, ask=97.01)
            s["positions"][p["symbol"]] = p
            v.close_position(s, q, {q["symbol"]: q}, "TEST_LOSS")
        self.assertEqual(s["cooldownUntil"], 0)
        self.assertEqual(s["markets"]["TEST0USDT"].get("cooldownUntil", 0), 0)
        self.assertEqual(s["lossStreak"], 0)

    def test_scan_seven_positions_no_count_cap(self):
        # With portfolioRisk=8% (32 U) and minOrderRisk=1% (4 U), 4 LONG + 3 SHORT of ~4.3 U each = 7 positions.
        names = ["TEST%dUSDT" % n for n in range(7)]
        s = account(names)
        collector = FakeCollector(names, 2)
        for n in range(4, 7):
            collector.overrides[names[n]] = quote(names[n], "SHORT")
        orig_universe = collector.universe
        def mixed_universe():
            u = orig_universe()
            for row in u["members"]:
                if row["symbol"] in names[4:]:
                    row["changePct"] = -5.0
            return u
        collector.universe = mixed_universe
        result = v.scan(s, collector, clock=lambda: NOW)
        self.assertEqual(len(s["positions"]), 7)
        self.assertEqual(result["summary"]["status"], "ok")
        b = result["summary"]["budget"]
        self.assertLessEqual(b["riskUsed"], b["riskLimit"])
        self.assertLessEqual(b["sameSideUsed"]["LONG"], b["sameSideRiskLimit"])
        self.assertLessEqual(b["sameSideUsed"]["SHORT"], b["sameSideRiskLimit"])
        self.assertLessEqual(b["marginUsed"], b["marginLimit"])
        self.assertEqual(len(result["events"]), 7)

    def test_scan_serial_budget_and_first_observation(self):
        names = ["TEST%dUSDT" % n for n in range(30)]
        s = account(names)
        result = v.scan(s, FakeCollector(names, 2), clock=lambda: NOW)
        self.assertGreater(len(s["positions"]), 3)
        self.assertLess(len(s["positions"]), 30)
        b = result["summary"]["budget"]
        self.assertLessEqual(b["sameSideUsed"]["LONG"], b["sameSideRiskLimit"])
        s = account([])
        v.scan(s, FakeCollector(), clock=lambda: NOW)
        self.assertFalse(s["events"])
        s["lastScanAt"] = NOW - 180001
        v.scan(s, FakeCollector(), clock=lambda: NOW)
        self.assertFalse(s["events"])

    def test_off_list_holding_missing_quote_blocks_entries(self):
        s = account(["TEST0USDT", "OFFUSDT"])
        s["positions"]["OFFUSDT"] = position("OFFUSDT")
        collector = FakeCollector()
        collector.errors["OFFUSDT"] = "offline"
        result = v.scan(s, collector, clock=lambda: NOW)
        self.assertEqual(collector.calls[0], "OFFUSDT")
        self.assertFalse(s["events"])
        self.assertIsNone(result["summary"]["equity"])
        self.assertEqual(result["summary"]["status"], "data_error")

    def test_close_on_rank_failure_and_no_reopen_same_scan(self):
        for rank_failure in (True, False):
            s = account(["OFFUSDT", "TEST0USDT"])
            s["positions"]["OFFUSDT"] = position("OFFUSDT")
            collector = FakeCollector()
            collector.ranking_error = rank_failure
            collector.overrides["OFFUSDT"] = dict(quote("OFFUSDT"), bid=89, ask=89.01, mark=89)
            v.scan(s, collector, clock=lambda: NOW)
            self.assertEqual([e["type"] for e in s["events"]], ["CLOSE"])
            self.assertFalse(s["positions"])

    def test_revalidation_and_pause_before_fill(self):
        for pause in (False, True):
            s, collector, stop = account(), FakeCollector(), [False]
            original = collector.quote
            def altered(symbol, instrument, p=None):
                q = original(symbol, instrument, p)
                if len(collector.calls) == 2:
                    if pause:
                        stop[0] = True
                    else:
                        q["volumeRatio"] = .5
                return q
            collector.quote = altered
            v.scan(s, collector, clock=lambda: NOW, stopped=lambda: stop[0])
            self.assertFalse(s["events"])

    def test_entry_deadline_rechecked_after_network_request(self):
        s, collector, clock = account(), FakeCollector(), [NOW]
        original = collector.quote
        def delayed(symbol, instrument, p=None):
            q = original(symbol, instrument, p)
            if len(collector.calls) == 2:
                clock[0] += 30001
                q["time"] = clock[0]
            return q
        collector.quote = delayed
        v.scan(s, collector, clock=lambda: clock[0])
        self.assertFalse(s["events"])

    def test_source_quote_expiry_not_hidden_by_server_clock(self):
        q = dict(quote(), sourceTimes=dict(book=NOW - 30001, premium=NOW))
        with self.assertRaises(ValueError):
            v.validate_quote(q, q["symbol"], NOW)
        s, p, _ = fixture()
        self.assertIsNone(v.totals(s, {q["symbol"]: q}, NOW)["equity"])

    def test_pause_before_scan_causes_no_collection_or_trade(self):
        s, collector = account(), FakeCollector()
        v.scan(s, collector, clock=lambda: NOW, stopped=lambda: True)
        self.assertFalse(collector.calls)
        self.assertFalse(s["events"])


class CollectorTests(unittest.TestCase):
    def test_indicators(self):
        self.assertEqual(v.ema([100] * 100, 20), 100)
        bars = [dict(high=101, low=99, close=100) for _ in range(100)]
        self.assertEqual(v.atr(bars), 2)

    def raw_bars(self, interval):
        end = NOW // interval * interval
        return [[end - (65 - n) * interval, "100", "101", "99", "100", "200",
                 end - (64 - n) * interval - 1] for n in range(65)]

    def fetcher(self, endpoint, params):
        symbol = params.get("symbol", "TEST0USDT")
        if endpoint == "time":
            return dict(serverTime=NOW)
        if endpoint == "ticker/bookTicker":
            return dict(symbol=symbol, time=NOW, bidPrice="100", askPrice="100.01")
        if endpoint == "premiumIndex":
            return dict(symbol=symbol, time=NOW, markPrice="100", lastFundingRate="-0.0001")
        if endpoint == "klines":
            interval = {"5m": v.BAR, "15m": 3 * v.BAR, "1h": v.HOUR_BAR}[params["interval"]]
            return self.raw_bars(interval)
        if endpoint == "fundingRate":
            return []
        raise AssertionError("Unexpected endpoint " + endpoint)

    def test_mocked_collector_never_needs_private_endpoints(self):
        collector = v.BinancePublic(clock=lambda: NOW, fetch=self.fetcher)
        try:
            q = collector.quote("TEST0USDT", I, position())
            self.assertEqual(q["atr"], 2)
            self.assertEqual(q["volumeRatio"], 1)
            self.assertEqual(q["close15"], 100)
            self.assertEqual(q["close1h"], 100)
            self.assertEqual(q["ema1hfast"], 100)
            self.assertEqual(q["ema1hslow"], 100)
            with self.assertRaises(ValueError):
                collector.http_get("order", {})
        finally:
            collector.close()

    def test_collector_rejects_stale_wrong_symbol_and_truncated_funding(self):
        for mode in ("stale", "symbol", "truncated"):
            def fetch(endpoint, params):
                raw = self.fetcher(endpoint, params)
                if endpoint == "ticker/bookTicker":
                    if mode == "stale":
                        raw["time"] = NOW - 30001
                    if mode == "symbol":
                        raw["symbol"] = "WRONGUSDT"
                if endpoint == "fundingRate" and mode == "truncated":
                    return [{}] * 1000
                return raw
            c = v.BinancePublic(clock=lambda: NOW, fetch=fetch)
            try:
                with self.assertRaises(ValueError):
                    c.quote("TEST0USDT", I, position())
            finally:
                c.close()

    def test_candles_closed_only_and_contiguous(self):
        raw = self.raw_bars(v.BAR)
        raw.append([NOW, "100", "101", "99", "100", "200", NOW + v.BAR - 1])
        self.assertEqual(len(v.closed_candles(raw, NOW, v.BAR)), 65)
        del raw[20]
        with self.assertRaises(ValueError):
            v.closed_candles(raw, NOW, v.BAR)

    def test_rank_only_eligible_fresh_top_fifteen_each_side(self):
        contracts, tickers = [], []
        for n in range(80):
            symbol = "TEST%dUSDT" % n
            contracts.append(contract(symbol))
            # Distinct volumes so volume-overlay membership is deterministic.
            tickers.append(dict(symbol=symbol, priceChangePercent=str(n - 40), lastPrice="100",
                                quoteVolume=str(10000000 + n), closeTime=NOW))
        contracts[-1]["underlyingType"] = "INDEX"
        tickers[0]["closeTime"] = NOW - 120001
        def fetch(endpoint, params):
            return {"time": dict(serverTime=NOW), "exchangeInfo": dict(symbols=contracts), "ticker/24hr": tickers}[endpoint]
        c = v.BinancePublic(clock=lambda: NOW, fetch=fetch)
        try:
            u = c.universe()
            # Top-25 gainers + Top-25 losers; volume overlay may add more with |chg|>=3.
            self.assertGreaterEqual(len(u["members"]), 50)
            self.assertEqual(u["members"][0]["symbol"], "TEST78USDT")
            self.assertEqual(u["members"][25]["symbol"], "TEST1USDT")
            symbols = [m["symbol"] for m in u["members"]]
            self.assertEqual(len(symbols), len(set(symbols)))
        finally:
            c.close()

    def test_instrument_constraints(self):
        self.assertEqual(v.parse_instrument(contract("TEST0USDT")), I)
        item = contract("TEST0USDT")
        item["filters"][1]["stepSize"] = "0.0015"
        with self.assertRaises(ValueError):
            v.parse_instrument(item)


class PersistenceTests(unittest.TestCase):
    def test_clean_account_never_inherits_old_data_or_fetches_market_history(self):
        with tempfile.TemporaryDirectory() as temp:
            old_root, new_root = Path(temp) / "old-account", Path(temp) / "new-account"
            old_root.mkdir()
            old = account()
            old.update(balance=999, lossStreak=3, cooldownUntil=NOW + 600000)
            old["positions"]["TEST0USDT"] = position()
            old["events"].append(dict(type="OLD_EVENT"))
            v.save_json(old_root / "state.json", old)
            old_bytes = (old_root / "state.json").read_bytes()
            with patch.object(v, "BinancePublic", side_effect=AssertionError("Initialization must stay offline")):
                state = v.init_account(new_root, NOW)
            self.assertEqual(state["initialBalance"], 400)
            self.assertEqual(state["balance"], 400)
            self.assertEqual(v.totals(state, {}, NOW)["equity"], 400)
            for key in ("positions", "markets", "exitHistories", "lastQuotes"):
                self.assertEqual(state[key], {})
            self.assertEqual(state["events"], [])
            for key in ("lastScanAt", "lastSummary", "daily"):
                self.assertIsNone(state[key])
            self.assertEqual(state["lossStreak"], 0)
            self.assertEqual(state["cooldownUntil"], 0)
            self.assertFalse(state["pendingDailyLiquidation"])
            self.assertEqual(state["runStatus"], "PAUSED")
            self.assertEqual(sorted(p.name for p in new_root.iterdir()), ["state.json"])
            self.assertEqual((old_root / "state.json").read_bytes(), old_bytes)

    def test_initialization_is_explicit_isolated_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "new"
            v.init_account(root, NOW)
            before = (root / "state.json").read_bytes()
            with self.assertRaises(FileExistsError):
                v.init_account(root)
            self.assertEqual((root / "state.json").read_bytes(), before)
            self.assertEqual(v.load_state(root)["runStatus"], "PAUSED")
            v.request_pause(root)
            self.assertEqual(v.load_state(root)["balance"], 400)

    def test_atomic_write_and_nonfinite_rejection(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "test.json"
            v.save_json(path, {"a": 1})
            with self.assertRaises(ValueError):
                v.save_json(path, {"a": float("nan")})
            self.assertEqual(json.loads(path.read_text()), {"a": 1})

    def test_second_process_cannot_take_writer_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "new"
            v.init_account(root, NOW)
            with v.file_lock(root / ".writer.lock"):
                child = subprocess.run([sys.executable, "-c", "from pathlib import Path; import strategy_v82 as v; "
                                        "print(v.lock_busy(Path(%r)))" % str(root)],
                                       cwd=Path(__file__).parent, text=True, capture_output=True, timeout=5)
                self.assertEqual(child.stdout.strip(), "True")
            self.assertFalse(v.lock_busy(root))

    def test_offline_worker_commits_then_pauses_and_no_wait_messages(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "new"
            v.init_account(root, NOW)
            before = (root / "state.json").read_bytes()
            with patch.object(v, "scan") as check, patch("builtins.print") as output:
                def offline(state, collector, **kwargs):
                    return dict(events=[], summary=dict(errors=[]), evidence=[])
                check.side_effect = offline
                v.run_account(root, once=True, collector_factory=FakeCollector)
                check.assert_called_once()
                output.assert_not_called()
            state = v.load_state(root)
            self.assertEqual(state["runStatus"], "PAUSED")
            self.assertEqual(state["balance"], 400)
            self.assertFalse(state["positions"])
            self.assertNotEqual((root / "state.json").read_bytes(), before)

    def test_pause_active_worker_does_not_liquidate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "new"
            v.init_account(root, NOW)
            s, p, q = fixture()
            s["runStatus"] = "PAUSED"
            v.save_json(root / "state.json", s)
            code = '''
from pathlib import Path
import time
import strategy_v82 as v
class Offline:
    def close(self): pass
def check(state, collector, stopped):
    print("READY", flush=True)
    while not stopped(): time.sleep(.02)
    return dict(events=[], summary=dict(errors=[]), evidence=[])
v.scan = check
v.run_account(Path(__import__('sys').argv[1]), collector_factory=Offline)
'''
            child = subprocess.Popen([sys.executable, "-u", "-c", code, str(root)], cwd=Path(__file__).parent,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(), "READY")
                paused = v.request_pause(root, timeout=5)
                child.communicate(timeout=5)
                self.assertEqual(child.returncode, 0)
                self.assertEqual(paused["runStatus"], "PAUSED")
                self.assertEqual(paused["positions"], s["positions"])
                self.assertEqual(paused["events"], s["events"])
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate()

    def test_unexpected_scan_failure_rolls_back_uncommitted_cycle_and_pauses(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "new"
            initial = v.init_account(root, NOW)
            def broken(state, collector, **kwargs):
                state["balance"] = 1
                state["events"].append(dict(type="TEST_UNCOMMITTED"))
                raise ValueError("simulated internal failure")
            with patch.object(v, "scan", side_effect=broken):
                with self.assertRaisesRegex(ValueError, "internal failure"):
                    v.run_account(root, once=True, collector_factory=FakeCollector)
            saved = v.load_state(root)
            self.assertEqual(saved["balance"], initial["balance"])
            self.assertEqual(saved["events"], initial["events"])
            self.assertEqual(saved["runStatus"], "PAUSED")
            self.assertFalse(v.lock_busy(root))


class StrategyV83Tests(unittest.TestCase):
    def test_v83_rejects_legacy_v82_ledger_without_conversion(self):
        legacy = v.new_state(NOW)
        legacy.update(schema="bian-python-v82-1", portfolioVersion="V8.2-candidate", exitVariant="v81_review")
        with self.assertRaisesRegex(ValueError, "refusing conversion"):
            v.validate_state(legacy)

    def test_1h_trend_alignment_and_24h_direction_alignment(self):
        for side in ("LONG", "SHORT"):
            s, q = account(), quote(side=side)
            self.assertEqual(v.signal_for(s, q, NOW)["side"], side)
            # Misaligned 1H trend blocks entry.
            bad_1h = copy.deepcopy(q)
            bad_1h["ema1hfast"], bad_1h["ema1hslow"] = bad_1h["ema1hslow"], bad_1h["ema1hfast"]
            res = v.signal_for(s, bad_1h, NOW)
            self.assertIsNone(res["side"])
            self.assertIn("1H_TREND_NOT_ALIGNED", res["reasons"][side]["breakout"])
            # Opposite 24h change blocks entry.
            res_24h = v.signal_for(s, q, NOW, change_pct=-q["changePct"])
            self.assertIsNone(res_24h["side"])
            self.assertIn("24H_CHANGE_NOT_ALIGNED", res_24h["reasons"][side]["breakout"])

    def test_breakout_lookback_uses_8_closed_5m_bars(self):
        def fetch(endpoint, params):
            raw = CollectorTests().fetcher(endpoint, params)
            if endpoint == "klines" and params["interval"] == "5m":
                # Furthest bar inside 8-bar lookback (five[-9:-1]); outside the old 6-bar window.
                raw[-9][2] = "108.5"
                raw[-9][3] = "92.5"
            return raw
        c = v.BinancePublic(clock=lambda: NOW, fetch=fetch)
        try:
            q = c.quote("TEST0USDT", I)
            self.assertEqual(q["priorHigh"], 108.5)
            self.assertEqual(q["priorLow"], 92.5)
        finally:
            c.close()

    def test_minimum_initial_stop_distance_is_two_percent(self):
        s, q = account(), quote(side="LONG")
        q["atr"] = 0.2  # 2*ATR = 0.4 (< 2% of ~100.28)
        order = v.size_order(s, q, dict(side="LONG", stopAnchor=100.0), {q["symbol"]: q}, NOW)
        self.assertIsNotNone(order)
        self.assertGreaterEqual(order["distance"] / order["entry"], 0.02 - 1e-6)

    def test_15m_trend_exit_uses_slow_ema50_not_fast_ema20(self):
        for side in ("LONG", "SHORT"):
            s, p, q = fixture(side)
            d = v.direction(side)
            q.update(ema15fast=100, ema15slow=100 - 4 * d, close15=100 - 2 * d)
            apply(s, q)
            self.assertIn(p["symbol"], s["positions"])
            q["close15"] = 100 - 5 * d
            apply(s, q)
            self.assertNotIn(p["symbol"], s["positions"])
            self.assertEqual(s["events"][-1]["reason"], "CONFIRMED_15M_TREND_LOST")

    def test_partial_close_suppressed_after_profit_trailing_activates(self):
        for side in ("LONG", "SHORT"):
            s, p, q = fixture(side)
            d = v.direction(side)
            # First move >= 1R so protective stop moves into profit and sets stopMoved=True.
            q.update(bid=111 if d > 0 else 88.99, ask=111.01 if d > 0 else 89, mark=111 if d > 0 else 89)
            apply(s, q)
            self.assertTrue(p["structureExit"]["stopMoved"])
            # Now trigger a 5m structure-weakness candle while staying above the protective stop.
            p["structureExit"]["level"] = dict(price=110.5 if d > 0 else 89.5, pivotCloseTime=0)
            q["time"] += v.BAR
            q["candle"] = bar(q["candle"]["closeTime"] + v.BAR, 110 if d > 0 else 90)
            q.update(bid=110 if d > 0 else 89.99, ask=110.01 if d > 0 else 90, mark=110 if d > 0 else 90)
            apply(s, q)
            self.assertEqual(p["qty"], 10)
            self.assertFalse(p["structureExit"]["partialTaken"])

    def test_minor_losses_do_not_trigger_global_cooldown_and_real_loss_sets_symbol_cooldown(self):
        s = account(["TEST0USDT", "TEST1USDT"])
        # V8.9 disables cooldowns (0ms): neither minor nor significant losses block re-entry.
        for _ in range(4):
            p, q = position("TEST0USDT"), quote("TEST0USDT")
            q.update(bid=99.5, ask=99.51, mark=99.5)
            s["positions"]["TEST0USDT"] = p
            v.close_position(s, q, {"TEST0USDT": q}, "MINOR_LOSS")
        self.assertEqual(s["lossStreak"], 0)
        self.assertEqual(s["cooldownUntil"], 0)
        self.assertEqual(s["markets"]["TEST0USDT"].get("cooldownUntil", 0), 0)
        # Significant loss (>= 0.25R) still tracks lossStreak, without locking re-entries.
        p, q = position("TEST0USDT"), quote("TEST0USDT")
        q.update(bid=96, ask=96.01, mark=96)
        s["positions"]["TEST0USDT"] = p
        v.close_position(s, q, {"TEST0USDT": q}, "REAL_LOSS")
        self.assertEqual(s["lossStreak"], 1)
        self.assertEqual(s["cooldownUntil"], 0)
        q0, q1 = quote("TEST0USDT"), quote("TEST1USDT")
        setup = dict(side="LONG", stopAnchor=99)
        self.assertNotIn("SYMBOL_LOSS_COOLDOWN", v.entry_blockers(s, q0, setup, {"TEST0USDT": q0}, NOW + 1000, False))
        self.assertNotIn("SYMBOL_LOSS_COOLDOWN", v.entry_blockers(s, q1, setup, {"TEST1USDT": q1}, NOW + 1000, False))


class StrategyV84Tests(unittest.TestCase):
    def test_v84_rejects_legacy_v83_ledger_without_conversion(self):
        legacy = v.new_state(NOW)
        legacy.update(schema="bian-python-v83-1", portfolioVersion="V8.3-candidate", exitVariant="v83_review")
        with self.assertRaisesRegex(ValueError, "refusing conversion"):
            v.validate_state(legacy)

    def test_mark_price_triggers_stop_while_fill_uses_executable_book_price(self):
        for side in ("LONG", "SHORT"):
            s, p, q = fixture(side)
            d = v.direction(side)
            # Book wick crosses stop (90 / 110), but mark stays safe (90.5 / 109.5) -> no stop triggered.
            q.update(bid=89.5 if d > 0 else 110.49, ask=89.51 if d > 0 else 110.5, mark=90.5 if d > 0 else 109.5)
            apply(s, q)
            self.assertIn(p["symbol"], s["positions"])
            self.assertFalse(s["events"])
            # Now mark crosses stop -> triggers OBSERVED_STOP_BREACH and fills using book bid/ask with slippage.
            q["mark"] = 89.9 if d > 0 else 110.1
            apply(s, q)
            self.assertNotIn(p["symbol"], s["positions"])
            self.assertEqual(s["events"][-1]["reason"], "OBSERVED_STOP_BREACH")
            expected_fill = (89.5 * (1 - v.SLIP)) if d > 0 else (110.5 * (1 + v.SLIP))
            self.assertAlmostEqual(s["events"][-1]["price"], expected_fill)

    def test_partial_close_requires_drawdown_at_or_below_minus_0_3r(self):
        # V8.8: structure partials disabled; deep drawdown still does not half-exit.
        s, p, q = fixture("LONG")
        d = v.direction("LONG")
        p["structureExit"]["level"] = dict(price=100 - d, pivotCloseTime=0)
        q["time"] += v.BAR
        q["candle"] = bar(q["candle"]["closeTime"] + v.BAR, 100 - 2 * d)
        apply(s, q)
        self.assertEqual(p["qty"], 10)
        self.assertFalse(p["structureExit"]["partialTaken"])
        q["time"] += v.BAR
        q["candle"] = bar(q["candle"]["closeTime"] + v.BAR, 100 - 3.5 * d)
        apply(s, q)
        self.assertEqual(p["qty"], 10)
        self.assertFalse(p["structureExit"]["partialTaken"])

    def test_winning_close_skips_per_symbol_cooldown_and_resets_loss_streak(self):
        # V8.9: winning exits reset lossStreak without locking out second-leg re-entries.
        s, p, q = fixture("LONG")
        s["lossStreak"] = 3
        q.update(bid=112, ask=112.01, mark=112)
        v.close_position(s, q, {q["symbol"]: q}, "PROFIT_CLOSE")
        self.assertEqual(s["lossStreak"], 0)
        self.assertEqual(s["cooldownUntil"], 0)
        self.assertEqual(s["markets"][q["symbol"]].get("cooldownUntil", 0), 0)

    def test_fast_stop_scan_is_noop_when_safe_and_closes_within_fast_cycle_on_mark_breach(self):
        class FastCollector:
            def __init__(self, q_map):
                self.q_map = q_map
                self.calls = []
            def fast_quote(self, symbol, instrument):
                self.calls.append(symbol)
                return copy.deepcopy(self.q_map[symbol])

        s, p, q = fixture("LONG")
        p["qty"] = 2
        p["originalQty"] = 2
        fast_safe = dict(symbol=q["symbol"], time=NOW + 10000, bid=99.0, ask=99.01, mark=99.0,
                         sourceTimes=dict(book=NOW + 10000, premium=NOW + 10000), funding=[], spread=0.0001)
        c_safe = FastCollector({q["symbol"]: fast_safe})
        self.assertIsNone(v.fast_stop_scan(s, c_safe, clock=lambda: NOW + 10000))
        self.assertEqual(c_safe.calls, [q["symbol"]])
        self.assertIn(q["symbol"], s["positions"])
        self.assertFalse(s["events"])

        fast_hit = dict(fast_safe, time=NOW + 20000, bid=89.5, ask=89.51, mark=89.8,
                        sourceTimes=dict(book=NOW + 20000, premium=NOW + 20000))
        c_hit = FastCollector({q["symbol"]: fast_hit})
        res = v.fast_stop_scan(s, c_hit, clock=lambda: NOW + 20000)
        self.assertIsNotNone(res)
        self.assertTrue(res["summary"]["fastStopCheck"])
        self.assertEqual([e["reason"] for e in res["events"]], ["OBSERVED_STOP_BREACH"])
        self.assertFalse(s["positions"])
        self.assertAlmostEqual(res["events"][0]["price"], 89.5 * (1 - v.SLIP))

    def test_fast_quote_uses_only_lightweight_public_endpoints(self):
        seen = []
        def fetch(endpoint, params):
            seen.append(endpoint)
            return CollectorTests().fetcher(endpoint, params)
        c = v.BinancePublic(clock=lambda: NOW, fetch=fetch)
        try:
            q = c.fast_quote("TEST0USDT", I)
            self.assertEqual(set(seen), {"time", "ticker/bookTicker", "premiumIndex"})
            self.assertEqual(q["mark"], 100)
        finally:
            c.close()


class StrategyV85Tests(unittest.TestCase):
    def test_v85_rejects_legacy_v84_ledger_without_conversion(self):
        legacy = v.new_state(NOW)
        legacy.update(schema="bian-python-v84-1", portfolioVersion="V8.4-candidate", exitVariant="v84_review")
        with self.assertRaisesRegex(ValueError, "refusing conversion"):
            v.validate_state(legacy)

    def test_baseline_adverse_funding_filter_allows_neutral_and_blocks_crowded(self):
        # V8.9: baseline +0.01% (0.0001) allowed; strictly crowded (> 0.01%) blocked.
        s, q = account(), quote(side="LONG")
        q["fundingRate"] = 0.0001
        self.assertEqual(v.signal_for(s, q, NOW)["side"], "LONG")
        q["fundingRate"] = 0.00015
        res = v.signal_for(s, q, NOW)
        self.assertIsNone(res["side"])
        self.assertIn("ADVERSE_FUNDING_CROWDED", res["reasons"]["LONG"]["breakout"])
        q["fundingRate"] = -0.0005
        self.assertEqual(v.signal_for(s, q, NOW)["side"], "LONG")

        # SHORT: -0.01% allowed; deeper negative funding (< -0.01%) blocked.
        s, q = account(), quote(side="SHORT")
        q["fundingRate"] = -0.0001
        self.assertEqual(v.signal_for(s, q, NOW)["side"], "SHORT")
        q["fundingRate"] = -0.00015
        res = v.signal_for(s, q, NOW)
        self.assertIsNone(res["side"])
        self.assertIn("ADVERSE_FUNDING_CROWDED", res["reasons"]["SHORT"]["breakout"])
        q["fundingRate"] = 0.0003
        self.assertEqual(v.signal_for(s, q, NOW)["side"], "SHORT")

    def test_collector_quote_parses_last_funding_rate_without_extra_endpoint(self):
        c = v.BinancePublic(clock=lambda: NOW, fetch=CollectorTests().fetcher)
        try:
            q = c.quote("TEST0USDT", I)
            self.assertEqual(q["fundingRate"], -0.0001)
        finally:
            c.close()

    def test_fast_stop_scan_prefers_fresh_ws_quote_and_falls_back_to_rest_when_stale(self):
        class CountingCollector:
            def __init__(self, rest_q):
                self.rest_q = rest_q
                self.calls = []
            def fast_quote(self, symbol, instrument):
                self.calls.append(symbol)
                return copy.deepcopy(self.rest_q)

        # Fresh WS quote triggers immediate stop WITHOUT calling REST fast_quote.
        s, p, q = fixture("LONG")
        p["qty"] = p["originalQty"] = 2
        ws_hit = dict(symbol=q["symbol"], time=NOW + 2000, bid=89.6, ask=89.7, mark=89.8,
                      sourceTimes=dict(book=NOW + 2000, premium=NOW + 2000), funding=[], spread=0.001, source="WS")
        c1 = CountingCollector(ws_hit)
        res = v.fast_stop_scan(s, c1, clock=lambda: NOW + 2000, ws_quotes={q["symbol"]: ws_hit})
        self.assertIsNotNone(res)
        self.assertEqual(c1.calls, [])
        self.assertEqual([e["reason"] for e in res["events"]], ["OBSERVED_STOP_BREACH"])
        self.assertAlmostEqual(res["events"][0]["price"], 89.6 * (1 - v.SLIP))

        # Stale WS quote (>30s old) is ignored and falls back to REST fast_quote.
        s2, p2, q2 = fixture("LONG")
        p2["qty"] = p2["originalQty"] = 2
        stale_ws = dict(ws_hit, time=NOW - 40000, sourceTimes=dict(book=NOW - 40000, premium=NOW - 40000))
        fresh_rest = dict(ws_hit, time=NOW + 5000, bid=89.4, ask=89.5, mark=89.7,
                          sourceTimes=dict(book=NOW + 5000, premium=NOW + 5000), source="REST")
        c2 = CountingCollector(fresh_rest)
        res2 = v.fast_stop_scan(s2, c2, clock=lambda: NOW + 5000, ws_quotes={q2["symbol"]: stale_ws})
        self.assertIsNotNone(res2)
        self.assertEqual(c2.calls, [q2["symbol"]])
        self.assertAlmostEqual(res2["events"][0]["price"], 89.4 * (1 - v.SLIP))


class StrategyV86Tests(unittest.TestCase):
    def test_v86_rejects_legacy_v85_ledger_without_conversion(self):
        legacy = v.new_state(NOW)
        legacy.update(schema="bian-python-v85-1", portfolioVersion="V8.5-candidate", exitVariant="v85_review")
        with self.assertRaisesRegex(ValueError, "refusing conversion"):
            v.validate_state(legacy)

    def test_rules_default_partial_sides_disabled(self):
        self.assertEqual(v.RULES["partialSides"], "NONE")
        self.assertFalse(v.partial_allowed_for("LONG"))
        self.assertFalse(v.partial_allowed_for("SHORT"))

    def test_structure_partials_disabled_both_sides(self):
        s_s, p_s, q_s = fixture("SHORT")
        p_s["structureExit"]["level"] = dict(price=101, pivotCloseTime=0)
        q_s["time"] += v.BAR
        q_s["candle"] = bar(q_s["candle"]["closeTime"] + v.BAR, 103.5)
        apply(s_s, q_s)
        self.assertEqual(p_s["qty"], 10)
        self.assertFalse(p_s["structureExit"]["partialTaken"])

        s_l, p_l, q_l = fixture("LONG")
        p_l["structureExit"]["level"] = dict(price=99, pivotCloseTime=0)
        q_l["time"] += v.BAR
        q_l["candle"] = bar(q_l["candle"]["closeTime"] + v.BAR, 96.5)
        apply(s_l, q_l)
        self.assertEqual(p_l["qty"], 10)
        self.assertFalse(p_l["structureExit"]["partialTaken"])
        self.assertFalse(any(e["type"] == "PARTIAL_CLOSE" for e in s_l["events"]))


class StrategyV87Tests(unittest.TestCase):
    def test_v87_rejects_legacy_v86_ledger_without_conversion(self):
        legacy = v.new_state(NOW)
        legacy.update(schema="bian-python-v86-1", portfolioVersion="V8.6-candidate", exitVariant="v86_review")
        with self.assertRaisesRegex(ValueError, "refusing conversion"):
            v.validate_state(legacy)

    def test_pyramid_ready_requires_stop_moved_and_min_r(self):
        s, p, q = fixture("LONG")
        q.update(bid=110, ask=110.01, mark=110)
        self.assertFalse(v.pyramid_ready(p, q))  # stop not moved yet
        p["structureExit"]["stopMoved"] = True
        self.assertTrue(v.pyramid_ready(p, q))  # +1R on mark vs entry 100 / dist 10
        q.update(bid=108, ask=108.01, mark=108)
        self.assertTrue(v.pyramid_ready(p, q))  # +0.8R meets V8.8 pyramidMinR
        q.update(bid=104, ask=104.01, mark=104)
        self.assertFalse(v.pyramid_ready(p, q))  # only +0.4R

    def test_pyramid_rejects_losing_add_and_averages_winner(self):
        s, p, q = fixture("LONG")
        # Keep residual same-side budget so an add can still size under 6%.
        p["qty"] = p["originalQty"] = 1
        p["structureExit"]["stopMoved"] = True
        p["stop"] = 107.5
        p["initialDistance"] = 7.5
        # Losing mark relative to entry: not ready.
        q.update(bid=99, ask=99.01, mark=99)
        self.assertFalse(v.pyramid_ready(p, q))
        # Winning add against protective stop (+0.8R on dist 7.5 needs mark>=106).
        q.update(bid=110, ask=110.01, mark=110)
        self.assertTrue(v.pyramid_ready(p, q))
        order = v.size_pyramid_order(s, q, p, {q["symbol"]: q}, NOW)
        self.assertIsNotNone(order)
        self.assertGreater(order["qty"], 0)
        setup = dict(side="LONG", entryType="TREND_PULLBACK", triggerCloseTime=q["candle"]["closeTime"] + v.BAR)
        before = p["qty"]
        old_entry = p["entry"]
        self.assertTrue(v.pyramid_position(s, q, setup, order, {q["symbol"]: q}))
        self.assertGreater(p["qty"], before)
        self.assertEqual(p["pyramidCount"], 1)
        self.assertEqual(s["events"][-1]["type"], "PYRAMID")
        self.assertAlmostEqual(p["entry"], (old_entry * before + order["entry"] * order["qty"]) / p["qty"])


class StrategyV88Tests(unittest.TestCase):
    def test_v88_rejects_legacy_v87_ledger_without_conversion(self):
        legacy = v.new_state(NOW)
        legacy.update(schema="bian-python-v87-1", portfolioVersion="V8.7-candidate", exitVariant="v87_review")
        with self.assertRaisesRegex(ValueError, "refusing conversion"):
            v.validate_state(legacy)

    def test_15m_exit_grace_holds_while_still_half_r_in_profit(self):
        s, p, q = fixture("LONG")
        # Still +0.6R on the 5m close, but 15m trend already lost -> hold.
        q.update(close15=99, ema15fast=100, ema15slow=100,
                 bid=106, ask=106.01, mark=106,
                 candle=bar(q["candle"]["closeTime"], 106, 105))
        apply(s, q)
        self.assertIn(p["symbol"], s["positions"])
        # Drop under grace (+0.4R) with 15m lost -> exit.
        q.update(candle=bar(q["candle"]["closeTime"] + v.BAR, 104, 105),
                 bid=104, ask=104.01, mark=104, time=q["time"] + v.BAR)
        apply(s, q)
        self.assertNotIn(p["symbol"], s["positions"])
        self.assertEqual(s["events"][-1]["reason"], "CONFIRMED_15M_TREND_LOST")

    def test_strong_trail_widens_after_two_r(self):
        s, p, q = fixture("LONG")
        # +2R activates strong 5.0 ATR trail: 120 - 5 = 115.
        q.update(bid=120, ask=120.01, mark=120)
        apply(s, q)
        self.assertEqual(p["stop"], 115)
        self.assertTrue(p["structureExit"]["stopMoved"])


class StrategyV89Tests(unittest.TestCase):
    def test_v89_rejects_legacy_v88_ledger_without_conversion(self):
        legacy = v.new_state(NOW)
        legacy.update(schema="bian-python-v88-1", portfolioVersion="V8.8-candidate", exitVariant="v88_review")
        with self.assertRaisesRegex(ValueError, "refusing conversion"):
            v.validate_state(legacy)

    def test_v89_rules_funding_and_zero_cooldown_defaults(self):
        self.assertEqual(v.RULES["maxAdverseFundingRate"], 0.0001)
        self.assertEqual(v.RULES["cooldownMs"], 0)
        self.assertEqual(v.RULES["symbolCooldownMs"], 0)
        self.assertFalse(v.RULES["symbolCooldownOnAnyClose"])
        # Baseline +0.005% funding must allow LONG breakout.
        s, q = account(), quote(side="LONG")
        q["fundingRate"] = 0.00005
        self.assertEqual(v.signal_for(s, q, NOW)["side"], "LONG")


if __name__ == "__main__":
    unittest.main(verbosity=2)
