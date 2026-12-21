#!/usr/bin/env python3
"""Public Finney metagraph -> bittensor-miner-watchdog dry-run example.

Read-only. Maps PUBLIC on-chain miner metrics (incentive, emission, blocks since
last update) of public UIDs into the watchdog's JSON-Lines record format, then
runs the real `watchdog.py --once --dry-run` so you can see the exact alert
format before installing anything on your own host.

No wallet, key, or private data is used. Hotkeys/coldkeys are never read.

Usage:
  # offline, from the bundled snapshot (standard library only):
  python3 examples/finney_uid_health_dry_run.py

  # live Finney read (requires `pip install bittensor`):
  python3 examples/finney_uid_health_dry_run.py --live --netuid 1 --uid 231

Exit code 2 means the watchdog would have stopped the miner (dry-run: nothing is stopped).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SNAPSHOT = os.path.join(HERE, "finney_metagraph_snapshot.json")


def load_snapshot(netuid: int):
    with open(SNAPSHOT, encoding="utf-8") as f:
        snap = json.load(f)
    sub = snap["subnets"].get(str(netuid))
    if sub is None:
        sys.exit(f"netuid {netuid} not in snapshot; available: {sorted(snap['subnets'])} (or use --live)")
    return {"source": "bundled snapshot", "captured_at_utc": snap["captured_at_utc"],
            "block": sub["block"], "name": sub["name"], "miners": sub["miners"]}


def load_live(netuid: int):
    try:
        import bittensor as bt  # optional dependency, only for --live
    except ImportError:
        sys.exit("--live requires the bittensor package (pip install bittensor); omit --live to use the snapshot")
    st = bt.Subtensor(network="finney")
    mg = st.metagraph(netuid=netuid)
    permits = [bool(x) for x in mg.validator_permit]
    miners = []
    for i, is_val in enumerate(permits):
        if is_val:
            continue  # only non-validator (miner) UIDs
        miners.append({"uid": i, "incentive": round(float(mg.incentive[i]), 6),
                       "emission": round(float(mg.emission[i]), 6),
                       "consensus": round(float(mg.consensus[i]), 6),
                       "last_update": int(mg.last_update[i]),
                       "block_at_registration": int(mg.block_at_registration[i])})
    return {"source": "live Finney", "captured_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "block": int(mg.block), "name": str(mg.name), "miners": miners}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--netuid", type=int, default=1)
    ap.add_argument("--uid", type=int, default=None, help="public miner UID (default: top-incentive miner UID)")
    ap.add_argument("--live", action="store_true", help="read the live Finney metagraph (needs bittensor)")
    ap.add_argument("--min-incentive", type=float, default=0.0,
                    help="alert if the UID's incentive is <= this value (default 0.0 = zero incentive)")
    ap.add_argument("--max-blocks-since-update", type=int, default=None,
                    help="optional: alert if blocks since last_update exceed this value")
    args = ap.parse_args()

    data = load_live(args.netuid) if args.live else load_snapshot(args.netuid)
    miners = data["miners"]
    if not miners:
        sys.exit("no miner UIDs found")
    if args.uid is None:
        row = max(miners, key=lambda m: m["incentive"])
    else:
        match = [m for m in miners if m["uid"] == args.uid]
        if not match:
            sys.exit(f"UID {args.uid} is not a miner UID on netuid {args.netuid} (validator or out of range)")
        row = match[0]

    block = data["block"]
    since_update = block - row["last_update"] if row.get("last_update") is not None else None
    earning = len([m for m in miners if m["incentive"] > 0])

    problems = []
    if row["incentive"] <= args.min_incentive:
        problems.append(f"incentive={row['incentive']} <= {args.min_incentive}")
    if (args.max_blocks_since_update is not None and since_update is not None
            and since_update > args.max_blocks_since_update):
        problems.append(f"blocks_since_last_update={since_update} > {args.max_blocks_since_update}")

    print(f"source={data['source']} network=finney block={block} captured_at_utc={data['captured_at_utc']}")
    print(f"subnet={args.netuid} ({data['name']}) miner_uids={len(miners)} miner_uids_with_incentive>0={earning}")
    print(f"checked public miner uid={row['uid']} incentive={row['incentive']} emission={row['emission']} "
          f"consensus={row['consensus']} blocks_since_last_update={since_update}")

    ts = data["captured_at_utc"]
    record = {"ts_utc": ts, "task_id": f"finney-{args.netuid}-uid-{row['uid']}-block-{block}",
              "submission_status": "submitted_valid", "submission_sha256": "onchain",
              "local_check_problem": ("; ".join(problems) if problems else None)}

    with tempfile.TemporaryDirectory() as tmp:
        log = os.path.join(tmp, "chain_checks.jsonl")
        with open(log, "w", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        with open(os.path.join(ROOT, "config.example.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        cfg.update({"service_name": f"example-miner-sn{args.netuid}-uid{row['uid']}",
                    "log_file": os.path.join(tmp, "watchdog.log"),
                    "state_file": os.path.join(tmp, "state.json")})
        cfg["balance"]["enabled"] = False
        cfg["records"].update({"submissions_log": log, "metrics_log": None, "since_utc": "1970-01-01T00:00:00+00:00"})
        cfg["limits"]["stop_if_service_inactive"] = False
        cfg_path = os.path.join(tmp, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        print("mapped record fed to the watchdog (a threshold breach is written to the configurable "
              "'local_check_problem' field, which the output-check breaker treats as a stop condition):")
        print(json.dumps(record))
        print("--- watchdog.py --once --dry-run output ---")
        res = subprocess.run([sys.executable, os.path.join(ROOT, "watchdog.py"), "--config", cfg_path,
                              "--once", "--dry-run"], capture_output=True, text=True)
        sys.stdout.write(res.stdout)
        sys.stderr.write(res.stderr)
        print(f"--- exit code {res.returncode} ---")
        state_path = os.path.join(tmp, "state.json")
        if os.path.exists(state_path):
            with open(state_path, encoding="utf-8") as f:
                print("state.json:")
                print(f.read().rstrip())
    return res.returncode


if __name__ == "__main__":
    sys.exit(main())
