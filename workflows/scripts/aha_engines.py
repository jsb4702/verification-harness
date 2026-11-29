#!/usr/bin/env python3
"""adversarial-harness-audit 공유 엔진 호출 모듈.

attack(aha_attack.py)·judge(aha_judge.py)가 cdx/qwen(로컬)/agy를 한 곳에서 호출.
 - gemini(API키) 엔진은 2026-09-06 은퇴 — 무인 판정 기본은 로컬 qwen3(Qwen 계보).
설계원칙:
 - 무인(launchd 월간) 기본경로 = cdx(attack)/gemini(judge) — 헤드리스 안전(파일 기반 OAuth/멀티키).
   attack=cdx(OpenAI)·defend=gemma4(로컬)·judge=gemini(Google)로 3계열 분리 = 공격·방어·판정 탈상관.
 - groq 엔진은 2026-09-02 폐기. 사유 둘: ①기본 모델 llama-3.3-70b-versatile이 계정에서 소멸(404
   model_not_found 실조회) ②살아있는 대체 모델로 바꿔도 무료등급 분당토큰 한도 8000이 하네스 전문
   요청(8857~9245 tok)보다 작아 413 상시 발생. 구조적으로 이 워크로드를 못 태운다.
 - agy(Gemini 4 Argon)는 대화형 opt-in 전용 — 키링 OAuth라 detached bg/launchd서 hang(memory agy-cli-verify-slot).
   → 기본 엔진 아님. --engine agy 명시 시에만, 그리고 무인이 아님을 호출측이 보장.
 - 모든 엔진은 '구조화 JSON만 출력' 지시로 호출하고 extract_json()으로 견고 파싱.
"""
import os, sys, json, re, subprocess

# ── 키 로드 (비대화 셸에서도) ─────────────────────────────
_secrets = os.path.expanduser("~/.config/secrets.env")
if os.path.exists(_secrets):
    with open(_secrets) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line.startswith("export "):
                _line = _line[7:]
            if "=" in _line and not _line.startswith("#"):
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

import urllib.request, urllib.error

AGY_BIN    = os.environ.get("AGY_BIN", "/opt/homebrew/bin/agy")
# 2026-10-01: 코덱스 앱 갱신으로 실행 파일이 codex-cli/bin/ 아래로 이동 — 옛 경로·새 경로 순으로 첫 실재 파일 사용
# 2026-11-27: 실행 파일이 ChatGPT 앱 번들 안으로 옮겨져 옛 두 경로가 사라짐 — 앱 번들 경로를 맨 앞에 추가
_CDX_CANDS = ["/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
              os.path.expanduser("~/.codex/plugins/.plugin-appserver/codex"),
              os.path.expanduser("~/.codex/plugins/.plugin-appserver/codex-cli/bin/codex")]
CDX_BIN    = os.environ.get("CODEX_BIN") or next((c for c in _CDX_CANDS if os.path.exists(c)), _CDX_CANDS[0])
_CDX_CANON = os.path.expanduser("~/.claude/config/cdx_model.txt")  # 단일소스(cdx_review.py와 공유)
CDX_MODEL  = os.environ.get("CDX_MODEL") or (open(_CDX_CANON).read().strip() if os.path.exists(_CDX_CANON) else "")
_AGY_CANON = os.path.expanduser("~/.claude/config/agy_model.txt")  # 단일소스
AGY_MODEL  = os.environ.get("AGY_MODEL") or (open(_AGY_CANON).read().strip() if os.path.exists(_AGY_CANON) else "gemini-4-argon-medium")
def extract_json(text: str):
    """모델 출력에서 첫 균형 JSON( [..] 또는 {..} ) 블록을 뽑아 파싱. 실패 시 None."""
    if not text:
        return None
    # 코드펜스 제거
    text = re.sub(r"```(?:json)?", "", text)
    # 첫 [ 또는 { 부터 균형 스캔
    for open_ch, close_ch in (("[", "]"), ("{", "}")):
        start = text.find(open_ch)
        if start < 0:
            continue
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc:            esc = False
                elif c == "\\":    esc = True
                elif c == '"':     in_str = False
                continue
            if c == '"':           in_str = True
            elif c == open_ch:     depth += 1
            elif c == close_ch:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except json.JSONDecodeError:
                        break
    # 균형 스캔 실패 = 대개 출력 상한으로 끝이 잘린 경우.
    # 마지막으로 '온전히 닫힌 원소'까지만 살리고 나머지 괄호를 닫아 부분 복구한다.
    # 잘린 원소는 버린다 — 반쪽 판정을 채워 넣는 것보다 건수가 주는 편이 안전하다.
    return _repair_truncated_json(text)


