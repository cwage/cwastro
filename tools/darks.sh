#!/usr/bin/env bash
# Take dark frames with the main camera, scope capped, after the sensor has
# settled at the set point.
#   darks.sh TEMP GAIN OFFSET SLOT EXP:COUNT [EXP:COUNT ...]
#   darks.sh -10 200 50 7 60:40 10:30
# Turn on 12 V output 1 (the cooler's supply) and the cooler first; this sets
# the target temperature and waits until the sensor has read within 0.3 C of
# it for two minutes. SLOT puts a narrowband filter in front of the sensor
# to block any light the cap lets past. Frames go through capture.py --dark
# into ~/frames/<evening>/darks/; the last log line is "all darks done".
set -euo pipefail
cd "$(dirname "$0")"
temp=$1 gain=$2 offset=$3 slot=$4; shift 4
cam="ZWO CCD ASI1600MM Pro"
say() { echo "$(date +%H:%M:%S) $*"; }

indi_setprop "$cam.CCD_TEMPERATURE.CCD_TEMPERATURE_VALUE=$temp"
say "waiting for the sensor to settle at $temp C"
steady=0
for _ in $(seq 1 180); do
  now=$(indi_getprop -1 "$cam.CCD_TEMPERATURE.CCD_TEMPERATURE_VALUE" || echo nan)
  if python3 -c "import sys; sys.exit(0 if abs($now - ($temp)) <= 0.3 else 1)"; then
    steady=$((steady + 1))
  else
    steady=0
  fi
  [ "$steady" -ge 12 ] && break
  sleep 10
done
[ "$steady" -ge 12 ] || { say "FAILED: sensor did not settle at $temp C (last $now C)"; exit 1; }
say "settled at $now C, cooler $(indi_getprop -1 "$cam.CCD_COOLER_POWER.CCD_COOLER_VALUE")%"

for block in "$@"; do
  exp=${block%%:*} count=${block##*:}
  python3 capture.py darks --dark --slot "$slot" --gain "$gain" --offset "$offset" --exposure "$exp" --count "$count"
done
say "all darks done"
