#!/bin/sh
# Ubuntu/Debian systemd host. Installs files, but never starts the worker.
set -eu

if [ "$(id -u)" -ne 0 ]; then
    printf '%s\n' 'Run this installer with sudo.' >&2
    exit 1
fi
/usr/bin/python3 -c 'import sys; assert sys.version_info >= (3, 9), "Python 3.9+ required"'
command -v systemctl >/dev/null
SYSTEMD_VERSION=$(systemctl --version | awk 'NR == 1 {print $2}')
case "$SYSTEMD_VERSION" in
    ''|*[!0-9]*) printf '%s\n' 'Cannot identify systemd version.' >&2; exit 1 ;;
esac
if [ "$SYSTEMD_VERSION" -lt 245 ]; then
    printf '%s\n' 'systemd 245+ is required for an isolated journal.' >&2
    exit 1
fi
SOURCE=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
SERVICE=runtime-kit.service
ACTIVE=$(systemctl show --property=ActiveState --value "$SERVICE")
case "$ACTIVE" in
    inactive|failed|'') ;;
    *) printf '%s\n' 'Stop runtime-kit.service before upgrading. Existing account data will be preserved.' >&2; exit 1 ;;
esac
if ! id runtime-kit >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin runtime-kit
fi
if [ "$(id -u runtime-kit)" -eq 0 ]; then
    printf '%s\n' 'Refusing a privileged runtime-kit account.' >&2
    exit 1
fi
case " $(id -nG runtime-kit) " in
    *' sudo '*|*' wheel '*|*' root '*) printf '%s\n' 'Remove privileged groups from runtime-kit first.' >&2; exit 1 ;;
esac
getent group runtime-kit >/dev/null
install -d -o root -g root -m 0755 /opt/runtime-kit
install -d -o runtime-kit -g runtime-kit -m 0700 /var/lib/runtime-kit
for file in strategy_v82.py terminal_view.py request_limits.py feishu_notify.py feishu_card.py binance_ws.py binance_live.py live_v91.py; do
    install -o root -g root -m 0644 "$SOURCE/$file" "/opt/runtime-kit/$file"
done
if [ -L /etc/runtime-kit ]; then
    printf '%s\n' 'Refusing a symlinked configuration directory.' >&2
    exit 1
fi
install -d -o root -g runtime-kit -m 0750 /etc/runtime-kit
if [ -L /etc/runtime-kit/feishu.json ] || { [ -e /etc/runtime-kit/feishu.json ] && [ ! -f /etc/runtime-kit/feishu.json ]; }; then
    printf '%s\n' 'Feishu configuration must be a regular file, not a symlink.' >&2
    exit 1
fi
if [ ! -e /etc/runtime-kit/feishu.json ]; then
    install -o root -g runtime-kit -m 0640 "$SOURCE/deploy/feishu.example.json" /etc/runtime-kit/feishu.json
fi
chown root:runtime-kit /etc/runtime-kit/feishu.json
chmod 0640 /etc/runtime-kit/feishu.json
if [ ! -e /var/lib/runtime-kit/account-v91 ]; then
    runuser -u runtime-kit -- /usr/bin/python3 -B /opt/runtime-kit/strategy_v82.py init --data-dir /var/lib/runtime-kit/account-v91
else
    runuser -u runtime-kit -- /usr/bin/python3 -B /opt/runtime-kit/strategy_v82.py status --data-dir /var/lib/runtime-kit/account-v91 --format json
fi
install -o root -g root -m 0644 "$SOURCE/deploy/runtime-kit-system.service" /etc/systemd/system/runtime-kit.service
install -d -o root -g root -m 0755 /etc/systemd/journald@runtime-kit.conf.d
install -o root -g root -m 0644 "$SOURCE/deploy/journal-limits.conf" /etc/systemd/journald@runtime-kit.conf.d/limits.conf
systemctl daemon-reload
systemctl try-restart systemd-journald@runtime-kit.service
printf '%s\n' 'Installed; not started or enabled. Review deploy/OPERATIONS.md, then explicitly enable/start the service.'
