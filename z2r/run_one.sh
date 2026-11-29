#!/bin/bash
# One application-mix run: fresh VM -> per-tenant F2FS -> load -> all tenants start together ->
# Z2R stats snapshots at the start and end of the measurement window -> power off.
#
#   EXP=e1 SCHEME=Z2R MIX=4C1 REP=1 ./run_one.sh
#
#   SCHEME  BL-C CP PL BL-B Z2R Z2R-Online MU4 MU8 eZNS* eZNS*+M   (or BL-Cx2 / BL-Cx4: packing)
#   MIX     4C1..4C6 2C1..2C4 3C1..3C4, or a single tenant name (W1 R1 M1..M6) for alone runs
#   WARM / MEAS   warmup and measurement window, s (default 30 / 120)
#   LABELS  offline labels per slot (default: from results/labels/<MIX>.txt, written by
#           analyze.py from the BL-B run of the same mix; Z2R refuses to run without them)
#   GEOM    64g (4x4x4, 128 blocks) | 256g (8x8x4, 128 blocks)                 default 64g
#   Extra FEMU knobs pass through: INDEP KHOT KCOLD CKPT TICK_MS HOT_PCT INHERIT E11 ...
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=${ROOT:-/scratch/sml6844/Z2R_reCycle/runs}
QEMU_BIN=${QEMU_BIN:-/scratch/sml6844/Z2R_reCycle/bin/qemu-z2r}   # stable copy; rebuilds do not touch running VMs
GOLDEN=/scratch/sml6844/Z2R_reCycle/vm/z2r-golden.qcow2
KEY=/scratch/sml6844/image/femu_vm_key
: "${EXP:?}" "${SCHEME:?}" "${MIX:?}"
REP=${REP:-1}
WARM=${WARM:-30}
MEAS=${MEAS:-120}
PORT=${PORT:-18995}
GEOM=${GEOM:-64g}
CPUS=${CPUS:-0-31}

case $MIX in
4C1) T="W1 R1 M1 M2" ;; 4C2) T="M1 M2 M3 M4" ;; 4C3) T="M3 M4 M5 M6" ;; 4C4) T="M1 M2 M5 M6" ;;
4C5) T="W1 R1 M3 M4" ;; 4C6) T="W1 M1 M3 M5" ;;
2C1) T="R1 M4" ;; 2C2) T="W1 M5" ;; 2C3) T="M1 M2" ;; 2C4) T="M3 M6" ;;
3C1) T="R1 M2 M4" ;; 3C2) T="W1 M3 M5" ;; 3C3) T="M1 M3 M5" ;; 3C4) T="M2 M5 M6" ;;
W1|R1|M1|M2|M3|M4|M5|M6) T=$MIX ;;
PH) T="PH M1" ;;   # phase change: PH runs two benchmarks of (WARM+MEAS)/2 s each
# characterization (Sec. III): raw-zone fio tenants, 2 readers + 2 writers, hotness combinations
FH4) T="RD1 RD2 WR1 WR2"; FSPEC="R:520:hot,R:400:hot,W:200:hot,W:160:hot" ;;
FH2) T="RD1 RD2 WR1 WR2"; FSPEC="R:520:hot,R:400:cold,W:200:hot,W:160:cold" ;;
FH1) T="RD1 RD2 WR1 WR2"; FSPEC="R:520:cold,R:400:cold,W:200:hot,W:160:cold" ;;
FC4) T="RD1 RD2 WR1 WR2"; FSPEC="R:520:cold,R:400:cold,W:200:cold,W:160:cold" ;;
# E2 offered-load sweep: readers at iodepth FQD, writers rate-limited to WRATE MiB/s (= FQD/32 x 1024)
FS) T="RD1 RD2 WR1 WR2"; FSPEC="R:520:hot,R:400:hot,W:200:cold,W:160:cold" ;;
# tenant-count scaling: N raw-zone tenants, N/4 heavy writers, N/4 heavy readers, N/2 light readers
SC4|SC8|SC16)
	N=${MIX#SC}; T=""; FSPEC=""
	for ((i = 0; i < N; i++)); do
		if (( i < N / 4 )); then T+=" HW$i"; FSPEC+=",W:256:hot"
		elif (( i < N / 2 )); then T+=" HR$i"; FSPEC+=",R:256:hot"
		else T+=" LR$i"; FSPEC+=",R:256:cold"; fi
	done
	T=${T# }; FSPEC=${FSPEC#,}; NSLOTS=$N ;;
*) echo "unknown MIX $MIX" >&2; exit 2 ;;
esac
GMIX=""; i=0; for t in $T; do GMIX+="${GMIX:+,}$i:$t"; i=$((i + 1)); done

case $GEOM in
64g) DEV_MB=65536; NCH=4; NCHIP=4; NPL=4; NBLK=128; ZONE_MB=512; ZPS=32 ;;
256g) DEV_MB=262144; NCH=8; NCHIP=8; NPL=4; NBLK=128; ZONE_MB=2048; ZPS=32 ;;
*) echo "unknown GEOM" >&2; exit 2 ;;
esac
NSLOTS=${NSLOTS:-4}
if (( NSLOTS != 4 )); then ZPS=$((128 / NSLOTS)); fi   # 64g: 128 zones
NZ=$ZPS; PACK=1; ONLINE=${ONLINE:-0}; MU=4
case $SCHEME in
BL-C) SID=1 ;; CP) SID=2 ;; PL) SID=3 ;; BL-B) SID=4 ;; Z2R) SID=5 ;; Z2R-Online) SID=5; ONLINE=1 ;;
MU4) SID=6; MU=4 ;; MU8) SID=6; MU=8 ;; 'eZNS*') SID=7 ;; 'eZNS*+M') SID=8 ;;
BL-Cx2) SID=1; PACK=2 ;; BL-Cx4) SID=1; PACK=4 ;;
*) echo "unknown SCHEME $SCHEME" >&2; exit 2 ;;
esac
if (( PACK > 1 )); then
	# n tenants share one channel's zones: slot s uses zones [(s/n)*ZPS + (s%n)*ZPS/n, +ZPS/n) of
	# the device as seen by the BL-C mapping; on the host side they still get dm ranges of ZPS/n zones
	NZ=$((ZPS / PACK))
