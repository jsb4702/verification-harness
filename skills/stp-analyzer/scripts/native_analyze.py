"""stp-analyzer 네이티브 분석 백엔드 — 브라우저 WASM 힙(2GB 고정) 한계 초과 대형 STEP용.
로컬 br_server가 임포트해 사용. 파일은 localhost 밖으로 안 나감(로컬 전용 원칙 유지).
출력 스키마 = stp-worker.js 'result' 페이로드와 동형(바이너리 버퍼 + 희소 JSON).
"""
import threading
import time
import numpy as np


_SID = [0]


class Session:
    """분석 1회분 상태 — shape·엔티티 리스트·전송버퍼. 새 분석 시 통째 교체.
    sid: 단조증가 세션번호 — 클라이언트가 meta/buf/측정을 같은 분석에 결박(혼합 방지)."""
    def __init__(self):
        _SID[0] += 1
        self.sid = _SID[0]
        self.status = dict(stage='대기', done=False, error=None, sid=self.sid)
        self.shape = None
        self.faces = []
        self.edges = []
        self.vertices = []
        self.bufs = {}          # name -> bytes
        self.meta = None
        self.child = None       # 세션 0009: 부피·넓이 자식 프로세스
        self.served = set()     # 세션 0001-perf: 페이지가 받아 간 버퍼 이름(br_server 가 채움) — 다 받아 간 뒤 캐시를 씀
        self.fname = None       # 세션 0001-perf: 원래 파일 이름(업로드면 X-Filename, 캐시 목록 표시용)
        self.ck = None          # 세션 0003: 다시 열기 캐시 열쇠(_cache_key) — /native/colors 가 같은 항목에 색·트리를 씀
        self.colors_rec = None  # 세션 0003: 캐시 항목이 아직 안 써졌을 때 받아 둔 색 기록(_cache_save 가 이름 바꾼 뒤 씀)
        self.colors_lock = threading.Lock()


def _P(p):
    return [p.X(), p.Y(), p.Z()]


# 세션 0015(2026-11-28): 큰 형상은 솔리드 묶음별로 삼각화. BRepMesh_IncrementalMesh 를 형상 통째로 부르면 끝날 때까지 면마다
# 작업 자료를 쥐고 있어 메모리가 면 하나에 약 50 KB 늘어난다(큰 부품 하나 면 36,538 개 = +1.8 GB, 병렬·순차 같음) → 448,753 면
# 배 전체는 약 22 GB 라 메모리 감시(한 작업 15 GB)가 서버를 죽였다. 나눠 부르면 늘어남이 거의 없다.
# 나누는 단위 = 솔리드(그다음 솔리드 밖 셸, 그다음 셸 밖 면)를 면 MESH_CHUNK 개쯤 되게 모은 묶음. 솔리드를 가르면 묶음 경계
# 모서리의 점 나눔이 한쪽 면만 보고 정해져 곡면 삼각망이 조금 달라진다(seatlug 면 140 개를 97 개 묶음으로 자르면 삼각형
# 10,328 → 10,312). 솔리드 단위면 큰 부품 하나(솔리드 332)에서 통째와 면마다 삼각망이 비트 단위로 같다. 솔리드 하나가
# MESH_SPLIT 면을 넘을 때만 그 솔리드를 면 묶음으로 가른다(메모리 우선). 근거 ~/stepview-app/tests/big0015/NOTES.md.
# 면이 MESH_WHOLE_MAX 이하면 예전처럼 통째로 한 번 — 보통 파일은 동작 그대로. 묶음 사이에 GIL 이 풀려 상태 질의도 답한다.
MESH_WHOLE_MAX = 20000
MESH_CHUNK = 4096
MESH_SPLIT = 20000


def _mesh_groups(shape):
    """솔리드 → 솔리드 밖 셸 → 셸 밖 면 차례로 (모양, 면 수)."""
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID

    def nfaces(s):
        n = 0
        e = TopExp_Explorer(s, TopAbs_FACE)
        while e.More():
            n += 1
            e.Next()
        return n
    out = []
    for kind, avoid in ((TopAbs_SOLID, None), (TopAbs_SHELL, TopAbs_SOLID), (TopAbs_FACE, TopAbs_SHELL)):
        ex = TopExp_Explorer(shape, kind) if avoid is None else TopExp_Explorer(shape, kind, avoid)
        while ex.More():
            s = ex.Current()
            out.append((s, 1 if kind == TopAbs_FACE else nfaces(s)))
            ex.Next()
    return out


def mesh_chunked(shape, defl, angle, parallel, faces=None, st=None, tail=''):
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE
    if faces is not None:
        nF = len(faces)
    else:
        nF = 0
        ex = TopExp_Explorer(shape, TopAbs_FACE)
        while ex.More() and nF <= MESH_WHOLE_MAX:
            nF += 1
            ex.Next()
    if nF <= MESH_WHOLE_MAX:
        BRepMesh_IncrementalMesh(shape, defl, False, angle, parallel)
        return
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS, TopoDS_Compound
    b = BRep_Builder()
    groups = _mesh_groups(shape)
    total = sum(n for _, n in groups)
    done = [0]

    def run(items, n):
        if st is not None:
            st['stage'] = f'삼각화 {done[0]:,}/{total:,}면 {tail}'.rstrip()
        comp = TopoDS_Compound()
        b.MakeCompound(comp)
        for s in items:
            b.Add(comp, s)
        BRepMesh_IncrementalMesh(comp, defl, False, angle, parallel)
        done[0] += n
    pack, pn = [], 0
    for s, n in groups:
        if n > MESH_SPLIT:                     # 아주 큰 솔리드 하나 — 면 묶음으로 가름(경계 모서리 점 나눔이 조금 달라질 수 있음)
            if pack:
                run(pack, pn)
                pack, pn = [], 0
            fl = []
            e = TopExp_Explorer(s, TopAbs_FACE)
            while e.More():
                fl.append(TopoDS.Face_s(e.Current()))
                e.Next()
            for k in range(0, len(fl), MESH_CHUNK):
                run(fl[k:k + MESH_CHUNK], len(fl[k:k + MESH_CHUNK]))
            continue
        pack.append(s)
        pn += n
        if pn >= MESH_CHUNK:
            run(pack, pn)
            pack, pn = [], 0
    if pack:
        run(pack, pn)


# 부피·넓이 = 적응 적분(eps 1e-7) + 어긋남 검사 (세션 0008, 2026-11-26, 사용자 결정 11-25 '적응 적분+어긋남 검사'; 워커 stp-worker.js gpRobust 와 같은 규칙).
# 근거 ~/stepview-app/tests/m2n/app/worker_vol_0007_20261125/NOTES.md — 기본 적분(비적응형)은 STEP 9개 중 4개에서 전체 부피 −0.39~+0.34 %, 면 하나 넓이 최대 −62 %.
# 규칙: 기본·적응 차가 max(0.1 %, 바닥값 넓이 1e-10·대각² / 부피 1e-12·대각³) 안이면 적응 값. 넘으면 그 형상 복사본을 촘촘히 삼각화
# (부피 대각×4e-5 · 넓이 대각×1e-4, 각도 0.1 rad)해 삼각망 값에 가까운 쪽. 두 적분이 1 % 넘게 갈리고 둘 다 삼각망에서 0.5 % 넘게 멀면
# 삼각망 값(선형 돌출 면에서 적응 적분도 틀리는 경우). 화면용 삼각망(각도 0.5 rad)은 면 넓이가 최대 221 % 틀려 판정에 안 씀.
# 복사본 삼각화가 한 면이라도 실패하면 판정 없이 적응 값.
def _gp_of(s, kind, mode):
    from OCP.GProp import GProp_GProps
    from OCP.BRepGProp import BRepGProp
    g = GProp_GProps()
    if kind == 'vol':
        if mode == 'ad':
            BRepGProp.VolumeProperties_s(s, g, 1e-7, False, False)
        else:
            BRepGProp.VolumeProperties_s(s, g, False, False, mode == 'tri')
    else:
        if mode == 'ad':
            BRepGProp.SurfaceProperties_s(s, g, 1e-7, False)
        else:
            BRepGProp.SurfaceProperties_s(s, g, False, mode == 'tri')
    return g


def _mesh_ref(s, kind):
    """복사본을 촘촘히 삼각화한 GProps, 실패면 None (원본 형상의 화면용 삼각망은 건드리지 않음)."""
    import math
    try:
        from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
        from OCP.BRepMesh import BRepMesh_IncrementalMesh
        from OCP.Bnd import Bnd_Box
        from OCP.BRepBndLib import BRepBndLib
        from OCP.TopExp import TopExp_Explorer
        from OCP.TopAbs import TopAbs_FACE
        from OCP.TopoDS import TopoDS
        from OCP.BRep import BRep_Tool
        from OCP.TopLoc import TopLoc_Location
        c = BRepBuilderAPI_Copy(s, True, False).Shape()
        bb = Bnd_Box()
        BRepBndLib.Add_s(c, bb, False)
        d = math.dist(_P(bb.CornerMin()), _P(bb.CornerMax())) or 1.0
        BRepMesh_IncrementalMesh(c, max(d * (4e-5 if kind == 'vol' else 1e-4), 1e-5), False, 0.1, False)
        e = TopExp_Explorer(c, TopAbs_FACE)
        while e.More():
            if BRep_Tool.Triangulation_s(TopoDS.Face_s(e.Current()), TopLoc_Location()) is None:
                return None
            e.Next()
        return _gp_of(c, kind, 'tri')
    except Exception:
        return None


