#!/usr/bin/env python3
"""bolt.py 검산. 외부 답(예제·표)과 물리 조건으로만 대조한다. 실행: python3 test_bolt.py"""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'scripts'))
import bolt as B  # noqa: E402

N = [0, 0]


def ok(name, cond, detail=''):
    N[0 if cond else 1] += 1
    print(f"[{'통과' if cond else '실패'}] {name} {detail}")


def near(name, got, want, tol):
    ok(name, abs(got - want) <= tol * abs(want), f'계산 {got:.4g} / 기준 {want:.4g} ({(got / want - 1) * 100:+.2f} %, 허용 ±{tol * 100:g} %)')


# 1. RS Technologies 예제 6.1 (DIN 912 M12x60-10.9, 구판 등가 원통식)
ex = dict(d=12, grade='10.9', muG=0.14, muK=0.10, alphaA=1.6, lK=42, segments=[[24, 12.0], [18, 'thread']], dw=17.23, dh=13.5, DA=80,
          plate_model='cylinder', head=0.4, nut=0.4, n=0.3, FA_max=24900, FA_min=0, FK_req=1000, fZ_um=5)
r = B.solve(ex)
near('예제 Φ', r['phi'], 0.035, 0.05)
near('예제 필요 F_Mmax', r['FMmax'], 42400, 0.02)
# 예제는 구판(탄성 비틀림) 표 값을 쓴다. 같은 조건으로 계산하면 맞아야 한다. 토크는 예제가 쓴 자리면 지름이 안 적혀 있어 5 % 로 본다
near('예제 허용 예압 F_M (구판 비틀림 조건)', B.preload_allow(B.thread(12), 940, 0.14, torsion=2.0), 56000, 0.02)
near('예제 예압 56 kN 의 조임 토크', B.torque(B.thread(12), 56000, 0.14, 0.10, (17.23 + 13.5) / 2) / 1000, 104, 0.05)
near('예제 볼트 추가 힘 Φ·F_A', r['phi'] * 24900, 872, 0.05)

# 2. 90 % 이용률 예압·토크 (μ 0.12, 8.8 — 공개 표 여러 곳에서 같은 값)
for d, F, M in ((6, 10.2, 10.1), (8, 18.6, 24.6), (10, 29.6, 48.5), (12, 43.1, 83.6)):
    t = B.thread(d); FM = B.preload_allow(t, 640, 0.12)
    near(f'M{d} 8.8 예압', FM / 1000, F, 0.015)
    near(f'M{d} 8.8 토크', B.torque(t, FM, 0.12, 0.12, (B.HEX_DW[d] + B.HOLE[d]) / 2) / 1000, M, 0.03)

# 3. 되돌리기: 필요 예압으로 조이면 남는 체결력이 정확히 필요 체결력이어야 한다 (옛 식이 어긋난 곳)
r3 = B.solve({**ex, 'FM': r['FMmax']})
near('F_Mmax 로 조이면 남는 체결력 = 필요 체결력', r3['FKR'], 1000, 1e-9)
old = 24900 / (1 - r['phi']) + 1000
ok('옛 식(나누기)은 이 조건을 못 맞춘다', abs((old - (1 - r['phi']) * 24900) - 1000) > 500, f"옛 식 되돌린 값 {old - (1 - r['phi']) * 24900:.0f} N")

# 4. 물리 조건
base = {k: v for k, v in B.EXAMPLE.items()}
f = lambda **k: B.solve({**base, **k})
ok('외력이 커지면 남는 체결력이 준다', f(FA_max=6000)['FKR'] < f()['FKR'])
ok('안착량이 커지면 남는 체결력이 준다', f(fZ_um=16)['FKR'] < f()['FKR'])
ok('마찰이 커지면 같은 이용률의 예압이 준다', f(muG=0.16)['FMzul'] < f()['FMzul'])
ok('피체결부가 무르면 Φ 가 커진다', f(E_plate=45000)['phi'] > f()['phi'])
hot = dict(dT_bolt=60, dT_plate=60, cte_bolt=11.5e-6, cte_plate=23.6e-6)
ok('알루미늄 판·강 볼트를 데우면 예압이 는다', f(**hot)['dFth'] < 0)
cold = {**hot, 'dT_bolt': -60, 'dT_plate': -60}
ok('식히면 예압이 준다', f(**cold)['dFth'] > 0 and f(**cold)['FKR'] < f()['FKR'])
ok('데우면 볼트 힘이 는다', f(**hot)['FS_max'] > f()['FS_max'])
# 원뿔식 극한: 판이 아주 넓으면 원뿔만, 좁으면 원통과 같아야 한다
E = 205000.
near('원뿔식, 바깥지름 = 자리면 지름이면 원통', B.delta_plates_cone(20, 13, 9, 13, E), 20 / (E * math.pi / 4 * (13 ** 2 - 81)), 1e-9)
D = [B.delta_plates_cone(20, 13, 9, x, E) for x in (14, 18, 22, 30, 60)]
ok('원뿔식, 넓어질수록 단단해진다', all(a >= b for a, b in zip(D, D[1:])), ' '.join(f'{x:.2e}' for x in D))

# 5. 잘못된 입력은 멈춘다
for name, kw in (('빠진 입력', {k: v for k, v in base.items() if k != 'fZ_um'}), ('모르는 이름', {**base, 'alpha': 1.6}), ('길이 합 불일치', {**base, 'lK': 25}), ('산포 1 미만', {**base, 'alphaA': .9})):
    try:
        B.solve(kw); ok(name + ' 거부', False)
    except ValueError as e:
        ok(name + ' 거부', True, str(e)[:50])
print(f'\n{N[0]}/{sum(N)} 통과')
sys.exit(1 if N[1] else 0)
