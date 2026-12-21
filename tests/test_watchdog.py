"""Offline test suite for bittensor-miner-watchdog (stdlib unittest; also pytest-discoverable)."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import watchdog as wd  # noqa: E402

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
OK = {"ts_utc": "2026-01-01T12:01:00+00:00", "task_id": "a", "submission_status": "submitted_valid",
      "local_check_problem": None, "submission_sha256": "x"}


def cfg(**over):
    base = {"balance": {"enabled": True, "url": "https://example.invalid/balance"},
            "records": {"problem_fields": ["local_check_problem"], "returned_marker_field": "submission_sha256"},
            "limits": {"hard_spend_cap": 0.5, "balance_floor": 1.5, "max_single_poll_drop": 0.2,
                       "max_service_restarts": 0, "max_consecutive_errors": 3}}
    c = wd.deep_merge(wd.DEFAULTS, base)
    return wd.deep_merge(c, over)


def ev(c, subs=(), mets=(), bal=2.1, prev=2.1, start=2.17, rd=0, fails=0, since=None, now=T0):
    return wd.evaluate(c, list(subs), list(mets), bal, prev, start, rd, fails, since, now)[0]


class TestEvaluate(unittest.TestCase):
    def test_normal_no_stop(self):
        self.assertIsNone(ev(cfg(), [OK]))

    def test_hard_spend_cap(self):
        self.assertIn("hard_spend_cap_reached", ev(cfg(), [OK], bal=1.66, prev=1.70))

    def test_spend_cap_not_reached(self):
        self.assertIsNone(ev(cfg(), [OK], bal=1.70, prev=1.72))

    def test_balance_floor(self):
        self.assertIn("balance_floor_reached", ev(cfg(), [OK], bal=1.5, prev=1.52, start=1.8))

    def test_single_poll_drop(self):
        self.assertIn("unexpected_single_poll_drop", ev(cfg(), [OK], bal=1.9, prev=2.11))

    def test_restart_loop(self):
        self.assertIn("service_restarts=1", ev(cfg(), [OK], rd=1))

    def test_restart_within_limit(self):
        self.assertIsNone(ev(cfg(limits={"max_service_restarts": 2}), [OK], rd=2))

    def test_corrupt_problem_field(self):
        self.assertIn("corrupt_or_unvalidated_output", ev(cfg(), [dict(OK, local_check_problem="bad patch")]))

    def test_corrupt_status_returned(self):
        r = dict(OK, submission_status="aborted_corrupt_patch", submission_sha256="y")
        self.assertIn("corrupt_status", ev(cfg(), [r]))

    def test_corrupt_status_not_returned_is_ok(self):
        r = dict(OK, submission_status="aborted_corrupt_patch", submission_sha256=None)
        self.assertIsNone(ev(cfg(), [r]))

    def test_required_true_field(self):
        c = cfg(records={"required_true_fields": ["validation_passed"]})
        self.assertIn("validation_passed=false", ev(c, [dict(OK, validation_passed=False)]))

    def test_required_present_field(self):
        c = cfg(records={"required_present_fields": ["patch_sha256"]})
        self.assertIn("missing_patch_sha256", ev(c, [OK]))

    def test_parse_error_line_is_corrupt(self):
        self.assertIn("log_parse_error", ev(cfg(), [{"_parse_error": True}]))

    def test_consecutive_errors_trip(self):
        subs = [dict(OK, task_id=str(i), submission_status="failed", submission_sha256=None) for i in range(3)]
        self.assertIn("consecutive_errors=3", ev(cfg(), subs))

    def test_consecutive_errors_reset_by_success(self):
        subs = [dict(OK, task_id="1", submission_status="failed", submission_sha256=None),
                dict(OK, task_id="2", submission_status="failed", submission_sha256=None),
                dict(OK, task_id="3"),
                dict(OK, task_id="4", submission_status="failed", submission_sha256=None)]
        self.assertIsNone(ev(cfg(), subs))

    def test_errors_from_metrics_when_no_submissions(self):
        mets = [{"ts_utc": OK["ts_utc"], "task_id": str(i), "status": "error"} for i in range(3)]
        self.assertIn("consecutive_errors=3", ev(cfg(), [], mets))

    def test_max_tasks(self):
        c = cfg(limits={"max_tasks": 8})
        self.assertIn("task_count_reached", ev(c, [dict(OK, task_id=str(i)) for i in range(8)]))
        self.assertIsNone(ev(c, [dict(OK, task_id=str(i)) for i in range(7)]))

    def test_cutoff(self):
        c = cfg(limits={"cutoff_utc": "2026-01-01T13:00:00Z"})
        self.assertIsNone(ev(c, [OK], now=datetime(2026, 1, 1, 12, 59, tzinfo=timezone.utc)))
        self.assertEqual(ev(c, [OK], now=datetime(2026, 1, 1, 13, 0, tzinfo=timezone.utc)), "cutoff_time_reached")

    def test_records_before_window_ignored(self):
        old = dict(OK, ts_utc="2026-01-01T10:00:00+00:00", local_check_problem="bad")
        self.assertIsNone(ev(cfg(), [old, OK], since=datetime(2026, 1, 1, 11, 0, tzinfo=timezone.utc)))

    def test_balance_unreadable(self):
        self.assertIn("balance_unreadable_5_times", ev(cfg(), [OK], bal=None, prev=None, fails=5))

    def test_balance_disabled_ignores_failures(self):
        c = cfg(balance={"enabled": False})
        self.assertIsNone(ev(c, [OK], bal=None, prev=None, fails=9))


class TestConfig(unittest.TestCase):
    def test_example_config_valid(self):
        c = wd.load_config(str(ROOT / "config.example.json"))
        self.assertEqual(wd.validate_config(c), [])

    def test_invalid_config_reported(self):
        c = wd.deep_merge(wd.DEFAULTS, {"service_name": "", "limits": {"hard_spend_cap": -1}, "poll_interval_s": 0})
        errs = wd.validate_config(c)
        self.assertGreaterEqual(len(errs), 3)

    def test_balance_enabled_without_limit(self):
        c = wd.deep_merge(wd.DEFAULTS, {"balance": {"enabled": True, "url": "https://x.invalid"}})
        self.assertTrue(any("no balance-based limit" in e for e in wd.validate_config(c)))

    def test_json_path(self):
        data = {"balance_infos": [{"currency": "USD", "total_balance": "2.17"}]}
        self.assertEqual(wd.json_path_get(data, "balance_infos.0.total_balance"), "2.17")

    def test_read_jsonl_marks_bad_lines(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.jsonl"
            p.write_text(json.dumps(OK) + "\n{not json\n\n")
            recs = wd.read_jsonl(str(p))
            self.assertEqual(len(recs), 2)
            self.assertTrue(recs[1]["_parse_error"])
        self.assertEqual(wd.read_jsonl(str(Path(d) / "missing.jsonl")), [])


class FakeProc:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.returncode = returncode


class FakeRunner:
    def __init__(self, active="active", nrestarts=0):
        self.calls = []
        self.active = active
        self.nrestarts = nrestarts

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if cmd[:2] == ["systemctl", "show"]:
            return FakeProc(f"NRestarts={self.nrestarts}\n")
        if cmd[:2] == ["systemctl", "is-active"]:
            return FakeProc(self.active + "\n")
        return FakeProc("", 0)

    def stopped(self):
        return any(c[:2] == ["systemctl", "stop"] for c in self.calls)


class TestWatchdogIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.subs = self.d / "submissions.jsonl"
        self.state = self.d / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, balances, runner=None, **over):
        c = cfg(service_name="my-miner", state_file=str(self.state), log_file=str(self.d / "w.log"),
                records={"submissions_log": str(self.subs), "since_utc": "2026-01-01T00:00:00Z"})
        c = wd.deep_merge(c, over)
        seq = list(balances)

        def reader():
            v = seq.pop(0) if len(seq) > 1 else seq[0]
            if isinstance(v, Exception):
                raise v
            return v
        notes = []
        runner = runner or FakeRunner()
        w = wd.Watchdog(c, runner=runner, balance_reader=reader, notifier=lambda p: notes.append(p) or True,
                        clock=lambda: T0)
        w.balance_reader_seq = seq
        return w, runner, notes

    def write_subs(self, *recs):
        self.subs.write_text("".join(json.dumps(r) + "\n" for r in recs))

    def test_healthy_cycle_continues(self):
        self.write_subs(OK)
        w, runner, notes = self.make([2.17, 2.15])
        self.assertEqual(w.step()[0], "continue")
        self.assertFalse(runner.stopped())
        st = json.loads(self.state.read_text())
        self.assertIsNone(st["stop_reason"])
        self.assertEqual(st["start_balance"], 2.17)

    def test_spend_cap_stops_and_alerts(self):
        self.write_subs(OK)
        w, runner, notes = self.make([2.17])
        w.step()
        w.balance_reader = lambda: 1.60
        w.last_balance_poll = -1e9
        action, reason = w.step()
        self.assertEqual(action, "stopped")
        self.assertIn("hard_spend_cap_reached", reason)
        self.assertTrue(runner.stopped())
        self.assertEqual(notes[-1]["event"], "hard_stop")
        self.assertIn(["systemctl", "stop", "my-miner"], runner.calls)

    def test_balance_floor_stops(self):
        self.write_subs(OK)
        w, runner, _ = self.make([1.9], limits={"hard_spend_cap": None, "start_balance": 1.9})
        w.step()
        w.balance_reader = lambda: 1.45
        w.last_balance_poll = -1e9
        self.assertEqual(w.step()[0], "stopped")
        self.assertTrue(runner.stopped())

    def test_corrupt_output_stops(self):
        self.write_subs(dict(OK, local_check_problem="corrupt"))
        w, runner, notes = self.make([2.17])
        action, reason = w.step()
        self.assertEqual(action, "stopped")
        self.assertIn("corrupt", reason)

    def test_restart_loop_stops(self):
        self.write_subs(OK)
        runner = FakeRunner(nrestarts=3)
        w, runner, _ = self.make([2.17], runner=runner)
        w.step()  # baseline = 3
        runner.nrestarts = 4
        self.assertEqual(w.step()[0], "stopped")

    def test_dry_run_never_stops(self):
        self.write_subs(dict(OK, local_check_problem="corrupt"))
        w, runner, _ = self.make([2.17], dry_run=True)
        self.assertEqual(w.step()[0], "stopped")
        self.assertFalse(runner.stopped())

    def test_custom_stop_command_placeholder(self):
        self.write_subs(dict(OK, local_check_problem="corrupt"))
        w, runner, _ = self.make([2.17], stop_command=["pkill", "-f", "{service_name}"])
        w.step()
        self.assertIn(["pkill", "-f", "my-miner"], runner.calls)

    def test_service_inactive_exits_without_stop(self):
        self.write_subs(OK)
        w, runner, notes = self.make([2.17], runner=FakeRunner(active="inactive"))
        self.assertEqual(w.step()[0], "exit")
        self.assertFalse(runner.stopped())
        self.assertEqual(notes[-1]["event"], "service_inactive")

    def test_balance_read_failures_trip(self):
        self.write_subs(OK)
        w, runner, _ = self.make([RuntimeError("boom")], balance={"max_consecutive_read_failures": 2})
        w.last_balance_poll = -1e9
        self.assertEqual(w.step()[0], "continue")
        w.last_balance_poll = -1e9
        action, reason = w.step()
        self.assertEqual(action, "stopped")
        self.assertIn("balance_unreadable", reason)

    def test_api_key_never_in_logs_or_state(self):
        self.write_subs(OK)
        os.environ["MINER_API_KEY"] = "SECRET-KEY-VALUE"
        try:
            w, _, _ = self.make([RuntimeError("denied")])
            w.step()
            self.assertNotIn("SECRET-KEY-VALUE", (self.d / "w.log").read_text())
            self.assertNotIn("SECRET-KEY-VALUE", self.state.read_text())
        finally:
            os.environ.pop("MINER_API_KEY", None)


class _Handler(BaseHTTPRequestHandler):
    received = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"balance_infos": [{"currency": "USD", "total_balance": "3.50"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        _Handler.received.append(json.loads(self.rfile.read(n)))
        self.send_response(204)
        self.end_headers()


class TestHttpBalanceAndWebhook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.srv.server_address[1]
        cls.t = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_http_balance_reader(self):
        c = cfg(balance={"url": f"http://127.0.0.1:{self.port}/balance"})
        w = wd.Watchdog(c, runner=FakeRunner())
        self.assertEqual(w._read_balance_http(), 3.50)

    def test_webhook_generic_and_slack(self):
        url = f"http://127.0.0.1:{self.port}/hook"
        os.environ["WATCHDOG_WEBHOOK_URL"] = url
        try:
            _Handler.received.clear()
            w = wd.Watchdog(cfg(), runner=FakeRunner())
            self.assertTrue(w.notify("hard_stop", "test", {}))
            w2 = wd.Watchdog(cfg(webhook={"format": "slack"}), runner=FakeRunner())
            self.assertTrue(w2.notify("hard_stop", "test", {}))
            self.assertEqual(_Handler.received[0]["event"], "hard_stop")
            self.assertIn("text", _Handler.received[1])
        finally:
            os.environ.pop("WATCHDOG_WEBHOOK_URL", None)

    def test_webhook_unset_is_noop(self):
        os.environ.pop("WATCHDOG_WEBHOOK_URL", None)
        w = wd.Watchdog(cfg(), runner=FakeRunner())
        self.assertFalse(w.notify("hard_stop", "x", {}))


class TestCli(unittest.TestCase):
    def test_self_test_passes(self):
        self.assertEqual(wd.self_test(), 0)

    def test_cli_check_and_self_test(self):
        p = subprocess.run([sys.executable, str(ROOT / "watchdog.py"), "--self-test"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = subprocess.run([sys.executable, str(ROOT / "watchdog.py"), "--config",
                            str(ROOT / "config.example.json"), "--check"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("config OK", p.stdout)

    def test_cli_once_dry_run_with_corrupt_record(self):
        with tempfile.TemporaryDirectory() as d:
            subs = Path(d) / "s.jsonl"
            subs.write_text(json.dumps(dict(OK, local_check_problem="corrupt")) + "\n")
            c = wd.deep_merge(wd.DEFAULTS, {"service_name": "my-miner", "state_file": str(Path(d) / "st.json"),
                                            "records": {"submissions_log": str(subs),
                                                        "since_utc": "2026-01-01T00:00:00Z",
                                                        "problem_fields": ["local_check_problem"]}})
            cp = Path(d) / "c.json"
            cp.write_text(json.dumps(c))
            p = subprocess.run([sys.executable, str(ROOT / "watchdog.py"), "--config", str(cp), "--once",
                                "--dry-run"], capture_output=True, text=True)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("corrupt_or_unvalidated_output", p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
