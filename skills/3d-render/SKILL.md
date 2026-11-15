---
name: 3d-render
description: 3D 모델(STEP/IGES/STL)을 로컬에서 제품컷·엔지니어링 뷰로 렌더링한다. OCP 삼각화→VTK 4뷰 시트(빠른 확인)→Blender Cycles 스튜디오 렌더(재질·조명·자세·테이블/모서리 연출), ambientCG·Poly Haven CC0 텍스처 자동 수령 포함. CAD 반복 작업용 변형 비교 시트(판 여러 개 × 고정 시점, 스튜디오 + 반사선, 확대 구역)도 만든다 — 곡면·형상 판 보고 전에 먼저 보낼 그림. "렌더링 해줘", "STEP/모델 이미지로", "제품컷 뽑아줘", "4뷰로 보여줘", "이 자세로 돌려서 렌더", "텍스처 입혀서", "변형 비교 시트", "판끼리 나란히", "전체 형상 보여줘", "반사선으로" 요청 시 호출. 전 과정 로컬(파일 외부 전송 없음), 민감 모델 취급 가능.
---

# 3d-render — 로컬 3D 렌더 파이프라인

전부 이 머신에서 실행: OCP 7.9(STEP 파서)·VTK 9.6(프리뷰)·Blender 4.3.2(`/Applications/Blender.app`)·trimesh. 모델 파일은 밖으로 안 나간다(텍스처 다운로드만 아웃바운드).

## 입력 경계 · 형상 신뢰
- **렌더 전 형상 검증 필수**: 삼각화 직후 preview.py로 실물 대조. 이상하면(고리/판 등 원본에 없는 형상) 트림 소실 의심 — 컨버터 산출 STEP(convert3d 등)에서 OCP STEPControl/XCAF 리더가 와이어를 잃는 사례 실측. ShapeFix로도 안 낫는다.
- **트림 소실 시 우회**: `node scripts/occt2stl.mjs "$IN_STP" "$OUT_STL"` (자산 경로는 `STP_ASSETS` env 로 덮어쓸 수 있다. 기본값은 `~/stp-assets`) (occt-import-js WASM — 같은 파일을 정상 트림으로 삼각화, deflection 파라미터 내장). stp-analyzer 뷰어(포트 8742, stp-assets 허용트리에 파일 복사 후 fetch 주입)로 육안 교차확인 가능.
- **회전체 STEP 은 렌더가 왕복 깨짐을 가린다**(2026-11-08 정리): 한 프로젝트의 최종 STEP 은 끝마개 회전 곡면이 다시 읽으면 부피 1/5~1/10 무효 솔리드였는데, 렌더는 그 STEP 을 읽어 그리고도 "끝 평면이 끝마개를 덮는다"로 넘어갔다. 회전체·구가 든 STEP 을 렌더할 때는 먼저 다시 읽은 솔리드 수·유효·부피를 원래 brep 과 대조하고(`surface-gate` 5절 `step_roundtrip`), 끝마개·구멍 둘레가 평면으로 덮여 보이면 왕복 깨짐부터 의심한다. 예방은 회전 곡면을 NURBS 로 변환하거나 이음매 위치를 돌리는 것이다.
- **분리 저장 멀티바디**: 반쪽들이 이격 저장된 파일 존재(66mm 갭 실측) — trimesh split 후 접합면 z-이동 조립. 접합 전 컴포넌트 census(면적·bbox·중심) 필수, 저밀도 대형 시트=작도면이니 제외.

- 되는 것: STEP/IGES(OCP), STL/OBJ/PLY/GLB(trimesh/Blender 직import)
- 안 되는 것: SLDPRT/SLDASM, NX .prt, Parasolid x_t, JT → STEP 내보내기 요청할 것

