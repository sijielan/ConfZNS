#!/usr/bin/env python3
"""Report figures from the Z2R runs.  PYTHONPATH=/scratch/sml6844/venvs/plot-lib python3 figures.py <runs> <outdir>"""
import os, sys
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
import aggregate as A

ROOT, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)
A.ROOT = ROOT
M6 = ['4C1', '4C2', '4C3', '4C4', '4C5', '4C6']
COL = {'BL-C': '#4C72B0', 'CP': '#64B5CD', 'PL': '#8172B2', 'BL-B': '#C44E52', 'Z2R': '#55A868',
       'Z2R-Online': '#CCB974', 'Z2R-Online@v11': '#8C613C', 'Z2R@paper': '#999999', 'Z2R@fixed': '#8DA0CB', 'MU4': '#E78AC3',
       'MU8': '#A6D854', 'eZNS*': '#FFD92F', 'eZNS*+M': '#E5C494', 'Z2R@h100': '#B3B3B3', 'Z2R@h50': '#A1D99B',
       'Z2R@prop': '#238B45'}


def bars(ax, groups, schemes, val, ylabel, log=False):
    x = np.arange(len(groups))
    w = 0.8 / len(schemes)
    for i, s in enumerate(schemes):
        ys = [val(s, g) for g in groups]
        ys = [y if y is not None else np.nan for y in ys]
        ax.bar(x + (i - (len(schemes) - 1) / 2) * w, ys, w, label=s, color=COL.get(s, None))
    ax.set_xticks(x)
    ax.set_xticklabels(groups, rotation=60, fontsize=7)
    ax.set_ylabel(ylabel)
    if log:
        ax.set_yscale('log')
    ax.grid(axis='y', alpha=.3)


def main_lat(exp='main', schemes=('BL-C', 'BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v11'), name='main_lat.png'):
    R = A.runs(exp)
    S = {(s, m): A.stats(R.get((s, m), [])) for s in schemes for m in M6}
    fig, axs = plt.subplots(2, 1, figsize=(12, 6.5))
    for ax, op in zip(axs, ('read', 'write')):
        groups = []
        for m in M6:
            d = next((R[(s, m)][0] for s in schemes if R.get((s, m))), None)
            if d:
                for t in A.tenants_of(d):
                    if any((t, op) in S[(s, m)] for s in schemes):
                        groups.append((m, t))
        bars(ax, [f'{m}/{t}' for m, t in groups], list(schemes),
             lambda s, g: S[(s, g.split('/')[0])].get((g.split('/')[1], op), {}).get('mean'),
             f'{op} mean latency (µs)', log=True)
        ax.set_title(f'Per-tenant mean device {op} latency (corrected model)')
    axs[0].legend(fontsize=8, ncol=len(schemes))
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, name), dpi=130)


def util_fig():
    R = A.runs('main')
    schemes = ['BL-C', 'BL-B', 'Z2R']
    U = {(s, m): A.util(R.get((s, m), [])) for s in schemes for m in M6}
    groups = []
    for m in M6:
        d = next((R[(s, m)][0] for s in schemes if R.get((s, m))), None)
        if d:
            groups += [(m, t) for t in A.tenants_of(d)]
    fig, ax = plt.subplots(figsize=(12, 3.2))
    bars(ax, [f'{m}/{t}' for m, t in groups], schemes, lambda s, g: U[(s, g.split('/')[0])].get(g.split('/')[1]),
         'utilization (%)')
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, 'util.png'), dpi=130)


def charac_fig():
    R = A.runs('charac')
    combos = ['FH4', 'FH2', 'FH1', 'FC4']
    sch = ['BL-C', 'CP', 'PL', 'BL-B']
    fig, axs = plt.subplots(1, 2, figsize=(11, 3.4))
    for ax, op in zip(axs, ('read', 'write')):
        groups = []
        for m in combos:
            for t in ['RD1', 'RD2', 'WR1', 'WR2']:
                groups.append((m, t))
        S = {(s, m): A.stats(R.get((s, m), [])) for s in sch for m in combos}
        g2 = [g for g in groups if any((g[1], op) in S[(s, g[0])] for s in sch)]
        bars(ax, [f'{m}/{t}' for m, t in g2], sch, lambda s, g: S[(s, g.split('/')[0])].get((g.split('/')[1], op), {}).get('mean'),
             f'{op} mean (µs)', log=True)
        ax.set_title(f'Characterization: {op}')
    axs[0].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, 'charac.png'), dpi=130)


