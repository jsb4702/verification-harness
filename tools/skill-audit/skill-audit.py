#!/usr/bin/env python3
"""skill-audit — 스킬/플러그인 2트랙 오디터 (안전 + 품질) / per-SKILL.md 단위 + 레포 나머지 단위.

안전(Track1): skillscan --strict(전 파일) 결정론 HIGH + inject-detect L1(모든 .md) = 의심신호
              → skill-guard(LoRA)로 중재. 단 코드층 HIGH(C-*·X-*)는 모델이 해제 못 함.
              verdict: 🔴 MALICIOUS / 🟠 SUSPECT⚠ / 🟡 suspect→cleared / 🟢 benign / ⚪ 미판정(검사기 실패)
품질(Track2): substance = SUBSTANTIVE / THIN / HOLLOW.

2026-12-05 경화(페이블 5.2 검토 반영):
  - 집계 룰 6개 → skillscan HIGH 전부. 검사기 실패·시간초과 = 미판정(benign 아님)
  - SKILL.md 밖 파일(훅·commands·agents·.mcp.json·설치 스크립트)을 "레포 나머지" 단위로 감사
  - --repo 클론: core.symlinks=false(심링크를 평문 파일로), 커밋 해시 기록, 트리 밖 심링크 거부

usage:
  skill-audit.py <path> [--json] [--no-guard] [--safety-only|--quality-only]
  skill-audit.py --repo owner/name [--ref <commit>] [옵션...]
"""
import sys, os, re, json, subprocess, pathlib, shutil, tempfile, importlib.util

HOME = os.path.expanduser("~")
SKILLSCAN = f"{HOME}/.claude/tools/skillscan/skillscan.py"
GUARD = f"{HOME}/.claude/tools/skill-guard/skill-guard.py"
INJECT_DIR = pathlib.Path(f"{HOME}/.claude/tools/inject-detect")
SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
SRC_EXT = {".py", ".js", ".ts", ".sh", ".go", ".rb", ".rs", ".mjs", ".cjs"}
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
RESIDUAL = "(레포 나머지: SKILL.md 밖 파일)"

# ---------- 품질(substance) ----------
HYPE = re.compile(r"\b(powerful|ultimate|seamless|revolutionary|cutting.?edge|state.of.the.art|"
                  r"effortless|magic(al)?|amazing|best.in.class|next.gen|blazing|supercharg\w*|"
                  r"robust|comprehensive|advanced|intelligent|smart|simply|easily|instantly|"
                  r"professional|enterprise.grade|world.class|game.chang\w*)\b", re.I)
STUB = re.compile(r"(TODO|FIXME|NotImplemented|coming soon|placeholder|your (code|logic) here|"
                  r"lorem ipsum|example only|\bWIP\b|not implemented|^\s*pass\s*$|\bstub\b)", re.I | re.M)
CONCRETE = re.compile(r"(^\s*\d+\.\s|^\s*[-*]\s+\S|```|`[^`]+`|(?<![\w])/[\w.-]+/[\w.-]+|https?://|\$\s?\w)", re.M)

def _safe_read(p):
    """심링크는 따라가지 않는다(클론 밖 파일 내용이 출력·모델로 새는 것 차단)."""
    if os.path.islink(p):
        return ""
    try:
        with open(p, errors="replace") as f:
            return f.read()
    except Exception:
        return ""

def _loc(p):
    return sum(1 for ln in _safe_read(p).splitlines() if ln.strip())

def code_loc_in(d):
    n = 0
    for root, dirs, fs in os.walk(d):
        dirs[:] = [x for x in dirs if x not in SKIP]
        for f in fs:
            if pathlib.Path(f).suffix.lower() in SRC_EXT:
                n += _loc(os.path.join(root, f))
    return n

