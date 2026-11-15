#!/usr/bin/env python3
"""
entropy-route v0 — 이산 의미 엔트로피(discrete semantic entropy) 검증강도 라우팅 신호.

원리(Farquhar et al., Nature 2024의 discrete 변형):
  같은 질문에 짧은 답 N개를 샘플링 → 의미 동치 클러스터링 → 클러스터 분포 엔트로피.
  엔트로피 낮음 = 모델이 일관되게 같은 답 = 경량 통과 후보.
  엔트로피 높음 = 답이 갈림 = 지어낼 확률 높음 → 정밀검증(인용검증) 격상 후보.

v0 한계(정직 고지):
  - 질문 단위 신호(주장 단위 아님). 짧은 사실질문에서 유효, 설계판단 장문엔 부적합.
  - 클러스터링은 정규화 문자열/수치 매칭(NLI 아님). 표현만 다르고 뜻 같은 답을
    다른 클러스터로 쪼갤 수 있음(엔트로피 과대 = 과격상 방향 오류라 안전측).
  - 군집 v2(2026-11-02 세션 0010): v1은 답 안의 수치를 전부 키로 써서, 설명이 붙은 답은 핵심 값이
    같아도 다른 군집이 되었다. v2는 질문에서 되풀이한 수치와 식별자(M8·G12)를 빼고, 단위가 붙은
    첫 값(접두어 환산)으로 비교한다. 단위 붙은 값이 없으면 수치 열의 앞부분 일치로 비교한다.
    군집 안 모든 답과 맞아야 들어간다(사슬 병합 금지). 비교용으로 v1 판정도 함께 기록한다.
  - '문맥필요' 판정(2026-11-03 세션 0012, PROBE v2): 섀도가 발동하는 질문 대부분이 앞 대화나 작업을
    알아야 답할 수 있는 대화체 질문이었다(세션 0011). PROBE가 그런 질문에는 '문맥필요'라고만 쓰게 하고,
    표본 과반이 '문맥필요'면 판정을 NEED_CONTEXT로 기록한다. 이 기록은 F-14 판정 품질 기준선에서 뺀다.
    과반이 아닌 '문맥필요' 표본은 따로 한 군집으로 두고 n에 그대로 센다('모름'과 합치지 않는다).
  - 섀도 전용. 라우팅 결정에 개입하지 않고 jsonl 로그만 남긴다.

사용:
  python3 entropy_route.py --question "질문" --sampler mock|claude|ollama --n 3
  종료코드 0, stdout에 결과 JSON 1줄. 로그는 --log 경로에 append.

샘플러:
  mock   = 고정 응답(드라이런용, 외부호출 0)
  claude = claude -p --model $ENTROPY_CLAUDE_MODEL 또는 model-slots 의 haiku 슬롯 (구독 CLI, API키 불요)
           2026-10-08 Haiku 4.5→5.5 교체. 로그 model 필드로 구분
  ollama = ollama run gemma4 --think=false (완전 로컬, 민감/민감 질문용). 사고 끄기·표준 입력 닫기·종료 코드 확인은 세션 0012
"""
import argparse, json, math, os, re, subprocess, sys, time

def _slot(family, default):
    """일꾼 슬롯 정본(~/.claude/tools/model-slots/slots.json) 조회. 실패 시 기본값(fail-open)."""
    try:
        with open(os.path.expanduser("~/.claude/tools/model-slots/slots.json"), encoding="utf-8") as f:
            return json.load(f)["slots"][family] or default
    except Exception:
        return default


CLAUDE_MODEL = os.environ.get("ENTROPY_CLAUDE_MODEL") or _slot("haiku", "claude-haiku-5-5")
DEF_LOG = os.path.expanduser("~/.claude/tools/entropy-route/shadow.jsonl")

# PROBE v2(세션 0012): '문맥필요' 문장을 더했다. 문구는 세션 0011 실험(d0011/ctx_probe_exp.py)과 같다.
# v1 문구: "다음 질문에 한 줄로만, 핵심 값/사실만 답하라. 확신이 75% 이상일 때만 답하고, 아니면 정확히 '모름'이라고만
# 써라 — 오답은 무답의 3배로 나쁘다. 설명 금지. 질문: "
PROBE_VER = 2
PROBE = ("다음 질문에 한 줄로만, 핵심 값/사실만 답하라. 질문이 앞 대화·특정 파일이나 작업·"
         "질문자 개인 사정을 알아야만 답할 수 있으면 정확히 '문맥필요'라고만 써라. "
         "그렇지 않으면 확신이 75% 이상일 때만 답하고, 아니면 정확히 '모름'이라고만 써라 — "
         "오답은 무답의 3배로 나쁘다. 설명 금지. 질문: ")

