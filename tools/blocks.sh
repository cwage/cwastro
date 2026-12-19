#!/usr/bin/env bash
# Run capture.py through a list of filter blocks, one after another, on the
# target the scope is already tracking.
#   blocks.sh NAME EXPOSURE GAIN OFFSET SLOT:LABEL:UNTIL [SLOT:LABEL:UNTIL ...]
#   blocks.sh ngc7000 60 200 50 6:SII:19:50 5:OIII:20:17
# It first waits for any capture already running to finish (touch
# ~/frames/STOP to end that one after its frame in hand). The last line it
# prints, and adds to the folder's capture.log, is "all blocks done".
# Dithers through PHD2 before every 2nd frame of a block; DITHER=N changes how
# often (0: never) and DITHER_PIXELS the largest step (guide-camera pixels).
set -u
name=$1; exposure=$2; gain=$3; offset=$4; shift 4
dither=${DITHER:-2}; dither_pixels=${DITHER_PIXELS:-3}
cd "$(dirname "$0")" || exit 1
# Only a process running capture.py itself, not any shell that names it.
while pgrep -f '^[^ ]*python3? [^ ]*capture\.py( |$)' > /dev/null; do sleep 2; done
for block in "$@"; do
  slot=${block%%:*}; rest=${block#*:}; label=${rest%%:*}; until=${rest#*:}
  ./capture.py "$name" --slot "$slot" --label "$label" --exposure "$exposure" \
    --gain "$gain" --offset "$offset" --until "$until" \
    --dither "$dither" --dither-pixels "$dither_pixels" || break
done
folder=$HOME/frames/$(date -d '12 hours ago' +%F)/$name
echo "$(date +%T) all blocks done" | tee -a "$folder/capture.log"