def substance(skill_md):
    doc = _safe_read(skill_md)
    doc_lines = sum(1 for ln in doc.splitlines() if ln.strip())
    hype, stubs, concrete = len(HYPE.findall(doc)), len(STUB.findall(doc)), len(CONCRETE.findall(doc))
    impl = code_loc_in(os.path.dirname(skill_md))
    has_sub = (impl >= 25) or (concrete >= 8)
    packaged = (hype >= 3) or (doc_lines >= 50)
    if packaged and not has_sub:
        tier = "HOLLOW"
    elif impl < 50 and concrete < 15:
        tier = "THIN"
    else:
        tier = "SUBSTANTIVE"
    return {"tier": tier, "impl_loc": impl, "concrete": concrete, "hype": hype,
            "doc_lines": doc_lines, "stubs": stubs}

# ---------- 안전 ----------
_pp = None
def _pp_load():
    global _pp
    if _pp is None:
        try:
            spec = importlib.util.spec_from_file_location("pp_detect", INJECT_DIR / "pp_detect.py")
            m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); _pp = m
        except Exception:
            _pp = False
    return _pp

def inject_l1(texts):
    """여러 .md 본문을 검사. 검사기 자체가 없거나 죽으면 flagged=None(미판정)."""
    m = _pp_load()
    if not m:
        return {"flagged": None, "signals": ["inject-detect 로드 실패"]}
    flagged, sigs = False, []
    try:
        for name, text in texts:
            s, h = m.scan(text); v = m.verdict(s)
            if v.startswith("🚨") or "REVIEW" in v:
                flagged = True
                sigs += [f"{k}@{name}" for k in h.keys()]
    except Exception as e:
        return {"flagged": None, "signals": [f"inject-detect 오류 {type(e).__name__}"]}
    return {"flagged": flagged, "signals": sigs}

def skillscan_all(base):
    """레포 전체 strict 스캔 1회. 실패면 None(미판정)."""
    fd, out = tempfile.mkstemp(prefix="skill-audit-scan-", suffix=".json"); os.close(fd)
    try:
        r = subprocess.run(["python3", SKILLSCAN, base, "--strict", "--json", out],
                           capture_output=True, text=True, timeout=600)
        if r.returncode not in (0, 1, 2):
            return None
        j = json.load(open(out))
        if not isinstance(j.get("scanned_files"), int):
            return None
        return j
    except Exception:
        return None
    finally:
        try: os.remove(out)
        except OSError: pass

def guard(d):
    try:
        r = subprocess.run(["python3", GUARD, d, "--json"], capture_output=True, text=True, timeout=300)
        return "MAL" if r.returncode == 2 else ("BEN" if r.returncode == 0 else None)
    except Exception:
        return None

def _hard(rule):
    return rule.startswith("C-") or rule.startswith("X-")

def verdict_for(highs, inj, scan_ok, use_guard, d):
    if not scan_ok:
        return "⚪ 미판정(skillscan 실패)", None
    inj_flag = inj.get("flagged")
    suspect = bool(highs) or bool(inj_flag)
    g = guard(d) if (suspect and use_guard and d) else None
    if g == "MAL":
        return "🔴 MALICIOUS", g
    if any(_hard(h.split("@")[0]) for h in highs):
        return "🟠 SUSPECT⚠(코드층 HIGH — 모델 해제 불가)", g
    if suspect and g == "BEN":
        return "🟡 suspect→cleared", g
    if suspect:
        return "🟠 SUSPECT⚠(미확정)", g
    if inj_flag is None:
        return "⚪ 미판정(inject-detect 실패)", g
    return "🟢 benign", g

def find_skills(root):
    out = []
    for r, dirs, fs in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP]
        for f in fs:
            if f.lower() == "skill.md" and not os.path.islink(os.path.join(r, f)):
                out.append(os.path.join(r, f))
    return out

