#!/usr/bin/env python3
"""bittensor-miner-watchdog - generic cost & health circuit breaker for Bittensor miners.

Protects a miner process (typically a systemd service) against:
  * API billing runaway        -> hard spend cap (spend since watchdog start)
  * provider balance drain     -> balance floor kill-switch
  * sudden balance drops       -> unexpected single-poll drop trigger
  * crash loops                -> systemd NRestarts limit
  * repeated failures          -> consecutive-error circuit breaker
  * bad outputs                -> corrupt / unvalidated submission breaker
  * optional task-count / wall-clock cut-offs

When a trigger fires the watchdog stops the miner (``systemctl stop`` by default,
or a custom command), writes a state file, and optionally posts a webhook alert.

Python 3.9+ standard library only. Secrets never live in the config file: API keys
and webhook URLs are read from environment variables (or a key file path).
``evaluate()`` is a pure function, fully unit-testable offline.

Usage:
  watchdog.py --config config.json            # run the loop
  watchdog.py --config config.json --once     # single evaluation (exit 2 if tripped)
  watchdog.py --config config.json --check    # validate config and exit
  watchdog.py --self-test                     # built-in offline checks
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

__version__ = "1.0.0"

DEFAULTS: Dict[str, Any] = {
    "service_name": "miner",
    "poll_interval_s": 15,
    "log_file": None,
    "state_file": None,
    "dry_run": False,
    "stop_command": None,  # default: ["systemctl", "stop", service_name]
    "webhook": {"url_env": "WATCHDOG_WEBHOOK_URL", "timeout_s": 10, "format": "generic"},
    "balance": {
        "enabled": False,
        "url": None,
        "api_key_env": "MINER_API_KEY",
        "api_key_file": None,
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "json_path": "balance_infos.0.total_balance",
        "poll_interval_s": 60,
        "timeout_s": 15,
        "max_consecutive_read_failures": 5,
    },
    "limits": {
        "start_balance": None,
        "hard_spend_cap": None,
        "balance_floor": None,
        "max_single_poll_drop": None,
        "max_service_restarts": None,
        "max_consecutive_errors": None,
        "max_tasks": None,
        "cutoff_utc": None,
        "stop_if_service_inactive": True,
        "stop_on_corrupt_output": True,
    },
    "records": {
        "submissions_log": None,
        "metrics_log": None,
        "since_utc": None,
        "timestamp_field": "ts_utc",
        "task_id_field": "task_id",
        "status_field": "submission_status",
        "valid_statuses": ["submitted_valid", "submitted", "ok", "success"],
        "error_statuses": ["failed", "error", "timeout", "timeout_no_submission"],
        "corrupt_statuses": ["corrupt", "aborted_corrupt_patch", "invalid_output"],
        "returned_marker_field": None,
        "problem_fields": [],
        "required_true_fields": [],
        "required_present_fields": [],
        "parse_error_is_corrupt": True,
    },
}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = json.loads(json.dumps(base))
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    return deep_merge(DEFAULTS, raw)


def validate_config(cfg: Dict[str, Any]) -> List[str]:
    errs: List[str] = []
    if not cfg.get("service_name"):
        errs.append("service_name is required")
    lim = cfg["limits"]
    for key in ("hard_spend_cap", "balance_floor", "max_single_poll_drop", "max_service_restarts",
                "max_consecutive_errors", "max_tasks", "start_balance"):
        v = lim.get(key)
        if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0):
            errs.append(f"limits.{key} must be a non-negative number or null")
    if lim.get("cutoff_utc") and parse_ts(lim["cutoff_utc"]) is None:
        errs.append("limits.cutoff_utc must be ISO-8601")
    bal = cfg["balance"]
    if bal.get("enabled"):
        if not bal.get("url"):
            errs.append("balance.url is required when balance.enabled is true")
        if not any(lim.get(k) is not None for k in ("hard_spend_cap", "balance_floor", "max_single_poll_drop")):
            errs.append("balance.enabled but no balance-based limit configured")
    if cfg.get("stop_command") is not None and not isinstance(cfg["stop_command"], list):
        errs.append("stop_command must be a list of strings or null")
    if not isinstance(cfg.get("poll_interval_s"), (int, float)) or cfg["poll_interval_s"] <= 0:
        errs.append("poll_interval_s must be > 0")
    return errs


def read_jsonl(path: Optional[str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not path:
        return out
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    out.append(obj if isinstance(obj, dict) else {"_parse_error": True})
                except Exception:
                    out.append({"_parse_error": True})
    except FileNotFoundError:
        pass
    return out


def json_path_get(data: Any, path: str) -> Any:
    cur = data
    for part in path.split("."):
        if isinstance(cur, list):
            cur = cur[int(part)]
        elif isinstance(cur, dict):
            cur = cur[part]
        else:
            raise KeyError(path)
    return cur


def _empty(v: Any) -> bool:
    return v in (None, "", "null", [], {})


def _in_window(records: List[Dict[str, Any]], start: Optional[datetime], ts_field: str) -> List[Dict[str, Any]]:
    if start is None:
        return list(records)
    res = []
    for r in records:
        if r.get("_parse_error"):
            res.append(r)
            continue
        t = parse_ts(r.get(ts_field))
        if t is None or t >= start:
            res.append(r)
    return res


def corrupt_reason(rec: Dict[str, Any], rc: Dict[str, Any]) -> Optional[str]:
    """Return a reason string if a returned record is corrupt/unvalidated."""
    if rec.get("_parse_error"):
        return "log_parse_error" if rc.get("parse_error_is_corrupt", True) else None
    status = rec.get(rc["status_field"])
    marker = rc.get("returned_marker_field")
    returned = status in rc["valid_statuses"] or (marker is not None and not _empty(rec.get(marker)))
    if status in rc["corrupt_statuses"]:
        if marker is None or returned:
            return f"corrupt_status={status}"
        return None
    if not returned:
        return None
    if status not in rc["valid_statuses"]:
        return f"returned_output_with_status={status}"
    for f in rc.get("problem_fields", []):
        if not _empty(rec.get(f)):
            return f"{f}={rec.get(f)}"
    for f in rc.get("required_true_fields", []):
        if f in rec and rec.get(f) is False:
            return f"{f}=false"
    for f in rc.get("required_present_fields", []):
        if _empty(rec.get(f)):
            return f"missing_{f}"
    return None


def evaluate(
    cfg: Dict[str, Any],
    submissions: List[Dict[str, Any]],
    metrics: List[Dict[str, Any]],
    balance: Optional[float],
    prev_balance: Optional[float],
    start_balance: Optional[float],
    restarts_delta: Optional[int],
    balance_read_failures: int,
    since: Optional[datetime],
    now: datetime,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Pure trigger evaluation. Returns (stop_reason or None, info dict)."""
    lim, rc = cfg["limits"], cfg["records"]
    subs = _in_window(submissions, since, rc["timestamp_field"])
    mets = _in_window(metrics, since, rc["timestamp_field"])
    ids = set()
    anon = 0
    for r in subs + mets:
        if r.get("_parse_error"):
            continue
        tid = r.get(rc["task_id_field"])
        if tid is not None:
            ids.add(str(tid))
        else:
            anon += 1
    completed = max(len(ids) + anon, len(subs))
    info: Dict[str, Any] = {"completed_tasks": completed, "submissions_in_window": len(subs),
                            "metrics_in_window": len(mets)}

    if lim.get("stop_on_corrupt_output", True):
        for r in subs:
            why = corrupt_reason(r, rc)
            if why:
                info["offending_task_id"] = r.get(rc["task_id_field"])
                return "corrupt_or_unvalidated_output: " + why, info

    max_err = lim.get("max_consecutive_errors")
    if max_err is not None:
        seq = [r for r in (subs if subs else mets) if not r.get("_parse_error")]
        streak = 0
        for r in reversed(seq):
            st = r.get(rc["status_field"], r.get("status"))
            if st in rc["error_statuses"] or r.get("status") in rc["error_statuses"]:
                streak += 1
            else:
                break
        info["consecutive_errors"] = streak
        if streak >= max_err:
            return f"consecutive_errors={streak}", info

    if balance is not None:
        if start_balance is not None:
            spent = round(start_balance - balance, 6)
            info["spent"] = spent
            if lim.get("hard_spend_cap") is not None and spent >= lim["hard_spend_cap"]:
                return f"hard_spend_cap_reached spent={spent} cap={lim['hard_spend_cap']}", info
        if lim.get("balance_floor") is not None and balance <= lim["balance_floor"]:
            return f"balance_floor_reached balance={balance} floor={lim['balance_floor']}", info
        if (lim.get("max_single_poll_drop") is not None and prev_balance is not None
                and (prev_balance - balance) >= lim["max_single_poll_drop"]):
            return f"unexpected_single_poll_drop {prev_balance}->{balance}", info
    max_fail = cfg["balance"].get("max_consecutive_read_failures")
    if cfg["balance"].get("enabled") and max_fail and balance_read_failures >= max_fail:
        return f"balance_unreadable_{balance_read_failures}_times", info

    if (lim.get("max_service_restarts") is not None and restarts_delta is not None
            and restarts_delta > lim["max_service_restarts"]):
        return f"service_restarts={restarts_delta}", info

    if lim.get("max_tasks") is not None and completed >= lim["max_tasks"]:
        return f"task_count_reached completed={completed}", info
    cutoff = parse_ts(lim.get("cutoff_utc"))
    if cutoff is not None and now >= cutoff:
        return "cutoff_time_reached", info
    return None, info


