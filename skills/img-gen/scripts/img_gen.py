#!/usr/bin/env python3
"""CLI 이미지 생성 — cdx(Codex/gpt-image-2) 또는 agy(Antigravity/generate_image) 백엔드 + 자기검수 루프(QA).

- cdx: 빌트인 image_gen 툴($imagegen 스킬). ChatGPT 계정 크레딧, 별도 API키 불요.
       image_generation feature flag = stable·true (0.144.0-alpha.4 실측 2026-07-17).
- agy: 에이전트 네이티브 generate_image 툴(모델 선택 아님 — `agy models`엔 이미지 모델 없음).
       headless(-p)는 permission auto-deny → ~/.gemini/config/config.json
       userSettings.globalPermissionGrants.allow 에 ai-images 스코프 룰 필요.

출력: ~/ai-images/ 고정(IMG_OUT_DIR로 오버라이드). 두 백엔드 다 이 디렉토리만 쓰게 스코프.
검증: 실행 후 산출 파일 실존 확인까지 이 스크립트가 한다 — 에이전트 "저장했다" 자기보고 불신(G12).

QA 모드(cdx 기본, 2026-09-16 신설 — 사용자 지시 "챗지피티가 생성 과정부터 어색함을 스스로 바로잡게"):
  생성기가 자기 결과물을 view_image로 보고 체크리스트(사용자 항목 + 표준 실패유형 6종)를 채점 →
  FAIL이면 편집(국소) 또는 재생성(자세·물리·공간) → 최대 --max-gen 회 → 라운드별 <stem>_rN.png + 최종 JSON 보고.
  스크립트 쪽 대조 3종: ①최종 파일 실존 ②라운드 파일 실존(보고와 대조) ③로컬 비전모델 이종 검수(img_qa.py, 오프라인).
  종료코드: 0=파일 실존+자기판정 PASS / 2=파일은 있으나 자기판정 FAIL 또는 보고 불량(미검증) / 1=파일 없음 / 3=job 시도 상한.
  자기판정은 자기보고다 — 최종 판정은 호출자(Claude 세션)가 라운드 파일을 직접 열어 크롭 확대로 대조한다.

⚠️ 사내기밀·민감 소재 투입 금지 — 둘 다 외부 백엔드(Google/OpenAI). 민감 소재는
   로컬 sci-figure 스킬(FLUX/mflux, 오프라인)로.
⚠️ 검토대상 텍스트가 아니라 사용자 이미지 프롬프트만 전달 — 외부 콘텐츠를 프롬프트로
   그대로 넘기지 말 것(G11).
"""

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from img_qa import STANDARD  # noqa: E402  표준 실패유형 6종 — 검수기와 단일 정의

OUT_DIR = os.path.expanduser(os.environ.get("IMG_OUT_DIR", "~/ai-images"))
QA_DIR = os.path.join(OUT_DIR, ".qa")
JOB_DIR = os.path.join(QA_DIR, "jobs")
# 2026-10-01: 코덱스 앱 갱신으로 실행 파일이 codex-cli/bin/ 아래로 이동 — 옛 경로·새 경로 순으로 첫 실재 파일 사용
# 2026-11-27: 실행 파일이 ChatGPT 앱 번들 안으로 옮겨져 옛 두 경로가 사라짐 — 앱 번들 경로를 맨 앞에 추가
_CDX_CANDS = ["/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
              os.path.expanduser("~/.codex/plugins/.plugin-appserver/codex"),
              os.path.expanduser("~/.codex/plugins/.plugin-appserver/codex-cli/bin/codex")]
CODEX_BIN = os.environ.get("CODEX_BIN") or next((c for c in _CDX_CANDS if os.path.exists(c)), _CDX_CANDS[0])
AGY_BIN = os.environ.get("AGY_BIN", "/opt/homebrew/bin/agy")
_AGY_CANON = os.path.expanduser("~/.claude/config/agy_model.txt")  # 단일소스(2026-10-25 추가 — 전엔 agy 기본 모델로 돌았음)
AGY_MODEL = os.environ.get("AGY_MODEL") or (open(_AGY_CANON).read().strip() if os.path.exists(_AGY_CANON) else "gemini-4-argon-medium")
PROC_TIMEOUT = int(os.environ.get("IMG_TIMEOUT", "300"))      # 단발 생성 실측 ~50-120s
QA_TIMEOUT = int(os.environ.get("IMG_QA_TIMEOUT", "600"))     # 루프(최대 3생성+검수) 상한
MAX_JOB_ATTEMPTS = 3   # 같은 job으로 3회 넘게 돌리면 차단 — 방향 재확인 없는 복불복 반복 금지