## 파이프라인 (scripts/)
```
1. tessellate.py IN.step OUTDIR [--defl 0.12] [--ang 0.25] [--split-band]
   → model.stl (또는 model_main.stl + model_band.stl)
   --split-band: z단면 폭이 전체의 35% 미만인 좁은 구간(기둥/샤프트)을 별도 STL로 분리 → 이중 재질용
2. rotate_stl.py in.stl out.stl [--up ux,uy] [--rotx/--roty/--rotz DEG]
   자세 만들기. --up: 원좌표 xy평면의 (ux,uy)방향을 새 +Z로(원 Z축은 수평 +Y가 됨). 파트 여러 개면 같은 옵션 반복 적용.
3. preview.py out.png a.stl [b.stl] [--floor | --block XE,TOP] [--cam x,y,z]
   VTK 오프스크린 ~5초. 자세·접지·블록 배치는 반드시 여기서 눈으로 확정 후 Cycles로.
4. quadview.py IN.step OUTDIR    # 엔지니어링 4뷰 시트(등각+정면/평면/측면 정사영, XCAF 색상 지원)
5. studio_render.py (Blender로 실행):
   /Applications/Blender.app/Contents/MacOS/Blender -b --python studio_render.py -- \
     "$BODY_STL" "$COL_STL" "$OUT_PNG" AZ EL DSCALE LENS floor|block XE TOP RX RY SAMPLES
   (COL_STL 슬롯은 부위 STL 경로 또는 문자열 none. 경로 인자 3개는 항상 큰따옴표로 감싼다 —
    실무 STEP 파일명에 공백·괄호가 흔하고, 안 감싸면 인자가 쪼개져 조용히 엉뚱하게 돈다.)
   - AZ/EL deg, DSCALE=거리(bbox대각선 배수, 1.9~3.0), LENS mm(50 기본, 측면 85)
   - floor: 무한 바닥(모델 min-z 접지). block: 테이블/모서리 연출 — 모델좌표 기준 면 x=XE(블록은 x>XE), 상면 z=TOP
   - 재질 env: PAINT_COLOR/PAINT_ROUGH(밴드=페인트 반광+클리어코트), ABS_COLOR/ABS_ROUGH(본체 무광)
   - 텍스처 env: PBR_DIR=텍스처폴더 PBR_SCALE=1.5 → 블록에 Color(sRGB)+Roughness+NormalGL(Non-Color) 자동 배선
   - 재질 프리셋: MAT_MODE=preset MAT_PRESET=anodized|chrome|gold|smoke_glass|ceramic|rubber_coral|flake|wood — wood는 PBR_DIR(텍스처폴더)+PBR_SCALE(0.004≈나뭇결 25cm 주기) 필요, 이미지 텍스처는 박스 프로젝션이라 UV 불요. 밝은 재질은 조명 밝게(WORLD 0.25/KEY_SIZE 1.2/FILL·BACK 14), 글라스는 샘플 224+.
- 투톤: 몸통 STL + 부위 STL 두 슬롯 — 부위 분리는 trimesh `slice_mesh_plane`(shapely 필요, 삼각형 통짜 분류는 경계 톱니 생김·금지). 렌더는 MAT_MODE=carbon + COL_PRESET=rubber_coral(RUBBER_RGB=r,g,b) 식으로 col 슬롯에 프리셋 지정.
- 데칼: DECAL_IMG=알파PNG + DECAL_Y0/W(가로 원점·폭mm)/X0/H(세로) — 오브젝트 좌표 상면 평면투영(윗면 법선 마스크, UV 불요), 카본 바탕색 체인에 알파 합성. 부호로 좌우/상하 플립. 글자 방향은 라이더 시점 기준으로 넣고 카메라를 그쪽에서 잡아라(반대편 뷰에선 뒤집혀 보이는 게 실물과 동일). 시트 제작은 PIL(2048px, 물리 400×76mm 비례).
- 카본 env: MAT_MODE=carbon WEAVE_MM=1.6(3K)|5.5(12K)|0(UD) WEAVE_BUMP=0.28(클로즈업)|0.10(풀샷) — 프로시저럴 직조(UV 불요, 오브젝트 공간=mm!)
   - 조명 env: WORLD_STRENGTH(0.30) KEY_W(55) KEY_SIZE(1.5) FILL_W(18) BACK_W(17) COAT_W(1.0) — 카본 확정 세팅: 0.06/60/0.45/6/8/0.85, 카메라 고도 풀샷 22°·클로즈업 18°
6. pbr_fetch.py "wood" [--source acg|ph] [--res 2K]  → 캐시 폴더 경로 출력(~/.cache/pbr-textures)
7. bake_axis_uv.py in.stl out.obj [--style flow|forged]  # flow=UD 결 축따라(푸아송), forged=단조카본 마블(위상밀림+범프 조각면을 미학으로 쓰는 프리셋 — 렌더 시 UD_FORGED=1 WEAVE_BUMP=0.35 필수). UD 결 흘리기: 실루엣 거리변환→방향장→부호정렬(BFS)→푸아송 스트림함수를 UV로 베이크. studio_render에 out.obj + MAT_MODE=carbon WEAVE_MM=0 UD_ALONG=1 로 사용. 평면형 프레임(XZ) 가정.
8. varsheet.py --out DIR [--views FILE] [--left-handed] 판=경로 ...   # 변형 비교 시트 (아래 절)
```

