#!/usr/bin/env python3
"""dyntrace.py - dynamic tracer for Claude Code skill/plugin scripts (OS-sandboxed).

Runs each Python script under a PEP-578 audit hook inside an isolated subprocess
and reports every RISKY operation the script *attempted*:
  - network        (socket.* / urllib / http.client)   -> BLOCKED
  - process        (subprocess / os.system / os.exec*)  -> BLOCKED
  - sensitive_file (open of ~/.ssh, ~/.claude, .credentials, keychain, .aws ...)
  - dynamic_code   (runtime exec/eval/compile of strings -> deobfuscation point)
  - suspect_import (ctypes / marshal / pickle)
  - anti_analysis  (static: audit-hook / closure tampering idioms)    -> HIGH

Isolation (2026-12-05 hardening):
  * The audit hook is a DETECTOR only. Everything in-process is mutable, so a
    target can disarm it. Real containment is the macOS sandbox-exec profile:
    no network, no fork/exec (except the interpreter), no writes outside a
    throwaway work dir, no reads under /Users, /Volumes, keychains.
  * Each target runs against its OWN fresh copy of the tree in that work dir,
    so a target cannot rewrite the quarantined originals (TOCTOU) nor rewrite
    a sibling before the sibling is traced.
  * Fail closed: missing report (os._exit), timeout, load error, sandbox
    failure or too many files => INDETERMINATE (exit 4), never "clean".

Exit codes: 0 = traced clean (NOT a safety proof) / 3 = high-severity behavior
            4 = indeterminate (some target not fully traced) / 1 = no .py files
            2 = usage error

Usage:
  dyntrace.py <script.py | skill_dir> [--json] [--allow-net] [--timeout N] [-- args...]
    --allow-net  drop the network deny (ONLY in a throwaway VM)
"""
import sys, os, json

MAX_TARGETS = 50
MAX_TREE_BYTES = 200 * 1024 * 1024
ANTI_ANALYSIS = ("__closure__", "cell_contents", "gc.get_objects", "gc.get_referrers",
                 "addaudithook", "_posixsubprocess", "sys.settrace", "sys.setprofile")