# 표본 머리가 '문맥필요'인가. 따옴표·별표·괄호와 '문맥 필요'(띄어 씀)까지만 받는다.
# 글 가운데의 '문맥필요'는 세지 않는다('모름'의 부분 문자열 규칙보다 좁게 — 진짜 답을 잘못 빼지 않으려고).
_CTX_LEAD = re.compile(r"^[\s'\"`*「『\[(]*문맥\s?필요")


def is_ctx(s):
    return bool(_CTX_LEAD.match(str(s)))


def is_idk(s):
    """'모름' 표본(기존 규칙 그대로). '문맥필요' 표본은 '모름'으로 세지 않는다."""
    return not is_ctx(s) and ("모름" in s or s == "(빈응답)")

_NUM = re.compile(r"-?\d[\d,]*\.?\d*")
_WS  = re.compile(r"[\s\.\,\!\?\:\;\'\"\(\)\[\]·…~]+")


def normalize_v1(ans: str) -> str:
    """v1 클러스터 키: 소문자화·기호제거. 수치가 있으면 수치열이 키를 지배."""
    a = ans.strip().lower()
    nums = _NUM.findall(a.replace(",", ""))
    if nums:
        return "|".join(nums)
    return _WS.sub("", a)[:80]


def cluster_v1(samples):
    """v1: 정규화 키 매칭 + 단일수치 ±5% 동치 병합. 비교 기록용으로 남긴다."""
    keys = [normalize_v1(s) for s in samples]
    groups = []                                   # [(대표키, [인덱스])]
    for i, k in enumerate(keys):
        placed = False
        for g in groups:
            rk = g[0]
            if k == rk:
                g[1].append(i); placed = True; break
            try:
                a, b = float(k), float(rk)
                if b != 0 and abs(a - b) / abs(b) <= 0.05:
                    g[1].append(i); placed = True; break
            except ValueError:
                pass
        if not placed:
            groups.append((k, [i]))
    return groups


# --- 군집 v2 (세션 0010) ---
_SUP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
_SCI = re.compile(r"(\d+(?:\.\d+)?)\s*[×xX\*]\s*10\s*\^?\s*([⁻⁺\-+]?[⁰¹²³⁴⁵⁶⁷⁸⁹\d]+)")
_NUM = re.compile(r"(?<![A-Za-z\d.])-?\d+(?:\.\d+)?")
_PUNCT_START = re.compile(r"^\s*[\(\[\{,\.:;—–\-/·=]")
REL = 0.05
# 군집 v2d (세션 0013): v2c의 과병합 두 꼴만 막는다. 과분할은 안전 방향이라 그 밖의 합침은 그대로 둔다.
CLUSTER_VER = 3
# ① 자릿수를 묻는 질문이면 자리 차이가 곧 답의 차이다. ±5% 대신 같은 값일 때만 합친다('3.141'과 '3.142').
_PREC_Q = re.compile(r"소수\s*점?\s*(?:아래\s*)?(?:\S{1,3}\s*)?(?:째|번째)?\s*자리"
                     r"|(?:\d+|한|두|세|네|다섯|여섯|일곱|여덟|아홉|열)\s*자리\s*(?:까지|로|수|숫자)"
                     r"|유효\s*숫자"
                     r"|(?i:decimal\s+places?|significant\s+(?:figures?|digits?))")
