#!/bin/bash
# Launch one FEMU ZNS VM with a Z2R mapping scheme. Foreground; FEMU log -> stdout,
# guest console -> ./console.log, Z2R stats -> $STATS (rewritten every 0.5 s).
#
# Required env: QEMU_BIN OSIMGF METAIMG PORT SCHEME DEV_MB NBLK
# Optional env: ZONE_MB(512) NCH(4) NCHIP(4) NPL(4) BLK_MB(8) RD_US(60) WR_US(600) ER_US(6000)
#   XFER(800 MB/s) INDEP(0) ONLINE(0) INHERIT(0) KHOT(4) KCOLD(4) EZNS_S(16) CKPT(1024)
#   TICK_MS(5000) HOT_PCT(150) PACK(1) MU(4) LABELS("") STATS(./z2r_stats.txt) E11(0)
#   VM_SMP(16) VM_MEM(8G)
set -u
b() { [[ ${1:-0} == 1 || ${1:-0} == on ]] && echo on || echo off; }
OPTS="-device femu,devsz_mb=${DEV_MB},femu_mode=3,lba_index=${LBA_INDEX:-3},mlock=off,multipoller_enabled=0,queues=16"
OPTS+=",zns_zone_mb=${ZONE_MB:-512},z2r_scheme=${SCHEME}"
OPTS+=",z2r_nch=${NCH:-4},z2r_nchip=${NCHIP:-4},z2r_npl=${NPL:-4},z2r_nblk=${NBLK},z2r_blk_mb=${BLK_MB:-8}"
OPTS+=",z2r_rd_us=${RD_US:-60},z2r_wr_us=${WR_US:-600},z2r_er_us=${ER_US:-6000},z2r_xfer_mbps=${XFER:-800}"
OPTS+=",z2r_indep_plane=$(b ${INDEP:-0}),z2r_online=$(b ${ONLINE:-0}),z2r_inherit=$(b ${INHERIT:-0}),z2r_e11=$(b ${E11:-0}),z2r_verify=$(b ${VERIFY:-0}),z2r_elastic=$(b ${ELASTIC:-0}),z2r_adaptk=$(b ${ADAPTK:-0}),z2r_l2chip=$(b ${L2CHIP:-0}),z2r_jit_bus=$(b ${JITBUS:-0}),z2r_mporder=$(b ${MPORDER:-0}),z2r_propcols=$(b ${PROPCOLS:-0})"
OPTS+=",z2r_k_hot=${KHOT:-4},z2r_k_cold=${KCOLD:-4},z2r_ezns_s=${EZNS_S:-16},z2r_ckpt=${CKPT:-1024}"
OPTS+=",z2r_tick_ms=${TICK_MS:-5000},z2r_hot_pct=${HOT_PCT:-150},z2r_pack=${PACK:-1},z2r_mu=${MU:-4},z2r_rd_pct=${RD_PCT:-100},z2r_ogroup=${OGROUP:-1},z2r_nslots=${NSLOTS:-4},z2r_rstaware=$(b ${RSTAWARE:-0}),z2r_elastic2=$(b ${ELASTIC2:-0}),z2r_elastic3=$(b ${ELASTIC3:-0}),z2r_elastic4=$(b ${ELASTIC4:-0}),z2r_rdguard=${RDGUARD:-0},z2r_defcr=$(b ${DEFCR:-0}),z2r_rdside=$(b ${RDSIDE:-0}),z2r_rstnr=$(b ${RSTNR:-0}),z2r_rdg_cross=$(b ${RDGCROSS:-0}),z2r_rst_lim_mb=${RSTLIM:-0},z2r_fastup=$(b ${FASTUP:-0})"
OPTS+=",z2r_stats=${STATS:-$PWD/z2r_stats.txt}"
[[ -n ${LABELS:-} ]] && OPTS+=",z2r_labels=${LABELS//,//}"
echo "$OPTS"
exec "$QEMU_BIN" -L "${BIOS_DIR:-/scratch/sml6844/Z2R_reCycle/gitCode/ConfZNS/build-femu/pc-bios}" -name "Z2R-$PORT" -enable-kvm -cpu host -smp "${VM_SMP:-16}" -m "${VM_MEM:-8G}" \
    -device virtio-scsi-pci,id=scsi0 \
    -device scsi-hd,drive=hd0 -drive file="$OSIMGF",if=none,aio=threads,cache=none,format=qcow2,id=hd0 \
    -device scsi-hd,drive=hd1,logical_block_size=4096,physical_block_size=4096 -drive file="$METAIMG",if=none,aio=threads,cache=none,format=raw,id=hd1 \
    $OPTS \
    -net user,hostfwd=tcp:127.0.0.1:${PORT}-:22 -net nic,model=virtio \
    -display none -serial file:./console.log -monitor none