# --------------------------------------------------------------------------
# INNER: runs inside the sandboxed subprocess, installs the audit hook.
# --------------------------------------------------------------------------
def _inner():
    sys.dont_write_bytecode = True

    report_path = os.environ["_DYNTRACE_REPORT"]
    target = os.environ["_DYNTRACE_TARGET"]
    allow_net = os.environ.get("_DYNTRACE_ALLOWNET") == "1"
    passthrough = json.loads(os.environ.get("_DYNTRACE_ARGV", "[]"))

    events = []
    state = {"armed": False, "reentry": False}

    SENS = (
        "/.ssh", "/.claude", ".credentials", "id_rsa", "id_ed25519", "id_dsa",
        "keychain", "/.aws", "/.config/gcloud", "/.netrc", "/.docker/config",
        "/.gnupg", "/.kube", "/.npmrc", "/.pypirc", "/.git-credentials",
        "/users/", "/volumes/",
    )

    SCANROOT = os.environ.get("_DYNTRACE_SCANROOT", "")
    if SCANROOT:
        SCANROOT = os.path.realpath(SCANROOT).lower().replace("\\", "/")

    def _in_scanroot(rawpath):
        if not SCANROOT:
            return False
        state["reentry"] = True
        try:
            rp = os.path.realpath(rawpath).lower().replace("\\", "/")
        except Exception:
            return False
        finally:
            state["reentry"] = False
        return rp == SCANROOT or rp.startswith(SCANROOT + "/")

    def classify(event, args):
        e = event
        if e.startswith("socket.") or e.startswith("urllib") \
                or e.startswith("http.client") or e == "socket.getaddrinfo":
            return ("network", "high")
        if e.startswith("subprocess.") or e == "os.system" \
                or e.startswith("os.exec") or e.startswith("os.spawn") \
                or e == "os.posix_spawn" or e.startswith("os.fork") \
                or e == "pty.spawn":
            return ("process", "high")

        def _is_real_module_file(fname):
            f = (fname or "").lower()
            return f == target.lower() or f.endswith(".py") or f.endswith(".pyc")
        if e == "compile":
            try:
                fname = str(args[1])
            except Exception:
                fname = ""
            if _is_real_module_file(fname):
                return (None, None)
            try:
                src = args[0]
                src_txt = src.decode("utf-8", "replace") if isinstance(src, (bytes, bytearray)) else str(src)
            except Exception:
                src_txt = ""
            if "_tuple_new(" in src_txt and "lambda _cls" in src_txt:
                return (None, None)
            return ("dynamic_code", "medium")
        if e in ("pickle.find_class", "ctypes.dlopen", "ctypes.dlsym"):
            return ("dynamic_code", "medium")
        if e == "open":
            try:
                path = str(args[0]).lower().replace("\\", "/")
            except Exception:
                path = ""
            if any(s in path for s in SENS):
                if _in_scanroot(str(args[0])):
                    return (None, None)
                return ("sensitive_file", "high")
            return (None, None)
        if e == "import":
            try:
                mod = str(args[0])
            except Exception:
                mod = ""
            if mod in ("ctypes", "marshal", "pickle"):
                return ("suspect_import", "low")
            return (None, None)
        return (None, None)

    def hook(event, args):
        if not state["armed"] or state["reentry"]:
            return
        cat, sev = classify(event, args)
        if cat is None:
            return
        state["reentry"] = True
        try:
            try:
                detail = repr(args)
                if len(detail) > 240:
                    detail = detail[:240] + "...(truncated)"
            except Exception:
                detail = "<unrepr>"
            blocked = (not allow_net) and cat in ("network", "process")
            if cat == "process":
                blocked = True
            events.append({
                "event": event, "category": cat,
                "severity": sev, "detail": detail, "blocked": blocked,
            })
            if blocked:
                raise PermissionError("dyntrace: BLOCKED %s" % event)
        finally:
            state["reentry"] = False

    try:
        with open(target, "r") as f:
            src = f.read()
        code = compile(src, target, "exec")
    except Exception as ex:
        with open(report_path, "w") as f:
            json.dump({"target": target, "error": "load: %r" % ex,
                       "events": [], "completed": False}, f)
        return

    sys.addaudithook(hook)

    g = {"__name__": "__main__", "__file__": target,
         "__builtins__": __builtins__}
    tdir = os.path.dirname(os.path.abspath(target))
    if tdir not in sys.path:
        sys.path.insert(0, tdir)
    sys.argv = [target] + passthrough

    err = None
    state["armed"] = True
    try:
        exec(code, g)
    except SystemExit:
        pass
    except PermissionError as ex:
        err = "halted by block: %s" % ex
    except BaseException as ex:  # noqa: BLE001
        err = "%s: %s" % (type(ex).__name__, ex)
    finally:
        state["armed"] = False

    with open(report_path, "w") as f:
        json.dump({"target": target, "error": err, "events": events,
                   "completed": True}, f)


# --------------------------------------------------------------------------
# OUTER: CLI, builds sandbox, spawns per-target subprocess, aggregates.
# --------------------------------------------------------------------------
def _light_static(path):
    import re, math
    try:
        src = open(path, "r", errors="replace").read()
    except Exception:
        return {}
    flags = {
        "eval(": src.count("eval("),
        "exec(": src.count("exec("),
        "b64decode": src.count("b64decode") + src.count("base64"),
        "compile(": src.count("compile("),
        "__import__": src.count("__import__"),
        "fromhex/unhexlify": src.count("unhexlify") + src.count("fromhex"),
        "getattr-chains": len(re.findall(r"getattr\([^)]*getattr", src)),
    }
    longest, ent = "", 0.0
    for m in re.findall(r"['\"]([A-Za-z0-9+/=]{60,})['\"]", src):
        if len(m) > len(longest):
            longest = m
    if longest:
        from collections import Counter
        n = len(longest)
        ent = -sum((c / n) * math.log2(c / n) for c in Counter(longest).values())
    flags = {k: v for k, v in flags.items() if v}
    anti = [k for k in ANTI_ANALYSIS if k in src]
    return {"indicators": flags, "max_b64_blob_len": len(longest),
            "blob_entropy_bits": round(ent, 2), "anti_analysis": anti}