def _gp_robust(s, kind, diag):
    """→ (값, 무게중심 [x, y, z], 'ad'|'def'|'mesh')"""
    import math
    gd = _gp_of(s, kind, 'def')
    try:
        ga = _gp_of(s, kind, 'ad')
    except Exception:
        ga = None
    if ga is None:
        return (gd.Mass(), _P(gd.CentreOfMass()), 'def')
    d, a = gd.Mass(), ga.Mass()
    floor = 1e-12 * diag ** 3 if kind == 'vol' else 1e-10 * diag * diag
    g, how = ga, 'ad'
    if not math.isfinite(a) and math.isfinite(d):
        g, how = gd, 'def'
    elif math.isfinite(d) and abs(d - a) > max(1e-3 * abs(a), floor):
        gm = _mesh_ref(s, kind)
        if gm is not None:
            r = gm.Mass()
            if math.isfinite(r):
                ed, ea = abs(d - r), abs(a - r)
                if abs(d - a) > 0.01 * abs(a) and ed > 0.005 * abs(r) and ea > 0.005 * abs(r):
                    g, how = gm, 'mesh'
                elif ed < ea:
                    g, how = gd, 'def'
    return (g.Mass(), _P(g.CentreOfMass()), how)


IGES_SEW_TOL = 0.01   # mm — IGES 낱장 면 sewing 허용오차


def _detect_fmt(path):
    """내용으로 STEP/IGES 판별 (업로드 임시파일은 확장자가 .step 고정이라 확장자만으론 못 믿음).
    STEP = 앞부분에 ISO-10303-21 / IGES = 첫 행 73열이 S(시작) 또는 G(전역) 구역 문자."""
    with open(path, 'rb') as f:
        head = f.read(4096)
    if b'ISO-10303-21' in head:
        return 'STEP'
    first = head.split(b'\n', 1)[0].rstrip(b'\r')
    if len(first) >= 73 and first[72:73] in (b'S', b'G'):
        return 'IGES'
    if path.lower().endswith(('.igs', '.iges')):
        return 'IGES'
    return 'STEP'


_CURRENT = [None]   # 세션 0008: 지금 분석 중인 Session — 앞 파일의 부피·넓이 뒤 계산(_props)은 이게 바뀌면 멈춤


def analyze(path, ses, lazy_edge_faces=20000):
    """path의 STEP을 파싱·삼각화·집계해 ses에 버퍼/메타 적재. 예외는 status.error로.
    세션 0008: status.done=True(화면·측정 가능) 뒤에 같은 스레드에서 부피·넓이·무게중심을 계속 계산(_props) →
    status.props = 'pending' → 'done'(meta 의 geom·solids·gpHow·propsMs 갱신) | 'cancelled' | 'error', 진행 = status.propsMsg."""
    _CURRENT[0] = ses
    try:
        _analyze(path, ses, lazy_edge_faces)
    except Exception as e:
        ses.status.update(error=f'{type(e).__name__}: {e}', done=True)
    finally:
        c = getattr(ses, 'child', None)        # 세션 0009: 부피·넓이 자식 프로세스가 남아 있으면 끝냄
        if c is not None:
            _child_kill(c)
            ses.child = None