fi
if [[ $SID == 5 || $SID == 8 ]] && [[ $ONLINE == 0 ]]; then
	LABELS=${LABELS:-$(cat "$ROOT/labels/$GEOM${LABELSET:+-$LABELSET}/$MIX.txt" 2>/dev/null)}
	[[ -n $LABELS ]] || { echo "no offline labels for $MIX (run BL-B first)" >&2; exit 2; }
fi
[[ $SID == 8 ]] && LABELS=${LABELS:-$(cat "$ROOT/labels/$GEOM${LABELSET:+-$LABELSET}/$MIX.txt" 2>/dev/null)}

# VTAG names a parameter variant: results go to <SCHEME>@<VTAG>
RUN_DIR="$ROOT/$EXP/${SCHEME}${VTAG:+@$VTAG}/$MIX/r$REP"
if [[ -f $RUN_DIR/status && $(cat "$RUN_DIR/status") == ok && -z ${FORCE:-} ]]; then echo "skip $RUN_DIR"; exit 0; fi
mkdir -p "$RUN_DIR" && cd "$RUN_DIR" || exit 1
rm -rf status samples out; mkdir -p samples
mem_avail=$(awk '/^MemAvailable:/ {print int($2/1024)}' /proc/meminfo)
(( mem_avail > DEV_MB + 20480 )) || { echo "not enough host memory ($mem_avail MiB)" >&2; echo nomem > status; exit 3; }
cat > config.env <<EOF
EXP=$EXP
SCHEME=$SCHEME
VTAG=${VTAG:-}
MIX=$MIX
TENANTS="$T"
REP=$REP
WARM=$WARM
MEAS=$MEAS
GEOM=$GEOM
SID=$SID
ONLINE=$ONLINE
PACK=$PACK
MU=$MU
LABELS=${LABELS:-}
NSLOTS=$NSLOTS
EXTRA="INDEP=${INDEP:-0} KHOT=${KHOT:-4} KCOLD=${KCOLD:-4} CKPT=${CKPT:-1024} TICK_MS=${TICK_MS:-5000} HOT_PCT=${HOT_PCT:-150} INHERIT=${INHERIT:-0} ELASTIC=${ELASTIC:-0} ADAPTK=${ADAPTK:-0} L2CHIP=${L2CHIP:-0} JITBUS=${JITBUS:-0} MPORDER=${MPORDER:-0} PROPCOLS=${PROPCOLS:-0} OGROUP=${OGROUP:-1} RSTAWARE=${RSTAWARE:-0} ELASTIC2=${ELASTIC2:-0} ELASTIC3=${ELASTIC3:-0} ELASTIC4=${ELASTIC4:-0} RDGUARD=${RDGUARD:-0} DEFCR=${DEFCR:-0} RDSIDE=${RDSIDE:-0} RSTNR=${RSTNR:-0} RDGCROSS=${RDGCROSS:-0} RSTLIM=${RSTLIM:-0} FASTUP=${FASTUP:-0} RD_PCT=${RD_PCT:-100} E11=${E11:-0} RD_US=${RD_US:-60} WR_US=${WR_US:-600} ER_US=${ER_US:-6000}"
GIT_REV=$(git -C "$HERE" rev-parse --short HEAD)$(git -C "$HERE" diff --quiet HEAD -- ../hw/femu || echo -dirty)
HOST_LOAD="$(cut -d' ' -f1-3 /proc/loadavg)"
STARTED=$(date -Is)
EOF

