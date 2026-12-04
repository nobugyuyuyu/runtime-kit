# Server Operations

Python 3.9+ and the standard library only. No API keys, model service, or real
orders. New accounts start paused at 400 USDT; existing accounts are never reset.
Code and writable account files live in separate directories.

## Install (Ubuntu/Debian, systemd 245+)

Review the downloaded code and installer before using sudo. From the checkout:

```sh
sudo sh deploy/setup.sh
sudo systemctl enable --now runtime-kit.service
```

To run **V8.4, V8.6 and V8.7 side-by-side** (isolated ledgers + pinned older trees):

```sh
# Optional hard reset of every account-* ledger under /var/lib/runtime-kit:
sudo CLEAR_LEDGERS=1 sh deploy/setup-triple.sh
sudo systemctl start runtime-kit.service        # latest (V9.1 1h-triggered 10d/5d) -> account-v91
sudo systemctl start runtime-kit-v90.service    # V9.0 4h 10d/5d -> account-v90
```

`deploy/setup.sh` installs the latest strategy as V9.1 → `account-v91` (500U initial).
`deploy/runtime-kit-v90-system.service` pins V9.0 (`9c12147`) in `/opt/runtime-kit-v90`
against `/var/lib/runtime-kit/account-v90` for side-by-side comparison.
The installer only installs and initializes missing data (or recreates after
`CLEAR_LEDGERS=1`). Starting is a separate explicit command. The `runtime-kit`
account has no login shell; code is root-owned in `/opt/runtime-kit` (latest)
and optionally `/opt/runtime-kit-v90` (pinned); account
data is in `/var/lib/runtime-kit/account-v91` / `account-v90`
(mode 0700).
Any pre-existing older ledger is left untouched and is refused by newer rule
validation rather than converted.
Do not give it credentials or access to another application's files. Avoid
reusing an existing privileged user named `runtime-kit`.

## Inspect And Stop

```sh
sudo systemctl status runtime-kit.service
sudo journalctl --namespace=runtime-kit -u runtime-kit.service -n 80 --no-pager
sudo -u runtime-kit python3 -B /opt/runtime-kit/strategy_v82.py status --data-dir /var/lib/runtime-kit/account-v91
sudo -u runtime-kit python3 -B /opt/runtime-kit/strategy_v82.py events --data-dir /var/lib/runtime-kit/account-v91
sudo systemctl stop runtime-kit.service
```

Stopping preserves positions and accounting; it does NOT liquidate. Stops and
funding cannot be evaluated while offline. The existing over-three-minute
check-gap rule still applies after restart and may close positions using newly
observed quotes. No historical fills are fabricated. To stay stopped after a
server reboot, also run `sudo systemctl disable runtime-kit.service`.

For machine-readable diagnostics, add `--format json` to `status`. `workerActive`
comes from the writer lock, not merely a saved RUNNING flag. Inspect `lastScanAt`,
`runtime.completedAt`, `runtime.scanDurationSeconds`, and `runtime.api` (used
weight, cooldown deadline/reason). This command reads saved data, not live prices.

## Retention And Failure Handling

- Scan diagnostics rotate at 8 MiB with seven backups (about 64 MiB of newly
  generated logs). A large pre-upgrade log ages out through normal rotation.
- The account JSON keeps fewer than 400 recent events. Up to sixteen immutable
  archives of 200 events are retained, each capped at 1 MiB. Older detail expires;
  `events` warns when history is truncated. Balances, open positions, funding
  cursors and per-trade accounting are never recomputed from retained history.
- `state.json` and the referenced `event-history/` files are one account. Back up
  the entire data directory while stopped, not just state.json. Never externally
  rotate, truncate or delete state.json, lock files, or event-history files.
- Before each scan, less than 128 MiB of free disk space stops the worker without
  liquidating. Exit 78 requires manual cleanup/restart, not repeated restarts.
  I/O failures stop the worker; the last published state remains authoritative.