def _analyze(path, ses, lazy_edge_faces):
    from OCP.STEPControl import STEPControl_Reader
    from OCP.IFSelect import IFSelect_ReturnStatus
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopExp import TopExp, TopExp_Explorer
    from OCP.TopAbs import (TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX, TopAbs_SOLID,
                            TopAbs_Orientation)
    from OCP.TopTools import (TopTools_IndexedDataMapOfShapeListOfShape,
                              TopTools_IndexedMapOfShape)
    from OCP.TopoDS import TopoDS
    from OCP.TopLoc import TopLoc_Location
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Surface, BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_SurfaceType, GeomAbs_CurveType
    from OCP.GProp import GProp_GProps
    from OCP.BRepGProp import BRepGProp
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    t0 = time.time()
    st = ses.status

    # 엔티티 수 — 정규식 바이트 스캔(JS 카운터와 동일 정의: 행두 공백* #숫자 공백* =).
    # 2청크 파이프라인: 각 매치는 시작위치가 속한 청크 라운드에서 1회만 집계,
    # 64B 룩어헤드로 경계 걸친 패턴 완성. 행두 판정은 직전 바이트 '\n' 여부로 (스트림 정합).
    fmt = _detect_fmt(path)
    # 세션 0001-perf: 다시 열기 캐시 — 같은 내용(sha256)·같은 엔진이면 읽기·변환·삼각화·수집(·정밀 값)을 건너뜀
    ck = _cache_key(path, st, lazy_edge_faces)
    ses.ck = ck                                 # 세션 0003: 색·트리 캐시(colors.json)가 같은 항목을 쓰도록
    if ck is not None and _cache_open(ck, ses, st, t0, path, fmt):
        return
    ses.child = _spawn_props_child(path, fmt)   # 세션 0009: 부피·넓이 자식 프로세스 — 같은 파일을 나란히 읽고 계산(못 띄우면 None → 이 스레드에서)
    st['stage'] = '엔티티 카운트'
    import re as _re
    ent_re = _re.compile(rb'(?m)^[ \t]*#\d+[ \t]*=')
    n_ent = 0
    if fmt == 'IGES':
        # IGES 엔티티 수 = 디렉터리(D) 구역 행 수 / 2 (엔티티당 D행 2개, 73열 = 구역 문자)
        n_d = 0
        with open(path, 'rb') as f:
            for line in f:
                if len(line) >= 73 and line[72:73] == b'D':
                    n_d += 1
        n_ent = n_d // 2
    else:
        with open(path, 'rb') as f:
            prev = None
            prev_at_line_start = True            # 파일 시작 = 행두
            while True:
                chunk = f.read(16 * 1048576)
                if prev is not None:
                    window = prev + (chunk[:64] if chunk else b'')
                    for m in ent_re.finditer(window):
                        if m.start() >= len(prev):
                            break                # 룩어헤드 영역 시작분은 다음 라운드 몫
                        if m.start() == 0 and not prev_at_line_start:
                            continue             # 청크 경계가 행 중간을 자른 가짜 행두
                        n_ent += 1
                    prev_at_line_start = prev.endswith(b'\n')
                if not chunk:
                    break
                prev = chunk

    shape, sew_tol = _read_shape(path, fmt, st)   # 세션 0009: 부피·넓이 자식 프로세스와 같은 코드
    ses.shape = shape

    # 면수·loose bbox → 적응 deflection (워커와 동일 공식)
    faces = _face_list(shape)
    nF = len(faces)
    bb = Bnd_Box()
    BRepBndLib.Add_s(shape, bb, False)
    cmin, cmax = bb.CornerMin(), bb.CornerMax()
    ldiag = float(np.linalg.norm(np.array(_P(cmax)) - np.array(_P(cmin)))) or 1.0
    adapt = min(max(1.0, (nF / 5000.0) ** 0.5), 7.5)
    defl = max(ldiag * 0.0008 * adapt, 1e-3)

    st['stage'] = f'삼각화 — {nF:,}면 (deflection {defl:.3f})'
    mesh_chunked(shape, defl, 0.5, True, faces, st, f'(deflection {defl:.3f})')   # 네이티브 = 병렬 삼각화 · 세션 0015: 큰 형상은 면 묶음별

    # ---- 면 수집: 메시 + 타입 + 축 ----
    ST, CT = GeomAbs_SurfaceType, GeomAbs_CurveType
    tname = {ST.GeomAbs_Plane: 'Plane', ST.GeomAbs_Cylinder: 'Cylinder',
             ST.GeomAbs_Cone: 'Cone', ST.GeomAbs_Sphere: 'Sphere',
             ST.GeomAbs_Torus: 'Torus', ST.GeomAbs_BSplineSurface: 'BSpline'}
    TCODE = {'Plane': 0, 'Cylinder': 1, 'Cone': 2, 'Sphere': 3, 'Torus': 4,
             'BSpline': 5, 'Other': 6}
    pos_parts, idx_parts = [], []
    facefl = np.zeros((nF, 2), dtype=np.int32)   # last=first-1(빈 면) 표현 위해 부호형
    ftype = np.zeros(nF, dtype=np.uint8)
    faceparams = {}
    face_type_count = {}
    axis_map, axes = {}, []
    node_off = 0
    tri_count = 0
    for fi, face in enumerate(faces):
        if fi % 8192 == 0:
            st['stage'] = f'면 수집 {fi:,}/{nF:,}'
        name = 'Other'
        try:
            sf = BRepAdaptor_Surface(face, True)
            name = tname.get(sf.GetType(), 'Other')
            if name == 'Plane':
                pl = sf.Plane()
                faceparams[fi] = dict(normal=_P(pl.Axis().Direction()), point=_P(pl.Location()))
            elif name == 'Cylinder':
                cy = sf.Cylinder()
                ax = cy.Axis()
                faceparams[fi] = dict(radius=cy.Radius(), center=_P(ax.Location()),
                                      axis=_P(ax.Direction()))
            elif name == 'Cone':
                cn = sf.Cone()
                ax = cn.Axis()
                faceparams[fi] = dict(center=_P(ax.Location()), axis=_P(ax.Direction()))
            elif name == 'Sphere':
                sp = sf.Sphere()
                faceparams[fi] = dict(radius=sp.Radius(), center=_P(sp.Location()))
        except Exception:
            pass
        face_type_count[name] = face_type_count.get(name, 0) + 1
        ftype[fi] = TCODE[name]
        fp = faceparams.get(fi)
        if fp and 'axis' in fp:
            d = np.array(fp['axis'])
            l = np.array(fp['center'])
            foot = l - d * float(l @ d)
            # 부호 정규화: 최대절대성분 기준(argmax) — 임계값 부근 요동에도 안정 (검수 2R 반영)
            lead = d[int(np.argmax(np.abs(d)))]
            sgn = -1.0 if lead < 0 else 1.0
            dd = d * sgn
            key = tuple(np.round(np.concatenate([dd, foot]) * 1000).astype(int))
            if key not in axis_map:
                axis_map[key] = len(axes)
                axes.append(dict(id=len(axes), point=[float(x) for x in foot],
                                 dir=[float(x) for x in dd], span=ldiag * 0.6))
        loc = TopLoc_Location()
        tri = BRep_Tool.Triangulation_s(face, loc)
        first = tri_count
        if tri is not None:
            trsf = loc.Transformation()
            nb, nt = tri.NbNodes(), tri.NbTriangles()
            pts = np.empty((nb, 3), dtype=np.float32)
            for n in range(1, nb + 1):
                p = tri.Node(n).Transformed(trsf)
                pts[n - 1] = (p.X(), p.Y(), p.Z())
            tris = np.empty((nt, 3), dtype=np.uint32)
            for k in range(1, nt + 1):
                t = tri.Triangle(k)
                tris[k - 1] = (t.Value(1) - 1, t.Value(2) - 1, t.Value(3) - 1)
            if face.Orientation() == TopAbs_Orientation.TopAbs_REVERSED:
                tris[:, [1, 2]] = tris[:, [2, 1]]   # winding 교정 — 법선·음영 반전 방지 (검수 2R)
            pos_parts.append(pts)
            idx_parts.append(tris + node_off)
            node_off += nb
            tri_count += nt
        facefl[fi] = (first, tri_count - 1)      # 빈 면 = (first, first-1) — 워커 규약과 동일

    positions = (np.concatenate(pos_parts) if pos_parts else np.zeros((0, 3), np.float32))
    indices = (np.concatenate(idx_parts) if idx_parts else np.zeros((0, 3), np.uint32))
    bb_min = positions.min(axis=0).tolist() if len(positions) else _P(cmin)
    bb_max = positions.max(axis=0).tolist() if len(positions) else _P(cmax)
    diag = float(np.linalg.norm(np.array(bb_max) - np.array(bb_min))) or ldiag

    # ---- 엣지: 위상맵(정확 인접집계) + lazy 분기 ----
    st['stage'] = '엣지 수집 (위상맵)'
    emap = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, emap)
    nE = emap.Extent()
    lazy = nF > lazy_edge_faces
    edges = []
    etype = np.zeros(nE, dtype=np.uint8)
    ECODE = {'line': 0, 'circle': 1, 'ellipse': 2, 'bspline': 3, 'other': 4}
    cname = {CT.GeomAbs_Line: 'line', CT.GeomAbs_Circle: 'circle',
             CT.GeomAbs_Ellipse: 'ellipse', CT.GeomAbs_BSplineCurve: 'bspline'}
    circles = {}
    elens = {}
    poly_parts = []
    edgeoff = np.zeros(nE + 1, dtype=np.uint32)
    free_edges = degen_edges = nonmanifold_edges = 0
    edge_type_count = {}
    for i in range(1, nE + 1):
        edge = TopoDS.Edge_s(emap.FindKey(i))
        eid = i - 1
        if eid % 16384 == 0 and eid:
            st['stage'] = f'엣지 수집 {eid:,}/{nE:,}'
        edges.append(edge)
        nadj = emap.FindFromIndex(i).Extent()
        if nadj < 2:
            if BRep_Tool.Degenerated_s(edge):
                degen_edges += 1
            else:
                free_edges += 1
        elif nadj > 2:
            nonmanifold_edges += 1           # 면 3개↑ 공유 엣지 (검수 2R: 집계 사각 해소)
        name = 'other'
        poly = np.zeros((0, 3), dtype=np.float32)
        try:
            cur = BRepAdaptor_Curve(edge)
            name = cname.get(cur.GetType(), 'other')
            if name == 'circle':
                c = cur.Circle()
                ax = c.Axis()
                circles[eid] = dict(radius=c.Radius(), center=_P(ax.Location()),
                                    axis=_P(ax.Direction()))
            if lazy:
                # 5점 샘플 — 폐곡선이 왕복 지름선으로 뭉개지지 않게 사각 루프 수준 확보 (검수 2R 반영)
                u0, u1 = cur.FirstParameter(), cur.LastParameter()
                pts = [cur.Value(u0 + (u1 - u0) * t) for t in (0.0, 0.25, 0.5, 0.75, 1.0)]
                poly = np.array([_P(p) for p in pts], dtype=np.float32)
            else:
                g = GProp_GProps()
                BRepGProp.LinearProperties_s(edge, g)
                elens[eid] = g.Mass()
                poly = _edge_poly(cur, defl)
        except Exception:
            pass
        edge_type_count[name] = edge_type_count.get(name, 0) + 1
        etype[eid] = ECODE[name]
        poly_parts.append(poly)
        edgeoff[eid + 1] = edgeoff[eid] + len(poly)
    edgepolys = (np.concatenate(poly_parts) if poly_parts else np.zeros((0, 3), np.float32))
    ses.edges = edges

    # ---- 버텍스 (TShape 유니크) ----
    st['stage'] = '버텍스 수집'
    vmap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_VERTEX, vmap)
    nV = vmap.Extent()
    verts = []
    vpos = np.empty((nV, 3), dtype=np.float32)
    for i in range(1, nV + 1):
        v = TopoDS.Vertex_s(vmap.FindKey(i))
        verts.append(v)
        p = BRep_Tool.Pnt_s(v)
        vpos[i - 1] = (p.X(), p.Y(), p.Z())
    ses.vertices = verts
    ses.faces = faces

    # ---- 물성·토폴로지 (해석적) ----
    st['stage'] = '부피·표면적 (해석적)'
    solids = 0
    sx = TopExp_Explorer(shape, TopAbs_SOLID)
    while sx.More():
        solids += 1
        sx.Next()
    # 세션 0015: 솔리드 밖 셸 수(열린 몸체) — 바디 수 = 솔리드 + 셸 을 화면에서 대조하도록. 60 MB 넘는 파일은 구조 트리가 없어 이것뿐.
    from OCP.TopAbs import TopAbs_SHELL
    shells = 0
    sx = TopExp_Explorer(shape, TopAbs_SHELL, TopAbs_SOLID)
    while sx.More():
        shells += 1
        sx.Next()
    # 열린 셸(솔리드 0) 입력에서 무게중심 예외로 분석 전체가 죽던 것 가드 (검수 지적 수리)
    import math
    fin = lambda x: float(x) if (isinstance(x, (int, float)) and math.isfinite(x)) else None
    volume = cog = None
    area = None
    # 세션 0008(사용자 결정 11-26 '계산을 화면 뒤로'): 부피·넓이·무게중심(적응 적분+어긋남 검사)은 완료 뒤 _props 가 계산.
    # 면 넓이는 ses.face_gp 에 채움 — 그 전에 면 측정이 오면 ent_info 가 그 자리에서 같은 규칙으로 계산해 남김.
    ses.ldiag = ldiag
    ses.face_gp = [None] * nF

    # ---- 면 → 솔리드 번호 (v1.18 재질·질량, 세션 0002 재질) — 부피는 완료 뒤 _props 에서 ----
    # 페이지가 솔리드 면들의 소속 다수결로 바디에 붙여 더한다. 이유 = ~/stepview-app/material/NOTES.md 6절.
    st['stage'] = '솔리드 소속'
    facesolid, solid_shapes, all_in = _solid_membership(shape, faces)   # 세션 0009: 자식 프로세스와 같은 코드
    ses.bufs = dict(
        positions=positions.tobytes(), indices=indices.tobytes(),
        vertices=vpos.tobytes(), facefl=facefl.tobytes(), facetype=ftype.tobytes(),
        edgepolys=edgepolys.tobytes(), edgeoff=edgeoff.tobytes(), edgetype=etype.tobytes(),
        facesolid=facesolid.tobytes(),
    )
    # 비유한값 정리 — axes/circles/elens까지 (검수 2R: fin 커버리지 확대)
    for ax in axes:
        ax['point'] = [fin(v) for v in ax['point']]
        ax['dir'] = [fin(v) for v in ax['dir']]
        ax['span'] = fin(ax['span'])
    for c in circles.values():
        c['radius'] = fin(c['radius'])
        c['center'] = [fin(v) for v in c['center']]
        c['axis'] = [fin(v) for v in c['axis']]
    elens = {k: fin(v) for k, v in elens.items()}
    ses.meta = dict(
        elapsed=round((time.time() - t0) * 1000), sid=ses.sid,
        native=True, lazyEdges=lazy, entities=int(n_ent), fmt=fmt, sewTol=sew_tol,
        geom=dict(volume=volume, area=area, cog=cog,
                  bbMin=[fin(v) for v in bb_min], bbMax=[fin(v) for v in bb_max],
                  diag=fin(diag),
                  dims=[fin(bb_max[k] - bb_min[k]) for k in range(3)]),
        topo=dict(solids=solids, shells=shells, faces=nF, edges=nE, vertices=nV,
                  faceTypes=face_type_count, edgeTypes=edge_type_count),
        quality=dict(freeEdges=free_edges, degenEdges=degen_edges,
                     nonManifold=nonmanifold_edges, lazyEdges=lazy,
                     tris=int(tri_count)),
        axes=axes, circles=circles, faceparams=faceparams, elens=elens,
        linDefl=defl,
        solids=dict(v=[], c=[]),   # 세션 0008: 솔리드 부피·무게중심은 _props 뒤 meta 에(소속 facesolid 버퍼는 지금)
        gpHow=None,
        props='pending',           # 세션 0008: 부피·넓이·무게중심 뒤 계산 중
    )
    st['stage'] = f'완료 ({time.time()-t0:.0f}s)'
    st['props'] = 'pending'
    st['propsMsg'] = '시작'
    st['done'] = True
    if ck is not None:
        _cache_save(ck, ses, shape, ldiag)     # 세션 0001-perf: 페이지가 버퍼를 받아 간 뒤(최대 3 s 기다림) 형상·버퍼·meta 저장
    _props(ses, shape, faces, solid_shapes, all_in, solids, ldiag, st, facesolid, ck)


