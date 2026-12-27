#!/usr/bin/env python3
"""VDI 2230 Part 1 볼트 체결 계산기 (동심 체결·동심 하중, 단일 볼트).

사용:  python3 bolt.py joint.json            # 판정표
       python3 bolt.py joint.json --json     # 전체 값
       python3 bolt.py --example             # 입력 예시
       python3 bolt.py table M8 8.8 0.12     # 90 % 이용률 예압·토크

식 출처: FVA-WB 8.0 KnowledgeBase(VDI 2230:2015 Part 1 인용) 식 221~245,
         RS Technologies 'Review of Design Guideline VDI 2230' 6.1 예제.
변형 원뿔(2015) 식은 원문 미확인(기억)이라 유한요소 해석과 대조해 쓴다(tests/README 참조).
단위: mm, N, MPa, K. 굽힘·편심 하중·다수 볼트 분배는 범위 밖이다.
"""
import json
import math
import sys

# ISO 261 보통나사 피치
PITCH = {3: .5, 4: .7, 5: .8, 6: 1.0, 8: 1.25, 10: 1.5, 12: 1.75, 14: 2.0, 16: 2.0, 18: 2.5, 20: 2.5, 22: 2.5, 24: 3.0, 27: 3.0, 30: 3.5}
# 육각머리 자리면 바깥지름 dw 최소(ISO 4014 A급 계열)와 중간급 구멍 dh(ISO 273). 예압표 검산용 기본값
HEX_DW = {4: 5.88, 5: 6.88, 6: 8.88, 8: 11.63, 10: 14.63, 12: 16.63, 14: 19.64, 16: 22.49, 20: 28.19, 24: 33.61}
HOLE = {3: 3.4, 4: 4.5, 5: 5.5, 6: 6.6, 8: 9.0, 10: 11.0, 12: 13.5, 14: 15.5, 16: 17.5, 20: 22.0, 24: 26.0}


def rp02(grade, d):
    """항복강도 최소(MPa). ISO 898-1 / ISO 3506-1 등급 정의값."""
    t = {'8.8': 640 if d <= 16 else 660, '10.9': 940, '12.9': 1100, 'A2-70': 450, 'A4-70': 450, 'A2-80': 600, 'A4-80': 600}
    if grade not in t:
        raise ValueError(f'모르는 강도 등급 {grade}: {sorted(t)} 중에서 고르거나 Rp02 를 직접 준다')
    return t[grade]


def thread(d, P=None):
    if P is None:
        if d not in PITCH:
            raise ValueError(f'M{d:g} 보통나사 피치가 표에 없다. P 를 직접 준다')
        P = PITCH[d]
    d2, d3 = d - 0.649519 * P, d - 1.226869 * P
    dS = (d2 + d3) / 2
    return dict(d=d, P=P, d2=d2, d3=d3, dS=dS, AS=math.pi / 4 * dS ** 2, A3=math.pi / 4 * d3 ** 2, AN=math.pi / 4 * d ** 2)


def preload_allow(t, Rp, muG, nu=0.9, d0=None, torsion=1.5):
    """허용 조립 예압 F_Mzul (식 230): 인장+비틀림 등가응력 = nu·Rp0.2.
    torsion: 1.5 = 전소성 비틀림(현행판), 2.0 = 탄성 비틀림(구판 표 검산용)."""
    d0 = d0 or t['dS']
    A0 = math.pi / 4 * d0 ** 2
    k = torsion * t['d2'] / d0 * (t['P'] / (math.pi * t['d2']) + 1.155 * muG)
    return A0 * nu * Rp / math.sqrt(1 + 3 * k * k)


def torque(t, FM, muG, muK, DKm):
    """조임 토크 N·mm (식 259)."""
    return FM * (0.16 * t['P'] + 0.58 * t['d2'] * muG + DKm / 2 * muK)


def delta_bolt(t, segs, E, head=0.5, nut=0.4):
    """볼트 탄성 변형성 δ_S (mm/N). segs = [[길이, 지름 또는 'thread'], ...] 물림 길이 안쪽만."""
    d = t['d']
    out = head * d / (E * t['AN']) + 0.5 * d / (E * t['A3']) + nut * d / (E * t['AN'])
    for L, dia in segs:
        A = t['A3'] if dia == 'thread' else math.pi / 4 * dia ** 2
        out += L / (E * A)
    return out


def delta_plates_cylinder(lK, dw, dh, DA, E):
    """피체결부 δ_P: 등가 원통식(VDI 2230 구판). RS Technologies 예제 검산용."""
    DA = min(DA, dw + lK)
    x = (lK * dw / DA ** 2) ** (1 / 3)
    A = math.pi / 4 * (dw ** 2 - dh ** 2) + math.pi / 8 * dw * (DA - dw) * ((x + 1) ** 2 - 1)
    return lK / (E * A)


