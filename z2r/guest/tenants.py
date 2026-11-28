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
META_MIB = 1024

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
    zs = zone_sectors()
    sh('sudo umount /mnt/t* 2>/dev/null; sudo dmsetup remove_all', check=False)
    sh('sudo sysctl -q -w kernel.randomize_va_space=0')
    for slot, wl in parse_mix(args.mix):
        nz = args.nz
        sh(f'echo "0 {nz * zs} linear /dev/nvme0n1 {slot * args.zps * zs}" | sudo dmsetup create zt{slot}')
        sh(f'echo "0 {META_MIB * 2048} linear /dev/sdb {slot * META_MIB * 2048}" | sudo dmsetup create mt{slot}')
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
    if bench in ('readrandom', 'readrandomwriterandom'):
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
    # fileserver: 33/67 R/W; nfiles x meanfilesize ~ footprint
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
    flowop openfile name=openfile1,filesetname=bigfileset,fd=1
    flowop appendfilerand name=appendfilerand1,iosize=$meanappendsize,fd=1
    flowop closefile name=closefile2,fd=1
    flowop openfile name=openfile2,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile1,fd=1,iosize=$iosize,directio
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
    flowop openfile name=openfile3,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile3,fd=1,iosize=$iosize,directio
    flowop appendfilerand name=appendfilerand3,iosize=$meanappendsize,fd=1
    flowop fsync name=fsyncfile3,fd=1
    flowop closefile name=closefile3,fd=1
    flowop openfile name=openfile4,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile4,fd=1,iosize=$iosize,directio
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
            cmd = db_cmd(slot, w, w['load'], extra='--disable_wal=1')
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
            cmd = db_cmd(slot, w, w['bench'], dur=args.dur)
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
    for slot, (name, pid) in procs.items():
        w = WL[name]
        if w['kind'] == 'db':
            r = parse_db(f'{OUT}/run{slot}.log')
        elif w['kind'] == 'fio':
            r = parse_fio(f'{OUT}/fio{slot}.json')
        else:
            r = parse_fb(f'{OUT}/run{slot}.log')
        res[slot] = dict(tenant=name, **r)
    json.dump(res, open(f'{OUT}/app.json', 'w'), indent=1)
    sh(f'sudo cat /sys/kernel/debug/f2fs/status > {OUT}/f2fs_status.txt', check=False)
    print(json.dumps(res))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd')
    ap.add_argument('--mix', default='')
    ap.add_argument('--zps', type=int, default=32)
    ap.add_argument('--nz', type=int, default=32)
    ap.add_argument('--dur', type=int, default=150)
    ap.add_argument('--timeout', type=int, default=600)
    a = ap.parse_args()
    dict(setup=setup, load=load, start=start, wait=wait)[a.cmd](a)


if __name__ == '__main__':
    main()
