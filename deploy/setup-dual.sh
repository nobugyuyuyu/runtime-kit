#!/bin/sh
# Install V8.7 (latest) beside a pinned V8.6 code tree so both ledgers can run.
# Does NOT start services. Requires: run from a checkout of runtime-kit on the server.
set -eu

SOURCE=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
V86_COMMIT="${V86_COMMIT:-206cd64}"

if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root: sudo sh deploy/setup-dual.sh" >&2
    exit 1
fi

# 1) Latest code -> /opt/runtime-kit (V8.7) via normal installer
sh "$SOURCE/deploy/setup.sh"

# 2) Pinned V8.6 tree -> /opt/runtime-kit-v86
install -d -o root -g root -m 0755 /opt/runtime-kit-v86
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
git -C "$SOURCE" archive --format=tar "$V86_COMMIT" | tar -x -C "$TMP"
# Keep only the runtime files the worker needs (same set setup.sh installs).
for f in strategy_v82.py binance_ws.py feishu_card.py feishu_notify.py terminal_view.py request_limits.py; do
    if [ -f "$TMP/$f" ]; then
        install -o root -g root -m 0644 "$TMP/$f" /opt/runtime-kit-v86/"$f"
    fi
done
# Optional: copy deploy marker
printf '%s\n' "$V86_COMMIT" > /opt/runtime-kit-v86/VERSION_PIN
chown root:root /opt/runtime-kit-v86/VERSION_PIN

# 3) Ensure isolated ledgers
if [ ! -e /var/lib/runtime-kit/account-v86 ]; then
    runuser -u runtime-kit -- /usr/bin/python3 -B /opt/runtime-kit-v86/strategy_v82.py init --data-dir /var/lib/runtime-kit/account-v86
fi
if [ ! -e /var/lib/runtime-kit/account-v87 ]; then
    runuser -u runtime-kit -- /usr/bin/python3 -B /opt/runtime-kit/strategy_v82.py init --data-dir /var/lib/runtime-kit/account-v87
fi

# 4) Dual systemd units
install -o root -g root -m 0644 "$SOURCE/deploy/runtime-kit-system.service" /etc/systemd/system/runtime-kit.service
install -o root -g root -m 0644 "$SOURCE/deploy/runtime-kit-v86-system.service" /etc/systemd/system/runtime-kit-v86.service
systemctl daemon-reload

printf '%s\n' "Dual install ready (not started)."
printf '%s\n' "  V8.7: systemctl start runtime-kit.service      -> account-v87"
printf '%s\n' "  V8.6: systemctl start runtime-kit-v86.service  -> account-v86 (pin $V86_COMMIT)"
