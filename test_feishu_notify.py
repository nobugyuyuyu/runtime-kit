"""Offline notifications tests: no real webhook, no existing account access."""

import copy
import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import feishu_notify as f
import strategy_v82 as v
from test_strategy_v82 import NOW, FakeCollector, account, fixture


URL = "https://open.feishu.cn/open-apis/bot/v2/hook/00000000-0000-0000-0000-000000000000"
CONFIG = dict(webhook_url=URL, secret="test-secret")


def sample():
    state, p, q = fixture()
    summary = dict(time=NOW, balance=state["balance"], errors=[], **v.totals(state, {q["symbol"]: q}, NOW))
    event = dict(id="sample-event", type="OPEN", time=NOW, accountId=state["accountId"], symbol=p["symbol"],
                 side="LONG", qty=10, price=100, stop=90, leverage=5, fee=0.5,
                 reason="CONFIRMED_TREND_PRICE_AND_VOLUME")
    return state, summary, event


class FeishuTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict("os.environ", {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_config_disabled_file_and_environment_override(self):
        self.assertIsNone(f.load_config(environ={}))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            v.save_json(path, CONFIG)
            self.assertEqual(f.load_config(path, environ={}), CONFIG)
            self.assertIsNone(f.load_config(path, environ={"FEISHU_WEBHOOK_URL": ""}))
            self.assertEqual(f.load_config(path, environ={"FEISHU_SECRET": "rotated"})["secret"], "rotated")

    def test_supported_webhook_hosts_are_preserved_without_rewriting(self):
        for host in ("open.feishu.cn", "open.larksuite.com", "open.larkoffice.com"):
            with self.subTest(host=host):
                url = URL.replace("open.feishu.cn", host)
                config = f.load_config(environ={"FEISHU_WEBHOOK_URL": url})
                self.assertEqual(config["webhook_url"], url)
                client = f.FeishuClient(config)
                with patch.object(client.opener, "open", return_value=io.BytesIO(b'{"code":0}')) as send:
                    client.send("offline test")
                    self.assertEqual(send.call_args[0][0].full_url, url)

    def test_config_rejects_redirect_targets_and_redacts_bad_inputs(self):
        urls = ["http://open.feishu.cn/open-apis/bot/v2/hook/1234567890123456", URL + "?secret=hidden",
                URL.replace("open.feishu.cn", "evil.example"), URL.replace("https://", "https://user:password@"),
                URL.replace("open.feishu.cn", "open.larkoffice.com.evil.example"),
                URL.replace("open.feishu.cn", "open.larkoffice.com@evil.example"),
                URL.replace("open.feishu.cn", "evil.example@open.larkoffice.com"),
                URL.replace("open.feishu.cn", "open.feishu.cn:8443"), URL + "#hidden", URL + "/extra"]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(f.NotificationError) as error:
                f.load_config(environ={"FEISHU_WEBHOOK_URL": url})
            self.assertEqual(str(error.exception), "CONFIG_INVALID_WEBHOOK")
        with self.assertRaisesRegex(f.NotificationError, "CONFIG_UNREADABLE_OR_INVALID"):
            f.load_config("/nonexistent/private-config", environ={})

    def test_signature_matches_independent_openssl_vector_and_unsigned_payload(self):
        data = json.loads(f.make_payload("模拟交易", "demo", 1599360473))
        self.assertEqual(data["timestamp"], "1599360473")
        self.assertEqual(data["sign"], "l1N0gAcBjdwBvGm1xMjOF0XSyaLRpR7tuO5dHfhAYc8=")
        self.assertEqual(data["content"]["text"], "模拟交易")
        unsigned = json.loads(f.make_payload("hello"))
        self.assertNotIn("sign", unsigned)
        self.assertNotIn("timestamp", unsigned)

    def test_http_success_is_explicit_and_request_is_post(self):
        client = f.FeishuClient(CONFIG)
        with patch.object(client.opener, "open", return_value=io.BytesIO(b'{"code":0,"msg":"ok"}')) as send:
            client.send("模拟交易")
            request = send.call_args[0][0]
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.full_url, URL)
            self.assertEqual(send.call_args[1]["timeout"], 5)
            self.assertEqual(json.loads(request.data)["msg_type"], "text")
        self.assertIsNone(f.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example"))

    def test_business_failures_bad_json_and_network_errors_are_redacted(self):
        client = f.FeishuClient(CONFIG)
        responses = [(b'{"code":19021,"msg":"test-secret"}', "API_19021"),
                     (b'{"code":11232}', "API_11232"), (b'{"code":false}', "INVALID_RESPONSE"),
                     (b'{}', "INVALID_RESPONSE"), (b'bad json', "NETWORK_OR_RESPONSE_ERROR"),
                     (b'x' * 65537, "RESPONSE_TOO_LARGE")]
        for raw, label in responses:
            with self.subTest(label=label), patch.object(client.opener, "open", return_value=io.BytesIO(raw)):
                with self.assertRaises(f.NotificationError) as error:
                    client.send("test")
                self.assertEqual(str(error.exception), label)
                self.assertNotIn("test-secret", str(error.exception))
        with patch.object(client.opener, "open", side_effect=URLError(URL)):
            with self.assertRaisesRegex(f.NotificationError, "^NETWORK_OR_RESPONSE_ERROR$"):
                client.send("test")

    def test_http_retry_after_and_redirect_error_do_not_leak_url(self):
        client = f.FeishuClient(CONFIG)
        for status, retry in ((429, "120"), (302, "0")):
            response = io.BytesIO(b"secret")
            failure = HTTPError(URL, status, "test-secret", {"Retry-After": retry}, response)
            with patch.object(client.opener, "open", side_effect=failure):
                with self.assertRaises(f.NotificationError) as error:
                    client.send("test")
            self.assertEqual(str(error.exception), "HTTP_%d" % status)
            self.assertEqual(error.exception.retry_seconds, float(retry))
            self.assertTrue(response.closed)

    def test_format_includes_action_all_positions_balance_and_saved_quote_times(self):
        state, summary, event = sample()
        before = copy.deepcopy((event, summary))
        text = f.format_message(event, summary, 400)
        for fragment in ("开仓", "模拟成交价：100", "余额：399.5000 U", "权益：399.5000 U", "全部持仓：1 笔",
                         "本笔累计 -0.5000 U", "TEST0USDT 多 5x", "保存快照", "sample-event", "报价时间"):
            self.assertIn(fragment, text)
        self.assertEqual((event, summary), before)

    def test_partial_close_final_pnl_stop_and_funding_are_distinct(self):
        state, summary, event = sample()
        for kind, fragment in (("CLOSE", "本笔最终净盈亏：-2.0000"),
                               ("PARTIAL_CLOSE", "本笔已记净额（不含剩余浮盈）：-2.0000"),
                               ("STOP_ADJUSTED", "止损：90 -> 95（无成交）"),
                               ("FUNDING", "本次资金费净影响：-0.1000")):
            with self.subTest(kind=kind):
                changed = dict(event, type=kind, previousStop=90, stop=95, fundingCost=.1, tradePnlIncludingCosts=-2)
                text = f.format_message(changed, summary, 400)
                self.assertIn(fragment, text)
                self.assertEqual(text.count("余额：399.5000 U"), 1)
                if kind in ("STOP_ADJUSTED", "FUNDING"):
                    self.assertNotIn("模拟成交价", text)

    def test_unknown_valuation_empty_positions_and_injected_mentions(self):
        state, summary, event = sample()
        summary.update(equity=None, floatingPnl=None)
        summary["positions"][0].update(floatingPnl=None, mark=None, quoteTime=None)
        event["reason"] = '<at user_id="all">everyone</at>'
        text = f.format_message(event, summary, 400)
        self.assertIn("权益：未知 U", text)
        self.assertIn("浮盈 未知 U", text)
        self.assertNotIn("<at", text)
        summary["positions"] = []
        self.assertIn("全部持仓：0 笔\n空仓", f.format_message(event, summary, 400))

    def test_large_unicode_snapshots_split_without_losing_positions(self):
        state, summary, event = sample()
        p = summary["positions"][0]
        summary["positions"] = [dict(p, symbol="TEST%dUSDT" % i) for i in range(250)]
        text = f.format_message(event, summary, 400)
        pieces = f.split_message(text, event["id"])
        self.assertGreater(len(pieces), 1)
        reconstructed = "".join(part.split("\n", 1)[1] for part in pieces)
        self.assertEqual(reconstructed, text)
        for i, part in enumerate(pieces, 1):
            self.assertIn("%d/%d" % (i, len(pieces)), part)
            self.assertLess(len(f.make_payload(part, CONFIG["secret"])), 20000)
        with self.assertRaises(f.NotificationError):
            f.make_payload("长" * 10000)

    def test_no_events_means_no_messages_and_old_ledger_is_not_replayed(self):
        state, summary, event = sample()
        state["events"] = [event]
        f.stage_notifications(state, [], summary, 0, NOW)
        self.assertEqual(state["feishuOutbox"]["pending"], [])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            v.save_json(root / "state.json", state)
            client = Mock(spec=f.FeishuClient)
            notifier = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: NOW)
            notifier.step()
            client.send.assert_not_called()

    def test_event_outbox_preserves_accounting_and_retention_is_bounded(self):
        state, summary, event = sample()
        original = copy.deepcopy(state)
        events = [dict(event, id=str(i)) for i in range(300)]
        self.assertTrue(f.stage_notifications(state, events, summary, 0, NOW))
        queue = state["feishuOutbox"]["pending"]
        self.assertLessEqual(len(queue), f.MAX_PENDING)
        self.assertEqual(state["feishuOutbox"]["droppedMessages"], 300 - len(queue))
        for key, value in original.items():
            self.assertEqual(state[key], value)
        f.stage_notifications(state, [], summary, queue[-1]["sequence"], NOW)
        self.assertFalse(state["feishuOutbox"]["pending"])
        self.assertEqual(state["feishuOutbox"]["lastSequence"], 300)

    def test_outbox_byte_and_age_limits_are_reported(self):
        state, summary, event = sample()
        with patch.object(f, "MAX_QUEUE_BYTES", 5000):
            self.assertTrue(f.stage_notifications(state, [dict(event, id=str(i)) for i in range(10)], summary, 0, NOW))
        size = sum(len(json.dumps(m, ensure_ascii=True, separators=(",", ":"))) + 1 for m in state["feishuOutbox"]["pending"])
        self.assertLessEqual(size, 5000)
        f.stage_notifications(state, [], summary, 0, NOW + f.MAX_AGE_MS + 1)
        self.assertEqual(state["feishuOutbox"]["droppedMessages"], 10)
        self.assertEqual(state["feishuOutbox"]["pending"], [])

    def test_delivery_survives_restart_and_acknowledged_message_not_resent(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            original = (root / "state.json").read_bytes()
            client = Mock(spec=f.FeishuClient)
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: NOW)
            sender.step()
            restarted = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: NOW + 2000)
            restarted.step()
            client.send.assert_called_once()
            self.assertEqual(f.delivery_status(root, state)["pendingMessages"], 0)
            self.assertEqual((root / "state.json").read_bytes(), original)
            self.assertEqual(f.read_receipt(root, state["accountId"])["lastEventId"], event["id"])

    def test_retries_respect_deadline_and_do_not_advance_ack_until_success(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()) as log:
            root = Path(directory)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            clock = [NOW]
            client = Mock(spec=f.FeishuClient)
            client.send.side_effect = [f.NotificationError("HTTP_429", 120), None]
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: clock[0])
            sender.step()
            self.assertEqual(f.read_receipt(root, state["accountId"])["ackSequence"], 0)
            self.assertEqual(sender.receipt["nextAttemptAt"], NOW + 120000)
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: clock[0])
            clock[0] = NOW + 119999
            sender.step()
            self.assertEqual(client.send.call_count, 1)
            clock[0] += 1
            sender.step()
            self.assertEqual(client.send.call_count, 2)
            self.assertEqual(sender.receipt["ackSequence"], 1)
            self.assertIsNone(sender.receipt["lastError"])
            self.assertNotIn(URL, log.getvalue())

    def test_expired_notification_is_not_sent_or_retried(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            root = Path(directory)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            client = Mock(spec=f.FeishuClient)
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: NOW + f.MAX_AGE_MS + 1)
            sender.step()
            client.send.assert_not_called()
            self.assertEqual(sender.receipt["ackSequence"], 1)
            self.assertEqual(sender.receipt["expiredMessages"], 1)

    def test_corrupt_delivery_receipt_disables_only_notifications(self):
        state, _, _ = sample()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()) as log:
            root = Path(directory)
            v.save_json(root / f.RECEIPT_FILE, dict(accountId="other", ackSequence=1))
            client = Mock(spec=f.FeishuClient)
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client)
            sender.start()
            self.assertFalse(sender.enabled)
            self.assertIsNone(sender.thread)
            client.send.assert_not_called()
            self.assertIn("DELIVERY_STATE_INVALID", log.getvalue())
            self.assertEqual(f.delivery_status(root, state)["lastError"], "DELIVERY_STATE_INVALID")

    def test_receipt_write_failure_preserves_account_and_can_retry_same_id(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            before = (root / "state.json").read_bytes()
            client = Mock(spec=f.FeishuClient)
            broken_save = Mock(side_effect=OSError("disk full"))
            sender = f.FeishuNotifier(root, state["accountId"], broken_save, client=client, clock=lambda: NOW)
            with self.assertRaises(OSError):
                sender.step()
            self.assertEqual(sender.receipt["ackSequence"], 1)
            self.assertTrue(sender.receipt_dirty)
            # A crash still loses the in-memory acknowledgement; webhooks do not
            # provide an exactly-once API. Same-process retries are tested below.
            f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: NOW).step()
            self.assertEqual(client.send.call_count, 2)
            self.assertEqual(client.send.call_args_list[0], client.send.call_args_list[1])
            self.assertEqual((root / "state.json").read_bytes(), before)

    def test_receipt_failure_retries_disk_write_without_resending_accepted_message(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            before = (root / "state.json").read_bytes()
            client = Mock(spec=f.FeishuClient)
            save = Mock(side_effect=OSError("disk full"))
            sender = f.FeishuNotifier(root, state["accountId"], save, client=client, clock=lambda: NOW)
            for _ in range(3):
                with self.assertRaises(OSError):
                    sender.step()
            client.send.assert_called_once()
            self.assertTrue(sender.receipt_dirty)
            save.side_effect = v.save_json
            sender.step()
            self.assertFalse(sender.receipt_dirty)
            self.assertEqual(f.read_receipt(root, state["accountId"])["ackSequence"], 1)
            client.send.assert_called_once()
            restarted = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: NOW + 2000)
            restarted.step()
            client.send.assert_called_once()
            self.assertEqual((root / "state.json").read_bytes(), before)

    def test_failed_receipt_write_does_not_bypass_server_retry_deadline(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            root = Path(directory)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            clock = [NOW]
            client = Mock(spec=f.FeishuClient)
            client.send.side_effect = [f.NotificationError("HTTP_429", 120), None]
            save = Mock(side_effect=OSError("disk full"))
            sender = f.FeishuNotifier(root, state["accountId"], save, client=client, clock=lambda: clock[0])
            with self.assertRaises(OSError):
                sender.step()
            self.assertEqual(sender.receipt["ackSequence"], 0)
            self.assertEqual(sender.receipt["nextAttemptAt"], NOW + 120000)
            save.side_effect = v.save_json
            sender.step()
            clock[0] += 119999
            sender.step()
            self.assertEqual(client.send.call_count, 1)
            clock[0] += 1
            sender.step()
            self.assertEqual(client.send.call_count, 2)
            self.assertEqual(sender.receipt["ackSequence"], 1)

    def test_restored_account_behind_receipt_disables_notifications_without_dropping_events(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            root = Path(directory)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            v.save_json(root / f.RECEIPT_FILE, dict(accountId=state["accountId"], ackSequence=500,
                                                  attempts=0, nextAttemptAt=0))
            before = copy.deepcopy(state)
            client = Mock(spec=f.FeishuClient)
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: NOW)
            sender.start()
            sender.stage(state, dict(events=[dict(event, id="new")], summary=summary))
            self.assertFalse(sender.enabled)
            self.assertIsNone(sender.thread)
            self.assertEqual(sender.last_log, "DELIVERY_STATE_AHEAD_OF_ACCOUNT")
            client.send.assert_not_called()
            self.assertEqual(f.delivery_status(root, state)["lastError"], "DELIVERY_STATE_AHEAD_OF_ACCOUNT")
            with self.assertRaisesRegex(f.NotificationError, "DELIVERY_STATE_AHEAD_OF_ACCOUNT"):
                f.stage_notifications(state, [event], summary, 500, NOW)
            self.assertEqual(state, before)
            self.assertEqual(v.load_state(root), before)

    def test_invalid_outbox_is_not_reset_or_allowed_to_suppress_notifications(self):
        state, summary, event = sample()
        f.stage_notifications(state, [event], summary, 0, NOW)
        invalid = [None, {}, dict(state["feishuOutbox"], lastSequence=True),
                   dict(state["feishuOutbox"], pending=[{}]),
                   dict(state["feishuOutbox"], pending=state["feishuOutbox"]["pending"] * 2)]
        for outbox in invalid:
            with self.subTest(outbox=outbox), tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
                root = Path(directory)
                damaged = dict(state, feishuOutbox=outbox)
                v.save_json(root / "state.json", damaged)
                before = (root / "state.json").read_bytes()
                sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=Mock(spec=f.FeishuClient))
                self.assertFalse(sender.enabled)
                self.assertEqual(sender.last_log, "OUTBOX_STATE_INVALID")
                self.assertEqual(f.delivery_status(root, damaged)["lastError"], "OUTBOX_STATE_INVALID")
                self.assertEqual((root / "state.json").read_bytes(), before)

    def test_notification_status_rechecks_account_after_concurrent_scan_commit(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stale = copy.deepcopy(state)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            v.save_json(root / f.RECEIPT_FILE, dict(accountId=state["accountId"], ackSequence=1,
                                                  attempts=0, nextAttemptAt=0, lastError=None))
            status = f.delivery_status(root, stale)
            self.assertEqual(status["pendingMessages"], 0)
            self.assertIsNone(status["lastError"])

    def test_notification_startup_read_failure_is_isolated(self):
        state, _, _ = sample()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            sender = f.FeishuNotifier(Path(directory), state["accountId"], v.save_json, client=Mock(spec=f.FeishuClient))
            self.assertFalse(sender.enabled)
            self.assertEqual(sender.last_log, "DELIVERY_STATE_UNREADABLE")

    def test_outbox_corruption_during_run_stops_only_sender_without_sending(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            root = Path(directory)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            client = Mock(spec=f.FeishuClient)
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: NOW)
            state["feishuOutbox"]["pending"] *= 2
            v.save_json(root / "state.json", state)
            before = (root / "state.json").read_bytes()
            sender.run()
            self.assertFalse(sender.enabled)
            self.assertTrue(sender.stop.is_set())
            self.assertEqual(sender.last_log, "OUTBOX_STATE_INVALID")
            client.send.assert_not_called()
            self.assertEqual((root / "state.json").read_bytes(), before)

    def test_terminal_status_shows_notification_health_without_changing_account(self):
        _, summary, _ = sample()
        health = dict(enabledAtLastScan=True, pendingMessages=2, lastSentAt=NOW,
                      lastError="HTTP_429", localErrorAtLastScan="DELIVERY_RECEIPT_WRITE_FAILED")
        status = dict(summary, savedRunStatus="RUNNING", workerActive=True, feishu=health)
        before = copy.deepcopy(status)
        text = f.view.format_status(status, 400, width=120)
        for fragment in ("飞书通知", "启用", "飞书待发送消息", "最近成功发送", "HTTP_429", "DELIVERY_RECEIPT_WRITE_FAILED"):
            self.assertIn(fragment, text)
        self.assertEqual(status, before)

    def test_slow_sender_does_not_block_staging_or_account_commits(self):
        state, summary, event = sample()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            f.stage_notifications(state, [event], summary, 0, NOW)
            v.save_json(root / "state.json", state)
            entered, release = threading.Event(), threading.Event()
            client = Mock(spec=f.FeishuClient)
            def slow_send(text):
                entered.set()
                self.assertTrue(release.wait(5))
            client.send.side_effect = slow_send
            sender = f.FeishuNotifier(root, state["accountId"], v.save_json, client=client, clock=lambda: NOW)
            sender.start()
            try:
                self.assertTrue(entered.wait(2))
                sender.stage(state, dict(events=[dict(event, id="second")], summary=summary))
                v.commit_state(root, state)
                self.assertEqual(len(v.load_state(root)["feishuOutbox"]["pending"]), 2)
                self.assertFalse(release.is_set())
            finally:
                release.set()
                sender.close()
            self.assertFalse(sender.thread.is_alive())


class FeishuIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict("os.environ", {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_real_scan_stages_notifications_only_after_committed_event(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            state = account()
            v.save_json(root / "state.json", state)
            scan = v.scan
            def fixed_clock(state, collector, stopped):
                return scan(state, collector, clock=lambda: NOW, stopped=stopped)
            client = Mock(spec=f.FeishuClient)
            with patch.object(f, "load_config", return_value=CONFIG), patch.object(f, "FeishuClient", return_value=client), patch.object(v, "scan", side_effect=fixed_clock):
                v.run_account(root, once=True, collector_factory=FakeCollector, output_format="json")
            saved = v.load_state(root)
            self.assertEqual(list(saved["positions"]), ["TEST0USDT"])
            self.assertEqual(len(saved["events"]), 1)
            self.assertEqual(saved["feishuOutbox"]["pending"][0]["eventId"], saved["events"][0]["id"])
            card = saved["feishuOutbox"]["pending"][0]["card"]
            self.assertIn("持仓信息 · 1 笔", json.dumps(card, ensure_ascii=False))
            self.assertNotIn(URL, (root / "state.json").read_text())
            self.assertNotIn("test-secret", (root / "state.json").read_text())

    def test_failed_commit_never_sends_or_leaves_uncommitted_notification(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            state = account()
            v.save_json(root / "state.json", state)
            scan, save = v.scan, v.save_json
            def fixed_clock(state, collector, stopped):
                return scan(state, collector, clock=lambda: NOW, stopped=stopped)
            def fail_new_event(path, state):
                if path.name == "state.json" and state.get("events"):
                    raise OSError("before replace")
                save(path, state)
            client = Mock(spec=f.FeishuClient)
            with patch.object(f, "load_config", return_value=CONFIG), patch.object(f, "FeishuClient", return_value=client), patch.object(v, "scan", side_effect=fixed_clock), patch.object(v, "save_json", side_effect=fail_new_event):
                with self.assertRaises(OSError):
                    v.run_account(root, once=True, collector_factory=FakeCollector)
            client.send.assert_not_called()
            saved = v.load_state(root)
            self.assertEqual(saved["balance"], 400)
            self.assertFalse(saved["events"])
            self.assertNotIn("feishuOutbox", saved)

    def test_invalid_config_does_not_stop_trading_or_expose_private_path(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as log:
            root = Path(directory)
            v.save_json(root / "state.json", account())
            scan = v.scan
            def fixed_clock(state, collector, stopped):
                return scan(state, collector, clock=lambda: NOW, stopped=stopped)
            with patch.object(v, "scan", side_effect=fixed_clock):
                v.run_account(root, once=True, collector_factory=FakeCollector, feishu_config=root / "private-secret-name.json")
            saved = v.load_state(root)
            self.assertEqual(len(saved["positions"]), 1)
            self.assertFalse(saved["runtime"]["feishuEnabled"])
            self.assertEqual(saved["runtime"]["feishuLocalError"], "CONFIG_UNREADABLE_OR_INVALID")
            self.assertNotIn("private-secret-name", log.getvalue())

    def test_invalid_outbox_does_not_stop_scan_or_reset_the_account(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            root = Path(directory)
            state = account()
            state["feishuOutbox"] = {"pending": "damaged"}
            v.save_json(root / "state.json", state)
            scan = v.scan
            def fixed_clock(state, collector, stopped):
                return scan(state, collector, clock=lambda: NOW, stopped=stopped)
            client = Mock(spec=f.FeishuClient)
            with patch.object(f, "load_config", return_value=CONFIG), patch.object(f, "FeishuClient", return_value=client), patch.object(v, "scan", side_effect=fixed_clock):
                v.run_account(root, once=True, collector_factory=FakeCollector)
            saved = v.load_state(root)
            self.assertEqual(saved["accountId"], state["accountId"])
            self.assertEqual(len(saved["positions"]), 1)
            self.assertEqual(saved["feishuOutbox"], {"pending": "damaged"})
            self.assertFalse(saved["runtime"]["feishuEnabled"])
            self.assertEqual(saved["runtime"]["feishuLocalError"], "OUTBOX_STATE_INVALID")
            client.send.assert_not_called()

    def test_notify_test_sends_saved_state_without_trading_or_modification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "account"
            v.init_account(root, NOW)
            before = (root / "state.json").read_bytes()
            client = Mock(spec=f.FeishuClient)
            with patch.object(f, "load_config", return_value=CONFIG), patch.object(f, "FeishuClient", return_value=client), redirect_stdout(io.StringIO()):
                self.assertEqual(v.main(["notify-test", "--data-dir", str(root)]), 0)
            client.send.assert_called_once()
            card = client.send.call_args[0][0]
            self.assertEqual(card["schema"], "2.0")
            text = json.dumps(card, ensure_ascii=False)
            self.assertIn("测试消息（未执行交易）", text)
            self.assertIn("余额 **400.0000 U**", text)
            self.assertIn("持仓信息 · 0 笔", text)
            self.assertEqual((root / "state.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