def _props(ses, shape, faces, solid_shapes, all_in, n_solids, ldiag, st, facesolid=None, ck=None):
    """세션 0008: 완료 뒤 부피·넓이·무게중심(적응 적분+어긋남 검사, 워커 computeProps 와 같은 규칙·같은 순서).
    세션 0009: 계산은 분석 시작 때 띄운 자식 프로세스(_spawn_props_child)가 같은 파일을 따로 읽어서 한다 — 파이썬은 OCC 호출 동안
    GIL 을 안 놓아서, 이 스레드가 긴 호출(N1 큰 솔리드·전체 부피 16 s 안팎) 안에 있으면 서버의 면 측정·상태·새 파일 요청이 그동안 멈췄음.
    여기서는 자식 출력을 기다리기만 함(select 대기 = GIL 놓음). 자식 결과는 면 수·면→솔리드 번호가 같을 때만 씀.
    자식이 없거나 실패·불일치면 이 스레드에서 같은 규칙으로 계산(0008 방식). 새 분석이 시작되면(_CURRENT 바뀜) 자식을 끝내고 'cancelled'."""
    import math
    t1 = time.time()
    fin = lambda x: float(x) if (isinstance(x, (int, float)) and math.isfinite(x)) else None

    def gone():
        if _CURRENT[0] is not ses:
            st['props'] = 'cancelled'
            return True
        return False

    def msg(s):
        st['propsMsg'] = s

    try:
        res = None
        child = getattr(ses, 'child', None)
        if child is not None:
            res = _props_from_child(child, ses, st, len(faces), facesolid)
            if res == 'cancelled':
                st['props'] = 'cancelled'
                return
            if res is not None:
                ses.propsVia = 'child'
        if res is None:
            if gone():
                return
            ses.propsVia = 'thread'
            res = _props_compute(shape, faces, solid_shapes, all_in, n_solids, ldiag, ses.face_gp, msg, gone)
            if res is None:
                return
        if gone():
            return
        m = dict(ses.meta)                     # 통째로 바꿔 끼움 — 요청 스레드가 meta 를 직렬화하는 중에 고치지 않게
        g = dict(m['geom'])
        g.update(volume=fin(res['volume']), area=fin(res['area']),
                 cog=[fin(v) for v in res['cog']] if res['cog'] is not None else None)
        m['geom'] = g
        m['solids'] = dict(v=[fin(v) for v in (res['solids_v'] or [])],
                           c=[[fin(x) for x in c] for c in (res['solids_c'] or [])])
        m['gpHow'] = res['gp_how']
        m['props'] = 'done'
        m['propsMs'] = round((time.time() - t1) * 1000)
        m['propsVia'] = ses.propsVia
        ses.meta = m
        st['propsMsg'] = f'끝 ({time.time() - t1:.0f}s)'
        st['props'] = 'done'
        if ck is not None:
            _cache_save_props(ck, ses, m)       # 세션 0001-perf: 정밀 값도 저장(다음에 열면 계산 없이)
    except Exception as e:
        st['propsMsg'] = f'{type(e).__name__}: {e}'
        st['props'] = 'error'


def _props_compute(shape, faces, solid_shapes, all_in, n_solids, ldiag, face_gp, msg, gone):
    """부피·넓이·무게중심 계산 본문(세션 0008 _props 안 코드 그대로, 세션 0009 에 함수로 뺌 — 부모 스레드·자식 프로세스 공용).
    넓이 = 면 합, 부피 = 면이 모두 솔리드 안이면 솔리드 합 아니면 전체 형상, 셸이면 면적 무게중심. 셋은 따로 감쌈.
    face_gp[i] 에 면마다 (넓이, 면적 무게중심, 방법)을 채움(이미 있으면 그 값을 씀). gone() 이 참이면 None.
    → dict(volume, area, cog, solids_v, solids_c, gp_how) — 값은 float 그대로(비유한값 정리는 부르는 쪽)."""
    import math
    fin = lambda x: float(x) if (isinstance(x, (int, float)) and math.isfinite(x)) else None
    gp_how = dict(ad=0, mesh=0)
    gp_how['def'] = 0
    nF = len(faces)
    area = area_cog = None
    A = ax_ = ay_ = az_ = 0.0
    try:
        for i, f in enumerate(faces):
            if gone():
                return None
            if i % 200 == 0:
                msg(f'넓이 {i:,}/{nF:,}면')
            r = face_gp[i]
            if r is None:
                r = _gp_robust(f, 'area', ldiag)
                face_gp[i] = r
            gp_how[r[2]] += 1
            m, c = r[0], r[1]
            if math.isfinite(m):
                A += m
                if all(math.isfinite(x) for x in c):
                    ax_ += m * c[0]
                    ay_ += m * c[1]
                    az_ += m * c[2]
        area = fin(A)
        if A:
            area_cog = [ax_ / A, ay_ / A, az_ / A]
    except Exception:
        area = area_cog = None
    solids_v = solids_c = None
    try:
        sv, sc = [], []
        for k, so in enumerate(solid_shapes):
            if gone():
                return None
            msg(f'부피 솔리드 {k + 1:,}/{len(solid_shapes):,}')
            r = _gp_robust(so, 'vol', ldiag)
            gp_how[r[2]] += 1
            sv.append(fin(r[0]))
            sc.append([fin(v) for v in r[1]])
        solids_v, solids_c = sv, sc
    except Exception:
        solids_v = solids_c = None
    volume = cog = None
    if n_solids > 0:
        try:
            if all_in and solids_v and all(v is not None for v in solids_v) and all(None not in c for c in solids_c):
                V = sum(solids_v)
                volume = fin(V)
                if V:
                    cog = [fin(sum(v * c[k] for v, c in zip(solids_v, solids_c)) / V) for k in range(3)]
            else:
                if gone():
                    return None
                msg('부피 전체 형상')
                r = _gp_robust(shape, 'vol', ldiag)
                gp_how[r[2]] += 1
                volume = fin(r[0])
                cog = [fin(v) for v in r[1]]
        except Exception:
            pass
    if cog is None and area_cog is not None:
        cog = [fin(v) for v in area_cog]   # 셸이면 면적 무게중심으로 대체
    return dict(volume=volume, area=area, cog=cog, solids_v=solids_v, solids_c=solids_c, gp_how=gp_how)


# ---- 세션 0009: 읽기·면 목록·솔리드 소속 (부모 _analyze 와 자식 프로세스가 같은 코드) ----
def _read_shape(path, fmt, st=None):
    """STEP/IGES 읽기 + (셸 없는 IGES 면) sewing — 세션 0008 _analyze 안 코드 그대로. → (shape, sew_tol)"""
    from OCP.STEPControl import STEPControl_Reader
    from OCP.IFSelect import IFSelect_ReturnStatus
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE
    if st is None:
        st = {}
    st['stage'] = f'{fmt} 파싱 (네이티브)'
    if fmt == 'IGES':
        from OCP.IGESControl import IGESControl_Reader
        rd = IGESControl_Reader()
    else:
        rd = STEPControl_Reader()
    if rd.ReadFile(path) != IFSelect_ReturnStatus.IFSelect_RetDone:
        raise RuntimeError(f'{fmt} read 실패')
    st['stage'] = 'BRep 변환 (TransferRoots)'
    rd.TransferRoots()
    shape = rd.OneShape()
    del rd                                   # 리더 엔티티그래프 해제
    if shape.IsNull():
        raise RuntimeError('형상 추출 실패')
    sew_tol = None
    if fmt == 'IGES':
        # 서피스 IGES(Rhino 등)는 셸 없이 낱장 면만 온다 → 모서리 공유가 없어 전 모서리가 '열린 모서리'로 집계됨.
        # 셸이 하나도 없을 때만 sewing으로 면을 이어 붙인다. 허용오차 0.01 mm = 형상 이동 상한(보수값),
        # 실제 틈은 열린 모서리로 그대로 남는다(시험 파일 실측: 85개, 0.1 mm면 17개).
        from OCP.TopAbs import TopAbs_SHELL
        if not TopExp_Explorer(shape, TopAbs_SHELL).More() and TopExp_Explorer(shape, TopAbs_FACE).More():
            from OCP.BRepBuilderAPI import BRepBuilderAPI_Sewing
            st['stage'] = 'IGES 면 sewing (0.01 mm)'
            sw = BRepBuilderAPI_Sewing(IGES_SEW_TOL)
            sw.Add(shape)
            sw.Perform()
            sewed = sw.SewedShape()
            if not sewed.IsNull():
                shape = sewed
                sew_tol = IGES_SEW_TOL
    return shape, sew_tol


def _face_list(shape):
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopoDS import TopoDS
    faces = []
    ex = TopExp_Explorer(shape, TopAbs_FACE)
    while ex.More():
        faces.append(TopoDS.Face_s(ex.Current()))
        ex.Next()
    return faces


def _solid_membership(shape, faces):
    """면 → 솔리드 번호(첫 자리) + 솔리드 목록 + '면이 모두 솔리드 안'(자리마다 채움) — 세션 0008 _analyze 안 코드 그대로.
    → (facesolid int32 배열, solid_shapes, all_in)"""
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopTools import TopTools_IndexedMapOfShape
    nF = len(faces)
    facesolid = np.full(nF, -1, dtype=np.int32)
    solid_shapes = []
    all_in = False
    try:
        fmap = TopTools_IndexedMapOfShape()
        first_pos = {}
        pos_all = {}   # 같은 면이 목록에 두 번 나와도 워커(fs)처럼 자리마다 채워 '면이 모두 솔리드 안'을 판정
        for i, f in enumerate(faces):
            k = fmap.Add(f)
            first_pos.setdefault(k, i)
            pos_all.setdefault(k, []).append(i)
        filled = np.zeros(nF, dtype=bool)
        sx = TopExp_Explorer(shape, TopAbs_SOLID)
        while sx.More():
            so = sx.Current()
            si = len(solid_shapes)
            solid_shapes.append(so)
            fe = TopExp_Explorer(so, TopAbs_FACE)
            while fe.More():
                k = fmap.FindIndex(fe.Current())
                i = first_pos.get(k)
                if i is not None and facesolid[i] < 0:
                    facesolid[i] = si
                for j in pos_all.get(k, ()):
                    if not filled[j]:
                        filled[j] = True
                        break
                fe.Next()
            sx.Next()
        all_in = bool(solid_shapes) and bool(filled.all())
    except Exception:
        solid_shapes = []
        facesolid[:] = -1
        all_in = False
    return facesolid, solid_shapes, all_in


