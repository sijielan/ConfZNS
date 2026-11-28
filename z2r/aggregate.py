#!/usr/bin/env python3
"""Aggregate Z2R runs into report tables (Markdown) and paper-style CSVs.

  aggregate.py <runs_root> [--exp main] > tables.md

Repetitions: means and throughput are averaged, percentiles take the median (collect.py rule).
"""
import csv, glob, json, math, os, statistics as st, sys
from collections import defaultdict

ROOT = sys.argv[1] if len(sys.argv) > 1 else '/scratch/sml6844/Z2R_reCycle/runs'


def runs(exp):
    """-> {(scheme, mix): [run_dir, ...]} for runs with status ok"""
    out = defaultdict(list)
    for d in sorted(glob.glob(os.path.join(ROOT, exp, '*', '*', 'r*'))):
        try:
            if open(os.path.join(d, 'status')).read().strip() != 'ok':
                continue
        except OSError:
            continue
        parts = d.split(os.sep)
        out[(parts[-3], parts[-2])].append(d)
    return out


def stats(dirs):
    """-> {(tenant, op): dict(mean, p99, p999, cmds)} merged over repetitions"""
    acc = defaultdict(lambda: defaultdict(list))
    for d in dirs:
        for r in csv.DictReader(open(os.path.join(d, 'stats.csv'))):
            k = (r['tenant'], r['op'])
            for f in ('mean_us', 'p99_us', 'p999_us', 'cmds_per_s'):
                acc[k][f].append(float(r[f]))
    out = {}
    for k, v in acc.items():
        out[k] = dict(mean=st.mean(v['mean_us']), p99=st.median(v['p99_us']), p999=st.median(v['p999_us']),
                      cmds=st.mean(v['cmds_per_s']), n=len(v['mean_us']))
    return out


def util(dirs):
    acc = defaultdict(list)
    for d in dirs:
        for r in csv.DictReader(open(os.path.join(d, 'util.csv'))):
            acc[r['tenant']].append(float(r['util_pct']))
    return {k: st.mean(v) for k, v in acc.items()}


def summ(dirs, key):
    vals = []
    for d in dirs:
        try:
            vals.append(json.load(open(os.path.join(d, 'summary.json')))[key])
        except Exception:
            pass
    return st.mean(vals) if vals else float('nan')


def tenants_of(d):
    for line in open(os.path.join(d, 'config.env')):
        if line.startswith('TENANTS='):
            return line.split('=', 1)[1].strip().strip('"').split()
    return []


def fmt(x, nd=0):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return '–'
    return f'{x:.{nd}f}'


def red(base, new):
    if base is None or new is None or base <= 0:
        return None
    return 100.0 * (base - new) / base


def gmean(xs):
    xs = [x for x in xs if x and x > 0]
    return math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else float('nan')


def lat_table(exp, schemes, mixes, base='BL-B', title=''):
    R = runs(exp)
    print(f'\n#### {title or exp}: per-tenant mean device latency (µs)\n')
    for op in ('read', 'write'):
        print(f'\n**{op}**\n')
        hdr = '| mix | tenant | ' + ' | '.join(schemes) + ' | ' + ' | '.join(f'{s} vs {base}' for s in schemes if s != base) + ' |'
        print(hdr)
        print('|' + '---|' * (2 + len(schemes) + len([s for s in schemes if s != base])))
        for mix in mixes:
            S = {s: stats(R.get((s, mix), [])) for s in schemes}
            any_dir = next((R[(s, mix)][0] for s in schemes if R.get((s, mix))), None)
            if not any_dir:
                continue
            for t in tenants_of(any_dir):
                vals = {s: S[s].get((t, op), {}).get('mean') for s in schemes}
                if all(v is None for v in vals.values()):
                    continue
                reds = [red(vals.get(base), vals[s]) for s in schemes if s != base]
                print(f'| {mix} | {t} | ' + ' | '.join(fmt(vals[s]) for s in schemes) + ' | ' +
                      ' | '.join((fmt(r, 1) + '%') if r is not None else '–' for r in reds) + ' |')


def reductions(exp, scheme, mixes, base='BL-B'):
    """max / mean reduction of per-tenant mean latency vs base, per op"""
    R = runs(exp)
    out = {}
    for op in ('read', 'write'):
        rs = []
        for mix in mixes:
            A, B = stats(R.get((base, mix), [])), stats(R.get((scheme, mix), []))
            for (t, o), v in B.items():
                if o == op and (t, o) in A:
                    rs.append((red(A[(t, o)]['mean'], v['mean']), mix, t))
        if rs:
            out[op] = dict(max=max(rs), mean=st.mean(r[0] for r in rs), n=len(rs))
    return out


