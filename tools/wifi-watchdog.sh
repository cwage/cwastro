#!/usr/bin/env bash
# Reconnect the Wi-Fi when the router stops answering. Run every minute as root
# by wifi-watchdog.timer; installed as /usr/local/sbin/cwastro-wifi-watchdog by
# provision/install-network.sh. It never reboots: that would end a capture run.
#
# On 2026-12-19 the box dropped off the Wi-Fi twice (9:20 PM, 11:02 PM) and
# came back only when power-cycled, over 4 hours the second time, while it went
# on imaging offline. The cause was lost with the volatile journal.
#
# Escalates with the number of failed checks in a row (one a minute):
#   2: bring the connection up again
#   4: switch the Wi-Fi radio off and on
#   6, 12, then every 30: reload the Wi-Fi driver (brcmfmac)
# Every failed check is logged (journal tag wifi-watchdog) with the link state
# and the driver's latest kernel messages, so the next drop leaves evidence.
set -u
state=/run/cwastro-wifi-watchdog
mkdir -p "$state"
gw=$(ip route show default | awk '{print $3; exit}')
if [ -n "$gw" ]; then
  echo "$gw" > /var/lib/cwastro-wifi-watchdog.gw
else
  gw=$(cat /var/lib/cwastro-wifi-watchdog.gw 2>/dev/null || true)
fi
fails=$(cat "$state/fails" 2>/dev/null || echo 0)
if [ -n "$gw" ] && ping -c 3 -W 3 "$gw" > /dev/null 2>&1; then
  if [ "$fails" -gt 0 ]; then
    logger -t wifi-watchdog "router $gw answering again after $fails failed checks"
  fi
  echo 0 > "$state/fails"
  exit 0
fi
fails=$((fails + 1))
echo "$fails" > "$state/fails"
conn=$(nmcli -g GENERAL.CONNECTION device show wlan0 2>/dev/null)
if [ -z "$conn" ]; then
  conn=$(nmcli -t -f NAME,TYPE connection show | awk -F: '$2 == "802-11-wireless" {print $1; exit}')
fi
logger -t wifi-watchdog "router ${gw:-unknown} not answering (check $fails); wlan0 $(nmcli -g GENERAL.STATE device show wlan0 2>/dev/null), connection ${conn:-none}"
dmesg | grep -i -E 'brcmf|wlan0' | tail -5 | logger -t wifi-watchdog
if [ "$fails" -eq 2 ]; then
  logger -t wifi-watchdog "bringing up $conn"
  nmcli connection up "$conn" > /dev/null 2>&1
elif [ "$fails" -eq 4 ]; then
  logger -t wifi-watchdog "Wi-Fi radio off and on"
  nmcli radio wifi off; sleep 5; nmcli radio wifi on
elif [ "$fails" -eq 6 ] || [ "$fails" -eq 12 ] || [ $((fails % 30)) -eq 0 ]; then
  logger -t wifi-watchdog "reloading the Wi-Fi driver"
  modprobe -r brcmfmac_cyw brcmfmac; sleep 3; modprobe brcmfmac
fi
