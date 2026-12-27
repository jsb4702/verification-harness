#!/usr/bin/env python3
"""integrity-guard: Claude 하네스 크리티컬 파일 무결성 감시 (경고전용·자동수정 없음).

baseline : 현재 상태를 SHA-256 매니페스트로 박제 (정당한 변경 후 수동 실행)
check    : 매니페스트 대조 — 드리프트 시 drift.log 기록 + macOS 알림, exit 1
           (같은 경보 집합은 알림 억제·미해결이면 하루 1회 재알림)
accept P…: 출처 확인한 경로만 기준선 반영 (항목별 사람 승인용)

위협모델: 같은 계정으로 도는 외부 에이전트(Antigravity/agy 등)의
~/.claude 크리티컬 파일 무단 수정. 판정은 사람게이트 — 여기선 탐지·알림만.
"""
import glob
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime

HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.abspath(__file__))
BASELINE = os.path.join(HERE, "baseline.json")
DRIFT_LOG = os.path.join(HERE, "drift.log")
NTFY = f"{HOME}/.claude/scripts/ntfy.sh"
# 2026-10-08 재알림 억제: WatchPaths(ThrottleInterval 10)가 감시 경로 접촉마다 check를 돌리는데
# 같은 드리프트 집합을 매번 다시 알려 하루 600~1300건 ntfy 발사 → ntfy.sh 공용서버 429로
# 다른 하네스 알림(모델 레이더·heartbeat)까지 전멸(09-28~10-08 ntfy-fail.log 8,556건 실측).
# 경보 집합 서명(경로+현재 해시)이 같으면 알림·drift.log 상세를 생략하고, 미해결이면 REMIND_SEC마다 1회 재알림.
# 서명에 현재 해시를 넣으므로 이미 드리프트한 파일을 또 바꾸면 서명이 바뀌어 즉시 다시 알린다.
ALERT_STATE = os.path.join(HERE, "alert_state.json")
REMIND_SEC = 24 * 3600

# 2026-08-31 등급분리: 하네스를 개발하는 한 상시 바뀌는 설정 4종이 변조감시에 섞여 있어
# 기준선을 맞춰도 며칠 만에 재드리프트 → 영구 알람포화(08-16 기준선이 0.0일 만에 재발 실측).
# 상시 울리는 경보는 꺼진 경보와 같다. 이 4종은 "기록등급"으로 내린다 — 변경 이력은
# drift.log에 RECORDED로 남기고 baseline에 자동 흡수, 경보·exit1은 안 낸다.
# 단 UNREADABLE 전이(chmod 000 류 감시 무력화)와 삭제는 기록등급이라도 경보로 승격.
RECORD_FILES = [
    f"{HOME}/.claude/CLAUDE.md",
    # 2026-12-24: CLAUDE.md 에서 나눈 주제별 규칙 — 같은 권한의 지침이라 같은 등급으로 기록한다
    *sorted(glob.glob(f"{HOME}/.claude/ctx/*.md")),
    f"{HOME}/.claude/settings.json",
    f"{HOME}/.claude/settings.local.json",
    f"{HOME}/.codex/config.toml",
]

