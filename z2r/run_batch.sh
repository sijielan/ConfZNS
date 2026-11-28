#!/bin/bash
# Run a job list one VM at a time. Each line: EXP SCHEME MIX REP [VAR=value ...]; '#' comments.
# Finished runs (status ok) are skipped, so a batch can be restarted.
#   ./run_batch.sh jobs/p0.txt >> /scratch/sml6844/Z2R_reCycle/runs/batch.log 2>&1 &
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
JOBS=$1
n=0
while read -r exp scheme mix rep rest; do
	[[ -z ${exp:-} || $exp == \#* ]] && continue
	n=$((n + 1))
	echo "$(date -Is) start #$n $exp $scheme $mix r$rep $rest"
	env $rest EXP="$exp" SCHEME="$scheme" MIX="$mix" REP="$rep" "$HERE/run_one.sh" < /dev/null
	echo "$(date -Is) end   #$n $exp $scheme $mix r$rep -> $?"
done < "$JOBS"
echo "$(date -Is) batch done ($n jobs)"