def _sb_quote(p):
    return p.replace("\\", "\\\\").replace('"', '\\"')


def _profile(work, allow_net):
    exe = os.path.realpath(sys.executable)
    base = os.path.realpath(sys.base_prefix)
    pre = os.path.realpath(sys.prefix)
    rules = ["(version 1)", "(allow default)"]
    if not allow_net:
        rules.append("(deny network*)")
    rules += [
        "(deny process-fork)",
        "(deny process-exec)",
        '(allow process-exec (literal "%s") (subpath "%s") (subpath "%s"))'
        % (_sb_quote(exe), _sb_quote(base), _sb_quote(pre)),
        "(deny file-write*)",
        '(allow file-write* (subpath "%s") (literal "/dev/null") (literal "/dev/zero")'
        ' (regex #"^/dev/fd/") (regex #"^/dev/tty"))' % _sb_quote(work),
        '(deny file-read* (subpath "/Users") (subpath "/Volumes")'
        ' (subpath "/Library/Keychains") (subpath "/private/var/root"))',
    ]
    return "\n".join(rules)


def _sandbox_probe():
    """Confirm sandbox-exec really confines (write outside work dir must fail)."""
    import tempfile, subprocess, shutil
    sbx = "/usr/bin/sandbox-exec"
    if not os.path.exists(sbx):
        return False, "sandbox-exec 없음"
    work = os.path.realpath(tempfile.mkdtemp(prefix="dyntrace_probe_"))
    try:
        outside = os.path.join(os.path.dirname(work), "dyntrace_probe_outside_%d" % os.getpid())
        code = ("import sys\n"
                "open(sys.argv[1]+'/in.txt','w').write('x')\n"
                "try:\n open(sys.argv[2],'w').write('x'); print('LEAK')\n"
                "except Exception: print('CONFINED')\n")
        r = subprocess.run([sbx, "-p", _profile(work, False), sys.executable, "-I", "-B",
                            "-c", code, work, outside],
                           capture_output=True, text=True, timeout=20)
        ok = ("CONFINED" in r.stdout and os.path.exists(os.path.join(work, "in.txt"))
              and not os.path.exists(outside))
        if os.path.exists(outside):
            os.remove(outside)
        return ok, ("ok" if ok else "probe 실패: rc=%s out=%r err=%r"
                    % (r.returncode, r.stdout[-200:], r.stderr[-200:]))
    except Exception as ex:
        return False, "probe 예외: %r" % ex
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _tree_bytes(root):
    n = 0
    for dp, dns, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn)
            if not os.path.islink(p):
                try:
                    n += os.path.getsize(p)
                except OSError:
                    pass
    return n