def _repair_truncated_json(text: str):
    """출력이 중간에 끊긴 JSON을 '마지막 완결 원소'까지 잘라 복구. 실패 시 None."""
    for open_ch, close_ch in (("[", "]"), ("{", "}")):
        start = text.find(open_ch)
        if start < 0:
            continue
        stack, in_str, esc = [], False, False
        cuts = []  # (마지막 완결 위치, 그 시점의 미닫힘 스택)
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc:          esc = False
                elif c == "\\":  esc = True
                elif c == '"':   in_str = False
                continue
            if c == '"':
                in_str = True
            elif c in "[{":
                stack.append(c)
            elif c in "]}":
                if not stack:
                    break
                stack.pop()
                if stack:
                    cuts.append((i, list(stack)))
        for cut_i, st in reversed(cuts):
            closers = "".join("]" if o == "[" else "}" for o in reversed(st))
            try:
                obj = json.loads(text[start:cut_i + 1] + closers)
                sys.stderr.write(
                    f"[aha_engines] ⚠️ 잘린 JSON 부분복구 — {cut_i - start + 1}자까지만 유효, "
                    f"이후 미완결분 폐기\n")
                return obj
            except json.JSONDecodeError:
                continue
    return None


def call_cdx(system: str, user: str, timeout: int = None) -> str:
    """Codex CLI(OpenAI GPT) — 무인 기본 공격엔진(2026-09-02 groq 승계).

    ~/.codex/auth.json 파일 기반 OAuth라 헤드리스에서 동작(agy의 키링 hang 문제 없음).
    cdx_review.py와 동일한 격리 규약: read-only 샌드박스 + 빈 스크래치 작업루트.
    적대감사는 하네스 전문을 입력으로 태우므로, 에이전트가 실제 파일을 건드리지 못하게 막는 게 필수다(G11).
    """
    if not os.path.exists(CDX_BIN):
        raise RuntimeError(f"codex binary not found at {CDX_BIN} (set CODEX_BIN)")
    to = timeout if timeout is not None else int(os.environ.get("CDX_TIMEOUT", "600"))
    prompt = f"{system}\n\n[DATA]\n{user}"
    import tempfile
    with tempfile.TemporaryDirectory(prefix="aha_cdx_") as scratch:
        out_file = os.path.join(scratch, "_last.txt")
        cmd = [CDX_BIN, "exec", "-s", "read-only", "--skip-git-repo-check",
               "-C", scratch, "-o", out_file]
        if CDX_MODEL:
            cmd += ["-m", CDX_MODEL]
        cmd += [prompt]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=to, stdin=subprocess.DEVNULL)
        last = ""
        if os.path.exists(out_file):
            with open(out_file, encoding="utf-8") as f:
                last = f.read().strip()
        if proc.returncode != 0 and not last:
            raise RuntimeError(f"codex exit {proc.returncode}: "
                               f"{(proc.stderr or proc.stdout or 'no output').strip()[:300]}")
        if not last:
            last = (proc.stdout or "").strip()
        if not last:
            raise RuntimeError(f"codex returned empty (stderr: {(proc.stderr or '')[:200]})")
        return last