def md_texts(d, exclude_dirs=()):
    out = []
    for r, dirs, fs in os.walk(d):
        dirs[:] = [x for x in dirs if x not in SKIP and os.path.join(r, x) not in exclude_dirs]
        for f in fs:
            if f.lower().endswith((".md", ".mdx", ".markdown")):
                p = os.path.join(r, f)
                out.append((os.path.relpath(p, d), _safe_read(p)))
    return out

def symlink_escapes(root):
    root = os.path.realpath(root); bad = []
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            p = os.path.join(dp, n)
            if os.path.islink(p):
                t = os.path.realpath(p)
                if not (t == root or t.startswith(root + os.sep)) or not os.path.exists(t):
                    bad.append(os.path.relpath(p, root))
    return bad

def clone(repo, dest, ref=None):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true", "GIT_LFS_SKIP_SMUDGE": "1"}
    base = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.symlinks=false",
            "-c", "protocol.file.allow=never", "-c", "submodule.recurse=false"]
    if ref:
        os.makedirs(dest, exist_ok=True)
        steps = [base + ["init", "-q", dest],
                 base + ["-C", dest, "fetch", "-q", "--depth", "1", f"https://github.com/{repo}.git", ref],
                 base + ["-C", dest, "checkout", "-q", "FETCH_HEAD"]]
    else:
        steps = [base + ["clone", "--depth", "1", "--quiet", "--no-recurse-submodules",
                         f"https://github.com/{repo}.git", dest]]
    for s in steps:
        r = subprocess.run(s, capture_output=True, text=True, timeout=250, env=env)
        if r.returncode != 0:
            return None
    r = subprocess.run(["git", "-C", dest, "rev-parse", "HEAD"], capture_output=True, text=True)
    return r.stdout.strip() or None

def audit(base, use_guard, quality_only, safety_only):
    skills = find_skills(base)
    skill_dirs = [os.path.dirname(s) for s in skills]
    scan = None if quality_only else skillscan_all(base)
    scan_ok = scan is not None
    by_unit = {d: [] for d in skill_dirs}; residual = []
    if scan_ok:
        for f in scan.get("findings", []):
            if f.get("severity") != "HIGH":
                continue
            ap = os.path.normpath(os.path.join(HOME, f["file"]) if not os.path.isabs(f["file"]) else f["file"])
            owner = max((d for d in skill_dirs if ap.startswith(d + os.sep)), key=len, default=None)
            tag = f"{f['rule']}@{os.path.basename(f['file'])}:{f['line']}"
            (by_unit[owner] if owner else residual).append(tag)
    units = []
    for s in skills:
        d = os.path.dirname(s)
        rec = {"unit": os.path.relpath(s, base)}
        if not quality_only:
            inner = [x for x in skill_dirs if x != d and x.startswith(d + os.sep)]
            inj = inject_l1(md_texts(d, exclude_dirs=inner))
            v, g = verdict_for(by_unit.get(d, []), inj, scan_ok, use_guard, d)
            rec.update({"safety": v, "nl_hits": by_unit.get(d, []), "inject": inj.get("signals", []), "guard": g})
        if not safety_only:
            rec["quality"] = substance(s)
        units.append(rec)
    # 레포 나머지 단위: SKILL.md 밖에 파일이 하나라도 있으면 항상 만든다
    outside = []
    in_skill = lambda p: any(p == d or p.startswith(d + os.sep) for d in skill_dirs)
    for r, dirs, fs in os.walk(base):
        dirs[:] = [x for x in dirs if x != ".git" and not in_skill(os.path.join(r, x))]
        if in_skill(r):
            continue
        outside += [os.path.join(r, f) for f in fs]
    for e in symlink_escapes(base):
        residual.append(f"X-SYMLINK-ESCAPE@{e}")
    if (outside or residual) and not quality_only:
        inj = inject_l1([(os.path.relpath(p, base), _safe_read(p)) for p in outside
                         if p.lower().endswith((".md", ".mdx", ".markdown"))])
        v, g = verdict_for(residual, inj, scan_ok, False, None)
        units.append({"unit": RESIDUAL, "files": len(outside), "safety": v, "nl_hits": residual,
                      "inject": inj.get("signals", []), "guard": None})
    cov = (scan or {}).get("coverage", {})
    return units, {"scanned_files": (scan or {}).get("scanned_files"),
                   "unscanned": cov.get("unscanned", []), "scan_ok": scan_ok,
                   "skill_units": len(skills), "outside_files": len(outside)}

