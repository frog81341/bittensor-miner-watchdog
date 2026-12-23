# bittensor-miner-watchdog

A small, dependency-free (Python 3.9+ standard library only) **cost and health circuit breaker for Bittensor miners**.

Miners that call paid LLM / inference APIs can lose money silently: a retry loop, a stuck solver, or a crash loop can burn API credit for hours, and a corrupt output can be submitted without anyone noticing. This watchdog watches your miner's logs, the systemd unit, and (optionally) your API provider balance, and **hard-stops the miner** the moment a safety limit is crossed.

## Features

| Protection | Config key | What it does |
|---|---|---|
| API billing-runaway protection / hard spend cap | `limits.hard_spend_cap` | Stops the miner when spend since watchdog start (or `limits.start_balance`) reaches the cap |
| Balance floor kill-switch | `limits.balance_floor` | Stops the miner when the provider balance falls to/below the floor |
| Sudden-drop detection | `limits.max_single_poll_drop` | Stops on an unexpectedly large balance drop between two polls |
| Unreadable-balance fail-safe | `balance.max_consecutive_read_failures` | Stops if the balance cannot be read N times in a row (fail closed) |
| Crash-loop breaker | `limits.max_service_restarts` | Stops when systemd `NRestarts` grows beyond the limit |
| Consecutive-error breaker | `limits.max_consecutive_errors` | Stops after N consecutive failed/timeout records |
| Corrupt-output breaker | `limits.stop_on_corrupt_output` | Stops if a returned submission is corrupt / unvalidated (status, problem fields, missing validation flags) |
| Batch / time cut-offs | `limits.max_tasks`, `limits.cutoff_utc` | Optional bounded runs |
| systemd integration | `systemd/miner-watchdog.service` | Hardened unit that binds to your miner service |
| Webhook alerts | `webhook.*` | Generic JSON, Slack or Discord notification on start / hard stop / inactive |

Secrets never go in the config file: the provider API key is read from an environment variable (`balance.api_key_env`) or a key file path, and the webhook URL from `webhook.url_env`.

## Quick start

```bash
git clone https://github.com/frog81341/bittensor-miner-watchdog.git
cd bittensor-miner-watchdog

python3 watchdog.py --self-test                 # built-in offline checks
cp config.example.json config.json              # edit service_name, log paths, limits
python3 watchdog.py --config config.json --check
python3 watchdog.py --config config.json --dry-run   # observe without ever stopping the miner
```

Run under systemd:

```bash
sudo mkdir -p /opt/miner-watchdog /etc/miner-watchdog
sudo cp watchdog.py /opt/miner-watchdog/
sudo cp config.json /etc/miner-watchdog/config.json
sudo install -m 600 /dev/null /etc/miner-watchdog/watchdog.env   # add MINER_API_KEY=..., WATCHDOG_WEBHOOK_URL=...
sudo cp systemd/miner-watchdog.service /etc/systemd/system/
# edit the unit so it references your miner unit name instead of my-miner.service
sudo systemctl daemon-reload
sudo systemctl enable --now miner-watchdog.service
```

## Log format

The watchdog reads JSON-Lines logs written by your miner. Field names are configurable under `records`. A typical submission record:

```json
{"ts_utc": "2026-01-01T12:01:00+00:00", "task_id": "abc", "submission_status": "submitted_valid", "local_check_problem": null, "submission_sha256": "..."}
```

## Balance endpoint

Any HTTPS JSON balance endpoint works. Set `balance.url` and `balance.json_path` (dot-separated, list indexes allowed), e.g. `balance_infos.0.total_balance`. The key is sent as `<auth_header>: <auth_prefix><key>`.

## Tests

```bash
python3 -m unittest discover -s tests -v
# or
python3 -m pytest -q tests
```

## Example: public Finney metagraph dry-run (see the alert format before installing)

`examples/finney_uid_health_dry_run.py` takes **public** on-chain miner metrics (incentive, emission,
blocks since last update) for a public miner UID and feeds them to the real `watchdog.py --once --dry-run`,
so you can see exactly what an alert and `state.json` look like. It is read-only, uses no wallet or keys,
and never reads hotkeys or coldkeys. Dry-run never stops anything.

```bash
python3 examples/finney_uid_health_dry_run.py                    # SN1, top-incentive public miner UID, bundled snapshot
python3 examples/finney_uid_health_dry_run.py --netuid 1 --uid 67 # a public UID with zero incentive
python3 examples/finney_uid_health_dry_run.py --live --netuid 1   # live Finney read (pip install bittensor)
```

Real output from the bundled snapshot (Finney block 9,774,413, captured 2026-12-21 23:56 UTC = 2026-12-22 08:56 JST).
Full output: [`examples/finney_dry_run_output.txt`](examples/finney_dry_run_output.txt).