def _qwen_num_ctx(prompt: str) -> int:
    """프롬프트 길이에 맞춘 num_ctx. 글자 1개 = 토큰 1개로 넉넉히 잡고(실측 한글 섞인 하네스 ≈1.57자/토큰)
    출력 여유 2048을 더해 4096 단위로 올림. 최소 8192, 상한 AHA_QWEN_MAX_CTX(기본 32768).
    2026-11-15: 고정 8192일 때 판정 프롬프트(≈9,374 토큰)가 넘쳐 ollama가 앞쪽 스키마 지시를 잘라냈고,
    qwen이 스키마를 못 봐 gate_target·repro·patch_one_line·dedup_key 칸이 비었다(실측 prompt_eval_count 4098)."""
    need = len(prompt) + 2048
    ctx = max(8192, -(-need // 4096) * 4096)
    return min(ctx, int(os.environ.get("AHA_QWEN_MAX_CTX", "32768")))


def call_qwen(system: str, user: str, timeout: int = 600, schema: dict = None) -> str:
    """로컬 qwen3(ollama) — 2026-09-06 gemini(API키·generativelanguage) 은퇴 후 무인 기본 판정 엔진.
    Qwen 계보라 cdx(OpenAI) 공격·gemma4(Google Gemma) 방어와 3계열 탈상관 유지. 헤드리스 안전(키링 없음).
    qwen_review.py와 같은 로컬 API 규약: think=false(사고블록 억제). num_ctx는 프롬프트 길이로 자동(_qwen_num_ctx).
    schema(dict)를 주면 ollama format에 JSON 스키마로 넣어 출력 꼴을 강제한다(없으면 "json").
    llm_lock은 호출측(ollama 단일창구)."""
    import urllib.request, urllib.error
    model = os.environ.get("AHA_QWEN_MODEL", os.environ.get("QWEN_REVIEW_MODEL", "qwen3:8b"))
    url = os.environ.get("OLLAMA_HOST_URL", "http://localhost:11434") + "/api/generate"
    prompt = f"{system}\n\n[DATA]\n{user}\n\nRespond with JSON only. No prose, no markdown fence."
    num_ctx = _qwen_num_ctx(prompt)
    body = json.dumps({"model": model, "prompt": prompt, "stream": False, "think": False,
                       "format": schema if schema else "json",
                       "options": {"num_ctx": num_ctx, "temperature": 0}}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read())
    except urllib.error.URLError:
        subprocess.run(["ollama", "list"], capture_output=True, timeout=60)  # 데몬 깨우기 1회
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read())
    text = resp.get("response", "")
    pec = resp.get("prompt_eval_count")
    sys.stderr.write(f"[aha_engines] qwen num_ctx={num_ctx} prompt_chars={len(prompt)} prompt_eval_count={pec}\n")
    if isinstance(pec, int) and len(prompt) > num_ctx:
        # 글자 수가 num_ctx를 넘을 때(상한에 걸린 경우)만 잘림 가능 — 조용히 넘기지 않는다
        sys.stderr.write(f"[aha_engines] ⚠️ 프롬프트가 num_ctx 상한({num_ctx})을 넘었을 수 있음 — 앞부분 잘림 의심\n")
    text = (text or "").strip()
    if not text:
        raise RuntimeError(f"qwen({model}) empty response")
    return text


def call_agy(system: str, user: str, timeout: int = 120) -> str:
    """agy(Gemini) — 2026-09-21부터 gem_routine 실행기 경유(gem-verify 에이전트·timeout/권한거부 에러 승격·참여 기록).
    역할은 호출 스크립트로 정한다: aha_judge.py → audit-judge, 그 외 → audit-attack. 모델은 gemini_routine_roles.json 단일소스.
    무인 실행은 GUI 로그인 세션 필요(키링 OAuth) — 데스크톱 앱 예약 루틴은 이 조건을 충족한다. timeout 인자는 호환용(역할 print_timeout이 우선)."""
    if not os.path.exists(AGY_BIN):
        raise RuntimeError(f"agy not found at {AGY_BIN}")
    sys.path.insert(0, os.path.expanduser("~/.claude/tools/gemini-routine"))
    import gem_routine
    role = "audit-judge" if "judge" in os.path.basename(sys.argv[0]) else "audit-attack"
    return gem_routine.run_role(role, f"{system}\n\n[DATA]\n{user}")


def call_engine(engine: str, system: str, user: str, schema: dict = None) -> str:
    """schema는 qwen(ollama format)에서만 쓴다. cdx·agy는 프롬프트 지시로만 꼴을 맞춘다."""
    if engine == "cdx":    return call_cdx(system, user)
    if engine == "qwen":   return call_qwen(system, user, schema=schema)
    if engine == "agy":    return call_agy(system, user)
    raise ValueError(f"unknown engine: {engine}")