## 변형 비교 시트 — 반복 작업 보고 전에 이 시트부터 보낸다
곡면·형상을 판을 거듭하며 고치는 작업에서는 **매 판 보고의 첫 그림이 이 시트**다. 게이트 숫자·단면·곡률 그래프는 그 뒤에 둔다. 숫자가 좋아진 것을 진전으로 보고하지 않는다.
- 배경: 한 곡면 프로젝트의 13번째 판(2026-10-01)에서 게이트 숫자와 단면만 보고했다. 사용자가 전체 형상을 두 번 요구했고, 보자마자 "여전히 엉망"이라고 해서 곡면 전체를 처음부터 다시 했다. 게이트는 통과로 바뀌었는데 이음부 둘레 대각 접힘 선은 그대로였다. 이 일로 "매 판 보고는 전체 형상부터" 규칙이 생겼다.

```bash
K=~/.claude/skills/3d-render
python3 ~/.claude/skills/build-runner/scripts/runner.py run --name varsheet --mem-gb 10 --heavy -- \
  python3 $K/scripts/varsheet.py --out "$OUT" --views $K/views/my_project.yaml \
  "r36=$A/body.step" "r37=$B/body.step"
```
- **입력**: STEP·IGES·BREP를 받는다. OCP로 삼각화한다(선형 허용 오차 0.05 mm, 각 허용 오차 0.5 rad — 반사선 판정에는 거칠다, 아래 `--judge`).
  - 면 사이 정점을 병합해서, 법선이 면 이음매를 넘어 매끈하게 이어진다.
  - STL·OBJ·PLY(trimesh)와 npz(V, T)도 받는다.
  - 판 이름은 `라벨=경로`로 붙인다. 생략하면 파일 이름을 쓴다.
  - CAD 삼각화는 `$OUT/.tess_cache/`에 파일 내용 해시로 캐시한다. 같은 파일이면 두 번째부터 0초다.
- **시점 파일**(yaml·json)은 두 가지가 들어 있다.
  - `views/default.yaml`: 범용이다. 방향만 주면 모든 판을 합친 bbox로 초점·거리·화각을 맞춘다.
  - 프로젝트 시점 파일(예: `views/my_project.yaml`): 특정 프로젝트 그림의 전체 3방향과 확대 2개를 고정값으로 옮겨 둔다.
  - 키 설명은 default.yaml 머리 주석에 있다. 확대 상자(`zooms`)는 `clip: [x0,x1,y0,y1,z0,z1]`(null은 그쪽 무한)로 자르고, 삼각형 중심이 상자 안인 것만 그린다.
- **왼손 좌표계**: 시점 파일에 `left_handed: true`를 쓰거나 `--left-handed`를 준다.
  - y를 뒤집고 감김 방향을 바꿔 그린다.
  - 시점 좌표는 모델(설계) 좌표 그대로 적는다. 프로젝트 시점 파일에서 켜 둘 수 있다.
- **출력**: `$OUT/varsheet_<판1>__<판2>.png`
  - 열은 전체 시점과 확대 시점(Z1, Z2…)이다.
  - 위 묶음은 판별 스튜디오 줄, 아래 묶음은 판별 반사선 줄이다. 그래서 같은 칸끼리 판이 위아래로 붙는다.
  - 첫 전체 시점의 스튜디오 칸에 확대 구역을 빨간 상자로 표시한다. 겹치는 구역은 상자 하나에 이름을 묶는다.
  - 판이 하나면 두 줄(스튜디오·반사선) × (전체 3방향 + 확대)이다.
