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

The installer only installs and initializes missing data. Starting is a separate
explicit command. The `runtime-kit` account has no login shell; code is root-owned
in `/opt/runtime-kit`, data is in `/var/lib/runtime-kit/account` (mode 0700).
Do not give it credentials or access to another application's files. Avoid
reusing an existing privileged user named `runtime-kit`.

## Inspect And Stop

```sh
sudo systemctl status runtime-kit.service
sudo journalctl --namespace=runtime-kit -u runtime-kit.service -n 80 --no-pager
sudo -u runtime-kit python3 -B /opt/runtime-kit/strategy_v82.py status --data-dir /var/lib/runtime-kit/account
sudo -u runtime-kit python3 -B /opt/runtime-kit/strategy_v82.py events --data-dir /var/lib/runtime-kit/account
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
# Back up /var/lib/runtime-kit/account now, including event-history/.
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
