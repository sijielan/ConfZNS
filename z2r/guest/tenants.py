#!/usr/bin/env python3
"""Guest-side tenant driver for the Z2R experiments.

Every tenant slot s owns zones [s*ZPS, s*ZPS + NZ) of /dev/nvme0n1 (dm-linear zt<s>) and its
own F2FS, whose metadata lives on a 1 GiB slice of /dev/sdb (dm-linear mt<s>). The device
attributes all I/O of slot s to that tenant, including F2FS reclamation.

  tenants.py setup  --mix 0:W1,1:R1,2:M1,3:M2 [--zps 32] [--nz 32]
  tenants.py load   --mix ...          # preload phase (not measured)
  tenants.py start  --mix ... --dur S  # start all tenants in the background, return at once
  tenants.py wait                      # wait for all tenants, print a JSON summary per tenant
  tenants.py fio4   ...                # raw-zone fio tenants (characterization), see below
"""
import argparse, json, os, re, signal, subprocess, sys, time

OUT = '/home/femu/out'
META_MIB = 1024  # per-tenant metadata slice; must be a multiple of the zone size (--meta-mib)

# Table III. footprints in MiB. db_bench values are 1000 B, keys 16 B.
WL = {
    'W1': dict(kind='db', fp=2048, bench='fillrandom', num=2_000_000, threads=1, load=None),
    'R1': dict(kind='db', fp=4096, bench='readrandom', num=4_000_000, threads=8, load='fillseq'),
    'M1': dict(kind='fio', fp=200, mix=50),
    'M2': dict(kind='fio', fp=300, mix=80),
    'M3': dict(kind='db', fp=1024, bench='readrandomwriterandom', rw=50, num=1_000_000, threads=8, load='fillseq'),
    'M4': dict(kind='db', fp=4096, bench='readrandomwriterandom', rw=95, num=4_000_000, threads=8, load='fillseq'),
    'M5': dict(kind='fb', fp=512, wml='fileserver'),
    'M6': dict(kind='fb', fp=2048, wml='varmail'),
    # phase change: write-heavy (fillrandom) then read-heavy (readrandom) on the same DB;
    # db_bench applies --duration to each benchmark of the list
    'PH': dict(kind='db', fp=2048, bench='fillrandom,readrandom', num=2_000_000, threads=4, load=None),
}


def sh(cmd, check=True, **kw):
    r = subprocess.run(cmd, shell=True, text=True, capture_output=True, **kw)
    if check and r.returncode:
        sys.stderr.write(f'FAILED ({r.returncode}): {cmd}\n{r.stdout}\n{r.stderr}\n')
        sys.exit(1)
    return r.stdout


def parse_mix(s):
    out = []
    for item in s.split(','):
        slot, wl = item.split(':')
        out.append((int(slot), wl))
    return out


def zone_sectors():
    return int(open('/sys/block/nvme0n1/queue/chunk_sectors').read())


def mnt(slot):
    return f'/mnt/t{slot}'


def setup(args):
    global META_MIB
    META_MIB = args.meta_mib
    zs = zone_sectors()
    # multipathd claims new SCSI disks (sdb) and makes dm-linear on them fail with EBUSY
    sh('sudo systemctl stop multipathd.socket multipathd 2>/dev/null; sudo multipath -F 2>/dev/null', check=False)
    sh('sudo umount /mnt/t* 2>/dev/null; sudo dmsetup remove_all', check=False)
    sh('sudo sysctl -q -w kernel.randomize_va_space=0')
    # zoned writes must reach the device in order: mq-deadline's zone write lock does that
    sh('echo mq-deadline | sudo tee /sys/block/nvme0n1/queue/scheduler >/dev/null')
    for slot, wl in parse_mix(args.mix):
        nz = args.nz
        # right after boot udev may still hold the disks: settle and retry
        for dev, table in ((f'zt{slot}', f'0 {nz * zs} linear /dev/nvme0n1 {slot * args.zps * zs}'),
                           (f'mt{slot}', f'0 {META_MIB * 2048} linear /dev/sdb {slot * META_MIB * 2048}')):
            for attempt in range(10):
                sh('sudo udevadm settle', check=False)
                if sh(f'echo "{table}" | sudo dmsetup create {dev}', check=(attempt == 9)) is not None and \
                        os.path.exists(f'/dev/mapper/{dev}'):
                    break
                sh(f'sudo dmsetup remove {dev} 2>/dev/null', check=False)
                time.sleep(2)
        sh(f'sudo mkfs.f2fs -f -m -c /dev/mapper/zt{slot} /dev/mapper/mt{slot}')
        sh(f'sudo mkdir -p {mnt(slot)} && sudo mount -t f2fs /dev/mapper/mt{slot} {mnt(slot)} && sudo chmod 777 {mnt(slot)}')
    os.makedirs(OUT, exist_ok=True)
    print('setup ok')


