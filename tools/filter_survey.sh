#!/usr/bin/env bash
# A few frames through every filter on whatever the scope is pointing at, to
# compare focus, sky level and star colours between the slots.
#   filter_survey.sh [NAME] [FRAMES_PER_FILTER]
# Frames go to ~/frames/<evening>/NAME/ (default "filters"); then run
# filter_compare.py on that folder. Slots 5 and 6 are labelled by number: which
# is SII and which OIII is what the comparison is for.
set -u
name=${1:-filters}
n=${2:-3}
cd "$(dirname "$0")"
run() { ./capture.py "$name" --slot "$1" --label "$2" --exposure "$3" --gain "$4" --offset "$5" --count "$n"; }
run 1 L 20 139 21
run 2 R 30 139 21
run 3 G 30 139 21
run 4 B 30 139 21
run 5 slot5 60 200 50
run 6 slot6 60 200 50
run 7 Ha 60 200 50
echo "$(date +%T) survey done"