def ablation_fig():
    R = A.runs('main')
    sch = ['Z2R@paper', 'Z2R@h100', 'Z2R@h50', 'Z2R', 'Z2R@prop', 'Z2R-Online', 'Z2R-Online@v11']
    fig, ax = plt.subplots(figsize=(8, 3.2))
    vals = {}
    for s in sch:
        vals[s] = []
        for m in M6:
            B, Z = A.stats(R.get(('BL-B', m), [])), A.stats(R.get((s, m), []))
            rel = [Z[k]['mean'] / B[k]['mean'] for k in Z if k in B and B[k]['mean'] > 0]
            vals[s].append(A.gmean(rel) if rel else np.nan)
    bars(ax, M6, sch, lambda s, m: vals[s][M6.index(m)], 'latency / BL-B (geomean)')
    ax.axhline(1, color='k', lw=.8)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, 'ablation.png'), dpi=130)


def phase_fig(schemes=('BL-C', 'BL-B', 'Z2R', 'Z2R-Online@v11')):
    """PH tenant: fillrandom for ~183 s, then readrandom on the same DB (M1 runs in the background).
    Left: PH device read latency per 30 s window (first run). Right: application ops/s of each phase
    from db_bench, one bar per scheme (mean over runs), dots = individual runs."""
    import glob, re
    import analyze as AN
    R = A.runs('phase')
    names = {'BL-C': 'BL-C', 'BL-B': 'BL-B', 'Z2R': 'Z2R (offline)', 'Z2R-Online': 'Z2R online (base)',
             'Z2R-Online@v11': 'Z2R online (v11)'}
    fig, (ax, bx) = plt.subplots(1, 2, figsize=(11, 4), gridspec_kw=dict(width_ratios=[1.6, 1]))
    ax.axvspan(30, 183, color='#f2e6d9', alpha=.6)
    ax.axvspan(183, 360, color='#dfeaf5', alpha=.6)
    ax.text(106, 2600, 'write phase (fillrandom)', ha='center', fontsize=9)
    ax.text(272, 2600, 'read phase (readrandom)', ha='center', fontsize=9)
    apps = {}
    for s in schemes:
        runs_ok = []
        for d in sorted(R.get((s, 'PH'), [])):
            log = open(os.path.join(d, 'out', 'run0.log'), errors='ignore').read()
            got = {}
            for ph in ('fillrandom', 'readrandom'):
                m = re.search(ph + r'\s*:\s*[0-9.]+ micros/op (\d+) ops/sec', log)
                if m:
                    got[ph] = int(m.group(1)) / 1000
                    apps.setdefault((s, ph), []).append(got[ph])
            if 'readrandom' in got:          # runs that crashed (ENOSPC) are not drawn
                runs_ok.append((got['readrandom'], d))
        if not runs_ok:
            continue
        # left panel: the run with the median read-phase throughput (lower median for 2 runs)
        runs_ok.sort()
        d = runs_ok[(len(runs_ok) - 1) // 2][1]
        samples = sorted(glob.glob(os.path.join(d, 'samples', 's*.txt')), key=lambda p: int(p.split('/s')[-1][:-4]))
        snaps = [AN.parse(os.path.join(d, 'snap_w0.txt'))] + [AN.parse(p) for p in samples]
        t, rl = [], []
        for i in range(6, len(snaps), 6):
            h = AN.hdiff(snaps[i - 6]['hist'][(0, 'rd')], snaps[i]['hist'][(0, 'rd')])
            t.append(30 + 5 * i - 15)
            rl.append(h['sum'] / h['cnt'] / 1000 if h['cnt'] > 100 else np.nan)
        lab = names.get(s, s) + (f' [{os.path.basename(d)} of {len(runs_ok)}]' if len(runs_ok) > 1 else '')
        ax.plot(t, rl, marker='o', ms=4, lw=1.8, color=COL.get(s), label=lab)
    ax.set_yscale('log')
    ax.set_ylim(60, 4000)
    ax.set_xlim(30, 360)
    ax.set_xlabel('time since start (s)')
    ax.set_ylabel('PH device read latency (µs, 30 s mean)')
    ax.set_title('(a) device read latency of the phase-changing tenant (median run)', fontsize=10)
    ax.grid(alpha=.3)
    ax.legend(fontsize=8, loc='lower left')
    x = np.arange(2)
    w = 0.8 / len(schemes)
    for k, s in enumerate(schemes):
        for q, ph in enumerate(('fillrandom', 'readrandom')):
            v = apps.get((s, ph), [])
            if not v:
                continue
            xx = q + (k - (len(schemes) - 1) / 2) * w
            bx.bar(xx, np.mean(v), w, color=COL.get(s), label=names.get(s, s) if q == 0 else None)
            bx.scatter([xx] * len(v), v, s=10, color='k', zorder=3)
    bx.set_xticks(x)
    bx.set_xticklabels(['write phase\n(fillrandom)', 'read phase\n(readrandom)'])
    bx.set_ylabel('application throughput (kops/s)')
    bx.set_title('(b) db_bench throughput (dots = individual runs)', fontsize=10)
    bx.grid(axis='y', alpha=.3)
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, 'phase.png'), dpi=130)


for f in (main_lat, util_fig, charac_fig, ablation_fig, phase_fig):
    try:
        f()
    except Exception as e:
        print('figure', f.__name__, 'failed:', e)