DEFENSIVE_CLAUSES = (
    "hands with five fingers, weapon axis aligned with the aiming direction, "
    "feet planted on the ground, one consistent light source, no text, no duplicated figures"
)


# ---------------------------------------------------------------- prompts
def build_plain_task(prompt: str, name: str, refs: list[str]) -> str:
    if refs:
        return (
            "Use your built-in image generation skill ($imagegen) to EDIT the attached "
            "reference image.\n"
            f"Edit instruction: {prompt}\n"
            "Change ONLY what the instruction asks — keep composition, style, colors and "
            "all other characters identical to the reference.\n"
            f"Save the result as {name} in the current working directory. "
            "Do not write code or do anything else."
        )
    return (
        "Use your built-in image generation skill ($imagegen) to create an image.\n"
        f"Image description: {prompt}\n"
        f"Save it as {name} in the current working directory. "
        "Do not write code or do anything else."
    )


def build_qa_task(prompt: str, name: str, refs: list[str], checks: list[str], max_gen: int) -> str:
    stem = name[:-4]
    user_items = "\n".join(f"- id={i + 1}: {c}" for i, c in enumerate(checks)) or (
        "- (none given: derive 3-5 verifiable items from the description yourself, ids 1..n)")
    std_items = "\n".join(f"- id={k}: {t}" for k, t in STANDARD)
    if refs:
        first = (f"EDIT the attached reference image as instructed: {prompt}\n"
                 "Change only what the instruction asks; keep composition, style and all other elements identical.")
    else:
        first = f"GENERATE an image: {prompt}"
    return f"""You are producing an image with a mandatory self-QA loop. Use ONLY your built-in image generation skill ($imagegen / image_gen), the built-in view_image tool, and file copies into the current working directory. Do not write code or do anything else.

TASK: {first}
Add these defensive clauses to the generation prompt: "{DEFENSIVE_CLAUSES}".

CHECKLIST — grade every item by LOOKING at the produced image (zoom-check hands, weapon axes and contact points before passing them):
{user_items}
Standard items (always graded):
{std_items}

LOOP (hard cap: {max_gen} image generation calls in total, edits included):
1. Produce round 1. Copy the result into the current working directory as {stem}_r1.png.
2. Open it with view_image and grade EVERY checklist item PASS or FAIL, noting the location (left/right/top/bottom/center) and the reason for each FAIL. Never pass an item you did not actually verify.
3. If any item is FAIL and generation calls remain: for local defects (extra fingers, duplicated object, stray text) make ONE edit of the previous round with "change only <defect>; keep everything else identical"; for pose, composition, physics or space defects regenerate with a corrected description (edits cannot fix poses). Save as {stem}_r2.png, then {stem}_r3.png, and grade again.
4. Stop when all items PASS or the cap is reached. Copy the best round to {name} in the current working directory.

FINAL MESSAGE: output ONLY this JSON object (no prose, no code fences), with one entry per round actually produced:
{{"rounds":[{{"round":1,"file":"{stem}_r1.png","action":"generate","checks":[{{"id":"1","verdict":"PASS","note":"..."}}]}}],"final":"{name}","final_round":1,"verdict":"PASS","residual":[]}}
Set "verdict" to "FAIL" if the final image still has any FAIL item and list those items in "residual"."""


