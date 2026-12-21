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

## Paid setup & managed monitoring (optional)

The code is free and MIT-licensed. If you would rather have it installed, tuned and watched for you:

| Offer | Price | Includes |
|---|---|---|
| **Watchdog setup** | **$250 USDC** (one-time, prepaid) | Installation on your miner host, log-field mapping, spend-cap / balance-floor / breaker tuning for your API provider, systemd unit, webhook alerts (Discord/Slack/generic), dry-run verification, handover notes |
| **Managed monthly monitoring** | **$150 / month USDC** (prepaid) | Watchdog health checks, alert triage, threshold tuning after provider price or model changes, monthly summary of stops / spend / failures |

- Provider: **Frog Builds** — contact **frog3688@proton.me**
- Payment: USDC on Base (prepaid). Invoicing opens once a dedicated business receiving wallet is set up; the payment address is shared directly by email. No keys, wallets or API credentials are ever requested; setup is done with you or with access you choose to grant.
- No guarantee of mining rewards or ranking; the service is about cost control and failure containment.

## Related

- [Bittensor on-chain diagnostic samples](https://github.com/frog81341/bittensor-diagnostics-samples) — free, reproducible BetaBasket slippage and emission-gate diagnostics for validators and subnet teams.

## License

MIT — see [LICENSE](LICENSE).
