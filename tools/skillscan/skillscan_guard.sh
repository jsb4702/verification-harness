#!/bin/bash
# skillscan_guard.sh — skillscan 자동 가드 래퍼 (훅·launchd 공용, DRY)
# 모드:
#   (없음)        풀스캔. launchd 격주용. 항상 스캔.
#   --if-changed  ~/.claude/skills+plugins 트리 해시 변경시에만 스캔. SessionStart 훅용(저비용).
# HIGH>0 이면: 로그 + macOS 알림 + stderr 경고. 종료코드 3(스캔 실패)/2(HIGH)/0(그 외).

DIR="$HOME/.claude/tools/skillscan"
SCAN="$DIR/skillscan.py"
LOG="$DIR/scan.log"
OUT="$DIR/last_scan.json"
HASHFILE="$DIR/.tree_hash"
TS="$(date +%FT%H:%M:%S)"

# 2026-07-18: cdx 표면 추가 — 변경감지도 같이 넓혀야 자동갱신을 잡는다
targets=("$HOME/.claude/skills" "$HOME/.claude/plugins" \
         "$HOME/.codex/skills" "$HOME/.codex/plugins" "$HOME/.codex/hooks")

# --- 변경감지(훅 저비용 모드) ---
# 2026-12-05: 확장자 5종 → 전 파일(json·yaml·html·무확장자 실행파일 변경도 감지),
#   해시는 스캔 성공 뒤에만 저장(스캔이 한 번 죽으면 재검사가 영영 안 되던 구멍 — 페이블 검토 12번).
# 2026-12-22: CLI 가 켜질 때마다 새로 쓰는 기록 파일(.in_use/<PID>·동기화 시각·일회용 ID) 때문에 매번 전체 스캔이
#   돌던 것 수리(하루 5~11회 → 최대 600회, 세션 시작 6분 지연 실측). 이 파일들은 아래 스캔이 읽지도 않는다.
#   경로로 통째 빼지 않는다: 정해진 형식과 정확히 맞을 때만 빼거나, 매번 바뀌는 값만 지운 내용으로 비교한다.
#   형식이 조금이라도 다르면 다른 파일과 똑같이 mtime·크기·이름으로 본다(= 재검사).
fingerprint() {
  python3 - "$HOME" "${targets[@]}" <<'PY'
import hashlib, json, os, re, stat, sys
home, roots = sys.argv[1], sys.argv[2:]
PLUG, SKIL = home + "/.claude/plugins/", home + "/.claude/skills/"
PRUNE = {".venv", "site-packages", "node_modules", ".git"}
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ISO = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z"
SYNC = r"synced/[0-9a-f_-]+/"

def read(p, limit):
    with open(p, "rb") as f:
        b = f.read(limit + 1)
    if len(b) > limit:
        raise ValueError("size")
    return b.decode("utf-8")

def volatile(p, st):
    """None = 일반 파일로 취급 / "" = 뺀다 / 문자열 = 이 내용으로 비교"""
    if st.st_mode & 0o111:
        return None                      # 실행 권한이 붙으면 예외 없음
    in_plug = p.startswith(PLUG)
    r = p[len(PLUG):] if in_plug else p[len(SKIL):] if p.startswith(SKIL) else ""
    if in_plug:
        m = re.fullmatch(r"(?:cache|synced)/(?:[^/]+/)+\.in_use/(\d+)", r)
        if m:                            # 켜져 있는 CLI 표시
            ok = re.fullmatch(r'\{"pid":%s,"procStart":"[A-Za-z0-9: ]{1,40}"\}\s*' % m.group(1), read(p, 200))
            return "" if ok else None
        if r == ".last_inuse_sweep":
            return "iso" if re.fullmatch(ISO + r"\s*", read(p, 64)) else None
        if r == "known_marketplaces.json":   # 출처(source)는 남긴다 — 공식 스킵 범위를 정하는 값
            return re.sub(r'("lastUpdated": ?)"%s"' % ISO, r"\1T", read(p, 65536))
        if r == "plugin-directory-cache-v2.json":   # /plugin 목록 화면용 캐시(설치·실행 안 됨)
            d = json.loads(read(p, 50 * 1024 * 1024))
            return "dircache" if set(d) <= {"schemaVersion", "fetchedAt", "listings"} else None
        m = re.fullmatch(r"store/cc-plugin-[\w-]+\.json(\.tmp\.[0-9a-f]+)?", r)
        if m:
            t = re.sub(UUID, "U", read(p, 4096))
            return "" if m.group(1) and re.fullmatch(r'\{\s*("[\w-]+": "U [\w -]*",?\s*)*\}\s*', t) else t
    if re.fullmatch(SYNC + r"\.last-complete-round", r):
        return "round" if re.fullmatch(UUID + r" [a-z.-]{1,60}\s*", read(p, 200)) else None
    if re.fullmatch(SYNC + r"manifest\.json", r):
        return re.sub(r'("lastUpdated": ?)\d{13}', r"\1T", read(p, 4 * 1024 * 1024))
    if in_plug and re.fullmatch(SYNC + r"\.marketplaces\.json", r):
        t = re.sub(r'("etag": ?)"(?:W/)?\\?"?[\w+/=\\-]*\\?"?"', r"\1T", read(p, 65536))
        return re.sub(r'("updated_at": ?)"%s"' % ISO, r"\1T", t)
    if in_plug and re.fullmatch(SYNC + r"[^/]+\.meta\.json", r):
        return read(p, 65536)            # 같은 내용으로 다시 쓰기만 한다 → 내용으로 비교
    if re.fullmatch(re.escape(home) + r"/\.codex/hooks/[\w-]+\.log", p):
        with open(p, "rb") as f:
            return None if f.read(2) == b"#!" else ""
    return None

rows = []
def onerror(e):
    if not isinstance(e, FileNotFoundError):
        raise e
for root in roots:
    for dp, dns, fns in os.walk(root, onerror=onerror):
        dns[:] = [d for d in dns if d not in PRUNE]
        for fn in fns:
            p = os.path.join(dp, fn)
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                continue                 # 훑는 사이 지워진 파일
            if not stat.S_ISREG(st.st_mode):
                continue
            try:
                v = volatile(p, st)
            except FileNotFoundError:
                continue
            except Exception:
                v = None
            if v == "":
                continue
            rows.append("%d %d %s" % (int(st.st_mtime), st.st_size, p) if v is None
                        else "V %s %s" % (hashlib.sha256(v.encode()).hexdigest(), p))
rows.sort()
print(hashlib.sha256("\n".join(rows).encode("utf-8", "surrogateescape")).hexdigest())
PY
}
newhash=""
if [ "$1" = "--if-changed" ]; then
  newhash="$(fingerprint 2>/dev/null)" || newhash=""
  oldhash="$(cat "$HASHFILE" 2>/dev/null)"
  # 지문 계산이 실패하면(빈 값) 통과가 아니라 스캔한다
  if [ -n "$newhash" ] && [ "$newhash" = "$oldhash" ]; then
    exit 0   # 변경 없음 → 조용히 통과
  fi
