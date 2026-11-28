#!/usr/bin/env python3
"""Turn Z2R stats snapshots of one run into per-tenant CSVs.

  analyze.py run <run_dir>     -> stats.csv, util.csv, summary.json (+ offline labels from BL-B runs)
  analyze.py snap <file>       -> print a snapshot summary

Latency is the device-side latency of every command of a tenant's zone range (FEMU stats,
window = snap_w0 .. snap_w1), so host reclamation I/O counts toward its tenant.
"""
import json, os, re, sys, glob

FOOTPRINT_MIB = dict(W1=2048, R1=4096, M1=200, M2=300, M3=1024, M4=4096, M5=512, M6=2048,
                     RD1=520, RD2=400, WR1=200, WR2=160, PH=2048)
CLS = ['HW', 'CW', 'HR', 'CR']


def parse(path):
    d = dict(slots={}, hist={}, e11=None, labels={})
    for line in open(path):
        f = line.split()
        if not f:
            continue
        if f[0] == 'T':
            d['t_ns'] = int(f[1])
            d['tsc_per_ns'] = float(f[5])
            d['relabels'] = int(f[3])
        elif f[0] == 'S':
            kv = f[2:]
            d['slots'][int(f[1])] = {kv[i]: int(kv[i + 1]) for i in range(0, len(kv), 2)}
        elif f[0] == 'H':
            d['hist'][(int(f[1]), f[2])] = hist(f[3:])
        elif f[0] == 'E11':
            d['e11'] = hist(f[1:])
        elif f[0] == 'L':
            for x in f[1:]:
                z, c = x.split(':')
                d['labels'][int(z)] = c
        elif f[0] == 'W':
            d['wear'] = dict(erase_sum=int(f[2]), erase_max=int(f[4]))
    return d


def hist(f):
    b = {}
    for x in f[2:]:
        k, v = x.split(':')
        b[int(k)] = int(v)
    return dict(cnt=int(f[0]), sum=int(f[1]), b=b)


def hdiff(a, b):
    out = dict(cnt=b['cnt'] - a['cnt'], sum=b['sum'] - a['sum'], b={})
    for k, v in b['b'].items():
        dv = v - a['b'].get(k, 0)
        if dv:
            out['b'][k] = dv
    return out


def bucket_val(k):
    if k < 16:
        return k + 0.5
    e = k // 16 + 3
    sub = k % 16
    lo = (16 + sub) << (e - 4)
    return lo + (1 << (e - 4)) / 2


def pct(h, q):
    if h['cnt'] <= 0:
        return float('nan')
    tgt = q * h['cnt']
    acc = 0
    for k in sorted(h['b']):
        acc += h['b'][k]
        if acc >= tgt:
            return bucket_val(k)
    return bucket_val(max(h['b']))


def load_cfg(run):
    cfg = {}
    for line in open(os.path.join(run, 'config.env')):
        m = re.match(r'(\w+)=(.*)', line.strip())
        if m:
            cfg[m.group(1)] = m.group(2).strip('"')
    return cfg


def classify(slots, rates, hot_pct=100, rd_pct=100):
    """offline labels: read-dominant if R >= A, hot if the access rate exceeds hot_pct% of the mean"""
    act = [s for s in slots if rates[s][0] + rates[s][1] > 0]
    mean = sum(rates[s][0] + rates[s][1] for s in act) / max(1, len(act))
    lab = {}
    for s in slots:
        r, a = rates[s]
        rd = r * 100 >= rd_pct * a
        hot = (r + a) * 100 > hot_pct * mean
        lab[s] = ('H' if hot else 'C') + ('R' if rd else 'W')
    return lab