DB_COMMON = ('--key_size=16 --value_size=1000 --compression_type=none --use_direct_reads=true '
             '--use_direct_io_for_flush_and_compaction=true --cache_size=8388608 --write_buffer_size=67108864 '
             '--max_background_jobs=4 --target_file_size_base=67108864 --statistics=0 --histogram=1 '
             '--stats_interval_seconds=0 --seed=1')


def db_cmd(slot, w, bench, dur=None, extra=''):
    d = f'--db={mnt(slot)}/db --wal_dir={mnt(slot)}/db --num={w["num"]} --threads={w["threads"]} '
    if dur:
        d += f'--duration={dur} '
    if bench == 'readrandomwriterandom':
        d += f'--readwritepercent={w["rw"]} '
    if bench in ('readrandom', 'readrandomwriterandom'):  # not for the phase list: it creates the DB
        d += '--use_existing_db=1 '
    return f'db_bench --benchmarks={bench} {d} {DB_COMMON} {extra}'


FIO_JOB = '''[global]
ioengine=io_uring
direct=1
bs=4k
iodepth=16
time_based=1
runtime={dur}
group_reporting=1
random_distribution=zoned:90/10:10/90
randseed=1
[t]
filename={path}
size={fp}m
rw=randrw
rwmixread={mix}
'''

FB_WML = {
    # fileserver: 33/67 R/W; nfiles x meanfilesize ~ footprint. Files are reopened with O_DIRECT
    # (filebench applies directio at openfile) so whole-file reads reach the device, not the page cache
    'fileserver': '''set $dir={dir}
set $nfiles={nfiles}
set $meandirwidth=20
set $filesize=cvar(type=cvar-gamma,parameters=mean:131072;gamma:1.5)
set $nthreads=16
set $iosize=1m
set $meanappendsize=16k
define fileset name=bigfileset,path=$dir,size=$filesize,entries=$nfiles,dirwidth=$meandirwidth,prealloc=80
define process name=filereader,instances=1
{{
  thread name=filereaderthread,memsize=10m,instances=$nthreads
  {{
    flowop createfile name=createfile1,filesetname=bigfileset,fd=1
    flowop writewholefile name=wrtfile1,srcfd=1,fd=1,iosize=$iosize
    flowop closefile name=closefile1,fd=1
    flowop openfile name=openfile1,filesetname=bigfileset,fd=1,directio
    flowop appendfilerand name=appendfilerand1,iosize=$meanappendsize,fd=1
    flowop closefile name=closefile2,fd=1
    flowop openfile name=openfile2,filesetname=bigfileset,fd=1,directio
    flowop readwholefile name=readfile1,fd=1,iosize=$iosize
    flowop closefile name=closefile3,fd=1
    flowop deletefile name=deletefile1,filesetname=bigfileset
    flowop statfile name=statfile1,filesetname=bigfileset
  }}
}}
run {dur}
''',
    # varmail: 50/50 with fsync
    'varmail': '''set $dir={dir}
set $nfiles={nfiles}
set $meandirwidth=1000000
set $filesize=cvar(type=cvar-gamma,parameters=mean:131072;gamma:1.5)
set $nthreads=16
set $iosize=1m
set $meanappendsize=16k
define fileset name=bigfileset,path=$dir,size=$filesize,entries=$nfiles,dirwidth=$meandirwidth,prealloc=80
define process name=filereader,instances=1
{{
  thread name=filereaderthread,memsize=10m,instances=$nthreads
  {{
    flowop deletefile name=deletefile1,filesetname=bigfileset
    flowop createfile name=createfile2,filesetname=bigfileset,fd=1
    flowop appendfilerand name=appendfilerand2,iosize=$meanappendsize,fd=1
    flowop fsync name=fsyncfile2,fd=1
    flowop closefile name=closefile2,fd=1
    flowop openfile name=openfile3,filesetname=bigfileset,fd=1,directio
    flowop readwholefile name=readfile3,fd=1,iosize=$iosize
    flowop appendfilerand name=appendfilerand3,iosize=$meanappendsize,fd=1
    flowop fsync name=fsyncfile3,fd=1
    flowop closefile name=closefile3,fd=1
    flowop openfile name=openfile4,filesetname=bigfileset,fd=1,directio
    flowop readwholefile name=readfile4,fd=1,iosize=$iosize
    flowop closefile name=closefile4,fd=1
  }}
}}
run {dur}
''',
}