# ---------------------------------------------------------------- backends
def run_cdx(task: str, refs: list[str], out_file: str | None, timeout: int,
            reasoning: str | None = None) -> subprocess.CompletedProcess:
    cmd = [CODEX_BIN, "exec", "-s", "workspace-write", "--skip-git-repo-check"]
    if reasoning:
        cmd += ["-c", f'model_reasoning_effort="{reasoning}"']
    if out_file:
        cmd += ["-o", out_file]
    # -i는 multi-value 플래그 — 바로 뒤에 positional을 두면 이미지 경로로 삼킨다.
    # 반드시 다른 플래그(-C)가 -i 뒤에 오도록 배치해 값 수집을 끊는다.
    for r in refs or []:
        cmd += ["-i", os.path.expanduser(r)]
    cmd += ["-C", OUT_DIR, task]
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


AGY_BRAIN = os.path.expanduser("~/.gemini/antigravity-cli/brain")


def run_agy(prompt: str, name: str) -> subprocess.CompletedProcess:
    # headless는 미승인 툴 auto-deny → 승인된 generate_image 외 툴 사용을 프롬프트로 원천 차단.
    stem = os.path.splitext(name)[0]
    task = (
        "Use ONLY your generate_image tool. Do NOT run any terminal commands, "
        "do NOT list, read, copy or write any files.\n"
        f"Image description: {prompt}\n"
        f"Name the image {stem}. Stop right after generating it."
    )
    cmd = [AGY_BIN, "--sandbox", "--model", AGY_MODEL, "-p", task, "--print-timeout", f"{max(PROC_TIMEOUT - 20, 60)}s"]
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=PROC_TIMEOUT, stdin=subprocess.DEVNULL, cwd=OUT_DIR)


def harvest_agy(proc: subprocess.CompletedProcess, out_path: str, t0: float) -> str | None:
    """brain 디렉토리에서 이번 런 산출 이미지를 찾아 out 경로로 복사. 성공 시 최종 경로."""
    cand = None
    for p in re.findall(r"/Users/[^\s`'\"]+\.(?:png|jpe?g|webp)", proc.stdout or ""):
        if os.path.exists(p) and os.path.getmtime(p) >= t0 - 2:
            cand = p
            break
    if not cand:
        imgs = [f for f in glob.glob(os.path.join(AGY_BRAIN, "*", "*.*"))
                if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                and os.path.getmtime(f) >= t0 - 2]
        cand = max(imgs, key=os.path.getmtime) if imgs else None
    if not cand:
        return None
    final = os.path.splitext(out_path)[0] + os.path.splitext(cand)[1].lower()
    shutil.copy2(cand, final)
    return final


# ---------------------------------------------------------------- QA helpers
def parse_qa_report(text: str):
    """최종 메시지에서 JSON 보고 추출(코드펜스·잡말 관용). 반환 (dict|None, 사유)."""
    if not text or not text.strip():
        return None, "empty"
    s = text.strip()
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j < i:
        return None, "no-json"
    try:
        d = json.loads(s[i:j + 1])
    except json.JSONDecodeError as e:
        return None, f"bad-json: {str(e)[:80]}"
    if not isinstance(d, dict) or not isinstance(d.get("rounds"), list) or "verdict" not in d:
        return None, "schema"
    return d, None


def collect_rounds(stem: str, t0: float) -> list[str]:
    files = sorted(glob.glob(os.path.join(OUT_DIR, f"{stem}_r*.png")))
    return [f for f in files if os.path.getmtime(f) >= t0 - 2]


def hetero_check(final_path: str, checks: list[str]) -> dict:
    """로컬 비전모델(img_qa.py) 이종 대조. 실패해도 생성은 막지 않는다(advisory)."""
    qa_json = os.path.join(QA_DIR, os.path.basename(final_path) + ".local.json")
    cmd = [sys.executable, os.path.join(SCRIPT_DIR, "img_qa.py"), final_path, "--json", qa_json]
    for c in checks:
        cmd += ["--check", c]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"status": "skipped", "reason": "img_qa timeout 600s"}
    if proc.returncode != 0 or not os.path.exists(qa_json):
        return {"status": "skipped", "reason": (proc.stdout + proc.stderr).strip()[-300:]}
    with open(qa_json, encoding="utf-8") as f:
        d = json.load(f)
    d["status"] = "ok"
    d["json"] = qa_json
    return d