- HTTP 429/418 and server/network failures start a shared cooldown. Retry-After
  is honored; queued requests fail fast during cooldown rather than sleeping
  inside the scan. Already in-flight requests cannot be recalled. High reported
  one-minute weight (80% of a conservative limit) blocks further requests until
  the next minute. Cooldown is saved with account state and restored on restart.
  Other processes still share the IP; these protections are not a no-ban guarantee.
- 512 MiB memory and 80% CPU caps reduce interference, but can themselves cause
  termination or scan delays. Check real usage and other services on the host.
  No uptime, no-OOM, timely stop-fill, or profitability guarantees are implied.

The system service uses its own journal namespace. The installer applies only
`journald@runtime-kit.conf.d/limits.conf`, leaving other services' journal policy
unchanged. Persistent journals target 64 MiB and seven days; volatile fallback
targets 32 MiB. Rotation operates in whole files, so these are not filesystem
quotas. On upgrades, only this namespace's active journal process is restarted
to reload settings. The user-service variant uses the shared system journal and
needs host-owner retention settings. Use disk alerts and external uptime/scan-age
monitoring for unattended operation.

## Upgrade

```sh
sudo systemctl stop runtime-kit.service
# Back up /var/lib/runtime-kit/account-v91 (and any legacy ledger), including event-history/.
git pull --ff-only
sudo sh deploy/setup.sh
sudo systemctl start runtime-kit.service
```

Do not run `init` over an existing account or run two workers against it. An old
checkout cannot read archived event history; back up before upgrading and do not
use older code to write an upgraded account.

The separate `deploy/runtime-kit.service` is an optional USER-service template
for a checkout in `~/runtime-kit`. Use only one service variant. User services
need `loginctl enable-linger USER` for operation after logout; some user-manager
resource limits require cgroup delegation. The system service is recommended.

## Feishu Notifications (Optional)

Create a custom robot in a private Feishu group that contains only the intended
recipients: group Settings -> Group Bots -> Add Bot -> Custom Bot. Everyone in
the group can see the account details. Enable signature verification (recommended)
and copy its webhook URL and signing secret. If you use keyword verification,
set the keyword to `模拟交易`. No app ID, model, Feishu client, CLI or Python
package is required on the server. Official guide:
https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot

After running the installer, edit the private server-side file, not the checked-in
example. Do not paste credentials into shell commands, GitHub or public chats:

```sh
sudo nano /etc/runtime-kit/feishu.json
```

Fill `webhook_url` with the full webhook URL and `secret` with the signing secret.
The exact HTTPS hosts `open.feishu.cn`, `open.larksuite.com` and
`open.larkoffice.com` are supported. Keep the URL issued by the robot unchanged;
do not replace its domain. The checked-in example must remain empty.
An empty URL disables notifications; an empty secret means signing is disabled
and only works if the robot does not require signatures. This file is root-owned,
group-readable by runtime-kit (0640); upgrades preserve it. Never commit it.
The installer also repairs ownership/permissions of existing regular config
files without changing their contents, so a root-only restored file remains
readable by the service. Symlinked config directories/files are refused.

Send one explicit test message without starting trading or changing the account:

```sh
sudo -u runtime-kit python3 -B /opt/runtime-kit/strategy_v82.py notify-test --data-dir /var/lib/runtime-kit/account-v91 --feishu-config /etc/runtime-kit/feishu.json
```

Then restart the service to load the configuration:

```sh
sudo systemctl restart runtime-kit.service
```

For direct terminal/user-service use, provide `--feishu-config /private/path/feishu.json`
or set `FEISHU_CONFIG` in the service. `FEISHU_WEBHOOK_URL` and `FEISHU_SECRET`
environment variables are also supported, but a restricted file avoids shell
history exposure. A webhook URL cannot be supplied as a command-line argument.

