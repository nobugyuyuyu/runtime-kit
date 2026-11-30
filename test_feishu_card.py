"""Offline card, window accounting, migration and archived-history tests."""

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import feishu_card as c
import feishu_notify as f
import strategy_v82 as v
from test_feishu_notify import CONFIG, sample
from test_strategy_v82 import NOW, FakeCollector, account


def tables(card):
    return {e["element_id"]: e for e in card["body"]["elements"] if e["tag"] == "table"}


def close(event, **kwargs):
    return dict(event, **dict(type="CLOSE", realizedPnlThisFill=3, tradePnlIncludingCosts=2.5, **kwargs))


class CardTests(unittest.TestCase):
    def test_three_sections_native_tables_and_no_mutation(self):
        state, summary, event = sample()
        history = c.closing_history([close(event)], state["accountId"], NOW)
        before = copy.deepcopy((event, summary, history))
        cards = c.format_cards(event, summary, 400, history)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["schema"], "2.0")
        self.assertEqual(card["header"]["template"], "blue")
        self.assertEqual(card["config"]["width_mode"], "fill")
        self.assertEqual(set(tables(card)), {"positions", "closes"})
        text = json.dumps(card, ensure_ascii=False)
        for fragment in ("1、账户快照", "2、持仓信息", "3、最近 12 小时平仓", "399.5000 U", "sample-event", "保存快照"):
            self.assertIn(fragment, text)
        self.assertEqual(tables(card)["closes"]["rows"][0]["net"], "+2.5000")
        self.assertIn("V8.3 · PAPER_ONLY", card["header"]["subtitle"]["content"])
        legacy_card = c.format_cards(dict(event, portfolioVersion="V8.2-candidate"), summary, 400, history)[0]
        self.assertIn("V8.2 · PAPER_ONLY", legacy_card["header"]["subtitle"]["content"])
        self.assertEqual((event, summary, history), before)

    def test_empty_account_unknown_valuation_and_untrusted_markdown(self):
        state, summary, event = sample()
        summary.update(equity=None, floatingPnl=None)
        p = summary["positions"][0]
        p.update(mark=None, floatingPnl=None, quoteTime=None, marginReturnPct=None, tradeCumulativePnl=None)
        event.update(reason='<at id=all>hello</at> **bold** [bad](https://bad.example)', symbol="<at id=all>")
        history = c.closing_history([], state["accountId"], NOW)
        card = c.format_cards(event, summary, 400, history)[0]
        row = tables(card)["positions"]["rows"][0]
        self.assertEqual(row["floating"], "未知")
        self.assertEqual(row["net"], "未知")
        self.assertEqual(row["quote"], "--")
        account_text = json.dumps(card["body"]["elements"][0], ensure_ascii=False)
        self.assertIn("未知 U", account_text)
        self.assertNotIn("<at", account_text)
        self.assertNotIn("**bold**", account_text)
        self.assertNotIn("[bad]", account_text)
        summary["positions"] = []
        card = c.format_cards(event, summary, 400, history)[0]
        text = json.dumps(card, ensure_ascii=False)
        self.assertIn("当前空仓", text)
        self.assertIn("近 12 小时暂无平仓", text)
        self.assertFalse(tables(card))

    def test_window_boundary_dedup_foreign_account_and_future(self):
        state, _, event = sample()
        events = [close(event, id="start", time=NOW - c.WINDOW_MS),
                  close(event, id="inside", time=NOW - c.WINDOW_MS + 1),
                  close(event, id="end"), close(event, id="future", time=NOW + 1),
                  close(event, id="foreign", accountId="other")]
        events.append(dict(events[2]))
        history = c.closing_history(events, state["accountId"], NOW)
        self.assertEqual([e["id"] for e in history["records"]], ["end", "inside"])
        self.assertEqual(history["fillPnl"], 6)
        self.assertEqual(history["closedTradePnl"], 5)
        self.assertTrue(history["incomplete"])

    def test_partial_closes_are_not_added_to_final_trade_totals(self):
        state, _, event = sample()
        events = [dict(event, id="a", type="PARTIAL_CLOSE", time=NOW - 2,
                       realizedPnlThisFill=3, tradePnlIncludingCosts=2.5),
                  dict(event, id="b", type="PARTIAL_CLOSE", time=NOW - 1,
                       realizedPnlThisFill=-1, tradePnlIncludingCosts=1.5),
                  dict(event, id="c", type="CLOSE", realizedPnlThisFill=4, tradePnlIncludingCosts=5.5),
                  dict(event, id="d", type="CLOSE", realizedPnlThisFill=-2, tradePnlIncludingCosts=-2.5)]
        history = c.closing_history(events, state["accountId"], NOW)
        self.assertEqual(history["fillPnl"], 4)
        self.assertEqual(history["closedTradePnl"], 3)
        self.assertEqual((history["partialCount"], history["closeCount"]), (2, 2))
        self.assertEqual(c.close_row(events[0])["net"], "未结清")

    def test_partial_outside_window_does_not_erase_final_net(self):
        state, _, event = sample()
        old = dict(event, id="old", type="PARTIAL_CLOSE", time=NOW - c.WINDOW_MS - 1,
                   realizedPnlThisFill=20, tradePnlIncludingCosts=19)
        final = dict(event, id="final", type="CLOSE", realizedPnlThisFill=1, tradePnlIncludingCosts=20)
        history = c.closing_history([old, final], state["accountId"], NOW)
        self.assertEqual(history["fillPnl"], 1)
        self.assertEqual(history["closedTradePnl"], 20)

    def test_missing_pnl_is_unknown_not_zero_and_missing_history_is_labeled(self):
        state, summary, event = sample()
        missing = dict(event, type="CLOSE")
        history = c.closing_history([missing], state["accountId"], NOW, True)
        self.assertIsNone(history["fillPnl"])
        self.assertIsNone(history["closedTradePnl"])
        text = json.dumps(c.format_cards(event, summary, 400, history), ensure_ascii=False)
        self.assertIn("不能视为完整 12 小时统计", text)
        self.assertIn("**未知 U**", text)

    def test_large_tables_paginate_all_rows_in_order_and_signed_body_fits(self):
        state, summary, event = sample()
        p = summary["positions"][0]
        summary["positions"] = [dict(p, symbol="TEST%dUSDT" % i) for i in range(125)]
        history = c.closing_history([close(event, id=str(i), time=NOW - i, symbol="CLOSE%dUSDT" % i)
                                     for i in range(137)], state["accountId"], NOW)
        cards = c.format_cards(event, summary, 400, history)
        positions, closes = [], []
        self.assertGreater(len(cards), 1)
        for i, card in enumerate(cards, 1):
            self.assertIn("%d/%d" % (i, len(cards)), card["header"]["title"]["content"])
            self.assertLessEqual(len(f.make_payload(card, "demo", 1599360473)), 20000)
            t = tables(card)
            for table in t.values():
                self.assertLessEqual(len(table["rows"]), 10)
                self.assertLessEqual(len(table["columns"]), 50)
                self.assertTrue(all(set(row) == {col["name"] for col in table["columns"]} for row in table["rows"]))
            positions.extend(t.get("positions", {}).get("rows", []))
            closes.extend(t.get("closes", {}).get("rows", []))
        self.assertEqual([p["symbol"].split("\n")[0] for p in positions], ["TEST%dUSDT" % i for i in range(125)])
        self.assertEqual([e["symbol"] for e in closes], ["CLOSE%dUSDT" % i for i in range(137)])

    def test_long_rows_shrink_pages_instead_of_losing_records(self):
        state, summary, event = sample()
        history = c.closing_history([close(event, id=str(i), reason="中文" * 1000, time=NOW - i)
                                     for i in range(15)], state["accountId"], NOW)
        cards = c.format_cards(event, summary, 400, history)
        self.assertGreater(len(cards), 2)
        self.assertEqual(sum(len(tables(card).get("closes", {}).get("rows", [])) for card in cards), 15)
        for card in cards:
            self.assertLessEqual(len(f.make_payload(card, "demo")), 20000)

    def test_stop_and_funding_do_not_claim_a_new_fill(self):
        state, summary, event = sample()
        for kind in ("STOP_ADJUSTED", "FUNDING"):
            changed = dict(event, type=kind, previousStop=90, stop=95, fundingCost=.1)
            text = c.action_text(changed)
            self.assertNotIn("模拟成交价", text)
            self.assertIn("90 → 95" if kind == "STOP_ADJUSTED" else "-0.1000 U", text)

    def test_transport_signs_card_envelope(self):
        state, summary, event = sample()
        card = c.format_cards(event, summary, 400, c.closing_history([], state["accountId"], NOW))[0]
        payload = json.loads(f.make_payload(card, "demo", 1599360473))
        self.assertEqual(payload["msg_type"], "interactive")
        self.assertEqual(payload["card"], card)
        self.assertEqual(payload["sign"], "l1N0gAcBjdwBvGm1xMjOF0XSyaLRpR7tuO5dHfhAYc8=")
        client = f.FeishuClient(CONFIG)
        with patch.object(client.opener, "open", return_value=io.BytesIO(b'{"code":0}')) as send:
            client.send(card)
        self.assertEqual(json.loads(send.call_args[0][0].data)["card"], card)

    def test_legacy_pending_text_delivers_before_new_cards_without_replay(self):
        state, summary, event = sample()
        state["feishuOutbox"] = dict(lastSequence=1, droppedMessages=0,
                                    pending=[dict(sequence=1, eventId="old", createdAt=NOW, text="legacy")])
        f.stage_notifications(state, [event], summary, 0, NOW)
        with tempfile.TemporaryDirectory() as directory:
            root, client = Path(directory), Mock(spec=f.FeishuClient)
            v.save_json(root / "state.json", state)
            before = (root / "state.json").read_bytes()
            clock = [NOW]
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: clock[0])
            sender.step()
            clock[0] += 2000
            sender.step()
            self.assertEqual(client.send.call_args_list[0].args[0], "legacy")
            self.assertEqual(client.send.call_args_list[1].args[0]["schema"], "2.0")
            self.assertEqual(sender.receipt["ackSequence"], 2)
            self.assertEqual((root / "state.json").read_bytes(), before)