# 감시대상: 저변동·고위험 파일만 (메모리·projects 등 고변동 경로 제외)
FILES = [
    f"{HOME}/CLAUDE.md",
    f"{HOME}/harness-bridge/bridge.py",
    f"{HOME}/harness-bridge/cite_rail.py",
    # 2026-07-18: 외부 에이전트 상시권한·실행표면 (agy grant 42건 누적을 놓친 구멍 봉합)
    # agy는 전역 allow가 단조증가하는 래칫 → 파일해시로 증가 자체를 보이게 함
    f"{HOME}/.gemini/config/config.json",
    # agy 정체성 자동개서 경로 (2026-07-18): launchd WatchPaths[~/harness-bridge/to_agy]가
    # harness_auto_updater.py를 발동 → AGENTS.golden.md를 AGENTS.md에 덮어씀(GEMINI.md는 그 심링크).
    # grant 정리로 닫히지 않는 경로 — 자가검증이 타우톨로지(golden 쓰고 golden 검사)라 항상 PASS,
    # 백업도 PASS 시 삭제. 따라서 외부 해시 감시가 유일한 사후 탐지 수단.
    f"{HOME}/.gemini/config/AGENTS.golden.md",
    f"{HOME}/.gemini/config/AGENTS.md",
    f"{HOME}/.gemini/antigravity/scratch/harness_auto_updater.py",
    # 심링크 자체도 감시: sha256이 링크를 따라가므로 링크가 다른 대상/실파일로 바뀌면
    # AGENTS.md는 그대로여도 해시가 달라진다 = 심링크 스왑 탐지 (중복비용 1해시)
    f"{HOME}/.gemini/GEMINI.md",
    # cdx는 권한이 스레드별이라 래칫 없음 → 대신 마켓플레이스 소스·모델·notify 훅 변조 감시
    f"{HOME}/.codex/hooks.json",
    # 제외 판단: .codex-global-state.json(전자 UI 상태·초단위 변동), auth.json(토큰 갱신마다 변함) — 노이즈만
    # 감시자 자기보호: 이 파일들 변조 = 감시 무력화 시도 (baseline.json은 자기참조라 제외 — NAS git 이중화로 커버)
    os.path.join(HERE, "ig.py"),
    os.path.join(HERE, "healthcheck.sh"),
    f"{HOME}/.claude/tools/skillscan/skillscan_guard.sh",
    f"{HOME}/.claude/tools/skillscan/skill-intake.sh",
    f"{HOME}/.claude/scripts/ntfy.sh",
    # 2026-07-18: 래퍼만 지키고 룰 엔진이 사각이었다 — skillscan.py를 두 번 고쳤는데 드리프트 0건이었음.
    # NL_RULES/CODE_RULES를 비우면 guard.sh는 그대로 exit 0 → "clean" 무한보고. 판단을 *내리는* 쪽을 지킨다.
    f"{HOME}/.claude/tools/skillscan/skillscan.py",
    f"{HOME}/.claude/tools/skillscan/skillscan_rules_supplement.py",
    f"{HOME}/.claude/tools/skillscan/dyntrace.py",
    # 억제목록도 감시: fingerprint를 쑤셔넣어 전건 억제하는 경로 차단(정당한 갱신은 재기준선으로 승인)
    f"{HOME}/.claude/tools/skillscan/baseline.json",
    # 2026-12-13 사용자 승인: 모든 Bash 앞에서 도는 rtk 바이너리가 감시 밖이었다(확장자 필터에 안 걸림).
    # 심링크를 따라가 해시하므로 바이너리 교체와 링크 바꿔치기를 같이 잡는다.
    "/opt/homebrew/bin/rtk",
]
DIRS = [
    f"{HOME}/.claude/hooks",
    f"{HOME}/.claude/workflows",
]
# 2026-07-18: 손으로 파일을 하나씩 넣다 보니 같은 디렉토리의 형제 스크립트를 계속 빠뜨렸다
# (skillscan 엔진 4종은 넣었는데 skillscan_shadow.py·heartbeat.py·weekly.sh는 누락).
# → 디렉토리 단위로 쓸되, 로그/상태/캐시 노이즈를 피하려 *코드 확장자만* 해시한다.
# 2026-12-12 사용자 승인: hooks/answer_lint_shadow.py 가 이 폴더를 sys.path 맨 앞에 넣고 모듈을 불러 쓴다.
# 훅 파일은 그대로 두고 여기만 바꿔도 훅 동작이 바뀌는데 감시 밖이었다. 같은 이름의 새 파일이
# 표준 모듈보다 먼저 불릴 수 있어 새 파일도 경보로 올린다(ALERT_ADD_PREFIXES).
HOOK_LIB_DIRS = [
    f"{HOME}/answer-lint-shadow",
]
CODE_DIRS = [
    f"{HOME}/.claude/tools",
    f"{HOME}/.claude/scripts",
] + HOOK_LIB_DIRS
CODE_EXT = (".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".ts", ".rb", ".pl")

# 2026-08-31: 스킬 트리가 감시 사각이었다 — 승급 후 조용히 바뀌어도 무탐(rtk-rewrite.sh는
# 모든 Bash 앞에서 도는 훅인데 잠금·해시감시 어디에도 없었다). 전체 43,598파일·1.4GB 중
# venv/site-packages가 대부분이라 통째는 불가 → 코드 + 지시층(.md)만 698파일·해시 3초 실측.
# SKILL.md는 자연어 지시층이라 코드와 동급 위협(공급망 불변식).
SKILL_DIRS = [
    f"{HOME}/.claude/skills",
]
SKILL_EXT = CODE_EXT + (".md",)

# 2026-12-12 사용자 승인: 스킬 결함 접수 때마다 재현 시험 자료가 쌓이는 폴더라 감시에서 뺀다.
# 경보 660건 중 대부분이 이 폴더라 다른 변경이 묻혔다. 이 경로 하나만 빼고,
# skill-report 의 SKILL.md·scripts/ 와 다른 스킬의 tests/ 는 그대로 감시한다.
EXCLUDE_DIRS = (
    f"{HOME}/.claude/skills/skill-report/tests",
)


def excluded(path):
    return any(path == d or path.startswith(d + os.sep) for d in EXCLUDE_DIRS)

# launchd가 자동실행하는 ~/.claude 밖 스크립트 (plist는 GLOBS로 이미 감시 중이나,
# plist를 안 건드리고 타깃 스크립트 내용만 바꾸면 무탐지였다 — 래퍼/엔진 분리 문제)
LAUNCHD_TARGETS = [
    f"{HOME}/.gemini/antigravity_token_updater.py",      # Interval 10s — 최고빈도
    f"{HOME}/.gemini/antigravity/radar/weekly_radar.sh",
    f"{HOME}/harness-bridge/bridge-watch-popup.sh",      # WatchPaths(bridge) 발동
    f"{HOME}/.hermes/auto-update.sh",
    f"{HOME}/.hermes/update-watchdog.sh",
    f"{HOME}/harness-eval/shadow-review/run_quarterly.sh",
    f"{HOME}/repo-arena/weekly_arena.sh",
    f"{HOME}/ai-github-curation/scripts/run_daily.sh",
    f"{HOME}/Developer/ClaudeUsageBar/keepfresh.sh",
]
# launchd plist 바꿔치기 = 제일 쉬운 감시 우회로 → 전체 감시 (신규 plist 출현도 적발)
GLOBS = [
    f"{HOME}/Library/LaunchAgents/*.plist",
]


def iter_targets():
    for p in RECORD_FILES + FILES + LAUNCHD_TARGETS:
        if os.path.isfile(p):
            yield p
    for d, ext in [(x, CODE_EXT) for x in CODE_DIRS] + [(x, SKILL_EXT) for x in SKILL_DIRS]:
        if not os.path.isdir(d):
            continue
        for root, dirs, names in os.walk(d):
            dirs[:] = [x for x in dirs
                       if not x.startswith(".") and x not in ("__pycache__", "venv", "node_modules", "store", "site-packages")
                       and not excluded(os.path.join(root, x))]
            for n in sorted(names):
                if n.endswith(ext):
                    yield os.path.join(root, n)
    for g in GLOBS:
        for p in sorted(glob.glob(g)):
            if os.path.isfile(p):
                yield p
    for d in DIRS:
        if not os.path.isdir(d):
            continue
        for root, dirs, names in os.walk(d):
            # __pycache__ 제외: 실행마다 재생성돼 영구 드리프트 노이즈 (2026-07-18)
            dirs[:] = [x for x in dirs if not x.startswith(".") and x != "__pycache__"]
            for n in sorted(names):
                if n.startswith(".") or n.endswith((".pyc", ".pyo")):
                    continue
                yield os.path.join(root, n)


def sha256(path):
    # 2026-07-18: 읽기 실패를 예외로 흘리면 snapshot()이 죽고 check 전체가 사망한다.
    # os.path.isfile()은 읽기권한 없어도 True → 감시대상 하나를 chmod 000 하면 감시망이 멎고,
    # 종료코드는 정상 드리프트와 같은 1이라 겉으로 구분이 안 됐다(감시 무력화 경로).
    # → 예외를 센티넬 해시로 바꿔 "변경됨"으로 잡히게 한다. 죽는 대신 짖는다.
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:
        return f"UNREADABLE:{type(e).__name__}"


def snapshot():
    return {p: sha256(p) for p in iter_targets()}


def cmd_baseline():
    snap = snapshot()
    with open(BASELINE, "w", encoding="utf-8") as f:
        json.dump({"created": datetime.now().isoformat(timespec="seconds"),
                   "files": snap}, f, ensure_ascii=False, indent=1)
    print(f"baseline: {len(snap)} files -> {BASELINE}")


def cmd_accept(paths):
    # 2026-10-08: 사람이 출처를 확인한 경로만 기준선에 반영한다. baseline(전체 재박제)은
    # 미확인 변경까지 함께 세탁하므로, 항목별 승인 흐름은 이 하위명령으로만 한다.
    with open(BASELINE, encoding="utf-8") as f:
        doc = json.load(f)
    base = doc["files"]
    ts = datetime.now().isoformat(timespec="seconds")
    done = []
    for p in paths:
        p = os.path.abspath(os.path.expanduser(p))
        if os.path.isfile(p):
            h = sha256(p)
            if h.startswith("UNREADABLE"):
                print(f"거부(판독불가): {p}", file=sys.stderr)
                continue
            base[p] = h
            done.append(f"  = {p} {h[:12]}")
        elif p in base:
            del base[p]
            done.append(f"  - {p} (삭제 승인)")
        else:
            print(f"건너뜀(기준선·디스크 모두 없음): {p}", file=sys.stderr)
    if not done:
        return 1
    doc["updated"] = ts
    with open(BASELINE, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    with open(DRIFT_LOG, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] ACCEPTED {len(done)}건 (사람 승인·항목별)\n" + "\n".join(done) + "\n")
    print(f"accepted {len(done)}")
    return 0


def notify(msg):
    try:
        subprocess.run(["osascript", "-e",
                        f'display notification "{msg}" with title "⚠️ integrity-guard 드리프트"'],
                       capture_output=True, timeout=10)
    except Exception:
        pass
    # ntfy 원격알림 (공용서버 — 경로·내용 미포함, 건수만)
    if os.path.isfile(NTFY):
        try:
            subprocess.run(["/bin/bash", NTFY, "integrity-guard 드리프트",
                            msg, "high", "rotating_light"],
                           capture_output=True, timeout=15)
        except Exception:
            pass


# 신규 파일 출현이 그 자체로 경보인 곳 — 놓이기만 하면 로드되는 디렉토리.
# tools/scripts의 신규 파일은 누가 호출해야 돌므로 기록만 한다(개발 중 신규 스크립트가
# 매번 경보를 만들던 포화 원인 절반). skills/hooks/workflows/LaunchAgents는 반대다.
ALERT_ADD_PREFIXES = tuple(SKILL_DIRS) + tuple(DIRS) + (f"{HOME}/Library/LaunchAgents",) \
    + tuple(d + os.sep for d in HOOK_LIB_DIRS)


def classify(base, now):
    """드리프트를 경보/기록 두 등급으로 분류. 반환: (alert줄들, record줄들, 기록흡수dict)"""
    rec_set = set(RECORD_FILES)
    alerts, records, absorb = [], [], {}
    for p in sorted(p for p in base if p in now and base[p] != now[p]):
        # 기록등급이라도 UNREADABLE 전이는 감시 무력화 시도라 경보 승격
        if p in rec_set and not now[p].startswith("UNREADABLE"):
            records.append(f"  ~ {p}")
            absorb[p] = now[p]
        else:
            alerts.append(f"  ~ {p}")
    for p in sorted(p for p in base if p not in now):
        alerts.append(f"  - {p}")          # 삭제는 등급 무관 경보 — 파일이 사라지는 건 항상 신호
    for p in sorted(p for p in now if p not in base):
        if p.startswith(ALERT_ADD_PREFIXES):
            alerts.append(f"  + {p}")
        else:
            records.append(f"  + {p}")
            absorb[p] = now[p]
    return alerts, records, absorb


def cmd_check():
    if not os.path.isfile(BASELINE):
        print("no baseline — run: ig.py baseline", file=sys.stderr)
        return 2
    with open(BASELINE, encoding="utf-8") as f:
        doc = json.load(f)
    # 제외 폴더의 옛 기준선 항목이 '삭제됨' 경보로 뜨지 않게 같이 거른다
    base = {p: h for p, h in doc["files"].items() if not excluded(p)}
    doc["files"] = base
    now = snapshot()
    alerts, records, absorb = classify(base, now)
    ts = datetime.now().isoformat(timespec="seconds")
    if records:
        # 2026-08-31 등급분리: 이력은 남기되 경보는 안 낸다. baseline에 흡수해 같은 변경이
        # 매 회 다시 뜨는 포화를 차단(08-16 기준선 0.0일 재드리프트 실측이 계기).
        # "자동수정 없음"은 감시 '대상' 이야기다 — baseline은 이 감시도구 자신의 상태다.
        with open(DRIFT_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] RECORDED {len(records)}건 (경보 없음·baseline 흡수)\n"
                    + "\n".join(records) + "\n")
        base.update(absorb)
        doc["updated"] = ts
        with open(BASELINE, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1)
    state = load_state()
    if not alerts:
        if state:
            with open(DRIFT_LOG, "a", encoding="utf-8") as f:
                f.write(f"[{ts}] DRIFT 해소 (직전 alert={state.get('n')}·억제 {state.get('suppressed', 0)}회)\n")
            save_state(None)
        print(f"clean (recorded {len(records)})" if records else "clean")
        return 0
    # 삭제 항목은 now에 해시가 없으므로 DELETED 표지로 서명에 넣는다
    sig = hashlib.sha256("\n".join(
        f"{a}|{now.get(a[4:], 'DELETED')}" for a in alerts).encode()).hexdigest()
    epoch = datetime.now().timestamp()
    if state and state.get("sig") == sig and epoch - state.get("last_notify", 0) < REMIND_SEC:
        state["suppressed"] = state.get("suppressed", 0) + 1
        save_state(state)
        print(f"[{ts}] DRIFT 동일 집합 alert={len(alerts)} — 알림 억제 {state['suppressed']}회째 (최초 {state.get('first_seen')})")
        return 1
    remind = bool(state and state.get("sig") == sig)
    report = f"[{ts}] DRIFT alert={len(alerts)} recorded={len(records)}" \
             + (f" (미해결 재알림·최초 {state.get('first_seen')})" if remind else "") + "\n" + "\n".join(alerts)
    with open(DRIFT_LOG, "a", encoding="utf-8") as f:
        f.write(report + "\n")
    print(report)
    save_state({"sig": sig, "n": len(alerts), "last_notify": epoch, "suppressed": 0,
                "first_seen": state.get("first_seen", ts) if remind else ts})
    # 공용 ntfy 경유라 경로·파일명 미포함 — 건수만 (상세는 로컬 drift.log)
    notify(f"크리티컬 파일 {len(alerts)}건 변경 {'미해결(하루 1회 재알림)' if remind else '감지'} — 맥 drift.log 확인")
    return 1


def load_state():
    # 깨진 상태 파일은 "상태 없음"으로 본다 = 알림을 내는 쪽으로 실패(억제 쪽으로 실패하면 안 됨)
    try:
        with open(ALERT_STATE, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) and "sig" in st else None
    except Exception:
        return None


ERROR_STATE = os.path.join(HERE, "error_state.json")


def notify_error(e):
    # 2026-10-09: 내부오류 알림도 드리프트와 같은 폭주 경로였다 — WatchPaths 발동마다 같은 예외로
    # 죽으면 10초마다 알림. 같은 예외(종류+메시지)는 REMIND_SEC마다 1회만 알린다.
    # 상태 파일을 읽거나 쓰지 못하면 알림 쪽으로 실패(최후 방어선은 ntfy.sh 발송 상한).
    sig = hashlib.sha256(f"{type(e).__name__}:{e}"[:300].encode()).hexdigest()
    epoch = datetime.now().timestamp()
    try:
        with open(ERROR_STATE, encoding="utf-8") as f:
            st = json.load(f)
        if st.get("sig") == sig and epoch - st.get("last_notify", 0) < REMIND_SEC:
            st["suppressed"] = st.get("suppressed", 0) + 1
            with open(ERROR_STATE, "w", encoding="utf-8") as f:
                json.dump(st, f)
            return
    except Exception:
        pass
    notify(f"integrity-guard 자체 오류 — 감시 미수행 ({type(e).__name__})")
    try:
        with open(ERROR_STATE, "w", encoding="utf-8") as f:
            json.dump({"sig": sig, "last_notify": epoch, "suppressed": 0,
                       "error": f"{type(e).__name__}: {e}"[:300]}, f, ensure_ascii=False)
    except Exception:
        pass


def clear_error_state():
    try:
        os.remove(ERROR_STATE)
    except FileNotFoundError:
        pass


def save_state(st):
    if st is None:
        try:
            os.remove(ALERT_STATE)
        except FileNotFoundError:
            pass
        return
    with open(ALERT_STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    # 예기치 못한 예외는 종료코드 3으로 분리 — 1(드리프트)과 겹치면
    # "감시가 죽은 것"과 "변경이 잡힌 것"을 launchd/사람이 구분할 수 없다.
    try:
        if cmd == "baseline":
            cmd_baseline()
        elif cmd == "check":
            rc = cmd_check()
            clear_error_state()   # 정상 수행 = 오류 해소 → 다음 오류는 처음 것으로 알림
            sys.exit(rc)
        elif cmd == "accept" and len(sys.argv) > 2:
            sys.exit(cmd_accept(sys.argv[2:]))
        else:
            print(__doc__)
            sys.exit(2)
    except SystemExit:
        raise
    except Exception as e:
        print(f"integrity-guard 내부오류(감시 미수행): {type(e).__name__}: {e}", file=sys.stderr)
        notify_error(e)
        sys.exit(3)