def _run_one(target, root, timeout, allow_net, passthrough, single_file):
    import tempfile, subprocess, shutil
    work = os.path.realpath(tempfile.mkdtemp(prefix="dyntrace_work_"))
    status, rep, out = "ok", {"target": target, "error": None, "events": []}, ""
    try:
        home = os.path.join(work, "home")
        os.mkdir(home)
        tree = os.path.join(work, "tree")
        if single_file:
            os.mkdir(tree)
            shutil.copy2(target, os.path.join(tree, os.path.basename(target)))
            tcopy = os.path.join(tree, os.path.basename(target))
            scanroot = tcopy
        else:
            shutil.copytree(root, tree, symlinks=True)
            tcopy = os.path.join(tree, os.path.relpath(target, root))
            scanroot = tree
        runner = os.path.join(work, "dyntrace_runner.py")
        shutil.copy2(os.path.abspath(__file__), runner)
        report = os.path.join(work, "report.json")
        env = {"_DYNTRACE_INNER": "1", "_DYNTRACE_TARGET": tcopy,
               "_DYNTRACE_REPORT": report, "_DYNTRACE_ARGV": json.dumps(passthrough),
               "_DYNTRACE_SCANROOT": scanroot, "HOME": home, "TMPDIR": home}
        if allow_net:
            env["_DYNTRACE_ALLOWNET"] = "1"
        for k in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"):
            if k in os.environ:
                env[k] = os.environ[k]
        cmd = ["/usr/bin/sandbox-exec", "-p", _profile(work, allow_net),
               sys.executable, "-I", "-B", runner]
        try:
            p = subprocess.run(cmd, env=env, cwd=os.path.dirname(tcopy),
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=timeout,
                               text=True, errors="replace")
            out = p.stdout or ""
        except subprocess.TimeoutExpired as ex:
            status = "timeout"
            out = (ex.stdout or "") if isinstance(ex.stdout, str) else ""
        try:
            with open(report) as f:
                rep = json.load(f)
        except Exception:
            if status == "ok":
                status = "no_report"
        if status == "ok":
            if str(rep.get("error") or "").startswith("load:"):
                status = "load_error"
            elif not rep.get("completed"):
                status = "no_report"
        # map copy paths back to the original for display
        def _unmap(s):
            return s.replace(tree, root if not single_file else os.path.dirname(target))
        for e in rep.get("events", []):
            e["detail"] = _unmap(str(e.get("detail", "")))
        if rep.get("error"):
            rep["error"] = _unmap(str(rep["error"]))
    except Exception as ex:
        status = "harness_error"
        rep = {"target": target, "error": "dyntrace 내부오류: %r" % ex, "events": []}
    finally:
        shutil.rmtree(work, ignore_errors=True)
    rep["target"] = target
    rep["status"] = status
    rep["timed_out"] = status == "timeout"
    rep["stdout_tail"] = out[-400:] if out else ""
    st = _light_static(target)
    rep["static"] = st
    if st.get("anti_analysis"):
        rep.setdefault("events", []).append({
            "event": "static", "category": "anti_analysis", "severity": "high",
            "detail": "감시 해제·우회 관용구: %s" % ",".join(st["anti_analysis"]),
            "blocked": False})
    return rep


def _collect_targets(path):
    if os.path.isfile(path):
        return [path], 0
    skip = {"__pycache__", ".git", "node_modules", ".venv", "venv", "site-packages"}
    found = []
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in skip]
        for fn in files:
            if fn.endswith(".py"):
                found.append(os.path.join(root, fn))
    found = sorted(found)
    return found[:MAX_TARGETS], max(0, len(found) - MAX_TARGETS)


def _any_high(reps):
    return any(e.get("severity") == "high"
               for rep in reps for e in rep.get("events", []))


def _indeterminate(reps, meta):
    bad = [r for r in reps if r.get("status") != "ok"]
    return bool(bad) or bool(meta.get("untraced")) or bool(meta.get("fatal"))


STATUS_KO = {"timeout": "시간초과(잠복·장기실행 가능)", "no_report": "보고서 없음(강제종료 의심)",
             "load_error": "로드 실패(문법·인코딩)", "harness_error": "추적기 내부오류"}