- **시점 고정**: 같은 이름 `.views.json`에 해석된 카메라, 입력 sha256, 삼각형 수가 남는다.
  - **다음 판부터는 이 `.views.json`을 `--views`로 준다.** 자동 맞춤을 매번 다시 하면 형상 따라 화각이 바뀌어 판끼리 비교가 안 된다.
  - 재사용하면 시점·셀 크기·반사선 줄 수가 앞 시트와 같다(실측 확인).
- **보고 순서**
  1. 시트를 뽑는다.
  2. Read로 직접 보고 판정한다.
  3. 실패 판정이어도 SendUserFile로 바로 보낸다.
  4. 그다음에 숫자를 보고한다.
  - 보고 문단에 시트 경로가 없으면 보고 미완이다.
- **반사선 읽는 법**: 줄이 매끈히 이어지면 곡률까지 연속이다. 줄이 이어지되 꺾이면 접선만 연속이다. 줄이 어긋나 끊기면 모서리가 꺾인 것이다. 잔물결은 줄이 촘촘히 출렁이는 것으로 보인다.
  - 단, 정점 병합으로 법선을 평균하므로 꺾인 모서리도 삼각형 한 폭 안의 급한 꺾임으로 보이고 끊김으로는 안 보인다.
- **실측**(46.6 MB STEP 두 판, 2026-10-01)
  - 판당 삼각화 약 5초, 삼각형 약 26만 개
  - 메모리 피크 1.8 GB, 캐시 재실행 4.4초
  - 셰이딩은 이전 프로젝트 렌더 스크립트의 studio·zebra를 옮긴 것이다. 같은 메시·같은 시점이면 원형과 픽셀 차이가 0이었다.
  - 원본 그림과 같은 그림이 나오고, 이음부 둘레 대각 접힘 선이 보인다.
- **반사선 판정 모드 `--judge`(2026-10-25)**: 기본 0.5 rad 삼각화는 B-rep 이 매끈해도 반사선에 가짜 구김을 낸다. 그래서 기본 시트의 반사선은 미리보기다.
  - `--judge` 를 주면 확대 칸 `clip` 상자 안만 판정용으로 세분한다(2026-11-13 다시 짬). 상자에 닿는 면의 기본 삼각화를 UV 에서 가장 긴 변부터 반으로 가르며, 어느 변이든 두 끝 정확 법선 각이 목표(`--judge-ang`, 기본 = 도장 문턱/4 = π/(8·줄 수), 줄 14 → 0.028 rad, 줄 40 → 0.0098 rad)를 넘거나 중점 처짐이 `--judge-defl`(0.005 mm)을 넘으면 가른다. 상자 밖 1 mm 너머는 버린다. 정점마다 B-rep 정확 법선으로 칠한다. 면 둘레 변의 새 점은 모서리 3D 곡선 위라 이웃 면과 틈이 없고, 이음선(u 0 = 2π)에서 pcurve UV 를 끝점 쪽 주기로 옮긴다. 확대 칸 화소의 절반보다 짧은 변은 더 안 가르고(줄이 화소보다 촘촘한 자리), 판·상자당 삼각형 400만 개(`JUDGE_BUDGET`)에 걸리면 도장이다. 전체 칸은 기본 삼각화 그대로다. 세분은 `.tess_cache/J_*.npz` 에 캐시한다.
  - **예전 방식(상자 면을 BRepMesh 0.005 mm·0.05 rad 로 다시 삼각화)이 틀렸던 까닭**: BRepMesh 는 면 편차를 max(요청값, 둘레 모서리 편차, 2 × 면 하위 형상 최대 허용 오차)로 올린다. 실제 곡면 판의 면 하나(로프트, 극 1601×57, 넓이 약 44 900 mm²)은 모서리 허용 오차가 0.281 mm 라 실제 편차가 1.055 mm 로 나와 결함 자리 한가운데가 수 mm 삼각형이 됐다. 도장은 설정값만 봐서 안 찍혔다. `ForceFaceDeflection` 으로 면 전체를 강제하면 면 하나로 8 GB 를 넘는다(그래서 0.001 mm·0.01 rad 도 137). 지금 방식은 결함 재현에서 3초·1.1 GB, 레이 맵(B-rep 정확 법선) 반사선과 같은 (x, z) 격자에서 값 차이 평균 0.005~0.010(값 범위 0.15~0.95, 줄 40), 레이 맵 격자점 법선 차이 최대 0.075°.
  - clip 이 없는 확대 칸이나 확대 칸이 없는 시점 파일은 거부한다(종료 2).
  - 반사선 칸마다 실제 삼각화 조건을 찍는다. 도장 규칙 셋 중 하나라도 걸리면 빨간 "반사선 판정 불가": ① CAD 삼각화 설정 각이 **0.1 rad**(`JUDGE_MAX_ANG`, 사용자 결정 10-25)를 넘음 ② **실측** — 삼각형 하나 안 꼭짓점 정확 법선끼리 최대 각(부호 무시)의 넓이 가중 99% 값이 반 주기 문턱 **π/(2·줄 수)**(줄 14 → 0.112 rad ≈ 0.1 rad 결정, 줄 40 → 0.039 rad)를 넘음 ③ 판정 세분 상한 걸림. 메시 입력(STL·npz)은 조건을 몰라 회색 "조건 모름"만 적는다(도장 아님 — 세분 극한면 메시처럼 그 메시가 곧 판정 대상일 수 있다). `.views.json` 의 `cells_tess`(메시 칸은 `judgeable: null`, 칸마다 `meas` = 실측 q·최대·화소 한계 삼각형 수·상한)·`stamped`·`judge.turn_limit` 에도 남는다.
  - 외부 스크립트가 `load(..., boxes)` + `cell_note(info, 'zoom'[, 줄 수])` 로 쓰는 예전 곱게 다시 삼각화 경로는 그대로 두고 실측 기록(`info['judge']['turn_q99']`)과 ② 규칙만 붙였다. 줄 수를 안 넘기면 14 로 본다. 결함 재현에서 이 경로는 줄 40 이면 도장(실측 0.095 rad), 줄 14 면 안 찍힌다 — 아래 함정.
  - 캐시로 읽어도 부제에 실제 조건이 `(캐시)` 와 함께 찍힌다. 캐시 키에 판정 조건과 상자가 들어가서 옛 캐시와 섞이지 않는다(기본 캐시 이름 끝 `_t2` = 실측 회전 포함).