def delta_plates_cone(lK, dw, dh, DA, E, joint='through'):
    """피체결부 δ_P: 변형 원뿔(+슬리브). joint: through=관통 볼트·너트, tapped=탭 구멍. 여러 재질이면 E 는 등가값."""
    w = 1 if joint == 'through' else 2
    bL, y = lK / dw, DA / dw
    tan = (0.362 + 0.032 * math.log(bL / 2) + 0.153 * math.log(y)) if w == 1 else (0.348 + 0.013 * math.log(bL) + 0.193 * math.log(y))
    DAG = dw + w * lK * tan                      # 원뿔이 다 펴지는 데 필요한 바깥지름
    cone = lambda D: math.log((dw + dh) * (D - dh) / ((dw - dh) * (D + dh))) * 2 / (w * dh * tan)
    if DA >= DAG:
        s = cone(DAG)
    elif DA > dw:
        s = cone(DA) + 4 / (DA ** 2 - dh ** 2) * (lK - (DA - dw) / (w * tan))
    else:
        s = 4 * lK / (DA ** 2 - dh ** 2)
    return s / (E * math.pi)


def sigma_ASV(d):
    """열처리 전 전조 볼트의 피로한도(응력진폭 MPa, 식 242)."""
    return 0.85 * (150 / d + 45)


KEYS = {'d', 'P', 'grade', 'Rp02', 'muG', 'muK', 'alphaA', 'nu', 'E_bolt', 'E_plate', 'lK', 'segments', 'dw', 'dh', 'DA', 'joint', 'plate_model',
        'head', 'nut', 'n', 'FA_max', 'FA_min', 'FQ', 'muT', 'interfaces', 'FK_req', 'fZ_um', 'dT_bolt', 'dT_plate', 'cte_bolt', 'cte_plate',
        'FM', 'pG', 'DKm', 'rolled', 'name', 'note'}
NEED = ('d', 'muG', 'muK', 'alphaA', 'lK', 'segments', 'dw', 'dh', 'DA', 'FA_max', 'fZ_um')


def solve(j):
    bad = set(j) - KEYS
    if bad:
        raise ValueError(f'모르는 입력 {sorted(bad)}')
    miss = [k for k in NEED if k not in j]
    if miss:
        raise ValueError(f'빠진 입력 {miss} — 기본값으로 메우지 않는다')
    if 'grade' not in j and 'Rp02' not in j:
        raise ValueError('grade 나 Rp02 중 하나가 필요하다')
    t = thread(j['d'], j.get('P'))
    Rp = j.get('Rp02') or rp02(j['grade'], j['d'])
    muG, muK, aA = j['muG'], j['muK'], j['alphaA']
    if aA < 1:
        raise ValueError('alphaA 는 1 이상이어야 한다(F_Mmax/F_Mmin)')
    span = sum(s[0] for s in j['segments'])
    if abs(span - j['lK']) > 1e-6:
        raise ValueError(f'segments 길이 합 {span:g} 가 물림 길이 lK {j["lK"]:g} 와 다르다')
    ES, EP = j.get('E_bolt', 205000.), j.get('E_plate', 205000.)
    jt = j.get('joint', 'through')
    dS = delta_bolt(t, j['segments'], ES, j.get('head', 0.5), j.get('nut', 0.4 if jt == 'through' else 0.33))
    dP = (delta_plates_cylinder(j['lK'], j['dw'], j['dh'], j['DA'], EP) if j.get('plate_model') == 'cylinder'
          else delta_plates_cone(j['lK'], j['dw'], j['dh'], j['DA'], EP, jt))
    phi = j.get('n', 1.0) * dP / (dS + dP)
    FA, FAu = j['FA_max'], j.get('FA_min', 0.0)
    FZ = j['fZ_um'] * 1e-3 / (dS + dP)
    dFth = 0.0
    if 'dT_bolt' in j or 'dT_plate' in j:        # + = 예압 손실
        dFth = j['lK'] * (j['cte_bolt'] * j['dT_bolt'] - j['cte_plate'] * j['dT_plate']) / (dS + dP)
    FKQ = j.get('FQ', 0.0) / (j.get('interfaces', 1) * j['muT']) if j.get('FQ') else 0.0
    FKerf = max(j.get('FK_req', 0.0), FKQ)
    FMmin = FKerf + (1 - phi) * FA + FZ + max(dFth, 0.0)
    FMmax = aA * FMmin
    nu = j.get('nu', 0.9)
    FMzul = preload_allow(t, Rp, muG, nu)
    FM = j.get('FM', FMzul)                      # 실제로 조일 최대 예압
    DKm = j.get('DKm', (j['dw'] + j['dh']) / 2)  # 와셔를 쓰면 실제로 미끄러지는 면의 평균 지름을 직접 준다
    MA = torque(t, FM, muG, muK, DKm)
    FS = FM + phi * FA - min(dFth, 0.0)          # 볼트 힘 최대: 예압이 늘어나는 열 조건을 더한다
    sz = FS / t['AS']
    MG = FM * t['d2'] / 2 * (t['P'] / (math.pi * t['d2']) + 1.155 * muG)
    tau = MG / (math.pi / 16 * t['dS'] ** 3)
    sB = math.sqrt(sz ** 2 + 3 * (0.5 * tau) ** 2)
    sa = phi * (FA - FAu) / (2 * t['AS'])
    sA = sigma_ASV(j['d'])
    if j.get('rolled') == 'after':
        sA *= 2 - (FM + phi * (FA + FAu) / 2) / (Rp * t['AS'])
    FKR = FM / aA - FZ - (1 - phi) * FA - max(dFth, 0.0)
    Ap = math.pi / 4 * (j['dw'] ** 2 - j['dh'] ** 2)
    pmax = FS / Ap
    chk = [('조립 예압 F_Mzul ≥ F_Mmax', FMzul, FMmax, 'N', FMzul / FMmax if FMmax > 0 else math.inf),
           ('조일 예압 F_M ≤ F_Mzul', FMzul, FM, 'N', FMzul / FM),
           ('사용 중 등가응력 ≤ Rp0.2', Rp, sB, 'MPa', Rp / sB),
           ('응력진폭 ≤ 피로한도', sA, sa, 'MPa', sA / sa if sa > 0 else math.inf),
           ('남는 체결력 ≥ 필요 체결력', FKR, FKerf, 'N', FKR / FKerf if FKerf > 0 else (math.inf if FKR >= 0 else -1.0))]
    if j.get('pG'):
        chk.append(('자리면 압력 ≤ 한계', j['pG'], pmax, 'MPa', j['pG'] / pmax))
    rows = []
    for name, cap, dem, u, S in chk:             # 여유 10 % 이내는 단정하지 않는다
        exact = name.startswith('조일 예압')
        st = '실패' if S < 1 - 1e-9 else ('통과' if S >= 1.1 or exact else '경계')
        rows.append(dict(check=name, capacity=cap, demand=dem, unit=u, S=S, verdict=st))
    return dict(thread=t, Rp02=Rp, delta_S=dS, delta_P=dP, phi=phi, FZ=FZ, dFth=dFth, FKerf=FKerf, FMmin=FMmin, FMmax=FMmax, FMzul=FMzul, FM=FM,
                MA_Nm=MA / 1000, FS_max=FS, sigma_red_B=sB, sigma_a=sa, sigma_A=sA, FKR=FKR, p_max=pmax, checks=rows,
                verdict='실패' if any(r['verdict'] == '실패' for r in rows) else ('경계' if any(r['verdict'] == '경계' for r in rows) else '통과'),
                not_checked=[] if j.get('pG') else ['자리면 압력(pG 미입력)'])