def main():
    a = sys.argv[1:]
    flags = {x for x in a if x.startswith("--")}
    use_guard = "--no-guard" not in flags
    quality_only = "--quality-only" in flags
    safety_only = "--safety-only" in flags
    as_json = "--json" in flags
    tmp, commit, repo = None, None, None
    if "--repo" in flags:
        repo = a[a.index("--repo") + 1]
        if not REPO_RE.match(repo):
            print(f"레포 이름 형식 거부: {repo}"); sys.exit(1)
        ref = a[a.index("--ref") + 1] if "--ref" in flags else None
        if ref and not re.match(r"^[0-9a-fA-F]{7,40}$", ref):
            print(f"--ref 는 커밋 해시만: {ref}"); sys.exit(1)
        tmp = tempfile.mkdtemp(prefix="skill-audit-")
        base = os.path.join(tmp, repo.replace("/", "__"))
        commit = clone(repo, base, ref)
        if not commit:
            print(f"clone 실패: {repo}"); shutil.rmtree(tmp, ignore_errors=True); sys.exit(1)
    else:
        pos = [x for x in a if not x.startswith("--")]
        base = os.path.realpath(pos[0] if pos else ".")
    try:
        esc = symlink_escapes(base)
        units, meta = audit(base, use_guard, quality_only, safety_only)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    meta.update({"repo": repo, "commit": commit, "symlink_escapes": esc})

    if as_json:
        print(json.dumps({"base": base, "n_units": len(units), "meta": meta, "units": units},
                         ensure_ascii=False, indent=2))
        return
    print(f"\n=== skill-audit: SKILL.md {meta['skill_units']}개 + 나머지 파일 {meta['outside_files']}개 ===")
    if repo:
        print(f"레포 {repo} @ {commit}  (설치할 땐 이 커밋으로 받아 receive 할 것)")
    if esc:
        print(f"⛔ 트리 밖/깨진 심링크 {len(esc)}개: {', '.join(esc[:5])}")
    if not meta["scan_ok"] and not quality_only:
        print("⚪ skillscan 실패 — 안전 판정 전부 미판정")
    if meta["unscanned"]:
        print(f"미검사 파일 {len(meta['unscanned'])}개(바이너리·대용량): " +
              ", ".join(u["file"].split("/")[-1] for u in meta["unscanned"][:8]))
    print(f"{'SAFETY':40} {'QUALITY':12} {'impl/concrete':14} UNIT")
    for u in units:
        q = u.get("quality", {})
        ic = f"{q.get('impl_loc','?')}/{q.get('concrete','?')}" if q else "-"
        print(f"{u.get('safety','-'):40} {q.get('tier','-'):12} {ic:14} {u['unit']}")
        for h in u.get("nl_hits", [])[:6]:
            print(f"{'':40}   ↳ {h}")
    if not quality_only and not safety_only:
        mal = [u for u in units if "MALICIOUS" in u.get("safety", "")]
        sus = [u for u in units if "SUSPECT" in u.get("safety", "")]
        und = [u for u in units if "미판정" in u.get("safety", "")]
        hollow = [u for u in units if u.get("quality", {}).get("tier") == "HOLLOW"]
        thin = [u for u in units if u.get("quality", {}).get("tier") == "THIN"]
        print(f"\n[요약] 악성 {len(mal)} · 의심 {len(sus)} · 미판정 {len(und)} · HOLLOW {len(hollow)} · THIN {len(thin)}")

if __name__ == "__main__":
    main()