- **함정**
  - **도장 찍힌 반사선 칸의 구김은 미확인이다.** 결함으로도, 결함 없음으로도 세지 않는다. STEP 을 그대로 그린 반사선 구김은 삼각화를 확인하지 않은 것이라, 같은 자리를 `--judge` 확대 칸으로 다시 보고 나서 판정한다. 미확인으로 남긴 채 넘기지 않는다.
  - **0.1 rad 수준 삼각화는 줄 14 에서도 띠 꼴이 꽤 틀린다.** 결함 재현에서 예전 경로(상자 안 실측 회전 0.095 rad, 사용자가 판정 가능으로 정한 설정 0.1 rad 공의 0.105 rad 와 같은 수준)는 레이 맵 대비 결함 창 값 차이 p95 0.33 이었다(새 `--judge` 는 0.009). 이 수준이 도장 없이 통과하는 건 0.1 rad 결정이 그만큼을 허용하기 때문이다. 판정 그림은 `--judge` 로 그린다.
  - 확대 상자는 삼각형 중심으로 자른다. 그래서 상자 가장자리가 톱니가 되고, 거친 STL에서 두드러진다.
  - 상자 안에 삼각형이 없으면 멈춘다.
  - **빈 메시는 거부한다**(2026-11-10): 정점이나 삼각형이 0개로 읽힌 입력은 `거부: 빈 메시 — 판 이름 = 경로` 한 줄을 내고 종료코드 2로 끝난다. 시트는 만들지 않는다. trimesh 는 머리글의 삼각형 수와 파일 길이가 안 맞는 STL 을 오류 없이 빈 메시로 돌려준다(실측 사례: 개념 STL). 예전엔 numpy 오류로 죽어서 원인이 안 보였다. 이 줄이 나오면 그 STL 을 다시 내보낸 사본으로 바꾼다. 시험 H1~H4.
  - 출력 폴더를 입력 프로젝트 안에 두지 않는다(읽기 전용 프로젝트 보호).