def job_attempts(job: str) -> int:
    p = os.path.join(JOB_DIR, f"{job}.jsonl")
    if not os.path.exists(p):
        return 0
    with open(p, encoding="utf-8") as f:
        return sum(1 for line in f if line.strip())


def job_append(job: str, rec: dict) -> None:
    os.makedirs(JOB_DIR, exist_ok=True)
    with open(os.path.join(JOB_DIR, f"{job}.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="CLI image generation via cdx or agy, with self-QA loop")
    ap.add_argument("--via", choices=["cdx", "agy"], default="cdx",
                    help="backend (default: cdx — E2E 실증 경로)")
    ap.add_argument("--name", default=None, help="output filename (.png)")
    ap.add_argument("--ref", action="append", default=[],
                    help="reference image for edit mode (repeatable, cdx only)")
    qa = ap.add_mutually_exclusive_group()
    qa.add_argument("--qa", dest="qa", action="store_true", default=True,
                    help="self-QA loop + local hetero check (default)")
    qa.add_argument("--no-qa", dest="qa", action="store_false", help="legacy single shot, no QA")
    ap.add_argument("--check", action="append", default=[],
                    help="verifiable checklist statement derived from the request (repeatable)")
    ap.add_argument("--max-gen", type=int, default=3, help="cap on generation calls inside the loop (1-3)")
    ap.add_argument("--no-hetero", action="store_true", help="skip the local vision-model check")
    ap.add_argument("--job", default=None, help="job id: attempts are ledgered, >3 blocked unless --force")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--reasoning", default="medium", help="cdx model_reasoning_effort for QA runs")
    ap.add_argument("prompt", help="image description")
    a = ap.parse_args()

    if a.ref and a.via != "cdx":
        ap.error("--ref는 cdx 백엔드 전용 (agy headless는 이미지 첨부 경로 미배선)")
    for r in a.ref:
        if not os.path.exists(os.path.expanduser(r)):
            ap.error(f"--ref not found: {r}")
    a.max_gen = max(1, min(3, a.max_gen))

    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(QA_DIR, exist_ok=True)
    name = a.name or f"img_{time.strftime('%Y%m%d_%H%M%S')}.png"
    if not name.lower().endswith(".png"):
        name += ".png"
    if os.sep in name:
        ap.error("--name must be a bare filename (output dir is fixed to IMG_OUT_DIR)")
    stem = name[:-4]
    out_path = os.path.join(OUT_DIR, name)

    if a.job and not a.force and job_attempts(a.job) >= MAX_JOB_ATTEMPTS:
        print(f"BLOCKED: job '{a.job}' already has {job_attempts(a.job)} attempts (max {MAX_JOB_ATTEMPTS}). "
              "방향을 사용자와 재확인한 뒤 --force 로만 계속.")
        return 3

    binary = CODEX_BIN if a.via == "cdx" else AGY_BIN
    if not os.path.exists(binary):
        print(f"ERROR: {a.via} binary not found at {binary}")
        return 1

    qa_mode = a.qa and a.via == "cdx"
    print(f"[img-gen] via={a.via} qa={'loop' if qa_mode else ('hetero-only' if a.qa else 'off')} "
          f"max_gen={a.max_gen if qa_mode else 1} → {out_path}\n")
    t0 = time.time()
    last_msg_file = os.path.join(QA_DIR, f"{stem}.last.txt") if qa_mode else None
    try:
        if a.via == "cdx":
            task = (build_qa_task(a.prompt, name, a.ref, a.check, a.max_gen) if qa_mode
                    else build_plain_task(a.prompt, name, a.ref))
            proc = run_cdx(task, a.ref, last_msg_file, QA_TIMEOUT if qa_mode else PROC_TIMEOUT,
                           reasoning=a.reasoning if qa_mode else None)
        else:
            proc = run_agy(a.prompt, name)
    except subprocess.TimeoutExpired:
        print(f"ERROR: {a.via} timed out after {QA_TIMEOUT if qa_mode else PROC_TIMEOUT}s")
        return 1

    if a.via == "agy":
        harvested = harvest_agy(proc, out_path, t0)
        if harvested:
            out_path = harvested

    # 산출물 실존 검증 — 에이전트 자기보고 대신 파일로 판정(G12)
    exists = os.path.exists(out_path) and os.path.getsize(out_path) > 0
    if not exists:
        newer = [f for f in os.listdir(OUT_DIR)
                 if not f.startswith(".") and os.path.getmtime(os.path.join(OUT_DIR, f)) >= t0]
        err = (proc.stderr or proc.stdout or "no output").strip()
        print(f"ERROR: expected file not created (exit {proc.returncode})")
        if newer:
            print(f"  런 중 생성된 다른 파일: {newer}")
        print(f"  {err[:500]}")
        if a.via == "agy" and "permission" in err.lower():
            print("  → agy headless 권한: ~/.gemini/config/config.json userSettings.globalPermissionGrants.allow 확인.")
        if a.job:
            job_append(a.job, {"ts": time.strftime("%F %T"), "name": name, "result": "no-file"})
        return 1

    size_kb = os.path.getsize(out_path) / 1024
    if not a.qa:
        print(f"OK: {out_path} ({size_kb:.0f} KB, {time.time() - t0:.0f}s)")
        return 0

    # ---------------- QA 대조
    report = {"name": name, "final": out_path, "via": a.via, "prompt": a.prompt, "checks": a.check,
              "max_gen": a.max_gen if qa_mode else 1, "started": time.strftime("%F %T", time.localtime(t0)),
              "elapsed_s": None, "rounds_files": [], "codex_report": None, "self_verdict": "n/a",
              "self_reason": None, "hetero": None, "cap_violated": False}
    rc = 0
    if qa_mode:
        rounds = collect_rounds(stem, t0)
        report["rounds_files"] = rounds
        last = ""
        if last_msg_file and os.path.exists(last_msg_file):
            with open(last_msg_file, encoding="utf-8") as f:
                last = f.read()
        if not last:
            last = proc.stdout or ""
        rep, why = parse_qa_report(last)
        report["last_message_head"] = last[:2000]
        if rep is None:
            report["self_verdict"] = "UNVERIFIED"
            report["self_reason"] = f"report {why}"
            rc = 2
        else:
            report["codex_report"] = rep
            claimed = [r.get("file") for r in rep.get("rounds", []) if isinstance(r, dict)]
            missing = [c for c in claimed if c and not os.path.exists(os.path.join(OUT_DIR, c))]
            if missing:
                report["self_verdict"] = "UNVERIFIED"
                report["self_reason"] = f"claimed round files missing: {missing}"
                rc = 2
            else:
                v = str(rep.get("verdict", "")).upper()
                report["self_verdict"] = "PASS" if v == "PASS" else "FAIL"
                if report["self_verdict"] == "FAIL":
                    report["self_reason"] = f"residual={rep.get('residual')}"
                    rc = 2
            if len(rounds) > a.max_gen:
                report["cap_violated"] = True
    if not a.no_hetero:
        report["hetero"] = hetero_check(out_path, a.check)
    report["elapsed_s"] = round(time.time() - t0)
    report_path = os.path.join(QA_DIR, f"{stem}.qa.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    if a.job:
        job_append(a.job, {"ts": time.strftime("%F %T"), "name": name, "self": report["self_verdict"],
                           "rounds": len(report["rounds_files"]), "report": report_path})

    h = report["hetero"] or {}
    hetero_s = ("skipped" if not h or h.get("status") != "ok"
                else (f"FAIL{h.get('fails')}" if h.get("verdict") == "FAIL" else "PASS"))
    print(f"QA: self={report['self_verdict']}" + (f"({report['self_reason']})" if report["self_reason"] else "")
          + f" rounds={len(report['rounds_files'])}" + (" CAP_VIOLATED" if report["cap_violated"] else "")
          + f" hetero={hetero_s} report={report_path}")
    if report["rounds_files"]:
        print("ROUNDS: " + " ".join(report["rounds_files"]))
    if h.get("status") == "ok" and (h.get("fails") or h.get("extra_defects")):
        print(f"HETERO-FLAGS: fails={h.get('fails')} extra={h.get('extra_defects')}  ← 크롭 확대로 대조 후 판정")
    print(f"OK: {out_path} ({size_kb:.0f} KB, {report['elapsed_s']}s)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