fi

# --- 스캔 실행 (정적·네트워크0, baseline 제외→새 위협만). 실패 = 경고(통과 아님) ---
BASE="$DIR/baseline.json"
TMPOUT="$OUT.tmp.$$"
python3 "$SCAN" --with-plugins --with-codex --baseline "$BASE" --json "$TMPOUT" >/dev/null 2>&1; SRC=$?
if [ "$SRC" -gt 2 ] || ! python3 -c "import json,sys;j=json.load(open(sys.argv[1]));assert isinstance(j['scanned_files'],int) and j['scanned_files']>0" "$TMPOUT" 2>/dev/null; then
  rm -f "$TMPOUT"
  echo "$TS SCAN_FAILED rc=$SRC" >> "$LOG"
  osascript -e "display notification \"skillscan 재검사 실패(rc=$SRC) — 활성트리 미검사 상태\" with title \"⚠️ 하네스 스킬 보안\" sound name \"Basso\"" 2>/dev/null
  echo "⚠️ [skillscan] 재검사 실패(rc=$SRC) — 결과 없음. 통과로 보지 않음. 다음 세션에 재시도." >&2
  exit 3
fi
mv "$TMPOUT" "$OUT"
[ -n "$newhash" ] && echo "$newhash" > "$HASHFILE"
HIGH="$(python3 -c "import json,sys;print(json.load(open('$OUT'))['counts'].get('HIGH',0))")"
MED="$(python3 -c "import json,sys;print(json.load(open('$OUT'))['counts'].get('MED',0))")"
echo "$TS HIGH=$HIGH MED=$MED" >> "$LOG"

if [ "${HIGH:-0}" -gt 0 ]; then
  # 백스톱 역할: 경고만. 자동이동(격리) 안 함 — 판정은 사람(Claude)검증+리빌드가 1차게이트.
  # 활성트리에서 HIGH가 떴다는 건 INTAKE 프로토콜을 우회해 직접 들어왔다는 신호 → 사람 개입 요구.
  osascript -e "display notification \"skillscan: HIGH=$HIGH 위협후보(활성트리). intake 프로토콜 우회 의심\" with title \"⚠️ 하네스 스킬 보안\" sound name \"Basso\"" 2>/dev/null
  echo "⚠️ [skillscan] HIGH=$HIGH MED=$MED — 활성트리 공급망 위협. INTAKE 우회 의심, 사람검증 요구: $OUT" >&2
  exit 2
fi
exit 0