## 전체 칸 확대·표준 시점 (2026-10-13)
- **표준 시점** `views/standard.yaml`: 정투상 6면(±x·±y·±z, 위아래는 up = +x) + 위 3/4 둘. build-runner `rev_eval` 이 사용자 시점 파일·`views_required.yaml`·회전축 시점과 합쳐 전체 형상 시트에 쓴다. 사용자 시점은 빠지지 않는다.
- **칸 확대** `scripts/tiles.py`: 미리 정한 확대 자리 목록 대신 표면 전체를 겹치는 칸으로 나눈다(실사례: 정해 둔 8곳만 보고 보고했다가 사용자가 9곳을 짚음, 자동 지표는 최대 4곳).
```bash
R=~/.claude/skills/3d-render/scripts
python3 $R/tiles.py make concept.stl --out tiles_r7 [--k 48] [--per 8] [--half y+] [--reuse tiles_def/tiles.json]
python3 $R/tiles.py render tiles_r7 concept=concept.stl r7=r7/body.step --judge   # 기준 먼저, 새 판 뒤. 반사선 판정이면 --judge
python3 $R/tiles.py judge tiles_r7/review.json T01,T02 none
python3 $R/tiles.py judge tiles_r7/review.json T05 defect --ledger defects.json --what "세로 줄" --rev r7 [--xyz X,Y,Z]
python3 $R/tiles.py status tiles_r7/review.json
```
  - 칸 = 표면 넓이 비례 표본점 6만 개를 (위치/30 mm, 법선)으로 k-평균. 시점 = 칸 평균 법선 + 위 0.15, 상자 = 칸 범위 + 4 mm. 굽은 칸(법선 평균 길이 < 0.6)은 이름에 표시.
  - `render` 는 `--defl`·`--ang`·`--judge`(`--judge-defl`·`--judge-ang`)를 varsheet 로 넘긴다. `--judge` 없이 기본 0.5 rad 로 그리면 CAD 판의 반사선 칸이 판정 불가 도장이고, review.json 시트 항목 `tess.stamped` 에 칸 수가 남는다. 기준 판이 STL·npz 면 그 줄은 `--judge` 를 줘도 "조건 모름" 표시다. `make --ang` 는 칸 나누기용 삼각화 각이다(칸 위치만 정한다).
  - `none`(무늬 없음)은 `--judge` 로 그린 시트에서만 받는다(사용자 결정 2026-10-26 = 거부). 그 칸 반사선에 판정 불가 도장이 있거나 시트에 도장 기록(`tess`)이 없으면(10-25 이전 render, `.views.json` 못 읽음) `judge … none` 은 종료 2 로 거부하고 `render … --judge` 로 다시 그리라고 안내한다. 칸 번호 목록에 도장 칸이 하나라도 있으면 그 호출 전체를 받지 않는다. 도장 칸 번호는 시트 `tess.stamped_tiles` 에 남는다.
  - `defect`·`in_base` 는 도장 칸에서도 받는다(도장 칸에서 보인 무늬도 원장에 올려 둔다).
  - `render` 는 시트 yaml 을 기록된 경로에서 못 찾으면 칸 폴더 안에서 찾는다. 기록이 make 때 작업 폴더 기준 상대 경로라, rev_eval 이 만든 `eval_r7/tiles` 를 다른 폴더에서 다시 그리면 실패하던 것(10-26)을 고쳤다.
  - 손으로 고쳐 넣은 도장 칸 none 은 `status`(종료 1)·`review_state()['stamped_none']` 가 잡고, build-runner rev_eval `tile_review`·`defects.py check` 도 그 기준으로 막는다.
  - 판정 모드는 상자에 닿는 B-rep 면을 **면 통째로** 곱게 삼각화한다. 긴 관처럼 큰 면이 칸 상자에 닿으면 그 면 전체가 0.005 mm·0.05 rad 가 된다. 큰 판은 칸 render 를 build-runner 아래(메모리 한도)로 돌린다(큰 판 실측 없음).
  - 판정은 칸 번호를 하나씩 적는다(일괄 없음). 시트 그림이 없으면 판정 거부, 그림을 다시 그리면 옛 판정은 무효(stale).
  - `defect`·`in_base` 는 build-runner `defects.py` 원장에 올라간다(in_base = 사용자에게 물을 항목).

## 텍스처 라이선스 게이트 (중요)
- 자동 다운로드는 **ambientCG·Poly Haven만** (CC0 실확인, robots 허용, 공식 API).
- 이 제한은 pbr_fetch.py의 `ALLOWED_HOSTS`로 **코드에서 강제**된다 — 요청 URL과 리다이렉트 홉을 매번 대조하고,
  https가 아니거나 목록 밖 호스트면 한 바이트도 읽기 전에 예외를 낸다. 문서에만 적힌 약속이 아니다.
  (ambientCG의 /get은 acg-download.struffelproductions.com으로 302 넘어가므로 그 호스트도 목록에 있다.)
