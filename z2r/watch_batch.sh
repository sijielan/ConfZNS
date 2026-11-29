#!/bin/bash
# Emit one line per failed run, a progress line every 10 finished runs, and BATCH DONE.
L=${1:-/scratch/sml6844/Z2R_reCycle/runs2/all.log}
R=${2:-/scratch/sml6844/Z2R_reCycle/runs2}
declare -A seen
for st in $(find $R -name status 2>/dev/null); do seen[$st]=1; done
n=0
d0=$(grep -c 'batch done' "$L" 2>/dev/null)
while true; do
	for st in $(find $R -name status 2>/dev/null); do
		[[ -n ${seen[$st]:-} ]] && continue
		seen[$st]=1; n=$((n + 1))
		s=$(cat "$st")
		[[ $s != ok ]] && echo "FAIL ${st%/status}: $s"
		(( n % 5 == 0 )) && echo "progress: $n new runs finished; last ${st%/status}"
	done
	(( $(grep -c 'batch done' "$L" 2>/dev/null) > d0 )) && { echo "BATCH DONE ($n runs)"; exit 0; }
	sleep 20
done