Public UID with incentive (no alert, exit code 0):

```text
source=bundled snapshot network=finney block=9774413 captured_at_utc=2026-12-21T23:56:56+00:00
subnet=1 (Apex) miner_uids=245 miner_uids_with_incentive>0=3
checked public miner uid=231 incentive=0.19791 emission=8.033485 consensus=0.198291 blocks_since_last_update=211005
--- watchdog.py --once --dry-run output ---
{"action": "continue", "reason": null}
--- exit code 0 ---
```

Public UID with zero incentive (alert, exit code 2 = "would have stopped"):

```text
source=bundled snapshot network=finney block=9774413 captured_at_utc=2026-12-21T23:56:56+00:00
subnet=1 (Apex) miner_uids=245 miner_uids_with_incentive>0=3
checked public miner uid=67 incentive=0 emission=0 consensus=0 blocks_since_last_update=326188
--- watchdog.py --once --dry-run output ---
2026-12-21T23:58:45+00:00 dry_run: would run ['systemctl', 'stop', 'example-miner-sn1-uid67']
2026-12-21T23:58:45+00:00 HARD STOP: corrupt_or_unvalidated_output: local_check_problem=incentive=0 <= 0.0
{"action": "stopped", "reason": "corrupt_or_unvalidated_output: local_check_problem=incentive=0 <= 0.0"}
--- exit code 2 ---
```

Notes: the example writes a threshold breach into the configurable `local_check_problem` field, which the
output-check breaker treats as a stop condition, hence the `corrupt_or_unvalidated_output` prefix. The core
watchdog watches your miner's logs, systemd unit and API balance; it does not poll the chain by itself.
On-chain values change every block, and a zero incentive has many possible causes, so treat this purely as a
formatting demo, not a diagnosis of any UID.

## Guide: immunity, pruning and deregistration risk

**[docs/IMMUNITY_AND_DEREGISTRATION_GUIDE.md](docs/IMMUNITY_AND_DEREGISTRATION_GUIDE.md)** explains how subnet immunity and
pruning decide which miner UID is deregistered, with a public SN5 Finney case (72 h immunity; non-immune survival floor
incentive 0.002319; a bottom-ranked UID replaced about 21 minutes after immunity ended). It includes a checklist for
catching a drop below the survival floor **before** immunity expires, using
`examples/finney_uid_health_dry_run.py --min-incentive <floor>`.

## Free OSS vs Managed Setup vs Monthly Monitoring

The code is free and MIT-licensed; everything below the free column is optional.

| | **Free OSS** | **Managed Setup** | **Monthly Monitoring** |
|---|---|---|---|
| Price | $0 (MIT) | **$250 USDC**, one-time | **$150 / month USDC** |
| Who does the work | You | Frog Builds, with you | Frog Builds |
| Deliverables | `watchdog.py`, example config, hardened systemd unit, tests, Finney dry-run example | Watchdog installed on your miner host; your log fields mapped to the config; spend cap / balance floor / breaker thresholds set for your API provider; systemd unit bound to your miner; webhook alerts (Discord / Slack / generic JSON) wired; dry-run verification together; written handover notes | Periodic watchdog health checks and alert triage; threshold tuning after provider price or model changes; monthly summary of stops, spend and failures |
| Scope limits | Community support via GitHub Issues / Discussions | One miner host and one provider per setup (additional hosts quoted separately before any work) | Monitoring of the watchdog and its alerts; not a guarantee of uptime, rewards or ranking |
| Access & secrets | — | We never ask for API keys, wallet keys or seed phrases; setup is done with you or with access you choose to grant | Same |
| Payment | — | USDC on Base, prepaid. **Payment details are provided upon scope confirmation.** Invoicing opens once a dedicated business receiving wallet is set up | Same |

**Ask about setup or monitoring:**
- Open a [managed setup / monitoring inquiry](https://github.com/frog81341/bittensor-miner-watchdog/issues/new?template=managed-setup-inquiry.yml) (subnet, UID count, alert channel, timeline), or
- Start a thread in [Discussions](https://github.com/frog81341/bittensor-miner-watchdog/discussions), or
- Email **Frog Builds** at **frog3688@proton.me**.

Please don't post API keys, webhook URLs, IP addresses or hotkeys in public issues. No mining rewards, ranking, uptime or savings are guaranteed.

## Related

- [Bittensor on-chain diagnostic samples](https://github.com/frog81341/bittensor-diagnostics-samples) — free, reproducible BetaBasket slippage and emission-gate diagnostics for validators and subnet teams.

## License

MIT — see [LICENSE](LICENSE).