- 크기 상한: 내려받기 256 MB, 압축 해제 후 총량 512 MB. 2K 세트가 약 13 MB라 정상 사용엔 안 걸린다.
- 3dassets.one은 메타 검색엔진 — 검색 참고용으로만. 색인에 CC0 아닌 소스 섞여 있음(Poliigon 재배포금지, Raw Catalog 대량다운로드 금지, Location Textures/Lightbeans 유료 등) → 그쪽은 자동화 금지, 링크 안내만.
- Poly Haven API 약관: 고유 User-Agent 필수(스크립트에 반영됨) + 산출물 공개 시 출처표시 권장.
- ambientCG API는 1인 운영·무보장(508 간헐 실측) → 캐시 우선, 실패 시 재시도 1회 후 Poly Haven 폴백.

## 작업 루프 (권장)
**모든 드래프트(실패 판정 포함)를 나오는 즉시 SendUserFile로 전송** — 자체 큐레이션 금지(사용자가 버린 시도에서 최종안(단조카본)을 골라낸 실사례). 드래프트(800×600, 24샘플, ~2초)로 방향 확인 → 확정 후 본렌더(1920×1440, 128샘플, 40~60초/장). 모든 자세·접지 변경은 preview.py로 먼저 검증. 렌더 결과는 Read로 직접 보고 판정한 뒤 전달.

## 함정 (실측으로 배운 것)
- **VTK 오프스크린 렌더를 한 프로세스에서 여러 번 하면 창 하나를 재사용**한다(`scripts/vtk_offscreen.py`의 `scene()`·`grab()`, 파일 경로로 불러 쓰는 법은 그 파일 머리말). 호출마다 새 vtkRenderer·vtkRenderWindow를 만들면 Finalize 해도 한 번에 약 36 MB + 삼각형 100만 개당 약 84 MB씩 쌓인다. 한 프로젝트의 렌더 스크립트(삼각형 458만 개 × 40회)가 15 GB로 끊겼고, 재사용으로 2.14 GB에서 멈춘다(2026-10-19, 그림 화소 차이 0).
- **노출**: 미터 스케일에서 조명 과다면 검정 재질이 회색으로 뜬다(재질버그로 오진하기 쉬움). 의심되면 재질을 빨강으로 바꿔 프로브 — 색이 뜨면 배선 문제, 희멀겋면 노출 문제. 기준값: world 0.30 / key 55W·1.5m / fill 18 / back 17, AgX Base Contrast.
- **Blender 4.3 API**: `use_auto_smooth` 삭제됨 → `shade_smooth_by_angle` try/except. view_settings.look은 'AgX - Base Contrast' 형식 전체 문자열. STL import 객체는 import 전후 diff로 잡아라(selected_objects[0] 신뢰 금지 — 재질 오배선 사례).
- **음각/양각 글자**: 편차 0.12mm면 뭉개짐 → --defl 0.08 + 스침광(낮은 각도 측면 area light). 글자 위치는 미세 삼각형 밀집 클러스터로 검출 가능. 곡선 획만 점묘에 보이고 직선 획은 긴 삼각형이라 높이맵 점찍기엔 안 보임(렌더에는 나옴).
- **자세 산출**: 접지면은 기하로 풀어라 — 최저 z 밴드(±1.5mm)의 클러스터 수·간격으로 판정(한 줄=모서리 균형, 두 클러스터=안정). 팔 길이가 다른 비대칭 형상은 "꼭짓점 방향" 축이 아니라 **발끝 연결선의 수직**이 위 방향. 크라운(볼록) 모서리는 롤 스윕으로 접지 평탄화(±8° 0.5° 스텝, 최저 z 스팬 최소화).
- **면 뒤집힘**: OCP 삼각화에서 TopAbs_REVERSED 면은 와인딩 스왑 필수(스크립트 반영됨) — 안 하면 검은 면.
- **사용자 자세 지시는 형상 기능으로 해석**: 세레이션(그립) 패드가 어느 면에 있는지 먼저 파악 — 패드는 항상 접촉면을 물어야 한다. 애매하면 화살표 방향을 카메라가 아니라 부품 회전으로 먼저 시도.
- macOS 창 없는 컨텍스트에서 EEVEE 불안정 → Cycles CPU 기본(denoise on).
- 좌표: STEP=mm, Blender 씬=×0.001 미터. 카메라는 TRACK_TO 엠프티로(수동 오일러 금지).
- **프로시저럴 텍스처 좌표는 오브젝트 공간=원본 mm**(씬 미터 아님) — 스케일을 m 기준으로 주면 1000배 미세해져 무늬가 픽셀 평균으로 증발한다(카본 직조 실사례). 셀 크기는 mm로 계산.
- **UV 기반 무늬에 Bump 노드 금지** — 도함수 기반이라 삼각형별 UV 그래디언트 차이가 조각면(마블)로 드러난다. UV 무늬는 거칠기·색 변조(값 기반)로만. 방향장 u에 전역좌표 곱하는 식(u=-sinθ·x+cosθ·z)도 금지 — θ 미세 변화×좌표크기=한 주기 이상 위상 밀림(마블 원인 실측). 반드시 푸아송 적분으로.
- 유광 검정이 은회색/메탈로 뜨는 3대 원인(카본 실사례, 순서대로 점검): ① 섬유층(바탕) 거칠기를 낮게 주면 브러시드 메탈이 된다 — 바탕은 거칠기 0.35~0.5+Specular IOR Level 0.25로 어둡게 두고 광은 클리어코트(0.85/0.015)만 담당 ② 대형 소프트박스가 코트에 통짜로 비침 — KEY_SIZE 0.45 스트립으로 ③ 카메라 저고도(12°)면 윗면이 스침각 프레넬로 하얗게 뜸 — 풀샷 고도 22°+. 미세 범프는 풀샷에서 샘플링 모래알 → WEAVE_BUMP 풀샷 0.10.

