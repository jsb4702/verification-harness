#!/usr/bin/env python3
"""PostToolUse(Edit|Write) 훅 — 하네스 변경을 클로드에게 1줄 상기. (실행 자체는 안 함 — 비차단)

1. ~/.claude/CLAUDE.md 또는 workflows/*.js 수정 → 회귀 스모크 상기 (원래 기능)
2. 훅 파일·settings 수정 → wiring.yaml 동시 등록 상기 (세션·파일당 1회)
3. wiring.yaml 수정 → wiring_lint 확인 상기 (세션당 1회)
4. 매 Edit/Write 마다 라이브 훅 배선(settings)과 정본(wiring.yaml)을 대조해
   미등재·소멸 배선이 새로 생겼으면 목록과 함께 상기 (같은 목록은 세션당 1회)
   — settings.json 은 Edit 금지라 훅 설치는 대개 Bash 스크립트로 일어난다.
     그 직후 아무 Edit/Write 에서 잡으려는 것. 대조 약 8 ms.
2026-10-12 2~4번 추가 (10-11 번역투 검사·세션 크기 알림 훅 5건 미등재로 회귀 exit 2).
어떤 오류든 조용히 통과.

시험용 환경변수: CHANGE_NAG_STATE_DIR, CHANGE_NAG_LINT, CHANGE_NAG_WIRING,
  CHANGE_NAG_SETTINGS_USER, CHANGE_NAG_SETTINGS_MANAGED
"""
import hashlib, importlib.util, json, os, sys

HOME = os.path.expanduser("~")
CLAUDE = os.path.join(HOME, ".claude")
STATE_DIR = os.path.expanduser(os.environ.get(
    "CHANGE_NAG_STATE_DIR", os.path.join(CLAUDE, "cache", "change-nag")))
LINT = os.path.expanduser(os.environ.get(
    "CHANGE_NAG_LINT", os.path.join(HOME, "harness-eval", "wiring_lint.py")))
WIRING_REL = "/.claude/wiring/wiring.yaml"


def is_hookish(fp):
    """훅으로 걸릴 수 있는 파일 또는 훅 배선 파일."""
    if not fp.startswith(CLAUDE + "/"):
        return False
    rel = fp[len(CLAUDE) + 1:]
    if rel in ("settings.json", "settings.local.json"):
        return True
    if rel.startswith("hooks/") and fp.endswith((".py", ".sh")) and ".bak" not in fp:
        return True
    parts = rel.split("/")
    # skills/<이름>/hooks/…, tools/<이름>/…hook….py|sh
    if len(parts) >= 4 and parts[0] == "skills" and parts[2] == "hooks":
        return True
    if len(parts) >= 3 and parts[0] == "tools" and "hook" in parts[-1] and fp.endswith((".py", ".sh")):
        return True
    return False


def drift():
    """라이브 훅 배선과 정본의 어긋남 목록 (미등재·소멸). 못 재면 예외."""
    spec = importlib.util.spec_from_file_location("wiring_lint_nag", LINT)
    wl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wl)
    for env, attr in (("CHANGE_NAG_WIRING", "WIRING"),
                      ("CHANGE_NAG_SETTINGS_USER", "SETTINGS_USER"),
                      ("CHANGE_NAG_SETTINGS_MANAGED", "SETTINGS_MANAGED")):
        if os.environ.get(env):
            setattr(wl, attr, os.environ[env])
    doc = wl.parse_wiring(wl.WIRING)
    hooks = [h for h in (doc.get("hooks") or []) if h.get("wired")]
    live = wl.live_hooks()
    out = []
    for ent in hooks:
        for ev in ent.get("events") or []:
            if not any(e2 == ev and wl.entity_matches_cmd(ent, c) for (_, e2, _, c) in live):
                out.append(f"정본에만 있음(배선 소멸): {ent['id']} ({ev})")
    for (src, ev, m, cmd) in live:
        if not any(ev in (h.get("events") or []) and wl.entity_matches_cmd(h, cmd) for h in hooks):
            out.append(f"미등재 배선: [{src}] {ev} {cmd[:80]}")
    return out


def state_path(sid):
    return os.path.join(STATE_DIR, f"{os.path.basename(sid)}.json")


def load_state(sid):
    try:
        return json.load(open(state_path(sid)))
    except Exception:
        return {}


def save_state(sid, st):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(state_path(sid), "w") as f:
        json.dump(st, f, ensure_ascii=False)


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    fp = (data.get("tool_input", {}) or {}).get("file_path", "") or ""
    sid = data.get("session_id") or "unknown"
    st = load_state(sid)
    msgs = []

    if (fp == os.path.join(CLAUDE, "CLAUDE.md")
            or ("/.claude/workflows/" in fp and fp.endswith(".js"))):
        msgs.append("하네스 파일이 수정됨. 변경의 비용대비실익 판정을 위해 회귀 스모크를 돌려라: "
                    "`bash ~/harness-eval/run_regression.sh` (무료·로컬). "
                    "회귀(exit 2) 나오면 유료 API eval로 확정.")

    hookish = st.setdefault("hookish", [])
    if fp and is_hookish(fp) and fp not in hookish:
        hookish.append(fp)
        msgs.append("훅 파일 또는 훅 배선이 수정됨. 이 훅을 settings 에 새로 걸거나 이벤트·인자를 바꾸면 "
                    "같은 작업 안에서 ~/.claude/wiring/wiring.yaml 에도 등록하라 "
                    "(백업 후 hooks 구역 {id: H-..., file, events, matcher, layer, mode, wired, note} + "
                    "규칙 연결 basis 1줄, 시험 있으면 tested_by). "
                    "확인 = `python3 ~/harness-eval/wiring_lint.py` exit 0.")

    if fp.endswith(WIRING_REL) and not st.get("wiring_edit"):
        st["wiring_edit"] = True
        msgs.append("wiring.yaml 이 수정됨. `python3 ~/harness-eval/wiring_lint.py` 가 🟢(exit 0)인지 확인하라.")

    try:
        d = drift()
    except Exception:
        d = None
    if d is not None:
        sig = hashlib.sha256("\n".join(sorted(d)).encode()).hexdigest()[:16] if d else ""
        if d and sig != st.get("drift_sig"):
            shown = "\n".join(f"  - {x}" for x in d[:5])
            if len(d) > 5:
                shown += f"\n  - … 외 {len(d) - 5}건"
            msgs.append("훅 배선 정본 어긋남 감지(라이브 settings ↔ ~/.claude/wiring/wiring.yaml). "
                        "이번 작업이 만든 것이면 wiring.yaml 에 등록하거나 지워라. "
                        "다른 세션 것이면 사용자에게 알려라. 매일 회귀가 이걸로 exit 2 난다.\n" + shown)
        st["drift_sig"] = sig

    save_state(sid, st)
    if msgs:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": "\n".join(msgs)}}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
