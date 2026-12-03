#!/usr/bin/env python3
"""All report tables (Markdown) from the corrected-model runs.  report_tables.py [runs2] > tables.md"""
import glob, json, math, os, re, statistics as st, sys
from collections import defaultdict
import aggregate as A
import analyze as AN

A.ROOT = sys.argv[1] if len(sys.argv) > 1 else '/scratch/sml6844/Z2R_reCycle/runs2'
M6 = ['4C1', '4C2', '4C3', '4C4', '4C5', '4C6']
M3 = ['4C1', '4C3', '4C5']
f = A.fmt


def present(exp, schemes, mixes):
    R = A.runs(exp)
    return [s for s in schemes if any(R.get((s, m)) for m in mixes)]


def geo_rows(exp, schemes, mixes, base='BL-C', title=''):
    sch = present(exp, schemes, mixes)
    print(f'\n**{title}**（相对 {base} 的几何平均，越小越好）\n')
    print('| 方案 | ' + ' | '.join(mixes) + ' | 全部 |')
    print('|---|' + '---|' * (len(mixes) + 1))
    for s in sch:
        row = [A.geo_table(exp, [s], [m], base)[s] for m in mixes]
        allv = A.geo_table(exp, [s], mixes, base)[s]
        print(f'| {s} | ' + ' | '.join(f(v, 2) for v in row) + f' | **{f(allv, 2)}** |')


def by_class(exp, scheme, mixes, base='BL-B'):
    """mean latency change vs base grouped by the tenant's final offline label (cost50)"""
    R = A.runs(exp)
    out = defaultdict(list)
    for m in mixes:
        try:
            labs = open(os.path.join(A.ROOT, 'labels', '64g-cost50', m + '.txt')).read().strip().split(',')
        except OSError:
            continue
        d = next(iter(R.get(('BL-B', m), [])), None)
        if not d:
            continue
        ts = A.tenants_of(d)
        B, S = A.stats(R.get((base, m), [])), A.stats(R.get((scheme, m), []))
        for t, lab in zip(ts, labs):
            for op in ('read', 'write'):
                if (t, op) in B and (t, op) in S:
                    out[(lab, op)].append(S[(t, op)]['mean'] / B[(t, op)]['mean'])
    return out


def main():
    print('## 附表（自动生成：z2r/report_tables.py，修正后的时序模型，runs2/）')
    print('\n### T1 主实验：每租户设备侧平均延迟（µs），6 个四租户 mix\n')
    sch = present('main', ['BL-C', 'BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v11', 'Z2R@prop', 'Z2R@paper'], M6)
    A.lat_table('main', sch, M6, title='T1')
    print('\n### T2 几何平均与消融\n')
    geo_rows('main', ['BL-C', 'CP', 'PL', 'BL-B', 'Z2R@paper', 'Z2R@v1', 'Z2R@h100', 'Z2R@h50', 'Z2R@el2',
                      'Z2R@el3', 'Z2R', 'Z2R@prop', 'Z2R-Online@zone', 'Z2R-Online@g32', 'Z2R-Online@g8',
                      'Z2R-Online@h50', 'Z2R-Online', 'Z2R-Online@v3', 'Z2R-Online@v4', 'Z2R-Online@v5', 'Z2R-Online@v6', 'Z2R-Online@base', 'Z2R-Online@v7', 'Z2R-Online@v8', 'Z2R-Online@v9', 'Z2R-Online@v10', 'Z2R-Online@v11', 'MU4', 'MU8', 'eZNS*', 'eZNS*+M'], M6, title='T2a 全部方案')
    geo_rows('main', ['BL-C', 'BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v11', 'Z2R@prop'], M6, base='BL-B', title='T2b 相对 BL-B')
    print('\n### T3 按租户类别（最终标签）统计的 Z2R / BL-B 延迟比\n')
    print('| 类别 | 操作 | Z2R/BL-B | Z2R+(prop)/BL-B | Z2R@h50/BL-B | Online-v11/BL-B | n |')
    print('|---|---|---|---|---|---|---|')
    c1, c2, c3 = by_class('main', 'Z2R', M6), by_class('main', 'Z2R@prop', M6), by_class('main', 'Z2R@h50', M6)
    c4 = by_class('main', 'Z2R-Online@v11', M6)
    for k in sorted(c1):
        print(f'| {k[0]} | {k[1]} | {f(A.gmean(c1[k]), 2)} | {f(A.gmean(c2.get(k, [])), 2)} | {f(A.gmean(c3.get(k, [])), 2)} | {f(A.gmean(c4.get(k, [])), 2)} | {len(c1[k])} |')
    print('\n### T4 尾延迟（每个 mix 最差租户的读 p99 / p99.9，µs）\n')
    A.tail_table('main', present('main', ['BL-C', 'BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v11', 'Z2R@prop'], M6), M6)
    print('\n### T5 隔离：相对单独运行的 slowdown（最差租户）与 Jain 公平指数\n')
    A.slowdown_table('main', 'alone', ['BL-C', 'BL-B', 'Z2R'], M6)
    print('\n### T6 利用率（footprint / 占用容量，%）\n')
    A.util_table('main', present('main', ['BL-C', 'BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v11', 'Z2R@prop', 'MU4', 'MU8', 'eZNS*', 'eZNS*+M'], M6), M6)
    print('\n### T7 吞吐 vs 租户数（设备侧 MB/s 与应用 kops）\n')
    A.tput_table('tput', present('tput', ['BL-C', 'BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v11'], ['M1']) or ['BL-C', 'BL-B', 'Z2R', 'Z2R-Online'], ['M1', 'W1', '2C3', '2C4', '3C3', '3C4'])
    A.tput_table('main', present('main', ['BL-C', 'BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v11'], ['4C2']), ['4C2', '4C4'])
    print('\n### T8 粒度特性（fio 原始 zone 租户，平均延迟 µs）\n')
    for m in ['FH4', 'FH2', 'FH1', 'FC4']:
        A.lat_table('charac', ['BL-C', 'CP', 'PL', 'BL-B'], [m], base='BL-C', title=f'charac {m}')
    A.lat_table('charac', ['BL-C@indep', 'CP@indep', 'PL@indep', 'BL-B@indep'], ['FH4'], base='BL-C@indep',
                title='E10：FH4，独立 plane 读')
    print('\n### T9 替代方案（4C1/4C3/4C5）\n')
    geo_rows('main', ['BL-C', 'BL-B', 'MU4', 'MU8', 'eZNS*', 'eZNS*+M', 'Z2R', 'Z2R@prop'], M3, title='T9')
    slo()
    tp()
    scale()
    e11()
    e2()
    e9()
    phase()


