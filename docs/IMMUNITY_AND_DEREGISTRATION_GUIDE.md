# Miner immunity, pruning and deregistration — a practical monitoring guide

Provider: **Frog Builds** — **frog3688@proton.me**. This guide uses **public Bittensor Finney chain data only**.
It explains how a miner UID can be deregistered after its immunity period ends, and how to notice the warning
signs early with `bittensor-miner-watchdog` and its public Finney dry-run example.

## 1. How immunity and pruning work

- Every subnet has a fixed number of UID slots (often 256, including the owner and validators).
- A newly registered UID is **immune** for `ImmunityPeriod` blocks (subnet hyperparameter). On many subnets this is
  **7,200 blocks (~24 h)** or **21,600 blocks (~72 h)**. Check the value for your subnet; it can be changed by the owner.
- When a new neuron registers and the subnet is full, the chain **deregisters (prunes)** one existing UID:
  the **non-immune** UID with the lowest **pruning score**. During immunity a UID cannot be pruned this way.
- The pruning score is derived from the UID's emissions / incentive as computed by the subnet. In practice, for miners,
  a low or zero **incentive** puts a UID at the bottom of the pruning order.
- Consequence: once immunity ends, a miner that sits at or near the bottom of the non-immune ranking can be replaced
  **as soon as the next registration happens**, which on busy subnets can be minutes, not days.

## 2. Public case study: SN5 (Finney, December 2026)

Observed from public chain state (read-only):

| Observation | Public value |
|---|---|
| Immunity period on SN5 | 21,600 blocks = 72.0 h |
| UID slots | 256 |
| Non-immune miner UIDs (no validator permit) at block 9,782,770 | 216 |
| Non-immune miners with incentive = 0 | 0 (every surviving non-immune miner had positive incentive) |
| Lowest incentive among surviving non-immune miners ("survival floor") | **0.002319** |
| Median incentive among non-immune miners | 0.004120 |
| New registrations on SN5, previous 24 h | ~12 (about one every 2 h) |
| New registrations, previous 72 h | 31 |

Timeline of one public miner UID on SN5:

| Event | Block | Time (JST) |
|---|---|---|
| Immunity ended (registration + 21,600 blocks) | 9,777,744 | 2026-12-22 20:03:00 |
| UID replaced by a newly registered hotkey | 9,777,851 | 2026-12-22 20:24:24 |

That is **107 blocks, about 21 minutes**, after immunity ended. Before it stopped earning, this UID's incentive was
**0.002075**, already below the 0.002319 survival floor of non-immune miners. With ~12 registrations per day, a
bottom-ranked non-immune UID had very little time.

Lessons:

1. **Immunity expiry is a deadline, not a grace period.** Know the block at which each of your UIDs loses immunity.
2. **Compare against the non-immune floor, not against zero.** "Incentive > 0" was not enough on SN5: the floor was 0.002319.
3. **Check early.** The useful time to detect a weak incentive is while the UID is still immune.
4. Numbers change every block and differ per subnet. Treat the SN5 values as one measured example, not a universal threshold.

## 3. Checklist: catch a drop below the survival floor before immunity expires

1. **Find immunity parameters** for your subnet (`ImmunityPeriod`) and your UID's `block_at_registration`.
   Immunity ends at `block_at_registration + ImmunityPeriod`.
2. **Estimate the survival floor**: list miner UIDs that are no longer immune, exclude validator-permit UIDs, and take
   the lowest incentive among them. Also look at the next few lowest values to see how much margin you have.
3. **Track your UID's incentive and emission** at a regular interval and compare it with the floor.
4. **Count registration pressure**: how many new registrations happened in the last 24–72 h. More registrations means
   faster pruning of bottom-ranked UIDs.
5. **Alert before expiry** if your incentive is below (or close to) the floor while immunity is ending, so you can decide
   whether to fix the miner, reduce cost, or stop.
6. Keep watching **cost** too: a miner that is failing can burn paid API credit while also sliding down the ranking.

## 4. Using bittensor-miner-watchdog

The core watchdog protects your host: it watches miner logs, the systemd unit and (optionally) your API provider balance,
and hard-stops the miner on spend caps, balance floors, crash loops, repeated errors or corrupt outputs.

For the on-chain side, the repository includes a read-only example that maps **public** metagraph values of a public
miner UID into the watchdog's record format and runs the real watchdog in dry-run mode:

```bash
# offline demo from the bundled public snapshot
python3 examples/finney_uid_health_dry_run.py --netuid 1 --uid 67

# live public Finney read (pip install bittensor); alert if incentive is at/below a floor you choose
python3 examples/finney_uid_health_dry_run.py --live --netuid 5 --uid <YOUR_UID> --min-incentive 0.002319
```

- `--min-incentive` sets the incentive floor that counts as a problem (default `0.0` = zero incentive).
  Set it to the non-immune survival floor you measured for your subnet.
- `--max-blocks-since-update` optionally alerts when the UID has not been updated by validators for too long.
- Exit code `2` means the watchdog would have raised a hard stop (dry-run: nothing is stopped).
- The example never reads hotkeys, coldkeys or wallets.

Suggested routine while a UID is immune: run the live check on a schedule (for example from cron), recompute the
survival floor daily, and review results before the immunity end block. To keep a history, append the printed
`incentive=` line with a timestamp to a log file.

Limits: the example is a point-in-time check. It does not compute immunity status or the survival floor for you, and it
cannot prevent deregistration. Deregistration depends on subnet rules, validator weights and other miners.

## 5. Optional help

The code is free and MIT-licensed. If you prefer help with setup or ongoing checks:

| Option | Price |
|---|---|
| Free OSS | $0 (MIT) |
| Managed Setup | **$250 USDC**, one-time |
| Monthly Monitoring | **$150 / month USDC** |

- Open a [managed setup / monitoring inquiry](https://github.com/frog81341/bittensor-miner-watchdog/issues/new?template=managed-setup-inquiry.yml)
  (subnet, number of UIDs, alert channel, timeline), or email **Frog Builds** at **frog3688@proton.me**.
- Payment details (USDC on Base) are provided after scope confirmation.
- We never ask for API keys, wallet keys or seed phrases. Please do not post keys, webhook URLs, IP addresses or hotkeys in public issues.
- No mining rewards, ranking, uptime, deregistration avoidance or savings are guaranteed.
