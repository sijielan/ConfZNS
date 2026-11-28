#!/bin/bash
# Boot (up) or stop (down) a throwaway FEMU VM in the current directory, for pipeline tests.
# up: env as launch_z2r.sh (SCHEME DEV_MB NBLK ...), PORT default 18991.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
PORT=${PORT:-18991}
case $1 in
up)
	[[ -f qemu.pid ]] && kill "$(cat qemu.pid)" 2>/dev/null && sleep 2
	rm -f os.qcow2; qemu-img create -q -f qcow2 -F qcow2 -b /scratch/sml6844/Z2R_reCycle/vm/z2r-golden.qcow2 os.qcow2
	rm -f meta.img; truncate -s 4G meta.img
	QEMU_BIN=${QEMU_BIN:-$HERE/../build-femu/qemu-system-x86_64} OSIMGF=$PWD/os.qcow2 METAIMG=$PWD/meta.img PORT=$PORT \
		STATS=$PWD/z2r_stats.txt nohup "$HERE/launch_z2r.sh" > femu.log 2>&1 &
	echo $! > qemu.pid
	for i in $(seq 1 100); do
		SSH_PORT=$PORT /scratch/sml6844/image/vm-ssh true 2>/dev/null && { echo up; exit 0; }
		kill -0 "$(cat qemu.pid)" 2>/dev/null || { echo died; tail femu.log; exit 1; }
		sleep 3
	done; echo timeout; exit 1 ;;
down)
	SSH_PORT=$PORT timeout 20 /scratch/sml6844/image/vm-ssh 'sudo poweroff' 2>/dev/null
	sleep 3; kill "$(cat qemu.pid)" 2>/dev/null; rm -f qemu.pid os.qcow2 meta.img ;;
esac