def tail_table(exp, schemes, mixes):
    R = runs(exp)
    print(f'\n#### {exp}: worst tenant read tail (µs) per mix\n')
    print('| mix | ' + ' | '.join(f'{s} p99 | {s} p99.9' for s in schemes) + ' |')
    print('|---|' + '---|---|' * len(schemes))
    for mix in mixes:
        row = []
        for s in schemes:
            S = stats(R.get((s, mix), []))
            reads = [(v['p99'], v['p999']) for (t, o), v in S.items() if o == 'read' and v['cmds'] > 10]
            if reads:
                row += [fmt(max(r[0] for r in reads)), fmt(max(r[1] for r in reads))]
            else:
                row += ['–', '–']
        print(f'| {mix} | ' + ' | '.join(row) + ' |')


def slowdown_table(exp, alone_exp, schemes, mixes):
    R, A = runs(exp), runs(alone_exp)
    print(f'\n#### {exp}: slowdown = co-running mean latency / alone mean latency (reads and writes, weighted by commands)\n')
    print('| mix | ' + ' | '.join(f'{s} worst | {s} Jain' for s in schemes) + ' |')
    print('|---|' + '---|---|' * len(schemes))
    agg = defaultdict(list)
    for mix in mixes:
        row = []
        for s in schemes:
            C = stats(R.get((s, mix), []))
            sl = []
            for t in {t for (t, o) in C}:
                al = stats(A.get((s, t), []))
                num = den = 0.0
                for op in ('read', 'write'):
                    if (t, op) in C and (t, op) in al and al[(t, op)]['mean'] > 0:
                        w = C[(t, op)]['cmds']
                        num += w * C[(t, op)]['mean'] / al[(t, op)]['mean']
                        den += w
                if den:
                    sl.append(num / den)
            if sl:
                jain = sum(sl) ** 2 / (len(sl) * sum(x * x for x in sl))
                row += [fmt(max(sl), 2), fmt(jain, 3)]
                agg[s].append((max(sl), jain))
            else:
                row += ['–', '–']
        print(f'| {mix} | ' + ' | '.join(row) + ' |')
    return agg


def util_table(exp, schemes, mixes):
    R = runs(exp)
    print(f'\n#### {exp}: storage utilization (footprint / held capacity, %)\n')
    print('| mix | tenant | ' + ' | '.join(schemes) + ' |')
    print('|---|---|' + '---|' * len(schemes))
    ratios = defaultdict(list)
    for mix in mixes:
        U = {s: util(R.get((s, mix), [])) for s in schemes}
        any_dir = next((R[(s, mix)][0] for s in schemes if R.get((s, mix))), None)
        if not any_dir:
            continue
        for t in tenants_of(any_dir):
            print(f'| {mix} | {t} | ' + ' | '.join(fmt(U[s].get(t), 1) for s in schemes) + ' |')
            for s in schemes:
                if U[s].get(t) and U.get('BL-C', {}).get(t):
                    ratios[s].append(U[s][t] / U['BL-C'][t])
    for s, v in ratios.items():
        print(f'\n{s}: mean utilization ratio vs BL-C = {st.mean(v):.2f}x (n={len(v)})')


def tput_table(exp, schemes, mixes):
    R = runs(exp)
    print(f'\n#### {exp}: aggregate device throughput (MB/s, reads+writes) and application ops/s\n')
    print('| config | ' + ' | '.join(f'{s} MB/s | {s} kops' for s in schemes) + ' |')
    print('|---|' + '---|---|' * len(schemes))
    for mix in mixes:
        row = []
        for s in schemes:
            d = R.get((s, mix), [])
            row += [fmt(summ(d, 'agg_dev_MBps'), 0), fmt(summ(d, 'agg_ops') / 1000, 1)] if d else ['–', '–']
        print(f'| {mix} | ' + ' | '.join(row) + ' |')


def geo_table(exp, schemes, mixes, base='BL-C'):
    """geometric mean over tenants and ops of mean latency relative to base"""
    R = runs(exp)
    out = {}
    for s in schemes:
        rel = []
        for mix in mixes:
            B = stats(R.get((base, mix), []))
            S = stats(R.get((s, mix), []))
            for k, v in S.items():
                if k in B and B[k]['mean'] > 0:
                    rel.append(v['mean'] / B[k]['mean'])
        out[s] = gmean(rel) if rel else float('nan')
    return out


