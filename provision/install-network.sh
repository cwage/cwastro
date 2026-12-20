#!/usr/bin/env bash
# Wi-Fi that recovers by itself, and a system log that survives reboots.
# Run on the Pi (it asks sudo for the system steps). Safe to run again.
#   install-network.sh [WIFI_CONNECTION_NAME]   (default: the saved Wi-Fi profile)
# First run 2026-12-20 on Raspberry Pi OS trixie, after the box dropped off the
# Wi-Fi twice in one night and stayed off until power-cycled.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
conn=${1:-$(nmcli -t -f NAME,TYPE connection show | awk -F: '$2 == "802-11-wireless" {print $1; exit}')}
[ -n "$conn" ] || { echo "no saved Wi-Fi connection found; give its name" >&2; exit 1; }

# 1. Keep the journal on the card (capped at 200 MB).
sudo install -d /etc/systemd/journald.conf.d
sudo install -m 644 "$here/config/journald-persistent.conf" /etc/systemd/journald.conf.d/50-cwastro-persistent.conf
sudo systemctl restart systemd-journald
# After a restart journald keeps writing to /run until asked to move to /var
# (at boot systemd-journal-flush.service asks); ask now.
sudo journalctl --flush

# 2. NetworkManager: never give up reconnecting (0 = forever; the default gives
#    up after 4 tries), and no Wi-Fi power saving (2 = off). This rewrites the
#    saved profile without dropping the link; it applies from the next connect.
sudo nmcli connection modify "$conn" connection.autoconnect-retries 0 802-11-wireless.powersave 2

# 3. The watchdog: every minute, reconnect if the router stops answering.
sudo install -m 755 "$here/tools/wifi-watchdog.sh" /usr/local/sbin/cwastro-wifi-watchdog
sudo install -m 644 "$here/systemd/wifi-watchdog.service" "$here/systemd/wifi-watchdog.timer" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wifi-watchdog.timer

echo "--- installed"
systemctl is-active wifi-watchdog.timer
nmcli -f connection.autoconnect-retries,802-11-wireless.powersave connection show "$conn"
journalctl --disk-usage