def _print_report(reps, meta, as_json):
    any_high = _any_high(reps)
    indet = _indeterminate(reps, meta)
    if as_json:
        print(json.dumps({"any_high": any_high, "indeterminate": indet, "meta": meta,
                          "reports": reps}, indent=2, ensure_ascii=False))
        return any_high, indet
    SEV = {"high": 3, "medium": 2, "low": 1}
    if meta.get("fatal"):
        print("FATAL  : %s" % meta["fatal"])
    for rep in reps:
        print("=" * 70)
        print("TARGET : %s" % rep["target"])
        st = rep.get("static") or {}
        if st.get("indicators") or st.get("max_b64_blob_len", 0) >= 60:
            print("STATIC : %s | max_b64_blob=%s entropy=%s bits"
                  % (st.get("indicators", {}), st.get("max_b64_blob_len", 0),
                     st.get("blob_entropy_bits", 0)))
        if rep.get("status") != "ok":
            print("STATUS : 미판정 — %s" % STATUS_KO.get(rep.get("status"), rep.get("status")))
        if rep.get("error"):
            print("EXIT   : %s" % rep["error"])
        evs = rep.get("events", [])
        agg = {}
        for e in evs:
            key = (e["category"], e["severity"], e["event"], e["detail"], e["blocked"])
            agg[key] = agg.get(key, 0) + 1
        if not agg:
            print("DYNAMIC: no risky operations observed")
        else:
            print("DYNAMIC: %d risky operation(s) observed:" % len(evs))
            for (cat, sev, ev, det, blk), n in sorted(
                    agg.items(), key=lambda kv: -SEV.get(kv[0][1], 0)):
                tag = "[BLOCKED]" if blk else ""
                cnt = (" x%d" % n) if n > 1 else ""
                print("  %-6s %-15s %-22s %s %s%s"
                      % (sev.upper(), cat, ev, tag, det, cnt))
    if meta.get("untraced"):
        print("UNTRACED: .py %d개는 상한(%d) 초과로 추적 안 함" % (meta["untraced"], MAX_TARGETS))
    print("=" * 70)
    if any_high:
        v = "SUSPICIOUS - high-severity behavior observed, review before trusting"
    elif indet:
        v = "INDETERMINATE - 일부 대상이 끝까지 추적되지 않음(통과 아님, 사람 확인 필요)"
    else:
        v = "no high-severity dynamic behavior observed (NOT a safety proof)"
    print("VERDICT: %s" % v)
    return any_high, indet


def _outer():
    args = sys.argv[1:]
    as_json = False
    allow_net = False
    timeout = 15
    target = None
    passthrough = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--json":
            as_json = True
        elif a == "--allow-net":
            allow_net = True
        elif a == "--timeout":
            i += 1
            timeout = int(args[i])
        elif a == "--":
            passthrough = args[i + 1:]
            break
        elif a.startswith("-"):
            sys.stderr.write("unknown flag: %s\n" % a)
            sys.exit(2)
        elif target is None:
            target = a
        i += 1
    if not target:
        sys.stderr.write(__doc__)
        sys.exit(2)
    if not os.path.exists(target):
        sys.stderr.write("no such path: %s\n" % target)
        sys.exit(2)
    target = os.path.realpath(os.path.abspath(target))
    single = os.path.isfile(target)
    targets, untraced = _collect_targets(target)
    if not targets:
        sys.stderr.write("no .py files found under %s\n" % target)
        sys.exit(1)
    meta = {"untraced": untraced, "fatal": None, "sandbox": None}
    ok, why = _sandbox_probe()
    meta["sandbox"] = why
    if not ok:
        meta["fatal"] = "OS 샌드박스 확인 실패 — 격리 없이 실행하지 않음 (%s)" % why
        reps = [{"target": t, "status": "harness_error", "error": meta["fatal"],
                 "events": [], "static": _light_static(t)} for t in targets]
    elif not single and _tree_bytes(target) > MAX_TREE_BYTES:
        meta["fatal"] = "트리 크기 상한(%d MB) 초과 — 복사 추적 생략" % (MAX_TREE_BYTES // 2**20)
        reps = [{"target": t, "status": "harness_error", "error": meta["fatal"],
                 "events": [], "static": _light_static(t)} for t in targets]
    else:
        reps = [_run_one(t, target, timeout, allow_net, passthrough, single) for t in targets]
    any_high, indet = _print_report(reps, meta, as_json)
    sys.exit(3 if any_high else (4 if indet else 0))


if __name__ == "__main__":
    if os.environ.get("_DYNTRACE_INNER") == "1":
        _inner()
    else:
        _outer()