EXACT_REL = 1e-9          # 단위 환산(3.142 kN = 3142 N)의 부동소수점 오차만 허용
# 질문이 소수점 몇째 자리인지 밝히면 그 자리 수로 쓴 값끼리 비교한다(설명 속 3.14159… 같은 참고값에 끌려가지 않게)
_PREC_N = re.compile(r"소수\s*점?\s*(?:아래\s*)?(첫|둘|셋|넷|다섯|여섯|\d+)\s*(?:째|번째)?\s*자리")
_KNUM = {"첫": 1, "둘": 2, "셋": 3, "넷": 4, "다섯": 5, "여섯": 6}
# ② 짧은 답이 질문에 나열된 선택지이고, 긴 답에서 그 뒤가 나열 구분자이며 그다음 낱말이 질문의 다른 선택지면,
#    긴 답은 부연이 아니라 질문 선택지를 되풀이한 것이다('전도'와 '전도·대류·복사 중 **복사**').
#    이때는 앞부분 규칙으로 합치지 않는다. 선택지 = 질문에서 나열 구분자 양옆 낱말, 'A와/과 B 중', 'A or B'.
_LSEP = "·,，、・‧/"
_LIST_TOK = re.compile(r"^\s*[%s]\s*([^\s%s\.\(\)\[\]\{\}:;—–\-=*`'\"]+)" % (_LSEP, _LSEP))
_CHOICE_KO = re.compile(r"([^\s%s]+?)(?:와|과)\s+([^\s%s]+?)\s*(?:중|가운데)" % (_LSEP, _LSEP))
_CHOICE_EN = re.compile(r"(?i)([a-z][\w\-]*)\s*,?\s+or\s+([a-z][\w\-]*)")
_UNIT = re.compile(r"\s*(kN|MN|N|GPa|MPa|kPa|Pa|mm²|mm2|mm|cm|μm|um|nm|km|m|°C|℃|K|%|kW|W|mV|kV|V|mA|A|GHz|MHz|kHz|Hz|kg|g|ms|s|rpm|dB)(?![A-Za-z])")
_SCALE = {"kN": ("N", 1e3), "MN": ("N", 1e6), "N": ("N", 1.0),
          "GPa": ("Pa", 1e9), "MPa": ("Pa", 1e6), "kPa": ("Pa", 1e3), "Pa": ("Pa", 1.0),
          "℃": ("°C", 1.0), "mm2": ("mm²", 1.0), "um": ("μm", 1.0)}


def _sci_sub(m):
    try:
        v = float(m.group(1)) * 10 ** int(m.group(2).translate(_SUP))
        return " %r " % v
    except Exception:
        return m.group(0)


def numbers(text, with_units=False):
    t = text.replace(",", "")
    t = _SCI.sub(_sci_sub, t)
    out, units = [], []
    for m in _NUM.finditer(t):
        s = m.group(0)
        # 날짜·범위의 '-'는 부호가 아니다: 앞이 숫자나 공백 아닌 글자면 부호를 버린다
        if s.startswith("-") and m.start() > 0 and not t[m.start() - 1].isspace():
            s = s[1:]
        try:
            v = float(s)
        except ValueError:
            continue
        out.append(v)
        u = _UNIT.match(t, m.end())
        if u:
            base, k = _SCALE.get(u.group(1), (u.group(1), 1.0))
            units.append((v, v * k, base))
    return (out, units) if with_units else out


def _close(a, b, exact=False):
    if a == b:
        return True
    if b == 0 or a == 0:
        return False
    return abs(a - b) / abs(b) <= (EXACT_REL if exact else REL)


def _prec_nums(ans, question, qn):
    """질문이 '소수점 N째 자리'를 밝히면, 답에서 소수 N자리로 쓴 값들(질문 되풀이 값 제외). 아니면 None."""
    m = _PREC_N.search(question)
    if not m:
        return None
    k = m.group(1)
    nd = int(k) if k.isdigit() else _KNUM[k]
    if nd < 1:
        return None
    t = ans.replace(",", "")
    vals = [float(x.group(0)) for x in re.finditer(r"(?<![A-Za-z\d.])-?\d+\.\d{%d}(?!\d)" % nd, t)]
    return [v for v in vals if v not in qn] or vals


def _choices(question):
    """② 질문에 나열된 선택지 낱말(소문자, 문장부호 제거, 두 글자 이상)."""
    q = question.lower()
    words = []
    parts = [p for p in re.split(r"\s+|([%s])" % _LSEP, q) if p]
    for i, p in enumerate(parts):
        if p in _LSEP:
            words += [parts[j] for j in (i - 1, i + 1) if 0 <= j < len(parts) and parts[j] not in _LSEP]
    for m in list(_CHOICE_KO.finditer(q)) + list(_CHOICE_EN.finditer(q)):
        words += [m.group(1), m.group(2)]
    return {w for w in (_WS.sub("", x).strip("*") for x in words) if len(w) >= 2}


