#!/usr/bin/env python3
"""mcp-intake: MCP 서버 공급망 게이트 (경고전용·자동차단 없음).

배경(2026-07-18): 스킬·플러그인은 skill-intake.sh가 격리→검증→승격으로 막는데,
MCP 서버는 .claude.json에 한 줄 넣으면 PyPI/npm에서 코드가 곧장 들어온다.
실측: jcodemunch-mcp가 3주간 20+ 버전 자동갱신(핀 없음), 238파일·4.2MB가
매 세션 툴 96개로 붙는데 INTAKE를 한 번도 안 거쳤다.

감지 5종:
  1) 신규 MCP 서버 등장            → INTAKE 미이행 신호
  2) 버전 핀 없음                  → 매 실행 최신판 = 통제 불가
  3) 등록 정의 변경(명령·인자·env)  → 재검토 요구
  4) 활성 패키지 정적 스캔 HIGH     → 악성 신호 (skillscan 재사용)
  5) 원격 서버 자기신고 버전 변경    → 서버측 코드/매니페스트 갱신 신호 (재검토 요구)
     (Claude Code MCP 디버그 로그의 serverVersion 파싱 — 원격 서버는 무인증
      조회가 막혀(consensus initialize 401 실측) 능동 프로브 불가, 수동 관측만.
      런타임 결과 내 릴레이 필드 감시는 relay_watch.py(PostToolUse 훅) 담당.)

판정은 사람게이트. 여기선 탐지·리포트만 한다.

2026-12-13 개정(사용자 승인):
  - 데스크톱 앱 설정(claude_desktop_config.json)도 읽는다. 앱이 이 파일의 서버를 Code 세션에도
    붙이는데 검사 밖이라, 11-19 에 지운 jcodemunch 가 버전 고정 없이 계속 돌고 있었다.
  - 로컬 파일 서버는 패키지 버전이 없으므로 실행 파일과 같은 폴더 코드의 해시로 변경을 잡는다.
    (하위 폴더나 다른 위치에서 불러 쓰는 모듈은 이 해시에 안 들어간다.)
  - 급한 경고(신규·정의 변경·코드 변경·버전 미고정·HIGH·스캔 실패)는 휴대폰 알림을 보내고,
    같은 경고는 7일에 한 번만 다시 보낸다. 원격 서버 버전 변경은 주간 점검에만 싣는다.
용법: mcp_intake.py check | baseline | accept <서버키>...
      accept 는 이름을 댄 서버만 기준 목록에 반영한다(사람 승인 뒤). baseline 은 전체를 다시 쓴다.
종료코드 0=급한 경고 없음 1=급한 경고 2=HIGH 3=내부오류
"""
import glob
import hashlib
import fcntl
import json
import os, re
import subprocess
import sys
import time
from datetime import datetime

HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.abspath(__file__))
BASELINE = os.path.join(HERE, "baseline.json")
LOG = os.path.join(HERE, "intake.log")
SKILLSCAN = f"{HOME}/.claude/tools/skillscan/skillscan.py"
CONFIGS = [f"{HOME}/.claude.json", f"{HOME}/.claude/settings.json"]
MCPLOG_ROOT = f"{HOME}/Library/Caches/claude-cli-nodejs"
DESKTOP_CONFIG = f"{HOME}/Library/Application Support/Claude/claude_desktop_config.json"
NTFY = f"{HOME}/.claude/scripts/ntfy.sh"
NOTIFY_STATE = os.path.join(HERE, "notify_state.json")   # {경고키: 마지막 알림 시각}
LAST_CHECK = os.path.join(HERE, "last_check.json")       # 주간 점검(heartbeat)이 읽는다
REMIND_SEC = 7 * 24 * 3600
RETRY_SEC = 3600                                         # 전송 실패 뒤 재시도 간격
CODE_EXT = (".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".rb")


def load_json_retry(path):
    """앱이 설정을 쓰는 순간과 겹칠 수 있어 한 번 더 읽는다. 끝내 실패하면 예외."""
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        time.sleep(0.5)
        return json.load(open(path, encoding="utf-8"))


UNREADABLE = []   # 이번 실행에서 못 읽은 설정 파일


def collect_servers():
    """전 설정에서 MCP 서버 정의 수집 → {스코프::이름: 정의}"""
    out = {}
    UNREADABLE.clear()
    if os.path.isfile(DESKTOP_CONFIG):
        try:
            for name, spec in (load_json_retry(DESKTOP_CONFIG).get("mcpServers") or {}).items():
                out[f"desktop::{name}"] = spec
        except Exception:
            UNREADABLE.append(DESKTOP_CONFIG)
    for cfg in CONFIGS:
        if not os.path.isfile(cfg):
            continue
        try:
            d = load_json_retry(cfg)
        except Exception:
            UNREADABLE.append(cfg)
            continue
        for name, spec in (d.get("mcpServers") or {}).items():
            out[f"global::{name}"] = spec
        for proj, pv in (d.get("projects") or {}).items():
            for name, spec in ((pv or {}).get("mcpServers") or {}).items():
                out[f"{proj}::{name}"] = spec
    # 2026-12-05: 프로젝트 .mcp.json(홈 작업폴더)·설치된 플러그인의 .mcp.json 도 수집(페이블 검토 15번)
    extra = [(f"project:{HOME}", os.path.join(HOME, ".mcp.json"))]
    try:
        ip = json.load(open(os.path.join(HOME, ".claude", "plugins", "installed_plugins.json"), encoding="utf-8"))
        for pid, recs in (ip.get("plugins") or {}).items():
            for r in (recs if isinstance(recs, list) else [recs]):
                path = (r or {}).get("installPath")
                if path:
                    extra.append((f"plugin:{pid}", os.path.join(path, ".mcp.json")))
    except Exception:
        pass
    for scope, f in extra:
        if not os.path.isfile(f):
            continue
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            out[f"{scope}::<.mcp.json 판독불가>"] = {"command": "?", "args": [f]}
            continue
        servers = d.get("mcpServers") if isinstance(d.get("mcpServers"), dict) else d
        for name, spec in (servers or {}).items():
            if isinstance(spec, dict):
                out[f"{scope}::{name}"] = spec
    return out


def spec_digest(spec):
    """정의를 정규화해 해시 — 명령·인자·env 변경을 잡는다."""
    norm = json.dumps({
        "command": spec.get("command"),
        "args": spec.get("args") or [],
        "env": sorted((spec.get("env") or {}).items()),
        "type": spec.get("type"),
        "url": spec.get("url"),
        "headers": sorted((spec.get("headers") or {}).items()),
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(norm.encode()).hexdigest()[:16]


_VER = re.compile(r"^v?\d+(\.\d+)*([-.+][0-9A-Za-z.-]+)?$")

def _is_pinned(a):
    """버전 부분이 숫자 버전일 때만 핀(2026-12-05 — '@' 하나만 있어도 핀으로 치던 오류 수정:
    @scope/pkg·pkg@latest 가 핀 판정됐다)."""
    if "==" in a:
        return bool(_VER.match(a.split("==", 1)[1].strip()))
    body = a[1:] if a.startswith("@") else a
    if "@" not in body:
        return False
    return bool(_VER.match(body.rsplit("@", 1)[1].strip()))


def local_entry(spec):
    """로컬 파일을 직접 실행하는 서버면 그 파일 경로, 아니면 None."""
    if spec.get("url"):
        return None
    args = [a for a in (spec.get("args") or []) if isinstance(a, str)]
    first = next((a for a in args if not a.startswith("-")), None) or spec.get("command") or ""
    path = os.path.expanduser(first)
    return path if os.path.isabs(path) and os.path.isfile(path) else None


def local_digest(entry):
    """실행 파일 + 같은 폴더의 코드 파일 해시. 파일 하나라도 바뀌거나 늘면 값이 달라진다."""
    folder = os.path.dirname(entry)
    names = {os.path.basename(entry)}
    names |= {n for n in os.listdir(folder)
              if n.endswith(CODE_EXT) and os.path.isfile(os.path.join(folder, n))}
    h = hashlib.sha256()
    for n in sorted(names):
        with open(os.path.join(folder, n), "rb") as f:
            h.update(f"{n}\0{hashlib.sha256(f.read()).hexdigest()}\n".encode())
    return h.hexdigest()[:16]


def pkg_spec(spec):
    """실행 인자에서 패키지 스펙 추출 + 핀 여부. (pkg, pinned)"""
    entry = local_entry(spec)
    if entry:
        return entry, True   # 버전 대신 local_digest 로 변경을 잡는다
    url = spec.get("url")
    if url:
        # 원격(http/sse) 서버: 코드가 로컬로 안 들어와 버전 핀 개념이 없다.
        # 식별자=엔드포인트, https면 핀 동급. 엔드포인트/헤더 변경은 digest가 잡는다.
        # 서버측 코드는 운영자가 언제든 갈 수 있음 → 신뢰근거는 INTAKE 시 출처검증.
        return url, url.startswith("https://")
    args = [a for a in (spec.get("args") or []) if isinstance(a, str)]
    for a in args:
        if a.startswith("-"):
            continue
        return a, _is_pinned(a)
    return (spec.get("command") or "?"), False


def active_pkg_dirs(pkg):
    """uv 캐시에서 해당 패키지의 활성(최신 설치) 디렉토리 추정. 로컬 파일이면 그 폴더."""
    if os.path.isabs(pkg) and os.path.isfile(pkg):
        return [os.path.dirname(pkg)]
    stem = pkg.split("==")[0].split("@")[0].replace("-", "_")
    cands = glob.glob(f"{HOME}/.cache/uv/archive-v0/*/{stem}")
    if not cands:
        return []
    cands.sort(key=lambda p: os.stat(p).st_mtime, reverse=True)
    return cands[:1]


def scan_pkg(path):
    """활성 패키지에 skillscan 정적 스캔. (HIGH, MED) 반환. 실패 시 (None, None)."""
    if not os.path.isfile(SKILLSCAN):
        return None, None
    tmp = os.path.join(HERE, ".scan.json")
    try:
        subprocess.run([sys.executable, SKILLSCAN, path, "--json", tmp],
                       capture_output=True, timeout=180)
        c = json.load(open(tmp)).get("counts", {})
        return c.get("HIGH", 0), c.get("MED", 0)
    except Exception:
        return None, None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def parse_server_version(path):
    """디버그 로그 1개에서 서버 자기신고 버전 추출. 없으면 None."""
    ver = None
    try:
        for line in open(path, encoding="utf-8"):
            if "Connection established with capabilities" not in line:
                continue
            dbg = json.loads(line).get("debug", "")
            i = dbg.find("{")
            if i < 0:
                continue
            sv = json.loads(dbg[i:]).get("serverVersion") or {}
            if sv:
                ver = f"{sv.get('name', '?')} {sv.get('version', '?')}"
    except Exception:
        return None
    return ver


def server_versions():
    """Claude Code MCP 디버그 로그에서 서버별 최신 자기신고 버전 수집.
    로그 포맷은 Claude Code 버전에 종속 — 파싱 실패는 조용히 건너뛴다
    (이 감지는 보조축, 주축은 relay_watch.py)."""
    best = {}  # 이름 -> (mtime, 버전)
    for d in glob.glob(f"{MCPLOG_ROOT}/*/mcp-logs-*"):
        name = os.path.basename(d).replace("mcp-logs-", "")
        files = sorted(glob.glob(os.path.join(d, "*.jsonl")),
                       key=os.path.getmtime, reverse=True)
        for fp in files[:5]:
            ver = parse_server_version(fp)
            if ver:
                mt = os.path.getmtime(fp)
                if name not in best or mt > best[name][0]:
                    best[name] = (mt, ver)
                break
    return {k: v[1] for k, v in best.items()}


def snapshot():
    snap = {}
    vers = server_versions()
    for key, spec in collect_servers().items():
        pkg, pinned = pkg_spec(spec)
        short = key.split("::", 1)[-1]
        snap[key] = {"digest": spec_digest(spec), "pkg": pkg, "pinned": pinned,
                     "server_version": vers.get(short)}
        entry = local_entry(spec)
        if entry:
            try:
                snap[key]["code"] = local_digest(entry)
            except OSError as e:
                snap[key]["code"] = f"UNREADABLE:{type(e).__name__}"
    return snap


def cmd_accept(keys):
    """이름을 댄 서버만 기준 목록에 반영한다. 나머지 항목은 안 건드린다."""
    now = snapshot()
    missing = [k for k in keys if k not in now]
    if missing:
        print(f"없는 서버키: {missing}\n현재: {sorted(now)}", file=sys.stderr)
        return 3
    doc = json.load(open(BASELINE, encoding="utf-8")) if os.path.isfile(BASELINE) else {}
    servers = doc.setdefault("servers", {})
    ts = datetime.now().isoformat(timespec="seconds")
    for k in keys:
        servers[k] = dict(now[k], accepted=ts)
    doc["updated"] = ts
    tmp = BASELINE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    os.replace(tmp, BASELINE)
    print(f"accept: {len(keys)}개 -> {BASELINE}")
    for k in keys:
        print(f"  {k}  {servers[k]}")
    return 0


def send_ntfy(n_urgent, n_high):
    """공용 서버라 서버 이름·경로 없이 건수만 보낸다. 전송됐으면 True."""
    msg = f"급한 경고 {n_urgent}건(위험 판정 {n_high}건) — 맥 mcp-intake/intake.log 확인"
    try:
        r = subprocess.run(["/bin/bash", NTFY, "MCP 검수기 경고", msg, "high", "rotating_light"],
                           capture_output=True, timeout=25)
        return r.returncode == 0
    except Exception:
        return False


def notify(urgent):
    """urgent = {경고키: 위험판정여부}. 7일 안에 알린 적 없는 키가 있을 때만 한 번 보낸다.
    세션 여러 개가 동시에 시작해도 한 번만 나가게 잠근다. 상태 파일이 깨졌으면 보내는 쪽으로 실패."""
    with open(NOTIFY_STATE + ".lock", "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "다른 세션이 처리 중"
        try:
            st = json.load(open(NOTIFY_STATE, encoding="utf-8"))
            sent = {k: float(v) for k, v in st.get("sent", {}).items()}
            failed = float(st.get("failed", 0))
        except Exception:
            sent, failed = {}, 0.0
        now = time.time()
        sent = {k: v for k, v in sent.items() if k in urgent}   # 풀린 경고는 잊는다
        due = [k for k in urgent if now - sent.get(k, 0) >= REMIND_SEC]
        result = "알림 없음"
        if due and now - failed >= RETRY_SEC:
            if send_ntfy(len(urgent), sum(urgent.values())):
                sent.update({k: now for k in urgent})
                failed, result = 0.0, "알림 보냄"
            else:
                failed, result = now, "알림 실패(1시간 뒤 다시 시도)"
        elif due:
            result = "알림 재시도 대기"
        tmp = NOTIFY_STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"sent": sent, "failed": failed}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, NOTIFY_STATE)
        return result


def cmd_baseline():
    snap = snapshot()
    json.dump({"created": datetime.now().isoformat(timespec="seconds"), "servers": snap},
              open(BASELINE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"baseline: {len(snap)} MCP 서버 -> {BASELINE}")
    for k, v in snap.items():
        print(f"  {k}  pkg={v['pkg']}  pinned={'✅' if v['pinned'] else '❌'}")


def cmd_check():
    now = snapshot()
    base = {}
    if os.path.isfile(BASELINE):
        try:
            base = json.load(open(BASELINE, encoding="utf-8")).get("servers", {})
        except Exception:
            base = {}

    added = [k for k in now if k not in base]
    changed = [k for k in now if k in base and now[k]["digest"] != base[k]["digest"]]
    removed = [k for k in base if k not in now]
    unpinned = [k for k, v in now.items() if not v["pinned"]]
    # 서버 자기신고 버전 변경 (기준선·현재 양쪽에 관측값이 있을 때만 비교)
    ver_changed = [
        (k, base[k].get("server_version"), now[k].get("server_version"))
        for k in now
        if k in base and base[k].get("server_version")
        and now[k].get("server_version")
        and base[k]["server_version"] != now[k]["server_version"]
    ]

    lines, worst = [], 0
    urgent, weekly = {}, []   # urgent: 경고키 -> 위험 판정 여부 / weekly: 주간 점검에만 싣는 줄
    code_changed = [k for k in now if k in base and k not in changed
                    and base[k].get("code") != now[k].get("code")]
    for k in added:
        lines.append(f"  + 신규 MCP 서버(INTAKE 미이행 의심): {k}  pkg={now[k]['pkg']}")
        urgent[f"new|{k}|{now[k]['digest']}|{now[k].get('code')}"] = False
    for k in changed:
        lines.append(f"  ~ 정의 변경(재검토 요구): {k}  pkg={now[k]['pkg']}")
        urgent[f"def|{k}|{now[k]['digest']}"] = False
    for k in code_changed:
        lines.append(f"  ~ 로컬 서버 코드 변경(재검토 요구): {k}  "
                     f"{base[k].get('code')} -> {now[k].get('code')}  {now[k]['pkg']}")
        urgent[f"code|{k}|{now[k].get('code')}"] = False
    for k in unpinned:
        lines.append(f"  ! 버전 미핀(매 실행 최신판): {k}  pkg={now[k]['pkg']}")
        urgent[f"unpinned|{k}"] = False
    for k, old_v, new_v in ver_changed:
        weekly.append(f"원격 서버 버전 {k.split('::')[-1]} {old_v.split()[-1]} -> {new_v.split()[-1]}")
        lines.append(f"  ~ 원격 서버버전 변경(주간 점검에서 재검토): {k}  {old_v} -> {new_v}"
                     f"  — 툴 설명문/릴레이 필드 재검토 후 accept·relay_watch.py 재핀 판단")
    for k in removed:
        lines.append(f"  - 제거됨: {k}")
        weekly.append(f"제거됨 {k.split('::')[-1]}")
    for p in UNREADABLE:
        lines.append(f"  ? 설정 파일 판독 실패(검사 못 함): {p}")
        weekly.append(f"설정 판독 실패 {os.path.basename(p)}")

    # 신규/변경 서버만 정적 스캔 (매번 전량 스캔은 비용 낭비)
    for k in sorted(set(added) | set(changed) | set(code_changed)):
        for d in active_pkg_dirs(now[k]["pkg"]):
            high, med = scan_pkg(d)
            if high is None:
                lines.append(f"  ? 스캔 실패: {k}")
                urgent[f"scanfail|{k}"] = False
            else:
                lines.append(f"  · 정적스캔 {k}: HIGH={high} MED={med}  ({os.path.basename(d)})")
                if high:
                    urgent[f"high|{k}|{now[k]['digest']}|{now[k].get('code')}"] = True
    if urgent:
        worst = 2 if any(urgent.values()) else 1

    ts = datetime.now().isoformat(timespec="seconds")
    alert = notify(urgent)
    with open(LAST_CHECK + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"ts": ts, "counts": {"HIGH": len(urgent), "MED": len(weekly)},
                   "note": " / ".join(weekly), "servers": sorted(now)}, f, ensure_ascii=False, indent=1)
    os.replace(LAST_CHECK + ".tmp", LAST_CHECK)

    if not lines:
        print("clean — MCP 서버 변경 없음, 전부 핀 상태")
        return 0
    if urgent:
        lines.append(f"  · 휴대폰: {alert}")
    report = "\n".join([f"[{ts}] MCP-INTAKE {'경고' if urgent else '기록'}"] + lines)
    print(report)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(report + "\n")
    return worst


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    try:
        if cmd == "baseline":
            cmd_baseline()
        elif cmd == "check":
            sys.exit(cmd_check())
        elif cmd == "accept" and len(sys.argv) > 2:
            sys.exit(cmd_accept(sys.argv[2:]))
        else:
            print(__doc__)
            sys.exit(3)
    except SystemExit:
        raise
    except Exception as e:
        print(f"mcp-intake 내부오류(검사 미수행): {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(3)
