import sys
F=sys.argv[1]          # final Z2R knobs
M6=['4C1','4C2','4C3','4C4','4C5','4C6']
V1='KHOT=32 KCOLD=4 ELASTIC=1 ADAPTK=1'
L=[]
for m in M6:
    L += [f'main BL-B {m} 1', f'main BL-C {m} 1', f'main Z2R {m} 1 {F}']
L += ['main CP 4C3 1', 'main PL 4C3 1']
for m in M6: L.append(f'main Z2R-Online {m} 1 {F}')
for m in ['FH4','FH2','FH1','FC4']:
    for s in ['BL-C','CP','PL','BL-B']: L.append(f'charac {s} {m} 1')
for s in ['BL-C','CP','PL','BL-B']: L.append(f'charac {s} FH4 1 VTAG=indep INDEP=1')
for t in ['W1','R1','M1','M2','M3','M4','M5','M6']:
    L += [f'alone BL-B {t} 1', f'alone BL-C {t} 1', f'alone Z2R {t} 1 {F}']
for m in M6: L.append(f'main Z2R {m} 1 VTAG=paper KHOT=4 KCOLD=4')
for m in M6: L.append(f'main Z2R {m} 1 VTAG=v1 {V1}')
for m in ['M1','W1','2C3','2C4','3C3','3C4']:
    L += [f'tput BL-B {m} 1', f'tput BL-C {m} 1', f'tput Z2R {m} 1 {F}', f'tput Z2R-Online {m} 1 {F}']
for m in ['4C1','4C3','4C5']:
    for s in ['MU4','MU8','eZNS*','eZNS*+M']: L.append(f'main {s} {m} 1')
for c in [256,512,1024,2048,4096]: L.append(f'e11 Z2R 4C5 1 VTAG=c{c} CKPT={c} E11=1 {F}')
L += ['phase BL-B PH 1 WARM=30 MEAS=330', 'phase BL-C PH 1 WARM=30 MEAS=330',
      f'phase Z2R PH 1 WARM=30 MEAS=330 {F}', f'phase Z2R-Online PH 1 WARM=30 MEAS=330 {F}',
      f'phase Z2R-Online PH 1 VTAG=inherit INHERIT=1 WARM=30 MEAS=330 {F}']
for m in M6: L.append(f'main Z2R-Online {m} 1 VTAG=inherit INHERIT=1 {F}')
for d in [1,4,16,32]:
    w=1024*d//32
    L += [f'e2 BL-B FS 1 VTAG=qd{d} FQD={d} WRATE={w}', f'e2 BL-C FS 1 VTAG=qd{d} FQD={d} WRATE={w}',
          f'e2 Z2R FS 1 VTAG=qd{d} FQD={d} WRATE={w} {F}']
for m in ['4C1','4C3','4C5']:
    L += [f'e9 BL-B {m} 1 GEOM=256g', f'e9 BL-C {m} 1 GEOM=256g', f'e9 Z2R {m} 1 GEOM=256g {F.replace("KHOT=32","KHOT=64")}']
for m in M6:
    L += [f'main BL-B {m} 2', f'main BL-C {m} 2', f'main Z2R {m} 2 {F}']
open('all6.txt','w').write('\n'.join(L)+'\n'); print(len(L))