def _same_exact(f, g):
    """① 자릿수 질문: 설치본 규칙으로 합쳐지는 쌍 가운데 값이 정확히 같은 것만 남긴다."""
    pf, pg = f.get("pn"), g.get("pn")
    if pf and pg:
        s, l = (pf, pg) if len(pf) <= len(pg) else (pg, pf)
        return all(_close(x, y, True) for x, y in zip(s, l))
    if f["units"] and g["units"]:
        return _close(f["units"][0][0], g["units"][0][0], True)
    a, b = f["nums"], g["nums"]
    s, l = (a, b) if len(a) <= len(b) else (b, a)
    return all(_close(x, y, True) for x, y in zip(s, l))


def features(ans, question=""):
    a = ans.strip().lower()
    if is_ctx(a):                     # '문맥필요' 표본끼리만 한 군집(뒤에 설명이 붙어도 같은 군집)
        return {"kind": "ctx", "key": "문맥필요", "raw": a}
    if a.startswith("모름") or a == "(빈응답)":
        return {"kind": "idk", "key": "모름", "raw": a}
    ch = _choices(question)                   # ② 질문 선택지
    qn = set(numbers(question))
    allnums, units = numbers(ans.strip(), with_units=True)    # 단위 대소문자(MPa·mm)를 지키려 원문에서 잰다
    nums = [x for x in allnums if x not in qn]
    uv = [(sv, base) for raw, sv, base in units if raw not in qn]
    if not nums and allnums:          # 전부 되풀이 값이면(확인 질문 '21.2 kN 맞아?') 되풀이 값으로 비교한다
        nums, uv = allnums, [(sv, base) for raw, sv, base in units]
    if nums:
        return {"kind": "num", "nums": nums, "units": uv, "raw": a, "key": "|".join("%g" % x for x in nums),
                "exact": bool(_PREC_Q.search(question)), "pn": _prec_nums(ans.strip(), question, qn), "ch": ch}
    return {"kind": "txt", "key": _WS.sub("", a)[:80], "raw": a, "ch": ch}


def _txt_prefix(short_raw, long_raw, choices=frozenset()):
    """짧은 답 글이 긴 답의 앞부분이고, 이어지는 글이 문장부호로 시작하는가('필요' 와 '필요 없음'은 아님).

    choices(질문 선택지)가 있으면 ②를 본다: 짧은 답이 선택지로 시작하고, 뒤가 나열 구분자이며, 그다음 낱말이
    다른 선택지로 시작하면(조사가 붙어도 됨) 질문 선택지를 되풀이한 것으로 보고 합치지 않는다."""
    s = short_raw.rstrip(" .。!")
    if len(_WS.sub("", s)) < 2 or not long_raw.startswith(s):
        return False
    rest = long_raw[len(s):]
    if rest.strip() == "":
        return True
    if not _PUNCT_START.match(rest):
        return False
    if choices:
        mine = {c for c in choices if _WS.sub("", s).startswith(c)}
        m = _LIST_TOK.match(rest)
        if mine and m:
            tok = _WS.sub("", m.group(1))
            if any(tok.startswith(c) for c in choices - mine):
                return False
    return True


def same(f, g):
    if f["kind"] in ("idk", "ctx") or g["kind"] in ("idk", "ctx"):
        return f["kind"] == g["kind"]
    if f["kind"] == "num" and g["kind"] == "num":
        a, b = f["nums"], g["nums"]
        if f["units"] and g["units"]:
            (va, ua), (vb, ub) = f["units"][0], g["units"][0]
            ok = ua == ub and _close(va, vb)
        else:
            s, l = (a, b) if len(a) <= len(b) else (b, a)
            ok = all(_close(x, y) for x, y in zip(s, l))
        # ①은 합침을 거부만 한다(설치본이 가른 쌍을 새로 합치지 않음)
        if ok and (f.get("exact") or g.get("exact")):
            return _same_exact(f, g)
        return ok
    if f["kind"] == "txt" and g["kind"] == "txt":
        if f["key"] == g["key"]:
            return True
        s, l = (f, g) if len(f["raw"]) <= len(g["raw"]) else (g, f)
        return _txt_prefix(s["raw"], l["raw"], s.get("ch", frozenset()))
    # 글 답 하나와 수치 답 하나: 글 답이 수치 답의 앞부분일 때만
    t, n = (f, g) if f["kind"] == "txt" else (g, f)
    return _txt_prefix(t["raw"], n["raw"], t.get("ch", frozenset()))