def e11():
    R = A.runs('e11')
    print('\n### T10 E11：ZSSG 查找开销（rdtscp 计时，已扣除 42 周期计时开销）\n')
    print('| C | 样本数 | mean ns | p99 ns |')
    print('|---|---|---|---|')
    for (s, m), ds in sorted(R.items(), key=lambda x: int(x[0][0].split('@c')[-1]) if '@c' in x[0][0] else 0):
        j = json.load(open(os.path.join(ds[0], 'summary.json'))).get('e11')
        if not j:
            continue
        tpn = j['tsc_per_ns']
        print(f"| {s.split('@c')[-1]} | {j['n']} | {max(0, j['mean_cycles'] - 42) / tpn:.1f} | {max(0, j['p99_cycles'] - 42) / tpn:.1f} |")


def e2():
    R = A.runs('e2')
    print('\n### T11 E2：负载扫描（FS：2 读 + 2 写，读 iodepth = d，写限速 d/32 × 1024 MiB/s），读者平均延迟 µs\n')
    print('| d | BL-C | BL-B | Z2R | BL-B/BL-C | Z2R/BL-C |')
    print('|---|---|---|---|---|---|')
    for d in [1, 4, 16, 32]:
        vals = {}
        for s in ['BL-C', 'BL-B', 'Z2R']:
            S = A.stats(R.get((f'{s}@qd{d}', 'FS'), []))
            r = [v['mean'] for (t, o), v in S.items() if o == 'read']
            vals[s] = st.mean(r) if r else None
        rb = vals['BL-B'] / vals['BL-C'] if vals['BL-B'] and vals['BL-C'] else None
        rz = vals['Z2R'] / vals['BL-C'] if vals['Z2R'] and vals['BL-C'] else None
        print(f"| {d} | {f(vals['BL-C'])} | {f(vals['BL-B'])} | {f(vals['Z2R'])} | {f(rb, 2)} | {f(rz, 2)} |")


def e9():
    print('\n### T12 E9：256 GiB（8 ch × 8 chip，2 GiB zone）\n')
    geo_rows('e9', ['BL-C', 'BL-B', 'Z2R'], M3, title='T12')
    A.util_table('e9', ['BL-C', 'BL-B', 'Z2R'], M3)


def phase():
    R = A.runs('phase')
    print('\n### T13 phase change（PH：fillrandom 前半段 → readrandom 后半段，M1 背景），PH 的读/写平均延迟（µs），每 30 s\n')
    for (s, m), ds in sorted(R.items()):
      for d in sorted(ds):
        log = open(os.path.join(d, 'out', 'run0.log'), errors='ignore').read()
        mm = re.search(r'readrandom\s*:\s*[0-9.]+ micros/op (\d+) ops/sec', log)
        tag = f"{s} {os.path.basename(d)}（读阶段 {int(mm.group(1)) / 1000:.1f}k ops/s）" if mm else f"{s} {os.path.basename(d)}（PH 空间不足崩溃）"
        samples = sorted(glob.glob(os.path.join(d, 'samples', 's*.txt')), key=lambda p: int(p.split('/s')[-1][:-4]))
        snaps = [AN.parse(os.path.join(d, 'snap_w0.txt'))] + [AN.parse(p) for p in samples]
        cells = []
        for i in range(6, len(snaps), 6):
            a, b = snaps[i - 6], snaps[i]
            hr = AN.hdiff(a['hist'][(0, 'rd')], b['hist'][(0, 'rd')])
            hw = AN.hdiff(a['hist'][(0, 'wr')], b['hist'][(0, 'wr')])
            r = hr['sum'] / hr['cnt'] / 1000 if hr['cnt'] else None
            w = hw['sum'] / hw['cnt'] / 1000 if hw['cnt'] else None
            cells.append(f'{f(r)}/{f(w)}')
        print(f'| {tag} | ' + ' | '.join(cells) + ' |')