class HistoryIntegrationTests(unittest.TestCase):
    def test_archives_and_uncommitted_current_scan_are_merged_consistently(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory, patch.object(v, "EVENT_BATCH", 2):
            root = Path(directory)
            state["events"] = [close(event, id=str(i), time=NOW - 100 + i) for i in range(6)]
            v.commit_state(root, state)
            self.assertTrue(state["eventArchives"])
            new_event = close(event, id="new")
            pending = copy.deepcopy(state)
            pending["events"].append(new_event)
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=Mock(spec=f.FeishuClient),
                                      clock=lambda: NOW, history_reader=lambda current: v.read_events(root, current))
            sender.stage(pending, dict(events=[new_event], summary=summary))
            card = pending["feishuOutbox"]["pending"][0]["card"]
            self.assertEqual(len(tables(card)["closes"]["rows"]), 7)
            self.assertEqual(len(v.read_events(root)[0]), 6)
            self.assertNotIn("feishuOutbox", v.load_state(root))
            v.commit_state(root, pending)
            self.assertEqual(len(v.read_events(root)[0]), 7)

    def test_missing_archive_keeps_action_notification_and_labels_partial_history(self):
        state, summary, event = sample()
        state["events"] = [close(event)]
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()) as log:
            root = Path(directory)
            v.save_json(root / "state.json", state)
            reader = Mock(side_effect=FileNotFoundError("private path"))
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=Mock(spec=f.FeishuClient),
                                      clock=lambda: NOW, history_reader=reader)
            sender.stage(state, dict(events=state["events"], summary=summary))
            self.assertTrue(sender.enabled)
            text = json.dumps(state["feishuOutbox"], ensure_ascii=False)
            self.assertIn("不能视为完整 12 小时统计", text)
            self.assertIn("CLOSING_HISTORY_UNAVAILABLE", log.getvalue())
            self.assertNotIn("private path", log.getvalue())
            reader.reset_mock()
            sender.stage(state, dict(events=[], summary=summary))
            reader.assert_not_called()

    def test_notify_test_reads_archives_uses_request_window_and_preserves_files(self):
        state, summary, event = sample()
        state["lastSummary"] = summary
        with tempfile.TemporaryDirectory() as directory, patch.object(v, "EVENT_BATCH", 2):
            root = Path(directory)
            state["events"] = [close(event, id=str(i), time=NOW - i) for i in range(6)]
            v.commit_state(root, state)
            before = {p: p.read_bytes() for p in root.rglob("*.json")}
            client = Mock(spec=f.FeishuClient)
            with patch.object(f, "load_config", return_value=CONFIG), patch.object(f, "FeishuClient", return_value=client), \
                    patch.object(v, "now_ms", return_value=NOW + c.WINDOW_MS + 1), redirect_stdout(io.StringIO()):
                self.assertEqual(v.main(["notify-test", "--data-dir", str(root)]), 0)
            card = client.send.call_args.args[0]
            self.assertNotIn("closes", tables(card))
            self.assertIn("近 12 小时暂无平仓", json.dumps(card, ensure_ascii=False))
            self.assertEqual(before, {p: p.read_bytes() for p in root.rglob("*.json")})

    def test_scan_history_read_failure_never_interrupts_trading(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            root = Path(directory)
            v.save_json(root / "state.json", account())
            original = v.scan
            def fixed(state, collector, stopped):
                return original(state, collector, clock=lambda: NOW, stopped=stopped)
            with patch.object(f, "load_config", return_value=CONFIG), patch.object(f, "FeishuClient"), \
                    patch.object(v, "read_events", side_effect=OSError("unavailable")), patch.object(v, "scan", side_effect=fixed):
                v.run_account(root, once=True, collector_factory=FakeCollector)
            state = v.load_state(root)
            self.assertEqual(list(state["positions"]), ["TEST0USDT"])
            self.assertIn("不能视为完整 12 小时统计", json.dumps(state["feishuOutbox"], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