def print_reductions(exp, schemes, mixes, base='BL-B'):
    print(f'\n#### {exp}: latency reduction of per-tenant mean latency vs {base}\n')
    print('| scheme | op | max reduction (mix, tenant) | mean reduction | n |')
    print('|---|---|---|---|---|')
    for s in schemes:
        r = reductions(exp, s, mixes, base)
        for op, v in r.items():
            m = v['max']
            print(f'| {s} | {op} | {m[0]:.1f}% ({m[1]} {m[2]}) | {v["mean"]:.1f}% | {v["n"]} |')


def section(title):
    print(f'\n### {title}\n')


if __name__ == '__main__':
    M6 = ['4C1', '4C2', '4C3', '4C4', '4C5', '4C6']
    M3 = ['4C1', '4C3', '4C5']
    what = sys.argv[2] if len(sys.argv) > 2 else 'all'
    R = runs('main')
    zs = sorted({s for (s, m) in R if s.startswith('Z2R')})
    if what in ('all', 'main'):
        section('Main comparison (6 four-tenant mixes)')
        lat_table('main', ['BL-C', 'BL-B'] + zs, M6)
        print_reductions('main', ['BL-C'] + zs, M6)
        g = geo_table('main', ['BL-B'] + zs + ['CP', 'PL'], M6)
        print('\nGeometric mean of per-tenant latency relative to BL-C (all ops, 6 mixes): ' +
              ', '.join(f'{k} {v:.2f}' for k, v in g.items()))
        tail_table('main', ['BL-C', 'BL-B'] + zs, M6)
        util_table('main', ['BL-C', 'BL-B'] + zs, M6)
        tput_table('main', ['BL-C', 'BL-B'] + zs, M6)
    if what in ('all', 'gran'):
        section('All granularities on 4C3')
        lat_table('main', ['BL-C', 'CP', 'PL', 'BL-B'] + zs, ['4C3'], title='4C3 granularities')
        util_table('main', ['BL-C', 'CP', 'PL', 'BL-B'] + zs, ['4C3'])
    if what in ('all', 'alone'):
        section('Isolation: slowdown vs running alone')
        slowdown_table('main', 'alone', ['BL-C', 'BL-B', 'Z2R'], M6)
        lat_table('alone', ['BL-C', 'BL-B', 'Z2R'], ['W1', 'R1', 'M1', 'M2', 'M3', 'M4', 'M5', 'M6'], title='alone runs')
    if what in ('all', 'tput'):
        section('Throughput vs number of co-running tenants')
        tput_table('tput', ['BL-C', 'BL-B', 'Z2R', 'Z2R-Online'], ['M1', 'W1', '2C3', '2C4', '3C3', '3C4'])
        tput_table('main', ['BL-C', 'BL-B', 'Z2R', 'Z2R-Online'], ['4C2', '4C4'])
    if what in ('all', 'alt'):
        section('Alternatives (MU4, MU8, eZNS*, eZNS*+M) on 4C1/4C3/4C5')
        sch = ['BL-C', 'BL-B', 'Z2R', 'MU4', 'MU8', 'eZNS*', 'eZNS*+M']
        g = geo_table('main', sch, M3)
        print('| scheme | latency geomean vs BL-C | mean utilization % |')
        print('|---|---|---|')
        for s2 in sch:
            us = [v for m in M3 for v in util(R.get((s2, m), [])).values()]
            print(f'| {s2} | {g[s2]:.2f} | {fmt(st.mean(us), 1) if us else "–"} |')
        lat_table('main', sch, M3, title='alternatives')
    if what in ('all', 'charac'):
        section('Characterization (raw-zone fio tenants)')
        C = runs('charac')
        for m in ['FH4', 'FH2', 'FH1', 'FC4']:
            lat_table('charac', ['BL-C', 'CP', 'PL', 'BL-B'], [m], base='BL-C', title=f'characterization {m}')
            tail_table('charac', ['BL-C', 'CP', 'PL', 'BL-B'], [m])
        lat_table('charac', ['BL-C@indep', 'CP@indep', 'PL@indep', 'BL-B@indep'], ['FH4'], base='BL-C@indep',
                  title='FH4 with independent-plane reads')
