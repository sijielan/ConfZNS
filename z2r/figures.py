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


for f in (main_lat, util_fig, charac_fig, ablation_fig):
    try:
        f()
    except Exception as e:
        print('figure', f.__name__, 'failed:', e)