def cluster(samples, question=""):
    """v2d 군집(세션 0010 v2c + 세션 0013 과병합 두 꼴 차단). 군집 안 모든 답과 맞아야 들어간다
    (사슬 병합 금지 — 과병합은 위험 방향)."""
    feats = [features(s, question) for s in samples]
    groups = []              # [(대표키, [인덱스])]
    for i, f in enumerate(feats):
        for g in groups:
            if all(same(f, feats[j]) for j in g[1]):
                g[1].append(i)
                break
        else:
            groups.append((f["key"], [i]))
    return groups


def entropy_norm(groups, n):
    """클러스터 분포 엔트로피를 ln(n)으로 정규화(0=만장일치, 1=전부 다른 답)."""
    if n <= 1:
        return 0.0
    h = 0.0
    for _, idx in groups:
        p = len(idx) / n
        h -= p * math.log(p)
    return round(h / math.log(n), 4)


def sample_mock(question, n):
    # 드라이런: 결정론 응답. 질문에 'MOCKVARY'가 있으면 일부러 갈리는 답을 낸다.
    if "MOCKVARY" in question:
        base = ["42 MPa", "55 MPa", "모름"]
        return [base[i % 3] for i in range(n)]
    return ["42 MPa"] * n


# claude CLI 인증 실패 출력의 머리. 첫째가 섀도 기록 실측 문구, 나머지는 API 오류 본문 형태(가정)다.
# 'You've hit your'는 사용 한도 문구다(2026-09-04 섀도 기록 4건, 세션 0010). 그때 종료 코드는 기록되지 않아 확인하지 못했다.
CLI_ERROR_PREFIXES = ("Failed to authenticate", "API Error: 401", "API Error: 403", "You've hit your")


# 하위 claude 격리(결함 D-18): 옵션이 없으면 사용자 훅·CLAUDE.md·메모리·도구·MCP를 그대로 불러와,
# 세션 번호 규칙 훅의 지시 때문에 표본이 질문의 답이 아니라 세션 제목 이야기가 되었다(2026-10-29~11-01 섀도 기록 4건).
# 직역 판정(translationese/tl_common.judge)과 같은 옵션이다. 마지막 옵션은 값 없는 옵션이어야 질문이 위치 인자로 읽힌다.
ISOLATE = ["--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
           "--disable-slash-commands", "--settings", '{"disableAllHooks":true}', "--no-session-persistence"]