def slo(schemes=('BL-C', 'BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v11', 'Z2R@prop', 'Z2R@tp', 'Z2R@tpprop'), mixes=M6):
    """per-tenant read tails split by the tenant's final label (light = CR/CW, heavy = HR/HW)"""
    R = A.runs('main')
    print('\n### T14 SLO 指标（每租户读延迟；轻租户 = 最终标签 CR/CW，重租户 = HR/HW）\n')
    print('| 方案 | 轻租户读 p99 几何平均 µs | 轻租户读 p99.9 | 重租户读 p99 | p99<500µs 的租户比例（轻/全部） | p99<1ms（轻/全部） | 最差轻租户 p99 |')
    print('|---|---|---|---|---|---|---|')
    for s in schemes:
        light99, light999, heavy99, allp = [], [], [], []
        for m in mixes:
            if not R.get((s, m)):
                continue
            labs = open(os.path.join(A.ROOT, 'labels', '64g-cost50', m + '.txt')).read().strip().split(',')
            ts = A.tenants_of(R[(s, m)][0])
            S = A.stats(R[(s, m)])
            for t, lab in zip(ts, labs):
                if (t, 'read') not in S:
                    continue
                v = S[(t, 'read')]
                allp.append((lab[1] in 'RW' and lab[0] == 'C', v['p99']))
                if lab[0] == 'C':
                    light99.append(v['p99'])
                    light999.append(v['p999'])
                else:
                    heavy99.append(v['p99'])
        if not allp:
            continue
        def frac(th, light_only):
            xs = [p for l, p in allp if l or not light_only]
            return sum(p < th for p in xs) / len(xs) if xs else float('nan')
        print(f'| {s} | {f(A.gmean(light99))} | {f(A.gmean(light999))} | {f(A.gmean(heavy99))} | '
              f'{frac(500, True):.0%} / {frac(500, False):.0%} | {frac(1000, True):.0%} / {frac(1000, False):.0%} | '
              f'{f(max(light99) if light99 else None)} |')


def tp():
    print('\n### T15 知道租户的强基线（TP：每租户独占 chip + 按需分配）\n')
    geo_rows('main', ['BL-C', 'CP', 'BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v11', 'Z2R@prop', 'Z2R@tp', 'Z2R@tpprop'], M6,
             title='T15a 相对 BL-C')
    A.util_table('main', present('main', ['BL-B', 'Z2R', 'Z2R@tp', 'Z2R@tpprop'], M6), M6)


def scale():
    R = A.runs('scale')
    print('\n### T16 租户数扩展（fio 原始 zone 租户：1/4 重写 HW，1/4 重读 HR，1/2 轻读 LR；平均延迟 µs）\n')
    print('设备侧每命令写延迟不可比（guest 把一部分 1 MiB 写拆成 2 个命令，比例随运行变化），写者用 fio 侧数字。\n')
    print('| 租户数 | 方案 | HW 写 MB/s（每写者） | HW 写 fio 延迟 | HR 读 | LR 读 | LR 读 p99 |')
    print('|---|---|---|---|---|---|---|')
    for n in [4, 8, 16]:
        for s in ['BL-B', 'Z2R', 'Z2R-Online', 'Z2R-Online@v3', 'Z2R-Online@v5', 'Z2R-Online@v9', 'Z2R-Online@v10', 'Z2R-Online@v11']:
            if not R.get((s, f'SC{n}')):
                continue
            S = A.stats(R.get((s, f'SC{n}'), []))
            g = defaultdict(list)
            for (t, o), v in S.items():
                g[(t[:2], o)].append(v)
            def m(k, key='mean'):
                return st.mean(x[key] for x in g[k]) if g.get(k) else None
            bw, lat = [], []
            for d in R.get((s, f'SC{n}'), []):
                for i in range(n // 4):
                    try:
                        w = json.load(open(os.path.join(d, 'out', f'fio4_{i}.json')))['jobs'][0]['write']
                    except (OSError, ValueError, KeyError, IndexError):
                        continue
                    bw.append(w['bw_bytes'] / 1e6)
                    lat.append(w['lat_ns']['mean'] / 1e3)
            mb = st.mean(bw) if bw else None
            ml = st.mean(lat) if lat else None
            print(f"| {n} | {s} | {f(mb)} | {f(ml)} | {f(m(('HR', 'read')))} | {f(m(('LR', 'read')))} | {f(m(('LR', 'read'), 'p99'))} |")


if __name__ == '__main__':
    main()