def fb_file(slot, w, dur):
    nfiles = int(w['fp'] * 1024 * 1024 / 131072 / 0.8)
    path = f'{OUT}/fb{slot}.f'
    open(path, 'w').write(FB_WML[w['wml']].format(dir=f'{mnt(slot)}/fb', nfiles=nfiles, dur=dur))
    return path


def load(args):
    procs = []
    for slot, name in parse_mix(args.mix):
        w = WL[name]
        log = open(f'{OUT}/load{slot}.log', 'w')
        if w['kind'] == 'db' and w['load']:
            cmd = db_cmd(slot, dict(w, threads=1), w['load'], extra='--disable_wal=1')
        elif w['kind'] == 'fio':
            cmd = f'fio --name=pre --filename={mnt(slot)}/fio.dat --size={w["fp"]}m --rw=write --bs=1m --direct=1'
        else:
            continue  # W1 starts empty; filebench preallocates in its own run (not measured: warmup)
        procs.append((slot, subprocess.Popen(cmd, shell=True, stdout=log, stderr=subprocess.STDOUT)))
    for slot, p in procs:
        if p.wait():
            sys.exit(f'load failed for slot {slot}, see {OUT}/load{slot}.log')
    sh('sync; echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null')
    print('load ok')


def start(args):
    procs = {}
    for slot, name in parse_mix(args.mix):
        w = WL[name]
        log = f'{OUT}/run{slot}.log'
        if w['kind'] == 'db':
            # the phase tenant runs two benchmarks, each for half the window
            cmd = db_cmd(slot, w, w['bench'], dur=args.dur // 2 if name == 'PH' else args.dur)
        elif w['kind'] == 'fio':
            job = f'{OUT}/fio{slot}.fio'
            open(job, 'w').write(FIO_JOB.format(dur=args.dur, path=f'{mnt(slot)}/fio.dat', fp=w['fp'], mix=w['mix']))
            cmd = f'fio --output-format=json --output={OUT}/fio{slot}.json {job}'
        else:
            # filebench preallocates first; give it the prealloc time on top of dur
            cmd = f'sudo filebench -f {fb_file(slot, w, args.dur)}'
        p = subprocess.Popen(f'exec {cmd} > {log} 2>&1', shell=True, start_new_session=True)
        procs[slot] = (name, p.pid)
    json.dump(procs, open(f'{OUT}/pids.json', 'w'))
    print('started', ' '.join(f'{s}:{n}' for s, (n, _) in procs.items()))


def parse_db(log):
    s = open(log).read()
    m = re.findall(r'^(\w+)\s*:\s*([\d.]+) micros/op (\d+) ops/sec', s, re.M)
    r = {}
    if m:
        r['us_per_op'] = float(m[-1][1])
        r['ops'] = float(m[-1][2])
    return r


def parse_fb(log):
    s = open(log).read()
    m = re.search(r'IO Summary:\s+(\d+) ops ([\d.]+) ops/s ([\d.]+)/([\d.]+) rd/wr\s+([\d.]+)mb/s ([\d.]+)ms/op', s)
    return dict(ops=float(m.group(2)), ms_per_op=float(m.group(6))) if m else {}


def parse_fio(path):
    try:
        j = json.load(open(path))['jobs'][0]
    except Exception:
        return {}
    return dict(ops=j['read']['iops'] + j['write']['iops'], rd_clat_us=j['read']['clat_ns']['mean'] / 1000,
                wr_clat_us=j['write']['clat_ns']['mean'] / 1000)


def wait(args):
    procs = json.load(open(f'{OUT}/pids.json'))
    deadline = time.time() + args.timeout
    for slot, (name, pid) in procs.items():
        while os.path.exists(f'/proc/{pid}') and time.time() < deadline:
            time.sleep(1)
        if os.path.exists(f'/proc/{pid}'):
            os.killpg(pid, signal.SIGTERM)
    res = {}
    if any(v[0] == 'fio4' for v in procs.values()):
        print('fio4 done')
        return
    for slot, (name, pid) in procs.items():
        w = WL[name]
        if w['kind'] == 'db':
            r = parse_db(f'{OUT}/run{slot}.log')
        elif w['kind'] == 'fio':
            r = parse_fio(f'{OUT}/fio{slot}.json')
        else:
            r = parse_fb(f'{OUT}/run{slot}.log')
        du = sh(f'sudo du -sm {mnt(slot)}', check=False).split()
        r['footprint_mib'] = int(du[0]) if du else None
        res[slot] = dict(tenant=name, **r)
    json.dump(res, open(f'{OUT}/app.json', 'w'), indent=1)
    sh(f'sudo cat /sys/kernel/debug/f2fs/status > {OUT}/f2fs_status.txt', check=False)
    sh(f'sudo dmesg > {OUT}/dmesg.txt; free -m > {OUT}/free.txt; cat /proc/diskstats > {OUT}/diskstats.txt', check=False)
    print(json.dumps(res))


# ---------------------------------------------------------------- raw-zone fio tenants
# Characterization tenants (paper Sec. III): readers issue 4 KiB random reads over their
# footprint, writers write their zones sequentially (1 MiB, QD1) and wrap around (fio resets).
# A cold tenant is rate-limited to RATE_FRAC of the hot tenant's rate measured alone.
#   tenants.py fio4 --spec R:520:hot,R:400:cold,W:200:hot,W:160:cold --dur 120 [--qd 32]
#                   [--rrate IOPS] [--wrate MiBps] [--zps 32]
def fio4(args):
    # one fio process per tenant: jobs of one fio instance on a zoned device run one at a time
    zs = zone_sectors() * 512
    glob_ = ['[global]', 'filename=/dev/nvme0n1', 'ioengine=io_uring', 'direct=1',
             'time_based=1', f'runtime={args.dur}', f'ramp_time={args.ramp}', 'randseed=1',
             'lat_percentiles=1', 'percentile_list=50:99:99.9:99.99', '']
    fill = ['[global]', 'filename=/dev/nvme0n1', 'ioengine=io_uring', 'direct=1', 'zonemode=zbd', '']
    jobs = {}
    for slot, item in enumerate(args.spec.split(',')):
        kind, fp, heat = item.split(':')
        fp = int(fp)
        off = slot * args.zps * zs
        nz = max(1, -(-fp * 1048576 // zs))
        sh(f'sudo blkzone reset -o {off // 512} -c {args.zps} /dev/nvme0n1')
        if kind == 'R':
            fill += [f'[fill{slot}]', 'rw=write', 'bs=1m', 'iodepth=1', f'offset={off}', f'size={nz * zs}', '']
            j = [f'[t{slot}]', 'rw=randread', 'bs=4k', f'iodepth={args.qd}', f'offset={off}', f'size={fp}m']
            if heat == 'cold':
                j.append(f'rate_iops={args.rrate}')
        else:
            j = ['zonemode=zbd', f'[t{slot}]', 'rw=write', 'bs=1m', 'iodepth=1', f'offset={off}',
                 f'size={nz * zs}']
            if heat == 'cold':
                j.append(f'rate={args.wrate}m')
        jobs[slot] = j
    os.makedirs(OUT, exist_ok=True)
    if len(fill) > 6:
        open(f'{OUT}/fill.fio', 'w').write('\n'.join(fill))
        sh(f'sudo fio {OUT}/fill.fio > {OUT}/fill.log')
    procs = {}
    for slot, j in jobs.items():
        g = list(glob_)
        if j[0] == 'zonemode=zbd':
            g.insert(-1, j.pop(0))
        open(f'{OUT}/fio4_{slot}.fio', 'w').write('\n'.join(g + j) + '\n')
        p = subprocess.Popen(f'exec sudo fio --output-format=json --output={OUT}/fio4_{slot}.json {OUT}/fio4_{slot}.fio '
                             f'> {OUT}/fio4_{slot}.log 2>&1', shell=True, start_new_session=True)
        procs[slot] = ['fio4', p.pid]
    json.dump(procs, open(f'{OUT}/pids.json', 'w'))
    print('started fio4', len(procs))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd')
    ap.add_argument('--mix', default='')
    ap.add_argument('--zps', type=int, default=32)
    ap.add_argument('--nz', type=int, default=32)
    ap.add_argument('--dur', type=int, default=150)
    ap.add_argument('--timeout', type=int, default=600)
    ap.add_argument('--spec', default='')
    ap.add_argument('--meta-mib', type=int, default=1024)
    ap.add_argument('--qd', type=int, default=32)
    ap.add_argument('--ramp', type=int, default=0)
    ap.add_argument('--rrate', type=int, default=20000)
    ap.add_argument('--wrate', type=int, default=64)
    a = ap.parse_args()
    dict(setup=setup, load=load, start=start, wait=wait, fio4=fio4)[a.cmd](a)


if __name__ == '__main__':
    main()