def run(rd):
    cfg = load_cfg(rd)
    tenants = cfg['TENANTS'].split()
    meas = float(cfg['MEAS'])
    a = parse(os.path.join(rd, 'snap_w0.txt'))
    b = parse(os.path.join(rd, 'snap_w1.txt'))
    dt = (b['t_ns'] - a['t_ns']) / 1e9
    samples = [parse(p) for p in sorted(glob.glob(os.path.join(rd, 'samples', 's*.txt')))]
    scheme, pack = cfg['SCHEME'], int(cfg.get('PACK', 1))
    geom = cfg.get('GEOM', '64g')
    owned_mib = (16384 if geom == '64g' else 65536) // pack
    zone_mib = 512 if geom == '64g' else 2048
    rows, urows, summ = [], [], dict(cfg=cfg, window_s=dt, tenants={})
    rates = {}
    try:
        app = json.load(open(os.path.join(rd, 'out', 'app.json')))
    except Exception:
        app = {}
    for s, t in enumerate(tenants):
        tsum = {}
        for op in ('rd', 'wr'):
            h = hdiff(a['hist'][(s, op)], b['hist'][(s, op)])
            if h['cnt'] == 0:
                continue
            mean = h['sum'] / h['cnt'] / 1000
            p99, p999 = pct(h, .99) / 1000, pct(h, .999) / 1000
            name = 'read' if op == 'rd' else 'write'
            rows.append(f'{t},{name},{mean:.1f},{p99:.1f},{p999:.1f},{h["cnt"] / dt:.1f}')
            tsum[name] = dict(mean_us=mean, p99_us=p99, p999_us=p999, cmds_per_s=h['cnt'] / dt)
        sa, sb = a['slots'][s], b['slots'][s]
        rpg, wpg = sb['rd_pages'] - sa['rd_pages'], sb['wr_pages'] - sa['wr_pages']
        rates[s] = (rpg / dt, wpg / dt)
        tsum['rd_MBps'] = (sb['rd_bytes'] - sa['rd_bytes']) / dt / 1e6
        tsum['wr_MBps'] = (sb['wr_bytes'] - sa['wr_bytes']) / dt / 1e6
        tsum['rd_pages_s'], tsum['wr_pages_s'] = rates[s]
        tsum['resets'] = sb['resets'] - sa['resets']
        tsum['erases'] = sb['erases'] - sa['erases']
        tsum['cls_pages'] = {c: sb['cls_' + c] - sa['cls_' + c] for c in CLS}
        # capacity held by the tenant, averaged over the window
        snaps = samples or [b]
        if scheme in ('BL-C', 'CP', 'PL', 'BL-Cx2', 'BL-Cx4'):
            held = owned_mib
        elif scheme in ('BL-B', 'MU4', 'MU8'):
            held = sum(x['slots'][s]['zones_now'] for x in snaps) / len(snaps) * zone_mib
        else:
            held = sum(x['slots'][s]['blocks_now'] for x in snaps) / len(snaps) * 8
        fp = (app.get(str(s), {}).get('footprint_mib') or FOOTPRINT_MIB.get(t, 0))
        util = 100.0 * fp / held if held else float('nan')
        tsum['footprint_mib'] = fp
        urows.append(f'{t},{util:.2f},{held:.0f}')
        tsum['held_mib'] = held
        tsum['util_pct'] = util
        tsum['app'] = app.get(str(s), {})
        summ['tenants'][t] = tsum
    summ['agg_ops'] = sum(v['app'].get('ops', 0) for v in summ['tenants'].values())
    summ['agg_dev_MBps'] = sum(v['rd_MBps'] + v['wr_MBps'] for v in summ['tenants'].values())
    summ['relabels'] = b['relabels'] - a['relabels']
    if b.get('e11') and b['e11']['cnt']:
        e = b['e11']
        tpn = b['tsc_per_ns']
        summ['e11'] = dict(n=e['cnt'], mean_cycles=e['sum'] / e['cnt'], p99_cycles=pct(e, .99), tsc_per_ns=tpn)
    open(os.path.join(rd, 'stats.csv'), 'w').write('tenant,op,mean_us,p99_us,p999_us,cmds_per_s\n' + '\n'.join(rows) + '\n')
    open(os.path.join(rd, 'util.csv'), 'w').write('tenant,util_pct,held_mib\n' + '\n'.join(urows) + '\n')
    if scheme == 'BL-B':
        lab = classify(range(len(tenants)), rates)
        summ['offline_labels'] = [lab[s] for s in range(len(tenants))]
        root = os.path.abspath(os.path.join(rd, '..', '..', '..', '..'))
        ld = os.path.join(root, 'labels', geom)
        os.makedirs(ld, exist_ok=True)
        lf = os.path.join(ld, cfg['MIX'] + '.txt')
        if not os.path.exists(lf):
            open(lf, 'w').write(','.join(summ['offline_labels']) + '\n')
        # cost rule: a program costs t_prog/t_read = 10 reads (write-dominant if 10A > R)
        labc = classify(range(len(tenants)), {k: (r, a * 10) for k, (r, a) in rates.items()})
        summ['offline_labels_cost'] = [labc[s] for s in range(len(tenants))]
        ldc = os.path.join(root, 'labels', geom + '-cost')
        os.makedirs(ldc, exist_ok=True)
        lfc = os.path.join(ldc, cfg['MIX'] + '.txt')
        if not os.path.exists(lfc):
            open(lfc, 'w').write(','.join(summ['offline_labels_cost']) + '\n')
        lab50 = classify(range(len(tenants)), {k: (r, a * 10) for k, (r, a) in rates.items()}, hot_pct=50)
        ld50 = os.path.join(root, 'labels', geom + '-cost50')
        os.makedirs(ld50, exist_ok=True)
        lf50 = os.path.join(ld50, cfg['MIX'] + '.txt')
        if not os.path.exists(lf50):
            open(lf50, 'w').write(','.join(lab50[s] for s in range(len(tenants))) + '\n')
    json.dump(summ, open(os.path.join(rd, 'summary.json'), 'w'), indent=1)
    idle = [t for t, v in summ['tenants'].items()
             if v.get('read', {}).get('cmds_per_s', 0) + v.get('write', {}).get('cmds_per_s', 0) < 5]
    for r in rows:
        print(r)
    if idle:
        print('ERROR: tenants without device I/O in the window:', idle)
        sys.exit(3)
    for r in urows:
        print('util', r)
    print('agg_ops', round(summ['agg_ops']), 'agg_dev_MBps', round(summ['agg_dev_MBps'], 1),
          'labels', summ.get('offline_labels', cfg.get('LABELS', '')))


if __name__ == '__main__':
    if sys.argv[1] == 'run':
        run(sys.argv[2])
    else:
        print(json.dumps(parse(sys.argv[2])['slots'], indent=1))
