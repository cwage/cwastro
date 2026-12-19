#!/usr/bin/env bash
# Run capture.py through a list of filter blocks, one after another, on the
# target the scope is already tracking.
#   blocks.sh NAME EXPOSURE GAIN OFFSET SLOT:LABEL:UNTIL [SLOT:LABEL:UNTIL ...]
#   blocks.sh ngc7000 60 200 50 6:SII:19:50 5:OIII:20:17
# It first waits for any capture already running to finish (touch
# ~/frames/STOP to end that one after its frame in hand). The last line it
# prints, and adds to the folder's capture.log, is "all blocks done".
set -u
name=$1; exposure=$2; gain=$3; offset=$4; shift 4
cd "$(dirname "$0")"
while pgrep -f "[c]apture.py" > /dev/null; do sleep 2; done
for block in "$@"; do
  slot=${block%%:*}; rest=${block#*:}; label=${rest%%:*}; until=${rest#*:}
  ./capture.py "$name" --slot "$slot" --label "$label" --exposure "$exposure" \
    --gain "$gain" --offset "$offset" --until "$until" || break
done
folder=$HOME/frames/$(date -d '12 hours ago' +%F)/$name
echo "$(date +%T) all blocks done" | tee -a "$folder/capture.log"