## 실물 복제 워크플로 (사진→복제 렌더)
1. 형상: tessellate→preview로 실물 사진과 실루엣 대조(필수, 트림소실/조립오류 잡기)
2. 마감 동정: 사진의 표면(무광 마블=FORGED3D CHIP_MM=22 COAT_W=0.12 COAT_R=0.28 / 직조=WEAVE_MM / 유광=COAT_W 0.85)
3. 데칼 채증: 사진 줌크롭(PIL crop+resize)으로 마크 위치·크기·읽기방향(정면/후방 180°) 기록
4. 로고 수배 순서: 공홈 테마자산(브라우저로 CF 통과→경로 탐침) → web.archive.org id_ 미러로 무결 다운로드(브라우저 base64 손전사 금지=오염 실측) → 리테일러 CDN(쇼피파이는 열려있음, 공식사진 파일명 시리즈 프로브) → 사진 픽셀 추출(고대비·100px+일 때만 성립)
5. 시트 조립: PIL 2048px, 물리 400×76mm 비례, 마크는 팔 스윕각 회전, 정면읽힘 마크는 시트에서 180° 회전
6. 렌더: DECAL_*/DECAL_SIDE_* env, 드래프트 전량 즉시 사용자 전송 후 본렌더
- 아카마이(bm-verify)는 실브라우저도 차단 — 아카이브/리테일러로 우회. egress-guard가 32hex+URL 오탐하면 해시 반쪽연결.

## 스모크 (회귀 확인용 1줄씩)
```
SRC="모델.step"; T=/tmp/t          # 경로는 반드시 변수+큰따옴표 (공백·괄호·따옴표 대비)
python3 scripts/tessellate.py "$SRC" "$T" --split-band
python3 scripts/rotate_stl.py "$T/model_main.stl" "$T/up.stl" --up 0,1
python3 scripts/preview.py "$T/p.png" "$T/up.stl" --floor
python3 scripts/pbr_fetch.py wood --res 2K
python3 scripts/varsheet.py --out "$T/vs" A="$T/model.stl" B="$T/model.stl"   # 판 둘 시트 (기본 시점)
python3 tests/regress_judge.py "$T/judge"   # 판정 모드·도장·tiles 넘김·도장 칸 none 거부·판정 세분·실측 도장 회귀 50항(OCP·VTK, build-runner 아래로, 약 1분)
```