# ---- 세션 0009: 부피·넓이 자식 프로세스 ----
# 부모(br_server 안 analyze)가 분석 시작 때 `python native_analyze.py --props-child <경로> <STEP|IGES>` 로 띄운다.
# 자식은 같은 코드로 읽고 면·솔리드를 모아 _props_compute 를 돌리고, 원래 표준출력(fd 1 복사본)에 '\x1eSV' 로 시작하는 줄만 쓴다
# (P = 진행 문구, R = 결과 JSON, E = 오류). OCC 가 C 쪽에서 찍는 글은 fd 1 을 stderr 로 돌려 섞이지 않게 함.
# 환경변수 STP_PROPS_INPROC=1 이면 자식 없이 부모 스레드에서(0008 방식).
_CHILD_TAG = b'\x1eSV'


def _spawn_props_child(path, fmt):
    import os
    import subprocess
    import sys
    import tempfile
    if os.environ.get('STP_PROPS_INPROC') == '1':
        return None
    exe = sys.executable
    if not exe or not os.path.exists(exe):
        return None
    try:
        err = tempfile.TemporaryFile()
        p = subprocess.Popen([exe, os.path.abspath(__file__), '--props-child', path, fmt],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, close_fds=True)
        p._sv_err = err
        p._sv_t0 = time.time()
        return p
    except Exception:
        return None


def _child_kill(p):
    try:
        if p.poll() is None:
            p.kill()
        p.wait(timeout=5)
    except Exception:
        pass
    for f in (getattr(p, 'stdout', None), getattr(p, '_sv_err', None)):
        try:
            f.close()
        except Exception:
            pass


def _props_from_child(p, ses, st, nF, facesolid):
    """자식 출력을 읽어 결과 dict, 새 분석이면 'cancelled', 실패·불일치면 None(부르는 쪽이 이 스레드에서 계산)."""
    import json
    import os
    import select
    fd = p.stdout.fileno()
    buf = b''
    res = None
    why = None
    try:
        while True:
            if _CURRENT[0] is not ses:
                return 'cancelled'
            r, _, _ = select.select([fd], [], [], 0.25)
            if not r:
                if p.poll() is not None:
                    r = [fd]                   # 끝났으면 남은 것 마저 읽음
                else:
                    continue
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            buf += chunk
            while b'\n' in buf:
                line, buf = buf.split(b'\n', 1)
                k = line.find(_CHILD_TAG)
                if k < 0:
                    continue
                tag, body = line[k + 3:k + 4], line[k + 5:]
                if tag == b'P':
                    st['propsMsg'] = json.loads(body)
                elif tag == b'R':
                    res = json.loads(body)
                elif tag == b'E':
                    why = json.loads(body)
        if res is None:
            try:
                p.wait(timeout=5)
                p._sv_err.seek(0)
                tail = p._sv_err.read()[-400:].decode('utf-8', 'replace')
            except Exception:
                tail = ''
            ses.propsChildErr = why or f'자식 결과 없음 (종료 {p.poll()}) {tail}'
            return None
        if res.get('nF') != nF or (facesolid is not None and res.get('facesolid') != facesolid.tolist()):
            ses.propsChildErr = f"자식 형상이 안 맞음(면 {res.get('nF')}/{nF})"
            return None
        fg = ses.face_gp
        for i, q in enumerate(res.get('face_gp') or []):
            if q is not None and i < len(fg) and fg[i] is None:
                fg[i] = (q[0], [q[1], q[2], q[3]], q[4])
        return res
    finally:
        _child_kill(p)


