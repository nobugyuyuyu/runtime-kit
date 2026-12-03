"""Offline presentation and restart tests. Never operate on the user's account."""

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import strategy_v82 as strategy
import terminal_view as view
from test_strategy_v82 import FakeCollector, NOW, fixture


class TerminalViewTests(unittest.TestCase):
    def sample(self):
        state, position, quote = fixture("SHORT")
        state["lastQuotes"] = {quote["symbol"]: quote}
        snapshot = dict(time=NOW, balance=state["balance"], **strategy.totals(state, state["lastQuotes"], NOW))
        event = dict(id="test-event-1", symbol=position["symbol"], type="OPEN", time=NOW,
                     side="SHORT", qty=position["qty"], price=.0054633605, leverage=15,
                     stop=.005567, fee=.123456, estimatedRiskIncludingCosts=7.9,
                     reason="CONFIRMED_TREND_PRICE_AND_VOLUME")
        return state, snapshot, event

    def test_numbers_time_and_chinese_alignment(self):
        self.assertEqual(view.precise(.0054633605), "0.0054633605")
        self.assertEqual(view.precise(18374.3), "18,374.3")
        self.assertEqual(view.amount(-.00000001, signed=True), "+0.0000")
        self.assertEqual(view.amount(None), "未知")
        self.assertEqual(view.timestamp(0, True), "1970-01-01 08:00:00.000")
        self.assertEqual(view.display_width("币种 USDT"), 9)
        self.assertEqual(view.display_width("e\u0301"), 1)
        rendered = view.table(["币种", "收益"], [["TESTUSDT", "+12.50"], ["中文USDT", "-0.40"]])
        self.assertEqual(len(set(map(view.display_width, rendered.splitlines()))), 1)

    def test_narrow_tables_wrap_without_clipping_price_or_id(self):
        _, snapshot, event = self.sample()
        event["reason"] = "UNKNOWN_" + "X" * 120
        for width in (40, 80, 120):
            rendered = view.format_events([event], width) + "\n" + view.format_snapshot(snapshot, 400, width)
            self.assertTrue(all(view.display_width(line) <= width for line in rendered.splitlines()))
            self.assertIn("0.0054633605", rendered)
            self.assertIn("test-event-1", rendered)
        self.assertNotIn("\x1b", view.table(["币种"], [["ABC\x1b[2JUSDT"]]))

    def test_renderers_are_read_only_and_keep_fee_accounting(self):
        state, snapshot, event = self.sample()
        before = copy.deepcopy((state, snapshot, event))
        rendered = view.format_events([event]) + view.format_snapshot(snapshot, state["initialBalance"])
        self.assertIn("开仓", rendered)
        self.assertIn("-0.1235", rendered)
        self.assertIn("本次记账(U)", rendered)
        self.assertIn("未扣未来平仓成本", rendered)
        self.assertEqual((state, snapshot, event), before)

    def test_funding_stop_partial_and_close_have_distinct_meanings(self):
        events = [
            dict(type="FUNDING", fundingCost=-.25, qty=999, settlementTime=NOW),
            dict(type="STOP_ADJUSTED", previousStop=.005, stop=.006, qty=999),
            dict(type="PARTIAL_CLOSE", qty=3, remainingQty=3, realizedPnlThisFill=-1.25,
                 tradePnlIncludingCosts=-1.5, price=100),
            dict(type="CLOSE", qty=3, remainingQty=0, realizedPnlThisFill=2,
                 tradePnlIncludingCosts=.5, price=101),
        ]
        rendered = view.format_events(events)
        self.assertIn("收取 0.2500 U", rendered)
        self.assertIn("+0.2500", rendered)
        self.assertIn("0.005 -> 0.006", rendered)
        self.assertIn("无成交", rendered)
        self.assertIn("本笔已记净额（不含剩余浮盈） -1.5000 U", rendered)
        self.assertIn("本笔最终净盈亏 +0.5000 U", rendered)
        self.assertIn("剩余数量 0", rendered)
        lines = rendered.splitlines()
        self.assertTrue(all("999" not in line for line in lines if "| 资金费结算" in line or "| 调整止损" in line))

    def test_stale_quotes_remain_unknown_not_zero(self):
        state, _, _ = self.sample()
        summary = dict(balance=state["balance"], **strategy.totals(state, {}, NOW))
        rendered = view.format_snapshot(summary, 400)
        self.assertIn("未知", rendered)
        self.assertNotIn("-0.5000", rendered)
        self.assertIsNone(summary["equity"])
        self.assertIsNone(summary["positions"][0]["tradeCumulativePnl"])

    def test_one_snapshot_for_multiple_actions_and_silence_without_actions(self):
        _, snapshot, event = self.sample()
        events = [dict(event, id="event-%s" % i) for i in range(3)]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            strategy.print_trade_events(events, snapshot, 400)
        text = output.getvalue()
        self.assertEqual(text.count("账户快照（已保存数据）"), 1)
        self.assertEqual(text.count("事件 ID:"), 3)
        for mode in ("table", "json"):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                strategy.print_trade_events([], snapshot, 400, mode)
            self.assertEqual(output.getvalue(), "")

    def test_json_trade_stream_retains_original_payload(self):
        _, snapshot, event = self.sample()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            strategy.print_trade_events([event], snapshot, 400, "json")
        self.assertEqual(json.loads(output.getvalue()), dict(event=event, accountSnapshot=snapshot))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            strategy.print_trade_events([event], output_format="json")
        self.assertEqual(json.loads(output.getvalue()), event)

    def test_status_cli_table_and_json_do_not_change_account(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "account"
            strategy.init_account(root, NOW)
            state, _, _ = self.sample()
            state["runStatus"] = "PAUSED"
            strategy.save_json(root / "state.json", state)
            before = (root / "state.json").read_bytes()
            for mode in ("table", "json"):
                with patch.object(strategy, "now_ms", return_value=NOW), contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(strategy.main(["status", "--data-dir", str(root), "--format", mode]), 0)
                if mode == "json":
                    payload = json.loads(output.getvalue())
                    self.assertEqual(payload["positions"][0]["qty"], 10)
                    self.assertEqual(payload["balance"], 499.5)
                else:
                    self.assertIn("持仓收益", output.getvalue())
                    self.assertIn("已暂停", output.getvalue())
                self.assertEqual((root / "state.json").read_bytes(), before)

    def test_status_retains_labeled_saved_valuation_between_minute_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "account"
            strategy.init_account(root, NOW)
            state, snapshot, _ = self.sample()
            state["lastSummary"] = snapshot
            state["lastScanAt"] = NOW
            strategy.save_json(root / "state.json", state)
            before = (root / "state.json").read_bytes()
            with patch.object(strategy, "now_ms", return_value=NOW + 45000), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(strategy.main(["status", "--data-dir", str(root)]), 0)
            equity_line = next(line for line in output.getvalue().splitlines() if "权益(U)" in line)
            self.assertIn("499.5000", equity_line)
            self.assertIn("已过期，仅历史估值", output.getvalue())
            self.assertIn("45.0", output.getvalue())
            self.assertEqual((root / "state.json").read_bytes(), before)
            self.assertIsNone(strategy.totals(state, state["lastQuotes"], NOW + 45000)["equity"])
            with patch.object(strategy, "now_ms", return_value=NOW + 45000), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(strategy.main(["status", "--data-dir", str(root), "--format", "json"]), 0)
            payload = json.loads(output.getvalue())
            self.assertIsNone(payload["equity"])
            self.assertEqual(payload["savedSnapshot"]["equity"], 499.5)
            self.assertEqual(payload["savedSnapshot"]["positions"][0]["quoteStatus"], "STALE")
            self.assertEqual(payload["savedSnapshot"]["valuationBasis"], "SAVED_QUOTES_AT_SCAN_COMPLETION")

    def test_saved_display_never_changes_trading_freshness_or_state(self):
        state, snapshot, _ = self.sample()
        state["lastSummary"] = snapshot
        before = copy.deepcopy(state)
        for delay, expected in ((0, "FRESH"), (30000, "FRESH"), (30001, "STALE"), (3600000, "STALE")):
            saved = strategy.saved_status_snapshot(state, NOW + delay)
            self.assertEqual(saved["time"], NOW)
            self.assertEqual(saved["equity"], snapshot["equity"])
            self.assertEqual(saved["positions"][0]["quoteStatus"], expected)
            rendered = view.format_snapshot(saved, 400, width=80)
            self.assertIn("不是查询此刻的即时权益或盈亏", rendered)
            self.assertTrue(all(view.display_width(line) <= 80 for line in rendered.splitlines()))
            if expected == "STALE":
                self.assertIsNone(strategy.budget(state, state["lastQuotes"], NOW + delay)["capital"])
                with self.assertRaises(ValueError):
                    strategy.validate_quote(state["lastQuotes"]["TEST0USDT"], "TEST0USDT", NOW + delay)
        self.assertEqual(state, before)

    def test_saved_display_uses_oldest_source_for_age(self):
        state, snapshot, _ = self.sample()
        state["lastSummary"] = snapshot
        state["lastQuotes"]["TEST0USDT"]["sourceTimes"] = dict(book=NOW - 10000, premium=NOW)
        saved = strategy.saved_status_snapshot(state, NOW + 25000)
        self.assertEqual(saved["positions"][0]["quoteAgeSeconds"], 35)
        self.assertEqual(saved["positions"][0]["quoteStatus"], "STALE")
        self.assertEqual(saved["equity"], snapshot["equity"])

    def test_missing_or_invalid_saved_quotes_still_have_unknown_pnl(self):
        for mode in ("missing", "bad-mark", "wrong-symbol", "pre-entry", "stale-at-save"):
            state, snapshot, _ = self.sample()
            state["lastSummary"] = snapshot
            q = state["lastQuotes"]["TEST0USDT"]
            if mode == "missing":
                state["lastQuotes"].clear()
            elif mode == "bad-mark":
                q["mark"] = -1
            elif mode == "wrong-symbol":
                q["symbol"] = "WRONGUSDT"
            elif mode == "pre-entry":
                q["time"] = NOW - 1
            else:
                q["sourceTimes"] = dict(book=NOW - 30001)
            saved = strategy.saved_status_snapshot(state, NOW + 45000)
            self.assertIsNone(saved["equity"])
            self.assertIsNone(saved["positions"][0]["floatingPnl"])
            self.assertEqual(saved["positions"][0]["quoteStatus"], "MISSING_OR_INVALID")

    def test_saved_snapshot_rejects_mismatched_account_or_future_time(self):
        for mode in ("balance", "qty", "new-entry", "closed", "future", "no-summary"):
            state, snapshot, _ = self.sample()
            state["lastSummary"] = snapshot
            if mode == "balance":
                state["balance"] += 1
            elif mode == "qty":
                state["positions"]["TEST0USDT"]["qty"] /= 2
            elif mode == "new-entry":
                state["positions"]["TEST0USDT"]["openedAt"] += 1
            elif mode == "closed":
                state["positions"].clear()
            elif mode == "future":
                snapshot["time"] = NOW + 60000
            else:
                state["lastSummary"] = None
            self.assertIsNone(strategy.saved_status_snapshot(state, NOW + 45000))

    def test_resume_preserves_positions_and_ledger_without_reset(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "account"
            strategy.init_account(root, NOW)
            state, _, event = self.sample()
            state["balance"], state["runStatus"] = 437.25, "PAUSED"
            state["events"] = [event]
            strategy.save_json(root / "state.json", state)
            def offline(saved, collector, **kwargs):
                self.assertEqual(saved["positions"], state["positions"])
                self.assertEqual(saved["events"], state["events"])
                self.assertEqual(saved["balance"], 437.25)
                return dict(events=[], summary=dict(errors=[]), evidence=[])
            with patch.object(strategy, "scan", side_effect=offline), contextlib.redirect_stdout(io.StringIO()) as output:
                strategy.run_account(root, once=True, collector_factory=FakeCollector)
            self.assertEqual(output.getvalue(), "")
            saved = strategy.load_state(root)
            self.assertEqual(saved["positions"], state["positions"])
            self.assertEqual(saved["events"], state["events"])
            self.assertEqual(saved["balance"], 437.25)
            self.assertEqual(saved["runStatus"], "PAUSED")

    def test_display_change_does_not_disable_existing_gap_exit(self):
        state, _, quote = fixture()
        state["markets"][quote["symbol"]]["lastValidCheck"] = quote["time"] - 180001
        strategy.manage_position(state, quote, {quote["symbol"]: quote})
        self.assertEqual(state["events"][-1]["reason"], "CHECK_GAP_OVER_3_MINUTES")
        self.assertFalse(state["positions"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
