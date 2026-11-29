"""Offline storage/restart regression tests using isolated temporary accounts."""

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import strategy_v82 as v
from test_strategy_v82 import NOW, FakeCollector, account, fixture


def event(index):
    return dict(id=str(index), type="STOP_ADJUSTED", time=NOW + index, symbol="TEST0USDT")


class RuntimeStorageTests(unittest.TestCase):
    def test_archive_retention_preserves_accounting_and_events_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state, _, _ = fixture()
            original = copy.deepcopy(state)
            state["events"] = [event(i) for i in range(900)]
            v.save_json(root / "state.json", state)
            v.commit_state(root, state)
            saved = v.load_state(root)
            self.assertLess(len(saved["events"]), 400)
            self.assertEqual(len(saved["eventArchives"]), 3)
            events, dropped = v.read_events(root)
            self.assertEqual([e["id"] for e in events], [str(i) for i in range(900)])
            self.assertEqual(dropped, 0)
            for key in ("balance", "positions", "daily", "markets", "lossStreak", "cooldownUntil"):
                self.assertEqual(saved[key], original[key])

    def test_long_run_history_is_bounded_and_not_counted_twice(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(v, "EVENT_BATCH", 3), patch.object(v, "EVENT_ARCHIVES", 2):
            root = Path(directory)
            state = v.new_state(NOW)
            for i in range(1000):
                state["events"].append(event(i))
                v.commit_state(root, state)
                state = v.load_state(root)
                self.assertLess(len(state["events"]), 6)
                self.assertLessEqual(len(list((root / "event-history").glob("*.json"))), 2)
            events, dropped = v.read_events(root)
            self.assertEqual(len(events) + dropped, 1000)
            self.assertEqual([e["id"] for e in events], [str(i) for i in range(dropped, 1000)])
            self.assertEqual(state["balance"], 400)
            v.commit_state(root, state)
            self.assertEqual(v.read_events(root), (events, dropped))

    def test_archive_commit_failure_never_exposes_uncommitted_events(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = v.new_state(NOW)
            v.save_json(root / "state.json", old)
            attempted = copy.deepcopy(old)
            attempted["events"] = [event(i) for i in range(401)]
            attempted["balance"] = 399
            real_save = v.save_json
            def fail_state(path, value):
                if path.name == "state.json":
                    raise OSError("disk full before replace")
                real_save(path, value)
            with patch.object(v, "save_json", side_effect=fail_state):
                with self.assertRaises(OSError):
                    v.commit_state(root, attempted)
            self.assertEqual(v.read_events(root), ([], 0))
            self.assertEqual(v.load_state(root)["balance"], 400)
            self.assertTrue(list((root / "event-history").glob("*.json")))
            v.commit_state(root, old)
            self.assertFalse(list((root / "event-history").glob("*.json")))

    def test_oversized_archive_does_not_publish_account_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = v.new_state(NOW)
            v.save_json(root / "state.json", old)
            changed = copy.deepcopy(old)
            changed["events"] = [dict(event(i), data="x" * 6000) for i in range(400)]
            with self.assertRaisesRegex(ValueError, "size limit"):
                v.commit_state(root, changed)
            self.assertEqual(v.load_state(root), old)

    def test_scan_log_rotation_has_strict_size_and_count_bounds(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(v, "SCAN_LOG_BYTES", 250), patch.object(v, "SCAN_LOG_BACKUPS", 3):
            root = Path(directory)
            for i in range(100):
                v.append_scan(root, {"i": i, "payload": "x" * 50})
            files = list(root.glob("scans.jsonl*"))
            self.assertEqual(len(files), 4)
            for path in files:
                self.assertLessEqual(path.stat().st_size, 250)
                for line in path.read_text().splitlines():
                    json.loads(line)
            current = (root / "scans.jsonl").read_bytes()
            self.assertEqual(json.loads(current.splitlines()[-1])["i"], 99)
            with self.assertRaises(ValueError):
                v.append_scan(root, {"huge": "x" * 300})
            self.assertEqual((root / "scans.jsonl").read_bytes(), current)

    def test_post_replace_failure_does_not_roll_back_committed_balance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "account"
            v.init_account(root, NOW)
            real_save, failed = v.save_json, [False]
            def commit_then_fail(path, value):
                real_save(path, value)
                if path.name == "state.json" and value["balance"] == 399 and not failed[0]:
                    failed[0] = True
                    raise OSError("directory fsync failed after replace")
            def offline(state, collector, **kwargs):
                state["balance"] = 399
                state["events"].append(event(1))
                return dict(events=[event(1)], summary=dict(errors=[]), evidence=[])
            with patch.object(v, "scan", side_effect=offline), patch.object(v, "save_json", side_effect=commit_then_fail), redirect_stdout(io.StringIO()) as output:
                with self.assertRaisesRegex(OSError, "fsync"):
                    v.run_account(root, once=True, collector_factory=FakeCollector)
                self.assertEqual(output.getvalue(), "")
            saved = v.load_state(root)
            self.assertEqual(saved["balance"], 399)
            self.assertEqual(saved["events"], [event(1)])
            self.assertEqual(saved["runStatus"], "PAUSED")

    def test_log_failure_keeps_committed_trade_and_existing_positions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initial, _, _ = fixture()
            v.save_json(root / "state.json", initial)
            def offline(state, collector, **kwargs):
                state["balance"] = 398
                state["events"].append(event(1))
                return dict(events=[event(1)], summary=dict(errors=[]), evidence=[])
            with patch.object(v, "scan", side_effect=offline), patch.object(v, "append_scan", side_effect=OSError("disk")), redirect_stdout(io.StringIO()):
                with self.assertRaises(OSError):
                    v.run_account(root, once=True, collector_factory=FakeCollector, output_format="json")
            saved = v.load_state(root)
            self.assertEqual(saved["positions"], initial["positions"])
            self.assertEqual(saved["balance"], 398)
            self.assertEqual(saved["events"], [event(1)])

    def test_low_disk_refuses_to_scan_or_reset_account(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "account"
            v.init_account(root, NOW)
            before = (root / "state.json").read_bytes()
            usage = v.shutil.disk_usage(root)._replace(free=100)
            with patch.object(v.shutil, "disk_usage", return_value=usage), patch.object(v, "scan") as scan:
                with self.assertRaises(v.StorageFull):
                    v.run_account(root, once=True, collector_factory=FakeCollector)
                scan.assert_not_called()
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(v.main(["run", "--once", "--data-dir", str(root)]), 78)
            self.assertEqual((root / "state.json").read_bytes(), before)

    def test_archive_missing_wrong_account_and_path_escape_fail_loudly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = v.new_state(NOW)
            state["events"] = [event(i) for i in range(400)]
            v.commit_state(root, state)
            name = state["eventArchives"][0]["name"]
            v.save_json(v.archive_path(root, name), dict(accountId="other", events=[event(i) for i in range(200)]))
            with self.assertRaises(ValueError):
                v.read_events(root)
            v.archive_path(root, name).unlink()
            with self.assertRaises(FileNotFoundError):
                v.read_events(root)
            with self.assertRaises(ValueError):
                v.archive_path(root, "../../state.json")

    def test_events_command_reads_archives_and_reports_expired_history(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(v, "EVENT_BATCH", 2), patch.object(v, "EVENT_ARCHIVES", 2):
            root = Path(directory)
            state = v.new_state(NOW)
            state["events"] = [event(i) for i in range(12)]
            v.commit_state(root, state)
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as error:
                self.assertEqual(v.main(["events", "--data-dir", str(root), "--format", "json"]), 0)
            self.assertEqual([json.loads(row)["id"] for row in output.getvalue().splitlines()], [str(i) for i in range(6, 12)])
            self.assertIn("6 older events expired", error.getvalue())

    def test_manifest_validation_and_interrupted_temp_cleanup(self):
        state = v.new_state(NOW)
        for manifest in (None, [dict(name="../../state.json", count=1)], [dict(name="bad", count=0)]):
            with self.subTest(manifest=manifest):
                state["eventArchives"] = manifest
                with self.assertRaises(ValueError):
                    v.validate_state(state)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "account"
            v.init_account(root, NOW)
            partial = root / ".v82-state.json-interrupted.tmp"
            control = root / ".v82-pause-request.json-active.tmp"
            partial.touch()
            control.touch()
            with patch.object(v, "scan", return_value=dict(events=[], summary=dict(errors=[]), evidence=[])):
                v.run_account(root, once=True, collector_factory=FakeCollector)
            self.assertFalse(partial.exists())
            self.assertTrue(control.exists())

    def test_restarted_worker_obeys_saved_api_cooldown_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "account"
            state = v.init_account(root, NOW)
            until = v.now_ms() + 600000
            state["runtime"] = dict(api=dict(cooldownUntil=until, reason="HTTP_418", failures=1))
            v.save_json(root / "state.json", state)
            with patch("strategy_v82.urlopen", side_effect=AssertionError("No HTTP allowed during cooldown")) as send, redirect_stderr(io.StringIO()):
                v.run_account(root, once=True)
                send.assert_not_called()
            saved = v.load_state(root)
            self.assertEqual(saved["balance"], 400)
            self.assertEqual(saved["runtime"]["api"]["cooldownUntil"], until)
            self.assertIsNone(saved["lastScanAt"])
            self.assertEqual(saved["runStatus"], "PAUSED")

    def test_full_scan_commits_and_compacts_without_losing_its_new_events(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = account()
            state["events"] = [event(i) for i in range(399)]
            v.save_json(root / "state.json", state)
            original_scan = v.scan
            def deterministic_scan(state, collector, stopped):
                return original_scan(state, collector, clock=lambda: NOW, stopped=stopped)
            with patch.object(v, "scan", side_effect=deterministic_scan), redirect_stdout(io.StringIO()) as output:
                v.run_account(root, once=True, collector_factory=FakeCollector, output_format="json")
            saved = v.load_state(root)
            self.assertEqual(len(saved["events"]), 200)
            self.assertEqual(len(v.read_events(root)[0]), 400)
            self.assertEqual(list(saved["positions"]), ["TEST0USDT"])
            printed = json.loads(output.getvalue())
            self.assertEqual(printed["event"]["type"], "OPEN")
            self.assertEqual(printed["event"]["id"], saved["events"][-1]["id"])
            self.assertEqual(saved["positions"]["TEST0USDT"]["tradeNet"], -printed["event"]["fee"])


if __name__ == "__main__":
    unittest.main()
