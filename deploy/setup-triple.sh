#!/bin/sh
# Install V8.7 (latest) beside pinned V8.6 and V8.4 trees for parallel ledgers.
# Does NOT start services. Requires: run from a checkout of runtime-kit on the server.
#
# CLEAR_LEDGERS=1  wipe every /var/lib/runtime-kit/account-* directory first
#                  (services must already be stopped). Fresh init for v84/v86/v87.
set -eu

SOURCE=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
V84_COMMIT="${V84_COMMIT:-06b56ce}"
V86_COMMIT="${V86_COMMIT:-206cd64}"
CLEAR_LEDGERS="${CLEAR_LEDGERS:-0}"
RUNTIME_FILES="strategy_v82.py binance_ws.py feishu_card.py feishu_notify.py terminal_view.py request_limits.py"

if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root: sudo CLEAR_LEDGERS=1 sh deploy/setup-triple.sh" >&2
    exit 1
fi

for svc in runtime-kit.service runtime-kit-v86.service runtime-kit-v84.service; do
    ACTIVE=$(systemctl show --property=ActiveState --value "$svc" 2>/dev/null || printf '%s\n' inactive)
    case "$ACTIVE" in
        inactive|failed|'') ;;
        *)
            printf '%s\n' "Stop $svc before installing. Existing account data will be preserved unless CLEAR_LEDGERS=1." >&2
            exit 1
            ;;
    esac
done

install_pin() {
    commit=$1
    dest=$2
    install -d -o root -g root -m 0755 "$dest"
    TMP=$(mktemp -d)
    git -C "$SOURCE" archive --format=tar "$commit" | tar -x -C "$TMP"
    for f in $RUNTIME_FILES; do
        if [ -f "$TMP/$f" ]; then
            install -o root -g root -m 0644 "$TMP/$f" "$dest/$f"
        fi
    done
    # Drop files that do not exist in this pin (e.g. binance_ws.py on V8.4).
    for f in $RUNTIME_FILES; do
        if [ ! -f "$TMP/$f" ] && [ -e "$dest/$f" ]; then
            rm -f "$dest/$f"
        fi
    done
    printf '%s\n' "$commit" > "$dest/VERSION_PIN"
    chown root:root "$dest/VERSION_PIN"
    rm -rf "$TMP"
}

if [ "$CLEAR_LEDGERS" = "1" ]; then
    install -d -o runtime-kit -g runtime-kit -m 0700 /var/lib/runtime-kit
    find /var/lib/runtime-kit -mindepth 1 -maxdepth 1 -type d -name 'account-*' -exec rm -rf {} +
    printf '%s\n' "Cleared all /var/lib/runtime-kit/account-* ledgers."
fi

# 1) Latest code -> /opt/runtime-kit (V8.7) via normal installer
# setup.sh itself refuses if runtime-kit.service is active (already checked).
sh "$SOURCE/deploy/setup.sh"

# 2) Pinned trees
install_pin "$V86_COMMIT" /opt/runtime-kit-v86
install_pin "$V84_COMMIT" /opt/runtime-kit-v84

# 3) Fresh / missing ledgers (setup.sh already handles account-v87)
if [ ! -e /var/lib/runtime-kit/account-v86 ]; then
    runuser -u runtime-kit -- /usr/bin/python3 -B /opt/runtime-kit-v86/strategy_v82.py init --data-dir /var/lib/runtime-kit/account-v86
fi
if [ ! -e /var/lib/runtime-kit/account-v84 ]; then
    runuser -u runtime-kit -- /usr/bin/python3 -B /opt/runtime-kit-v84/strategy_v82.py init --data-dir /var/lib/runtime-kit/account-v84
fi

# 4) Triple systemd units (resource caps sized for 2-vCPU co-run)
install -o root -g root -m 0644 "$SOURCE/deploy/runtime-kit-system.service" /etc/systemd/system/runtime-kit.service
install -o root -g root -m 0644 "$SOURCE/deploy/runtime-kit-v86-system.service" /etc/systemd/system/runtime-kit-v86.service
install -o root -g root -m 0644 "$SOURCE/deploy/runtime-kit-v84-system.service" /etc/systemd/system/runtime-kit-v84.service
systemctl daemon-reload

printf '%s\n' "Triple install ready (not started)."
printf '%s\n' "  V8.7: systemctl start runtime-kit.service      -> account-v87"
printf '%s\n' "  V8.6: systemctl start runtime-kit-v86.service  -> account-v86 (pin $V86_COMMIT)"
printf '%s\n' "  V8.4: systemctl start runtime-kit-v84.service  -> account-v84 (pin $V84_COMMIT)"