class Watchdog:
    def __init__(self, cfg: Dict[str, Any], runner: Callable[..., Any] = subprocess.run,
                 balance_reader: Optional[Callable[[], float]] = None,
                 notifier: Optional[Callable[[Dict[str, Any]], bool]] = None,
                 clock: Callable[[], datetime] = now_utc):
        self.cfg = cfg
        self.runner = runner
        self.balance_reader = balance_reader or self._read_balance_http
        self.notifier = notifier or self._notify_webhook
        self.clock = clock
        self.started = clock()
        self.since = parse_ts(cfg["records"].get("since_utc")) or self.started
        self.start_balance: Optional[float] = cfg["limits"].get("start_balance")
        self.balance: Optional[float] = None
        self.prev_balance: Optional[float] = None
        self.balance_failures = 0
        self.restart_baseline: Optional[int] = None
        self.last_balance_poll = 0.0

    def log(self, msg: str) -> None:
        line = f"{self.clock().isoformat(timespec='seconds')} {msg}"
        print(line, flush=True)
        path = self.cfg.get("log_file")
        if path:
            try:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    def write_state(self, state: Dict[str, Any]) -> None:
        path = self.cfg.get("state_file")
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2, default=str)
            os.replace(tmp, path)
        except Exception as exc:
            self.log(f"state write failed: {type(exc).__name__}")

    def _api_key(self) -> Optional[str]:
        b = self.cfg["balance"]
        if b.get("api_key_file"):
            try:
                with open(b["api_key_file"], "r", encoding="utf-8") as f:
                    return f.read().strip()
            except Exception:
                return None
        return os.environ.get(b.get("api_key_env") or "")

    def _read_balance_http(self) -> float:
        b = self.cfg["balance"]
        headers = {"Accept": "application/json"}
        key = self._api_key()
        if key:
            headers[b.get("auth_header", "Authorization")] = f"{b.get('auth_prefix', 'Bearer ')}{key}"
        req = urllib.request.Request(b["url"], headers=headers)
        with urllib.request.urlopen(req, timeout=b.get("timeout_s", 15)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return float(json_path_get(data, b.get("json_path", "balance")))

    def poll_balance(self, force: bool = False) -> None:
        b = self.cfg["balance"]
        if not b.get("enabled"):
            return
        if (not force and self.balance is not None
                and (time.monotonic() - self.last_balance_poll) < b.get("poll_interval_s", 60)):
            return
        self.last_balance_poll = time.monotonic()
        try:
            new = float(self.balance_reader())
            self.balance_failures = 0
            if self.balance is not None:
                self.prev_balance = self.balance
            self.balance = new
            if self.start_balance is None:
                self.start_balance = new
        except Exception as exc:  # never log key material
            self.balance_failures += 1
            self.log(f"balance read failed ({type(exc).__name__}) count={self.balance_failures}")

    def _systemctl(self, *args: str) -> str:
        try:
            res = self.runner(["systemctl", *args], capture_output=True, text=True, timeout=15)
            return (res.stdout or "").strip()
        except Exception:
            return ""

    def service_restarts(self) -> Optional[int]:
        out = self._systemctl("show", self.cfg["service_name"], "-p", "NRestarts")
        try:
            n = int(out.split("=", 1)[1])
        except Exception:
            return None
        if self.restart_baseline is None:
            self.restart_baseline = n
        return n - self.restart_baseline

    def service_active(self) -> Optional[str]:
        return self._systemctl("is-active", self.cfg["service_name"]) or None

    def stop_service(self) -> bool:
        cmd = self.cfg.get("stop_command") or ["systemctl", "stop", self.cfg["service_name"]]
        cmd = [str(c).replace("{service_name}", self.cfg["service_name"]) for c in cmd]
        if self.cfg.get("dry_run"):
            self.log(f"dry_run: would run {cmd}")
            return True
        try:
            res = self.runner(cmd, capture_output=True, text=True, timeout=60)
            return getattr(res, "returncode", 1) == 0
        except Exception as exc:
            self.log(f"stop command failed: {type(exc).__name__}")
            return False

    def _notify_webhook(self, payload: Dict[str, Any]) -> bool:
        w = self.cfg.get("webhook") or {}
        url = os.environ.get(w.get("url_env") or "") or w.get("url")
        if not url:
            return False
        if w.get("format") == "slack":
            body = {"text": f"[miner-watchdog] {payload.get('service_name')}: {payload.get('event')} "
                            f"{payload.get('reason') or ''}".strip()}
        elif w.get("format") == "discord":
            body = {"content": f"[miner-watchdog] {payload.get('service_name')}: {payload.get('event')} "
                               f"{payload.get('reason') or ''}".strip()}
        else:
            body = payload
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=w.get("timeout_s", 10)) as resp:
                return 200 <= resp.status < 300
        except Exception as exc:
            self.log(f"webhook failed ({type(exc).__name__})")
            return False

    def notify(self, event: str, reason: Optional[str], info: Dict[str, Any]) -> bool:
        payload = {"source": "bittensor-miner-watchdog", "version": __version__, "event": event,
                   "service_name": self.cfg["service_name"], "reason": reason,
                   "at_utc": self.clock().isoformat(timespec="seconds"), "info": info}
        try:
            return bool(self.notifier(payload))
        except Exception:
            return False

    def step(self) -> Tuple[str, Optional[str]]:
        """One evaluation cycle; returns (action, reason)."""
        self.poll_balance()
        rc = self.cfg["records"]
        subs = read_jsonl(rc.get("submissions_log"))
        mets = read_jsonl(rc.get("metrics_log"))
        reason, info = evaluate(self.cfg, subs, mets, self.balance, self.prev_balance, self.start_balance,
                                self.service_restarts(), self.balance_failures, self.since, self.clock())
        active = self.service_active()
        state = {"updated_utc": self.clock().isoformat(timespec="seconds"), "service_name": self.cfg["service_name"],
                 "balance": self.balance, "start_balance": self.start_balance, "service_active": active,
                 "stop_reason": reason, "dry_run": bool(self.cfg.get("dry_run")), **info}
        if reason:
            state["stop_command_ok"] = self.stop_service()
            state["stopped_utc"] = self.clock().isoformat(timespec="seconds")
            self.write_state(state)
            self.log(f"HARD STOP: {reason}")
            self.notify("hard_stop", reason, info)
            return "stopped", reason
        if (self.cfg["limits"].get("stop_if_service_inactive", True) and active is not None
                and active not in ("active", "activating", "reloading")):
            state["stop_reason"] = f"service_not_active_externally:{active}"
            self.write_state(state)
            self.log(f"service no longer active ({active}); watchdog exiting")
            self.notify("service_inactive", state["stop_reason"], info)
            return "exit", state["stop_reason"]
        self.write_state(state)
        return "continue", None

    def run(self) -> int:
        self.log(f"watchdog start v{__version__} service={self.cfg['service_name']} dry_run={self.cfg.get('dry_run')}")
        self.notify("started", None, {})
        while True:
            action, _reason = self.step()
            if action == "stopped":
                return 2
            if action == "exit":
                return 0
            time.sleep(self.cfg["poll_interval_s"])