- One notification per committed OPEN, PARTIAL_CLOSE, CLOSE, STOP_ADJUSTED or
  FUNDING event; no idle, startup or periodic account messages. Old ledger events
  are not replayed when notifications are first enabled.
- Uses a blue Feishu Card 2.0 with three sections: account snapshot (including the
  triggering action), a native holdings table, and a native closing-record table
  for the last 12 hours. Requires Feishu/Lark client 7.20+ for Card 2.0 display.
  Includes all remaining positions, floating PnL, booked balance and equity
  from the **end of that scan**. In a scan
  with several operations, notifications share its final snapshot, not the
  intermediate state. Each quote timestamp is shown. Delayed messages remain
  labeled historical snapshots, never claimed as live positions.
- Closing history uses current-account events and retained immutable archives,
  deduplicated by event ID, within `(snapshot time - 12h, snapshot time]`, newest
  first. An explicit `notify-test` uses its invocation time for this window while
  labeling the account's older saved snapshot separately. Partial and full closes
  are both shown. The fill subtotal sums `realizedPnlThisFill` (closing fee already
  deducted). The completed-trade total sums `tradePnlIncludingCosts` only on CLOSE,
  never on PARTIAL_CLOSE; it includes earlier partial fills, opening fees and
  booked funding, possibly from outside the window. These totals must NOT be
  added together or treated as the account's 12-hour return. Missing values remain
  unknown. Expired or unreadable history is explicitly marked incomplete; no
  reconstruction of balances or trading behavior is performed.
- Delivery runs in a separate thread. The outbox is committed atomically with
  the account, and delivery receipts are stored separately in `feishu-delivery.json`.
  The sender never changes positions, balance or the trading rules. Network errors
  retry after 5 seconds, with increasing delays up to 5 minutes; server Retry-After
  may extend this. Successful sends are spaced at least 1.1 seconds apart.
- Pending messages survive restarts. Already acknowledged messages are not resent.
  Webhooks offer no exactly-once guarantee: a crash or timeout after acceptance but
  before acknowledgement can cause a duplicate. Compare the event ID and part
  number; notifications never execute trades.
- If writing a delivery receipt fails after a successful send, the running process
  retains the acknowledgement and retries only the disk write, not the message.
  A crash before that acknowledgement is saved can still cause a duplicate.
  Notification I/O errors never modify the account balance or place another trade.
- Invalid outboxes or a receipt ahead of the account's outbox sequence disable
  notifications with an explicit error instead of silently dropping newer events.
  This can happen when restoring only an older `state.json` but retaining a newer
  receipt. Stop the worker and restore a consistent account-directory backup;
  do not delete/reset notification cursors as a quick fix. Trading is not reset.
- Outbox retains at most 256 message parts / about 2 MiB / 24 hours. Older unsent
  notifications can expire; drops are recorded and logged locally. Large tables
  split into numbered cards (at most ten rows per table per card) to preserve
  all holdings and retained closing records within Feishu's 20 KB limit. Each
  card repeats the overall snapshot/subtotals, not a separate per-page balance.
  Pre-upgrade queued text messages still deliver in their original format.
  The trade ledger remains authoritative. `run --once` can exit before delivery;
  pending notifications wait for the next normal run.
- Configuration is read at startup. Invalid configuration disables only messaging
  with a redacted local error. On connection errors, the scanner continues. Check
  `status --format json` -> `feishu` for pending, expired/dropped counts, last
  successful send, error and next retry. Missing saved valuations stay unknown.
  The normal table-format `status` also shows notification enablement at the last
  scan, pending count, last successful send and error codes. It does not send a
  message or claim that old enablement means the worker is currently running.

Notify-test sends saved account information to the configured group. Replacing a
webhook sends any remaining queued notifications to the new destination on restart;
verify the target group before enabling. Backups should include the delivery receipt
to reduce duplicate sends, and protect the config file separately as a secret.