EXAMPLE = dict(name='브래킷 M8 예시', d=8, grade='8.8', muG=0.12, muK=0.12, alphaA=1.6, lK=20, segments=[[12, 8.0], [8, 'thread']], dw=16.0, dh=9.0, DA=30, DKm=10.3,
               E_plate=69000, joint='tapped', n=0.5, FA_max=2500, FA_min=0, FQ=700, muT=0.15, fZ_um=8, pG=230)


def show(j, r):
    print(f"{j.get('name', '볼트 체결')}: {r['verdict']}")
    print(f"  M{j['d']:g}×{r['thread']['P']:g}  Rp0.2 {r['Rp02']:g} MPa  δS {r['delta_S']:.3e}  δP {r['delta_P']:.3e} mm/N  Φ {r['phi']:.4f}")
    print(f"  F_Mmin {r['FMmin']:.0f} = 필요 {r['FKerf']:.0f} + (1−Φ)F_A {(1 - r['phi']) * j['FA_max']:.0f} + 안착 {r['FZ']:.0f} + 열 {max(r['dFth'], 0):.0f} N")
    print(f"  F_Mmax {r['FMmax']:.0f} N   F_Mzul {r['FMzul']:.0f} N   조임 {r['FM']:.0f} N → 토크 {r['MA_Nm']:.1f} N·m")
    for c in r['checks']:
        print(f"  [{c['verdict']}] {c['check']}: {c['capacity']:.4g} / {c['demand']:.4g} {c['unit']} (여유 {c['S']:.2f})")
    for n in r['not_checked']:
        print(f'  [미검사] {n}')


def main(a):
    if a[:1] == ['--example']:
        print(json.dumps(EXAMPLE, ensure_ascii=False, indent=1)); return 0
    if a[:1] == ['table'] and len(a) == 4:
        d = float(a[1].lstrip('Mm')); d = int(d) if d == int(d) else d
        t, mu = thread(d), float(a[3])
        FM = preload_allow(t, rp02(a[2], d), mu)
        print(f"M{d:g} {a[2]} μ {mu:g}: F_M {FM / 1000:.1f} kN, M_A {torque(t, FM, mu, mu, (HEX_DW[d] + HOLE[d]) / 2) / 1000:.1f} N·m (이용률 90 %, 육각머리)"); return 0
    if not a:
        print(__doc__); return 2
    j = json.load(open(a[0])); r = solve(j)
    print(json.dumps(r, ensure_ascii=False, indent=1)) if '--json' in a else show(j, r)
    return 0 if r['verdict'] == '통과' else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