def self_test() -> int:
    cfg = deep_merge(DEFAULTS, {"balance": {"enabled": True, "url": "https://example.invalid/balance"},
                                "records": {"problem_fields": ["local_check_problem"],
                                            "required_present_fields": ["patch_sha256"],
                                            "returned_marker_field": "submission_sha256"},
                                "limits": {"hard_spend_cap": 0.5, "balance_floor": 1.5,
                                           "max_single_poll_drop": 0.2, "max_service_restarts": 0,
                                           "max_consecutive_errors": 3, "max_tasks": 8}})
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    ok = {"ts_utc": "2026-01-01T12:01:00+00:00", "task_id": "a", "submission_status": "submitted_valid",
          "local_check_problem": None, "patch_sha256": "x", "submission_sha256": "x"}
    results = []

    def case(name, subs, bal, prev, start, rd, fails, expect):
        r, _ = evaluate(cfg, subs, [], bal, prev, start, rd, fails, None, t0)
        results.append((name, (r is not None) == expect, r))

    case("normal", [ok], 2.1, 2.12, 2.17, 0, 0, False)
    case("spend_cap", [ok], 1.66, 1.70, 2.17, 0, 0, True)
    case("balance_floor", [ok], 1.5, 1.52, 1.8, 0, 0, True)
    case("single_drop", [ok], 1.9, 2.11, 2.17, 0, 0, True)
    case("restarts", [ok], 2.1, 2.1, 2.17, 1, 0, True)
    case("corrupt_problem", [dict(ok, local_check_problem="corrupt patch")], 2.1, 2.1, 2.17, 0, 0, True)
    case("corrupt_status_returned", [dict(ok, submission_status="aborted_corrupt_patch", submission_sha256="y")],
         2.1, 2.1, 2.17, 0, 0, True)
    case("corrupt_status_not_returned", [dict(ok, submission_status="aborted_corrupt_patch", submission_sha256=None)],
         2.1, 2.1, 2.17, 0, 0, False)
    case("missing_patch", [dict(ok, patch_sha256=None)], 2.1, 2.1, 2.17, 0, 0, True)
    case("errors3", [dict(ok, task_id=str(i), submission_status="failed", submission_sha256=None) for i in range(3)],
         2.1, 2.1, 2.17, 0, 0, True)
    case("count8", [dict(ok, task_id=str(i)) for i in range(8)], 2.0, 2.0, 2.17, 0, 0, True)
    case("balance_unreadable", [ok], None, None, 2.17, 0, 5, True)
    fails = [r for r in results if not r[1]]
    for name, okk, r in results:
        print(("PASS" if okk else "FAIL"), name, "->", r)
    print(f"{len(results) - len(fails)}/{len(results)} PASS")
    return 0 if not fails else 1


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Generic Bittensor miner cost & health watchdog")
    ap.add_argument("--config", "-c", help="path to config JSON")
    ap.add_argument("--once", action="store_true", help="evaluate once and exit (exit code 2 if tripped)")
    ap.add_argument("--check", action="store_true", help="validate config and exit")
    ap.add_argument("--dry-run", action="store_true", help="never actually stop the service")
    ap.add_argument("--self-test", action="store_true", help="run built-in offline checks")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.config:
        ap.error("--config is required")
    cfg = load_config(args.config)
    if args.dry_run:
        cfg["dry_run"] = True
    errs = validate_config(cfg)
    if errs:
        for e in errs:
            print("config error:", e, file=sys.stderr)
        return 1
    if args.check:
        print("config OK")
        return 0
    wd = Watchdog(cfg)
    if args.once:
        wd.poll_balance(force=True)
        action, reason = wd.step()
        print(json.dumps({"action": action, "reason": reason}))
        return 2 if action == "stopped" else 0
    return wd.run()


if __name__ == "__main__":
    sys.exit(main())