def _props_child_main(path, fmt):
    import json
    import os
    import sys
    proto = os.fdopen(os.dup(1), 'wb')
    os.dup2(2, 1)                              # OCC·파이썬 print 는 stderr 로 — 약속한 줄만 proto 로
    sys.stdout = sys.stderr

    def emit(tag, obj):
        proto.write(_CHILD_TAG + tag + b' ' + json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
        proto.flush()

    try:
        from OCP.TopExp import TopExp_Explorer
        from OCP.TopAbs import TopAbs_SOLID
        emit(b'P', '파일 읽는 중')
        shape, _ = _read_shape(path, fmt)
        faces = _face_list(shape)
        from OCP.Bnd import Bnd_Box
        from OCP.BRepBndLib import BRepBndLib
        bb = Bnd_Box()
        BRepBndLib.Add_s(shape, bb, False)
        ldiag = float(np.linalg.norm(np.array(_P(bb.CornerMax())) - np.array(_P(bb.CornerMin())))) or 1.0
        facesolid, solid_shapes, all_in = _solid_membership(shape, faces)
        n_solids = 0
        sx = TopExp_Explorer(shape, TopAbs_SOLID)
        while sx.More():
            n_solids += 1
            sx.Next()
        face_gp = [None] * len(faces)
        last = [0.0, '']

        def msg(s):
            now = time.time()
            stage = s.split(' ')[0] + (s.split(' ')[1] if s.startswith('부피') and ' ' in s else '')
            if now - last[0] > 0.5 or stage != last[1]:
                last[0], last[1] = now, stage
                emit(b'P', s)

        res = _props_compute(shape, faces, solid_shapes, all_in, n_solids, ldiag, face_gp, msg, lambda: False)
        res['nF'] = len(faces)
        res['nSolids'] = n_solids
        res['facesolid'] = facesolid.tolist()
        res['face_gp'] = [[q[0], q[1][0], q[1][1], q[1][2], q[2]] if q is not None else None for q in face_gp]
        emit(b'R', res)
    except Exception as e:
        emit(b'E', f'{type(e).__name__}: {e}')


# ---- 세션 0001-perf: 다시 열기 캐시 (2026-11-27, 사용자 승인 'A·B 진행') ----
# 같은 파일을 다시 열면 STEP 읽기·BRep 변환(TransferRoots)·삼각화·면/모서리 수집을 건너뛰고, 정밀 값(부피·넓이·무게중심·gpHow)도 저장값을 씀.
# 열쇠 = 파일 내용 sha256 + 엔진 표(이 파일·br_server.py 소스 sha256·캐시 판 번호 CACHE_VER·OCP·numpy·파이썬 판·lazy 기준).
# 항목 = <캐시>/<엔진 표 앞 16자>/<sha256>/ : shape.bin(OCC 이진 BinTools, 삼각망 포함) · b_<버퍼>.bin · meta.json(첫 화면 때) · info.json ·
#        props.json(정밀 값이 끝났을 때만, 면별 넓이·중심·방법 포함). 쓰기는 임시 폴더 → 이름 바꾸기(창 여러 개가 같은 파일을 열어도 안전).
# 열 때 면·모서리·꼭짓점 수와 표본(면 종류·면 삼각형 수·모서리 종류·꼭짓점 좌표, 각각 최대 약 2,000개)을 저장 버퍼와 대조 → 하나라도 다르면 그 항목을 지우고 처음부터 분석.
# 캐시 폴더 = STEPVIEW_CACHE_DIR(기본 ~/Library/Caches/StepView/open), 상한 = STEPVIEW_CACHE_MB(기본 2048 MB): 넘으면 오래 안 쓴 항목부터 지움,
# 30일 안 쓴 항목·1시간 넘은 임시 폴더도 지움, 한 항목이 상한의 절반을 넘으면 저장 안 함. STEPVIEW_CACHE=0 이면 캐시를 안 씀.
CACHE_VER = 1
CACHE_MAX_AGE_S = 30 * 86400
_BUF_NAMES = ('positions', 'indices', 'vertices', 'facefl', 'facetype', 'edgepolys', 'edgeoff', 'edgetype', 'facesolid')
_PAGE_BUFS = frozenset(_BUF_NAMES[:8])        # 페이지 nativePoll 이 받아 가는 것


def _src_sha(p):
    import hashlib
    try:
        with open(p, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return 'missing'


_SRC_SHA = _src_sha(__file__)                 # 불러온 그 순간의 소스(실행 중에 파일이 바뀌어도 이 프로세스의 코드와 맞는 값)
_TAG = [None]


def _engine_tag():
    if _TAG[0] is None:
        import hashlib
        import os
        import sys
        br = getattr(sys.modules.get('__main__'), 'BR_SRC_SHA', None)   # br_server 가 뜰 때 잰 자기 소스 해시
        if not br:
            br = _src_sha(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'br_server.py'))
        try:
            import OCP
            ocp = str(getattr(OCP, '__version__', '?'))
        except Exception:
            ocp = '?'
        s = f'stepview-open-cache {CACHE_VER}\nnative_analyze {_SRC_SHA}\nbr_server {br}\nOCP {ocp}\nnumpy {np.__version__}\npython {sys.version}\n'
        _TAG[0] = hashlib.sha256(s.encode()).hexdigest()
    return _TAG[0]


def _cache_root():
    import os
    return os.environ.get('STEPVIEW_CACHE_DIR') or os.path.expanduser('~/Library/Caches/StepView/open')


def _cache_cap():
    import os
    try:
        mb = float(os.environ.get('STEPVIEW_CACHE_MB') or 2048)
    except ValueError:
        mb = 2048.0
    return int(mb * 1048576)


def _cache_key(path, st, lazy_edge_faces=20000):
    import hashlib
    import os
    if os.environ.get('STEPVIEW_CACHE') == '0' or _cache_cap() <= 0:
        return None
    try:
        st['stage'] = '파일 지문(sha256)'
        with open(path, 'rb') as f:
            sha = hashlib.file_digest(f, 'sha256').hexdigest()
        tag = hashlib.sha256(f'{_engine_tag()} lazy {lazy_edge_faces}'.encode()).hexdigest()
        root = _cache_root()
        return dict(sha=sha, tag=tag, root=root, dir=os.path.join(root, tag[:16], sha), size=os.path.getsize(path))
    except Exception:
        return None


def _cache_drop(d):
    import shutil
    shutil.rmtree(d, ignore_errors=True)


def _sample_idx(n, k=2048):
    if n <= 0:
        return []
    s = list(range(0, n, max(1, n // k)))
    if s[-1] != n - 1:
        s.append(n - 1)
    return s


def _ftype_code(face):
    """_analyze 면 수집과 같은 분류 → 0..6"""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_SurfaceType as ST
    m = {ST.GeomAbs_Plane: 0, ST.GeomAbs_Cylinder: 1, ST.GeomAbs_Cone: 2, ST.GeomAbs_Sphere: 3,
         ST.GeomAbs_Torus: 4, ST.GeomAbs_BSplineSurface: 5}
    try:
        return m.get(BRepAdaptor_Surface(face, True).GetType(), 6)
    except Exception:
        return 6


def _etype_code(edge):
    """_analyze 모서리 수집과 같은 분류 → 0..4"""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_CurveType as CT
    m = {CT.GeomAbs_Line: 0, CT.GeomAbs_Circle: 1, CT.GeomAbs_Ellipse: 2, CT.GeomAbs_BSplineCurve: 3}
    try:
        return m.get(BRepAdaptor_Curve(edge).GetType(), 4)
    except Exception:
        return 4


def _cache_topo(shape, meta, bufs):
    """복원 형상에서 면·모서리·꼭짓점 목록(_analyze 와 같은 순서 규칙)을 만들고 저장 버퍼와 대조. 다르면 ValueError."""
    from OCP.TopExp import TopExp
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_VERTEX
    from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape, TopTools_IndexedMapOfShape
    from OCP.TopoDS import TopoDS
    from OCP.BRep import BRep_Tool
    from OCP.TopLoc import TopLoc_Location
    topo = meta['topo']
    faces = _face_list(shape)
    nF = len(faces)
    if nF != topo['faces']:
        raise ValueError(f'면 수 {nF}/{topo["faces"]}')
    emap = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, emap)
    nE = emap.Extent()
    if nE != topo['edges']:
        raise ValueError(f'모서리 수 {nE}/{topo["edges"]}')
    edges = [TopoDS.Edge_s(emap.FindKey(i)) for i in range(1, nE + 1)]
    vmap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_VERTEX, vmap)
    nV = vmap.Extent()
    if nV != topo['vertices']:
        raise ValueError(f'꼭짓점 수 {nV}/{topo["vertices"]}')
    verts = [TopoDS.Vertex_s(vmap.FindKey(i)) for i in range(1, nV + 1)]
    facefl = np.frombuffer(bufs['facefl'], dtype=np.int32).reshape(-1, 2)
    ftype = np.frombuffer(bufs['facetype'], dtype=np.uint8)
    etype = np.frombuffer(bufs['edgetype'], dtype=np.uint8)
    vpos = np.frombuffer(bufs['vertices'], dtype=np.float32).reshape(-1, 3)
    if len(facefl) != nF or len(ftype) != nF or len(etype) != nE or len(vpos) != nV:
        raise ValueError('버퍼 길이')
    for i in _sample_idx(nF):
        tri = BRep_Tool.Triangulation_s(faces[i], TopLoc_Location())
        nt = tri.NbTriangles() if tri is not None else 0
        if nt != int(facefl[i, 1]) - int(facefl[i, 0]) + 1:
            raise ValueError(f'면 {i} 삼각형 수 {nt}')
        if _ftype_code(faces[i]) != int(ftype[i]):
            raise ValueError(f'면 {i} 종류')
    for i in _sample_idx(nE):
        if _etype_code(edges[i]) != int(etype[i]):
            raise ValueError(f'모서리 {i} 종류')
    for i in _sample_idx(nV):
        p = BRep_Tool.Pnt_s(verts[i])
        if not np.array_equal(np.array((p.X(), p.Y(), p.Z()), dtype=np.float32), vpos[i]):
            raise ValueError(f'꼭짓점 {i} 좌표')
    return faces, edges, verts


def _cache_open(ck, ses, st, t0, path, fmt):
    """캐시 항목이 있고 대조를 통과하면 세션을 채우고 True. 정밀 값이 없으면 자식 프로세스를 띄워 _props 까지 이 자리에서."""
    import json
    import os
    d = ck['dir']
    if not os.path.isdir(d):
        return False
    try:
        st['stage'] = '다시 열기 캐시 읽는 중'
        with open(os.path.join(d, 'info.json'), encoding='utf-8') as f:
            info = json.load(f)
        if info.get('ver') != CACHE_VER or info.get('tag') != ck['tag'] or info.get('sha') != ck['sha']:
            raise ValueError('표 다름')
        with open(os.path.join(d, 'meta.json'), encoding='utf-8') as f:
            meta = json.load(f)
        bufs = {}
        for n in _BUF_NAMES:
            with open(os.path.join(d, 'b_' + n + '.bin'), 'rb') as f:
                bufs[n] = f.read()
            if len(bufs[n]) != info['bufs'][n]:
                raise ValueError('버퍼 크기 ' + n)
        from OCP.TopoDS import TopoDS_Shape
        from OCP.BinTools import BinTools
        shape = TopoDS_Shape()
        if not BinTools.Read_s(shape, os.path.join(d, 'shape.bin')) or shape.IsNull():
            raise ValueError('형상 읽기')
        faces, edges, verts = _cache_topo(shape, meta, bufs)
        props = None
        pp = os.path.join(d, 'props.json')
        if os.path.exists(pp):
            try:
                with open(pp, encoding='utf-8') as f:
                    q = json.load(f)
                if q.get('tag') == ck['tag'] and q.get('sha') == ck['sha'] and len(q.get('face_gp') or []) == len(faces):
                    props = q
            except Exception:
                props = None
        if props is None:
            facesolid = np.frombuffer(bufs['facesolid'], dtype=np.int32)
            fs2, solid_shapes, all_in = _solid_membership(shape, faces)
            if not np.array_equal(fs2, facesolid):
                raise ValueError('면 → 솔리드 소속')
    except Exception as e:
        _cache_drop(d)
        ses.cacheMiss = f'{type(e).__name__}: {e}'
        return False
    ses.shape, ses.faces, ses.edges, ses.vertices = shape, faces, edges, verts
    ses.ldiag = float(info['ldiag'])
    ses.face_gp = [None] * len(faces)
    ses.bufs = bufs
    meta = dict(meta)
    meta.update(sid=ses.sid, elapsed=round((time.time() - t0) * 1000), cache='hit', elapsedFirst=info.get('elapsed'))
    if props is not None:
        for i, q in enumerate(props['face_gp']):
            if q is not None:
                ses.face_gp[i] = (q[0], [q[1], q[2], q[3]], q[4])
        g = dict(meta['geom'])
        g.update(volume=props['volume'], area=props['area'], cog=props['cog'])
        meta.update(geom=g, solids=props['solids'], gpHow=props['gpHow'], props='done',
                    propsMs=props.get('propsMs'), propsVia='cache')
    ses.meta = meta
    try:
        os.utime(os.path.join(d, 'info.json'))   # 마지막으로 쓴 때(지우는 순서)
    except OSError:
        pass
    st['stage'] = f'완료 ({time.time() - t0:.1f}s · 다시 열기 캐시)'
    st['cache'] = 'hit'
    if props is not None:
        st['props'] = 'done'
        st['propsMsg'] = '캐시'
        st['done'] = True
        return True
    # 정밀 값이 아직 없음(처음 열었을 때 끝나기 전에 닫음 등) → 처음 열 때와 같은 자식 프로세스로 계산, 끝나면 props.json
    ses.child = _spawn_props_child(path, fmt)
    st['props'] = 'pending'
    st['propsMsg'] = '시작'
    st['done'] = True
    _props(ses, shape, faces, solid_shapes, all_in, int(meta['topo']['solids']), ses.ldiag, st, fs2, ck)
    return True


def _cache_save(ck, ses, shape, ldiag):
    """첫 화면 뒤 형상(이진, 삼각망 포함)·버퍼·meta 저장. 이진 쓰기는 GIL 을 잡으므로 페이지가 버퍼를 받아 간 뒤(최대 3 s 기다림) 씀."""
    import json
    import os
    import shutil
    import uuid
    try:
        t = time.time()
        while time.time() - t < 3.0 and not (_PAGE_BUFS <= ses.served) and _CURRENT[0] is ses:
            time.sleep(0.02)
        cap = _cache_cap()
        nb = sum(len(ses.bufs[n]) for n in _BUF_NAMES)
        if nb > cap // 2:
            return
        if os.path.isdir(ck['dir']):
            _colors_flush(ses)                    # 세션 0003: 다른 창이 먼저 쓴 항목에도 받아 둔 색 기록을
            return
        tdir = os.path.dirname(ck['dir'])
        os.makedirs(tdir, exist_ok=True)
        tmp = os.path.join(tdir, f'.tmp-{ck["sha"][:16]}-{os.getpid()}-{uuid.uuid4().hex[:8]}')
        os.makedirs(tmp)
        try:
            from OCP.BinTools import BinTools, BinTools_FormatVersion
            sp = os.path.join(tmp, 'shape.bin')
            if not BinTools.Write_s(shape, sp, True, False, BinTools_FormatVersion.BinTools_FormatVersion_CURRENT):
                raise RuntimeError('BinTools 쓰기 실패')
            for n in _BUF_NAMES:
                with open(os.path.join(tmp, 'b_' + n + '.bin'), 'wb') as f:
                    f.write(ses.bufs[n])
            meta = ses.meta
            with open(os.path.join(tmp, 'meta.json'), 'w', encoding='utf-8') as f:
                json.dump(meta, f, ensure_ascii=False)
            total = nb + os.path.getsize(sp)
            if total > cap // 2:
                raise RuntimeError('항목이 상한 절반보다 큼')
            info = dict(ver=CACHE_VER, tag=ck['tag'], sha=ck['sha'], size=ck['size'], name=ses.fname,
                        ldiag=ldiag, bufs={n: len(ses.bufs[n]) for n in _BUF_NAMES}, bytes=total,
                        elapsed=meta.get('elapsed'), faces=meta['topo']['faces'], tris=meta['quality']['tris'],
                        created=time.time())
            with open(os.path.join(tmp, 'info.json'), 'w', encoding='utf-8') as f:
                json.dump(info, f, ensure_ascii=False)
            try:
                os.rename(tmp, ck['dir'])
            except OSError:
                shutil.rmtree(tmp, ignore_errors=True)   # 다른 창이 먼저 씀
                _colors_flush(ses)                        # 세션 0003
                return
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            return
        _colors_flush(ses)                         # 세션 0003: 항목보다 먼저 온 색 기록(작은 파일은 리더가 먼저 끝남)
        _cache_prune(ck['root'], cap, keep=ck['dir'])
    except Exception:
        pass


def _cache_save_props(ck, ses, m):
    import json
    import os
    import uuid
    try:
        d = ck['dir']
        if not os.path.isdir(d):
            return                                # 첫 저장을 못 했으면(상한 등) 정밀 값도 안 씀
        fg = ses.face_gp
        if any(q is None for q in fg):
            return
        g = m['geom']
        props = dict(ver=CACHE_VER, tag=ck['tag'], sha=ck['sha'], volume=g.get('volume'), area=g.get('area'),
                     cog=g.get('cog'), solids=m.get('solids'), gpHow=m.get('gpHow'), propsMs=m.get('propsMs'),
                     propsVia=m.get('propsVia'),
                     face_gp=[[q[0], q[1][0], q[1][1], q[1][2], q[2]] for q in fg])
        tmp = os.path.join(d, f'.props-{os.getpid()}-{uuid.uuid4().hex[:8]}.json')
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(props, f)
        os.replace(tmp, os.path.join(d, 'props.json'))
    except Exception:
        pass


# ---- 세션 0003: 색·구조 트리 다시 열기 캐시 (속도 개선 C, 2026-11-27, 사용자 승인 '이대로 진행') ----
# 서버는 색·조립 트리를 안 만든다 — 페이지가 첫 열기 때 미리보기 리더(occt-import-js)로 만든 면 색·면 → 소속 메시·구조 트리를
# 같은 캐시 항목의 colors.json 에 두었다가 다시 열 때 그대로 내준다(리더 읽기 9 s 안팎을 건너뜀).
# 기록 = {ver, tag, sha, wtag, cver, nFaces, palette, colorIdx, owners, tree, created}
#   wtag = 색을 만든 코드 판(br_server 가 잰 페이지 옆 stp-worker.js · occt-import-js.js · occt-import-js.wasm 해시 16자씩),
#   cver = 페이지 COLOR_CACHE_VER, palette + colorIdx = 면 색(같은 색은 팔레트 한 칸, -1 = 색 없음), owners = 면 → 리더 메시 번호.
# 내줄 때 ver·tag·sha·wtag·면 수가 지금과 같아야 함 — 아니면 없음으로 답하고 파일은 두어 다음 첫 열기 저장이 덮어씀.
# 쓰기 = 임시 파일 → os.replace(props.json 과 같은 방식). 캐시 항목이 아직 없으면(버퍼 받아 가기 기다리는 중) 세션에 받아 두고
# _cache_save 가 이름 바꾼 뒤 씀(colors_lock 으로 받기·쓰기 순서를 묶어 기록을 잃지 않음).
def _colors_check(rec, n_faces):
    """페이지가 보낸 기록 모양 검사 → (정리한 기록, None) | (None, 사유)."""
    if not isinstance(rec, dict):
        return None, '모양'
    isint = lambda v: isinstance(v, int) and not isinstance(v, bool)
    cver = rec.get('cver')
    if not isint(cver):
        return None, 'cver'
    if rec.get('nFaces') != n_faces:
        return None, f'면 수 {rec.get("nFaces")}/{n_faces}'
    pal, idx, own, tree = rec.get('palette'), rec.get('colorIdx'), rec.get('owners'), rec.get('tree')
    if (pal is None) != (idx is None):
        return None, '팔레트'
    if idx is not None:
        if not isinstance(pal, list) or not isinstance(idx, list) or len(idx) != n_faces:
            return None, '색 번호 길이'
        npal = len(pal)
        if not all(isint(k) and -1 <= k < npal for k in idx):
            return None, '색 번호 범위'
    if own is not None and (not isinstance(own, list) or len(own) != n_faces or not all(isint(k) for k in own)):
        return None, '소속'
    if tree is not None and not isinstance(tree, dict):
        return None, '트리'
    return dict(cver=cver, nFaces=n_faces, palette=pal, colorIdx=idx, owners=own, tree=tree), None


def _colors_nfaces(ses):
    try:
        return int(ses.meta['topo']['faces'])
    except Exception:
        return -1


def colors_put(ses, rec, wtag):
    """POST /native/colors — 지금 세션의 캐시 항목에 colors.json. → (ok, 사유)"""
    ck = ses.ck
    if ck is None:
        return False, '캐시 꺼짐'
    if not wtag:
        return False, '코드 판 모름'
    r, why = _colors_check(rec, _colors_nfaces(ses))
    if r is None:
        return False, why
    r.update(ver=CACHE_VER, tag=ck['tag'], sha=ck['sha'], wtag=wtag, created=time.time())
    with ses.colors_lock:
        ses.colors_rec = r
    return _colors_flush(ses)


def _colors_flush(ses):
    """받아 둔 색 기록을 캐시 항목에 씀(항목이 있을 때만). → (ok, 사유)"""
    import json
    import os
    import uuid
    with ses.colors_lock:
        r, ck = ses.colors_rec, ses.ck
        if r is None or ck is None:
            return False, '받은 기록 없음'
        d = ck['dir']
        if not os.path.isdir(d):
            return True, '항목 기다림'            # _cache_save 가 이름 바꾼 뒤 씀(상한 등으로 안 쓰면 세션과 함께 버림)
        tmp = os.path.join(d, f'.colors-{os.getpid()}-{uuid.uuid4().hex[:8]}.json')
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(r, f, separators=(',', ':'))
            os.replace(tmp, os.path.join(d, 'colors.json'))
        except Exception as e:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False, f'쓰기 {type(e).__name__}'
        ses.colors_rec = None
        return True, '저장'


def colors_get(ses, wtag):
    """GET /native/colors — 지금 세션 캐시 항목의 colors.json 이 지금 열쇠·코드 판·면 수와 맞으면 (기록, None), 아니면 (None, 사유)."""
    import json
    import os
    ck = ses.ck
    if ck is None:
        return None, '캐시 꺼짐'
    if not wtag:
        return None, '코드 판 모름'
    try:
        with open(os.path.join(ck['dir'], 'colors.json'), encoding='utf-8') as f:
            r = json.load(f)
    except FileNotFoundError:
        return None, '없음'
    except Exception as e:
        return None, f'읽기 {type(e).__name__}'
    if not isinstance(r, dict):
        return None, '모양'
    if r.get('ver') != CACHE_VER or r.get('tag') != ck['tag'] or r.get('sha') != ck['sha']:
        return None, '표 다름'
    if r.get('wtag') != wtag:
        return None, '코드 판 다름'
    if r.get('nFaces') != _colors_nfaces(ses):
        return None, '면 수 다름'
    return {k: r.get(k) for k in ('cver', 'nFaces', 'palette', 'colorIdx', 'owners', 'tree')}, None


def _cache_prune(root, cap, keep=None):
    """상한·나이 넘은 항목을 오래 안 쓴 것부터 지움(마지막으로 쓴 때 = info.json 수정 시각). 1시간 넘은 임시 폴더도."""
    import os
    import shutil
    now = time.time()
    ents = []
    try:
        tags = list(os.scandir(root))
    except OSError:
        return
    for td in tags:
        if not td.is_dir():
            continue
        try:
            subs = list(os.scandir(td.path))
        except OSError:
            continue
        for e in subs:
            try:
                if e.name.startswith('.tmp-'):
                    if now - e.stat().st_mtime > 3600:
                        shutil.rmtree(e.path, ignore_errors=True)
                    continue
                if not e.is_dir():
                    continue
                size = sum(f.stat().st_size for f in os.scandir(e.path) if f.is_file())
                ip = os.path.join(e.path, 'info.json')
                used = os.path.getmtime(ip) if os.path.exists(ip) else e.stat().st_mtime
                ents.append((used, size, e.path))
            except OSError:
                continue
    ents.sort()
    total = sum(s for _, s, _ in ents)
    for used, size, p in ents:
        if total <= cap and now - used <= CACHE_MAX_AGE_S:
            break
        if p == keep:
            continue
        shutil.rmtree(p, ignore_errors=True)
        total -= size
    for td in tags:
        try:
            if td.is_dir() and not any(os.scandir(td.path)):
                os.rmdir(td.path)
        except OSError:
            pass


def _edge_poly(cur, defl):
    from OCP.GCPnts import GCPnts_TangentialDeflection
    try:
        d = GCPnts_TangentialDeflection(cur, 0.3, max(defl, 1e-3), 2, 1e-9, 1e-9)
        npt = d.NbPoints()
        out = np.empty((npt, 3), dtype=np.float32)
        for j in range(1, npt + 1):
            p = d.Value(j)
            out[j - 1] = (p.X(), p.Y(), p.Z())
        return out
    except Exception:
        u0, u1 = cur.FirstParameter(), cur.LastParameter()
        pts = [cur.Value(u0 + (u1 - u0) * t) for t in (0.0, 0.25, 0.5, 0.75, 1.0)]
        return np.array([_P(p) for p in pts], dtype=np.float32)


def measure(ses, a, b):
    """BRepExtrema 최소거리 — 워커 measure와 동형. 전 예외 가드(요청스레드 보호)."""
    try:
        from OCP.BRepExtrema import BRepExtrema_DistShapeShape
        from OCP.Extrema import Extrema_ExtFlag, Extrema_ExtAlgo
        pick = dict(face=ses.faces, edge=ses.edges, vertex=ses.vertices)
        la, lb = pick.get(a['kind'], []), pick.get(b['kind'], [])
        s1 = la[a['id']] if 0 <= a['id'] < len(la) else None
        s2 = lb[b['id']] if 0 <= b['id'] < len(lb) else None
        if s1 is None or s2 is None:
            return dict(error='엔티티 없음')
        dss = BRepExtrema_DistShapeShape(s1, s2, Extrema_ExtFlag.Extrema_ExtFlag_MIN,
                                         Extrema_ExtAlgo.Extrema_ExtAlgo_Grad)
        # IsDone=True여도 해 0개면 PointOnShape가 예외 — 선검사 (검수 지적 수리)
        if not dss.IsDone() or dss.NbSolution() < 1:
            return dict(error='거리해 없음')
        import math
        fin = lambda x: float(x) if math.isfinite(x) else None
        return dict(dist=fin(dss.Value()),
                    p1=[fin(v) for v in _P(dss.PointOnShape1(1))],
                    p2=[fin(v) for v in _P(dss.PointOnShape2(1))])
    except Exception as e:
        return dict(error=f'{type(e).__name__}: {e}')


def edge_info(ses, eid):
    """lazy 엣지 온디맨드 — 길이 + 정밀 폴리라인. 전 예외 가드."""
    try:
        from OCP.GProp import GProp_GProps
        from OCP.BRepGProp import BRepGProp
        from OCP.BRepAdaptor import BRepAdaptor_Curve
        if not (0 <= eid < len(ses.edges)):
            return dict(error='엔티티 없음')
        edge = ses.edges[eid]
        g = GProp_GProps()
        BRepGProp.LinearProperties_s(edge, g)
        defl = (ses.meta or {}).get('linDefl', 1e-3)
        poly = _edge_poly(BRepAdaptor_Curve(edge), defl)
        import math
        ln = g.Mass()
        return dict(id=eid, length=(float(ln) if math.isfinite(ln) else None),
                    poly=[float(x) if math.isfinite(x) else 0.0 for x in poly.reshape(-1)])
    except Exception as e:
        return dict(error=f'{type(e).__name__}: {e}')


def ent_info(ses, kind, eid):
    """측정용 엔티티 정밀 정보 (점·선·면 하나) — 워커 entInfo 와 같은 모양. 전 예외 가드.
    선: 길이·끝점·직선 방향·원(반지름·중심·축·호 각도)·타원(장단반경) + 정밀 폴리라인
    면: 면적·면적 중심·둘레(이음선·퇴화 모서리 뺌)·모서리 수·고리 수 + 종류별 값"""
    import math
    try:
        from OCP.GProp import GProp_GProps
        from OCP.BRepGProp import BRepGProp
        from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
        from OCP.BRep import BRep_Tool
        from OCP.GeomAbs import GeomAbs_CurveType as CT, GeomAbs_SurfaceType as ST
        from OCP.TopExp import TopExp_Explorer
        from OCP.TopAbs import TopAbs_EDGE, TopAbs_WIRE, TopAbs_Orientation
        from OCP.TopoDS import TopoDS
        pick = dict(face=ses.faces, edge=ses.edges, vertex=ses.vertices)
        lst = pick.get(kind, [])
        if not (0 <= eid < len(lst)):
            return dict(error='엔티티 없음')
        sh = lst[eid]
        fin = lambda x: float(x) if math.isfinite(x) else None
        P = lambda p: [fin(p.X()), fin(p.Y()), fin(p.Z())]

        def elen(e):
            g = GProp_GProps()
            BRepGProp.LinearProperties_s(e, g)
            return g.Mass()

        out = dict(kind=kind, id=eid)
        if kind == 'vertex':
            out['p'] = P(BRep_Tool.Pnt_s(sh))
        elif kind == 'edge':
            out['length'] = fin(elen(sh))
            cur = BRepAdaptor_Curve(sh)
            t, u0, u1 = cur.GetType(), cur.FirstParameter(), cur.LastParameter()
            out['p0'], out['p1'] = P(cur.Value(u0)), P(cur.Value(u1))
            out['pm'] = P(cur.Value((u0 + u1) / 2))
            out['closed'] = bool(cur.Value(u0).Distance(cur.Value(u1)) < 1e-7 * max(1.0, out['length'] or 0.0))
            if t == CT.GeomAbs_Line:
                out['type'] = 'line'
                out['dir'] = P(cur.Line().Direction())
            elif t == CT.GeomAbs_Circle:
                c = cur.Circle()
                ax = c.Axis()
                out.update(type='circle', radius=fin(c.Radius()), center=P(ax.Location()),
                           axis=P(ax.Direction()), sweep=fin(math.degrees(u1 - u0)))
            elif t == CT.GeomAbs_Ellipse:
                e = cur.Ellipse()
                ax = e.Axis()
                out.update(type='ellipse', major=fin(e.MajorRadius()), minor=fin(e.MinorRadius()),
                           center=P(ax.Location()), axis=P(ax.Direction()))
            elif t == CT.GeomAbs_BSplineCurve:
                out['type'] = 'bspline'
            elif t == CT.GeomAbs_BezierCurve:
                out['type'] = 'bezier'
            else:
                out['type'] = 'other'
            defl = (ses.meta or {}).get('linDefl', 1e-3)
            out['poly'] = [float(x) if math.isfinite(x) else 0.0 for x in _edge_poly(cur, defl).reshape(-1)]
        elif kind == 'face':
            face = TopoDS.Face_s(sh)
            # 넓이·중심 = 분석 때 남긴 적응 적분+어긋남 검사 값(세션 0008, 워커 faceParams 와 같은 규칙), 없으면 그 자리에서 같은 규칙으로
            fg = getattr(ses, 'face_gp', None)
            r = fg[eid] if (kind == 'face' and fg is not None and eid < len(fg) and fg[eid] is not None) else None
            if r is None:
                r = _gp_robust(face, 'area', getattr(ses, 'ldiag', 1.0))
                if fg is not None and eid < len(fg):
                    fg[eid] = r                # 세션 0008: 뒤 계산(_props)이 다시 씀
            out['area'] = fin(r[0])
            out['cog'] = [fin(v) for v in r[1]]
            out['areaHow'] = r[2]
            seen = []          # [edge, seam?] — 한 면에 두 번 나오는 모서리 = 이음선
            ex = TopExp_Explorer(face, TopAbs_EDGE)
            while ex.More():
                e = TopoDS.Edge_s(ex.Current())
                ex.Next()
                if BRep_Tool.Degenerated_s(e):
                    continue
                for s in seen:
                    if s[0].IsSame(e):
                        s[1] = True
                        break
                else:
                    seen.append([e, False])
            per, ne = 0.0, 0
            for e, seam in seen:
                if not seam:
                    per += elen(e)
                    ne += 1
            out['perimeter'], out['nEdges'] = fin(per), ne
            nw = 0
            wx = TopExp_Explorer(face, TopAbs_WIRE)
            while wx.More():
                nw += 1
                wx.Next()
            out['nWires'] = nw
            sf = BRepAdaptor_Surface(face, True)
            t = sf.GetType()
            u0, u1 = sf.FirstUParameter(), sf.LastUParameter()
            v0, v1 = sf.FirstVParameter(), sf.LastVParameter()
            if t == ST.GeomAbs_Plane:
                pl = sf.Plane()
                n = P(pl.Axis().Direction())
                if face.Orientation() == TopAbs_Orientation.TopAbs_REVERSED:
                    n = [-x for x in n]
                out.update(type='Plane', normal=n, point=P(pl.Location()))
            elif t == ST.GeomAbs_Cylinder:
                cy = sf.Cylinder()
                ax = cy.Axis()
                out.update(type='Cylinder', radius=fin(cy.Radius()), center=P(ax.Location()),
                           axis=P(ax.Direction()), height=fin(v1 - v0), sweep=fin(math.degrees(u1 - u0)),
                           v0=fin(v0), v1=fin(v1))
            elif t == ST.GeomAbs_Cone:
                cn = sf.Cone()
                a, R = cn.SemiAngle(), cn.RefRadius()
                ax = cn.Axis()
                out.update(type='Cone', semiAngle=fin(abs(math.degrees(a))), refRadius=fin(R), apex=P(cn.Apex()),
                           center=P(ax.Location()), axis=P(ax.Direction()),
                           r0=fin(abs(R + v0 * math.sin(a))), r1=fin(abs(R + v1 * math.sin(a))),
                           height=fin(abs((v1 - v0) * math.cos(a))), sweep=fin(math.degrees(u1 - u0)))
            elif t == ST.GeomAbs_Sphere:
                sp = sf.Sphere()
                out.update(type='Sphere', radius=fin(sp.Radius()), center=P(sp.Location()))
            elif t == ST.GeomAbs_Torus:
                to = sf.Torus()
                ax = to.Axis()
                out.update(type='Torus', major=fin(to.MajorRadius()), minor=fin(to.MinorRadius()),
                           center=P(ax.Location()), axis=P(ax.Direction()))
            else:
                out['type'] = {ST.GeomAbs_BSplineSurface: 'BSpline', ST.GeomAbs_BezierSurface: 'Bezier',
                               ST.GeomAbs_SurfaceOfRevolution: 'Revolution',
                               ST.GeomAbs_SurfaceOfExtrusion: 'Extrusion',
                               ST.GeomAbs_OffsetSurface: 'Offset'}.get(t, 'Other')
        else:
            return dict(error='종류 없음')
        return out
    except Exception as e:
        return dict(error=f'{type(e).__name__}: {e}')


if __name__ == '__main__':
    import sys as _sys
    if len(_sys.argv) >= 4 and _sys.argv[1] == '--props-child':
        _props_child_main(_sys.argv[2], _sys.argv[3])