OVERLAY=$RUN_DIR/os.qcow2
qemu-img create -q -f qcow2 -F qcow2 -b "$GOLDEN" "$OVERLAY" || exit 1
truncate -s $((ZONE_MB * 8))M meta.img
QPID=
cleanup() {
	if [[ -n $QPID ]] && kill -0 "$QPID" 2>/dev/null; then kill "$QPID"; sleep 2; kill -9 "$QPID" 2>/dev/null; fi
	rm -f "$OVERLAY" meta.img
	[[ -f femu.log ]] && gzip -f femu.log
}
trap cleanup EXIT

env QEMU_BIN="$QEMU_BIN" OSIMGF="$OVERLAY" METAIMG="$RUN_DIR/meta.img" PORT="$PORT" SCHEME=$SID \
	DEV_MB=$DEV_MB NCH=$NCH NCHIP=$NCHIP NPL=$NPL NBLK=$NBLK ZONE_MB=$ZONE_MB ONLINE=$ONLINE PACK=$PACK MU=$MU \
	LABELS="${LABELS:-}" NSLOTS=$NSLOTS STATS="$RUN_DIR/z2r_stats.txt" VM_SMP=${VM_SMP:-16} VM_MEM=${VM_MEM:-8G} \
	taskset -c "$CPUS" "$HERE/launch_z2r.sh" > femu.log 2>&1 < /dev/null &
QPID=$!

SSH_OPTS=(-i "$KEY" -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5)
vssh() { ssh "${SSH_OPTS[@]}" -p "$PORT" femu@127.0.0.1 "$@"; }
for i in $(seq 1 200); do
	kill -0 "$QPID" 2>/dev/null || { echo boot_failed > status; exit 1; }
	vssh true 2>/dev/null && break
	sleep 3
done
# filebench built on the host without _FORTIFY_SOURCE (the image's build aborts with
# "buffer overflow detected" while creating filesets)
scp -q "${SSH_OPTS[@]}" -P "$PORT" "$HERE/guest/tenants.py" /scratch/sml6844/Z2R_reCycle/bin/filebench femu@127.0.0.1: || { echo scp_failed > status; exit 1; }
vssh 'sudo install -m755 filebench /usr/local/bin/filebench' || { echo scp_failed > status; exit 1; }
t0=$(date +%s)
if [[ -n ${FSPEC:-} ]]; then
	vssh "echo mq-deadline | sudo tee /sys/block/nvme0n1/queue/scheduler" > setup.log 2>&1
	t1=$(date +%s)
	vssh "python3 tenants.py fio4 --spec $FSPEC --dur $((WARM + MEAS + 5)) --zps $ZPS --qd ${FQD:-32} --rrate ${RRATE:-16000} --wrate ${WRATE:-100}" > start.log 2>&1 || { echo start_failed > status; exit 1; }
else
vssh "python3 tenants.py setup --mix $GMIX --zps $ZPS --nz $NZ --meta-mib $((ZONE_MB * 2))" > setup.log 2>&1 || { echo setup_failed > status; exit 1; }
vssh "python3 tenants.py load --mix $GMIX" > load.log 2>&1 || { echo load_failed > status; exit 1; }
t1=$(date +%s)
cp z2r_stats.txt snap_load.txt
vssh "python3 tenants.py start --mix $GMIX --dur $((WARM + MEAS + 5))" > start.log 2>&1 || { echo start_failed > status; exit 1; }
fi
ts=$(date +%s)
sleep "$WARM"
cp z2r_stats.txt snap_w0.txt
for k in $(seq 5 5 "$MEAS"); do sleep 5; cp z2r_stats.txt "samples/s$k.txt"; done
cp z2r_stats.txt snap_w1.txt
vssh "python3 tenants.py wait --timeout ${WAIT_TIMEOUT:-60}" > app.log 2>&1
scp -q -r "${SSH_OPTS[@]}" -P "$PORT" femu@127.0.0.1:out ./out 2>/dev/null
t2=$(date +%s)
vssh 'sudo poweroff' 2>/dev/null
for i in $(seq 1 20); do kill -0 "$QPID" 2>/dev/null || break; sleep 1; done
echo "T_SETUP_LOAD=$((t1 - t0))" >> config.env
echo "T_RUN=$((t2 - ts))" >> config.env
echo "FINISHED=$(date -Is)" >> config.env
python3 "$HERE/analyze.py" run "$RUN_DIR" > analyze.log 2>&1 && echo ok > status || echo analyze_failed > status
cat status