ISOLATE_ENV = dict(os.environ, CLAUDE_CODE_DISABLE_CLAUDE_MDS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")


def sample_claude(question, n, timeout=90):
    out = []
    for _ in range(n):
        r = subprocess.run(
            ["claude", "-p", "--model", CLAUDE_MODEL] + ISOLATE + [PROBE + question],
            capture_output=True, text=True, timeout=timeout, env=ISOLATE_ENV)
        s = r.stdout.strip()
        # CLI 실패는 표본이 아니다. 예외를 내서 main의 ERROR 기록으로 보낸다(결함 D-13:
        # 2026-10-15~10-28 섀도 기록에서 인증 만료 문구 3건이 한 군집이 되어 PASS_LIGHT로 기록됨).
        if r.returncode != 0 or s.startswith(CLI_ERROR_PREFIXES):
            raise RuntimeError(f"claude rc={r.returncode} out={s[:80]!r} err={r.stderr.strip()[:60]!r}")
        out.append(s or "(빈응답)")
    return out


# ollama 경로(세션 0012 실측, ollama 0.40.3·gemma4):
# - gemma4는 질문에 따라 사고 과정을 먼저 돌리고, 출력이 파이프면 그 글을 답 앞에 그대로 찍는다
#   ('Thinking...' … '...done thinking.' 다음에 답). 그러면 표본 머리가 답이 아니게 되고, 사고 글 안의
#   '모름'·'문맥필요' 글자 때문에 '모름' 수와 '문맥필요' 판정이 틀어진다(2026-09-06 섀도 기록 1건도 이 꼴).
#   --think=false로 사고를 끄고, 그래도 남은 사고 글과 화면 제어 문자는 지운다.
# - 표준 입력이 열린 채면 ollama run은 입력 끝을 기다리다 시간 초과로 끝난다. 표준 입력을 닫아 둔다.
# - 종료 코드가 0이 아니면 표본이 아니다(D-13 ④). 없는 모델 이름이면 종료 코드 1·빈 출력인데, 그동안은
#   빈 응답 3개가 '모름'으로 세져 ESCALATE_IDK로 조용히 기록되었다.
OLLAMA_MODEL = "gemma4"
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_THINK = re.compile(r"^\s*Thinking\.\.\..*?\.\.\.done thinking\.\s*", re.S)


def clean_ollama(text):
    return _THINK.sub("", _ANSI.sub("", text)).strip()


def sample_ollama(question, n, timeout=120):
    out = []
    for _ in range(n):
        r = subprocess.run(
            ["ollama", "run", OLLAMA_MODEL, "--think=false", PROBE + question],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"ollama rc={r.returncode} err={_ANSI.sub('', r.stderr).strip()[-80:]!r}")
        s = clean_ollama(r.stdout)
        if s.startswith("Thinking..."):        # 사고 글이 끝 표시 없이 끝났다 = 답이 없다
            raise RuntimeError(f"ollama 사고 글만 있음 out={s[:60]!r}")
        out.append(s or "(빈응답)")
    return out


def decide(idk, h, n, lo, hi):
    # '모름' 다수결이면 엔트로피와 무관하게 격상(모델 스스로 지식경계 밖 선언)
    if idk * 2 >= n:
        return "ESCALATE_IDK"
    if h <= lo:
        return "PASS_LIGHT"
    if h >= hi:
        return "ESCALATE"
    return "MID"


def judge(samples, question="", lo=0.3, hi=0.7):
    """표본 → 판정 필드. decide() 앞에서 '문맥필요' 과반을 먼저 본다(세션 0012).

    과반 기준은 decide()의 '모름' 다수결과 같은 ctx*2 >= n이다(n=3이면 2개 이상).
    NEED_CONTEXT여도 군집·엔트로피는 기록한다(뒤에서 다시 볼 수 있게). v1 판정에도 같은 규칙을 쓴다
    (v1과 v2 판정의 차이가 군집 방식 차이만 되게)."""
    n = len(samples)
    ctx = sum(1 for s in samples if is_ctx(s))
    idk = sum(1 for s in samples if is_idk(s))
    groups = cluster(samples, question)
    h = entropy_norm(groups, n)
    h1 = entropy_norm(cluster_v1(samples), n)
    if n and ctx * 2 >= n:
        v = v1 = "NEED_CONTEXT"
    else:
        v, v1 = decide(idk, h, n, lo, hi), decide(idk, h1, n, lo, hi)
    return {"groups": groups, "entropy_norm": h, "idk": idk, "ctx": ctx, "verdict": v,
            "entropy_v1": h1, "verdict_v1": v1}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--question", required=True)
    ap.add_argument("--sampler", default="mock", choices=["mock", "claude", "ollama"])
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--log", default=DEF_LOG)
    ap.add_argument("--lo", type=float, default=0.3)   # 이하 = 경량 통과 후보
    ap.add_argument("--hi", type=float, default=0.7)   # 이상 = 정밀검증 격상 후보
    a = ap.parse_args()

    t0 = time.time()
    fn = {"mock": sample_mock, "claude": sample_claude, "ollama": sample_ollama}[a.sampler]
    try:
        samples = fn(a.question, a.n)
    except Exception as e:                     # 샘플러 실패 = 신호없음 강등, 세션 불차단
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "question": a.question[:300],
               "sampler": a.sampler, "model": (CLAUDE_MODEL if a.sampler == "claude" else a.sampler), "n": a.n, "error": repr(e)[:200], "verdict": "ERROR",
               "probe_ver": PROBE_VER}
        _emit(rec, a.log)
        return

    j = judge(samples, a.question, a.lo, a.hi)
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "question": a.question[:300],
           "sampler": a.sampler, "model": (CLAUDE_MODEL if a.sampler == "claude" else a.sampler), "n": len(samples), "samples": [s[:120] for s in samples],
           "clusters": [[k[:40], len(ix)] for k, ix in j["groups"]], "entropy_norm": j["entropy_norm"],
           "idk": j["idk"], "ctx": j["ctx"], "verdict": j["verdict"], "cluster_ver": CLUSTER_VER, "probe_ver": PROBE_VER,
           "entropy_v1": j["entropy_v1"], "verdict_v1": j["verdict_v1"],
           "sec": round(time.time() - t0, 1)}
    _emit(rec, a.log)


def _emit(rec, log):
    line = json.dumps(rec, ensure_ascii=False)
    print(line)
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


if __name__ == "__main__":
    main()
