#!/bin/bash
# skill-intake.sh — 외부 스킬/플러그인 도입 프로토콜 (신뢰경계: 검증·리빌드 전엔 활성불가)
#
# 불변식: 외부출처는 activate 전 INTAKE 격리 → 기계+사람 이중검증 → 리빌드/잠금 → 승격.
#         직접 ~/.claude/skills 직행 금지. promote는 기계검증 통과 + 사람 확인 시에만.
#
# 2026-12-05 경화(페이블 5.2 검토 15건 반영):
#   - 검사기 실패·시간초과·결과 없음 = 통과가 아니라 거부(fail-closed)
#   - 정적 검사는 --strict(확장자·폴더 스킵 없음, 미검사 파일 목록), 동적 검사는 OS 샌드박스
#   - seal 과 위험 승인은 사람이 터미널에서 직접 입력해야 통과(에이전트 비대화형 실행 거부)
#   - receive 해시·출처 커밋·봉인 해시·승격 해시를 장부(PROVENANCE.tsv 7열)에 기록
#   - 승격 직전 트리 해시 재대조(검사 중 변조 차단), 중첩 CLAUDE.md 무력화
#
# 흐름:
#   skill-intake.sh receive <소스경로> [이름] [출처설명]
#   skill-intake.sh seal <이름>                         (사람 전용 — 터미널에서 직접)
#   skill-intake.sh promote <이름> --via <rebuild|extract|sandbox> [--by <검증자>]
#   skill-intake.sh list | reject <이름>
set -u
DIR="$HOME/.claude/tools/skillscan"
SCAN="$DIR/skillscan.py"
DYN="$DIR/dyntrace.py"
INTAKE="$HOME/.claude/skill-intake"
SKILLS="$HOME/.claude/skills"
QDIR="$HOME/.claude/skillscan-quarantine"
PROV="$INTAKE/PROVENANCE.tsv"
HDR="$(printf 'name\tstatus\tsource\tdate\tvia\tby\ttree')"
mkdir -p "$INTAKE" "$QDIR"
if [ ! -f "$PROV" ]; then
  printf '%s\n' "$HDR" > "$PROV"
elif [ "$(head -1 "$PROV")" != "$HDR" ]; then
  # 6열 → 7열 헤더 이관(기존 행은 그대로, 빈 7열로 읽힘)
  { printf '%s\n' "$HDR"; tail -n +2 "$PROV"; } > "$PROV.tmp.$$" && mv "$PROV.tmp.$$" "$PROV"
fi
TS="$(date +%FT%H:%M:%S)"
# 자동 로드되는 지시 파일 — 정독 중 세션에 끌려 들어오지 않게 수령 시 이름을 바꾼다
AUTOLOAD_NAMES='CLAUDE.md CLAUDE.local.md'

prov() { printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "${3:--}" "$TS" "${4:--}" "${5:--}" "${6:--}" >> "$PROV"; }

valid_name() {
  case "$1" in
    ""|.|..|*..*|-*) return 1;;
  esac
  printf '%s' "$1" | grep -Eq '^[A-Za-z0-9._-]{1,120}$'
}

# 결정론적 트리해시(상대경로·정렬, 심링크 행 + 실행 권한 비트 포함)
tree_hash() { (cd "$1" && { find . -type f -exec sh -c 'for f; do printf "%s %s\n" "$(shasum "$f" | cut -c1-40)" "$f"; [ -x "$f" ] && printf "X %s\n" "$f"; done' _ {} + ; \
  find . -type l -exec sh -c 'for l; do printf "L %s -> %s\n" "$l" "$(readlink "$l")"; done' _ {} + ; } \
  | LC_ALL=C sort | shasum | cut -c1-16); }

symlink_gate() {
  python3 -I - "$1" <<'PY'
import os, sys
root = os.path.realpath(sys.argv[1])
bad = 0
for dp, dns, fns in os.walk(root):
    for n in dns + fns:
        p = os.path.join(dp, n)
        if os.path.islink(p):
            t = os.path.realpath(p)
            inside = t == root or t.startswith(root + os.sep)
            if not inside or not os.path.exists(t):
                print(f"  ⛔ 심링크 이탈/깨짐: {p} -> {os.readlink(p)} (해석: {t})")
                bad = 1
sys.exit(bad)
PY
}

# 자동 로드 지시 파일 무력화(이름 변경). 바꾼 개수를 출력.
neutralize_autoload() {
  local d="$1" n=0 f
  for nm in $AUTOLOAD_NAMES; do
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      mv "$f" "$f.intake-disabled" && n=$((n+1)) && echo "  🔇 자동 로드 파일 무력화: ${f#$d/} → .intake-disabled"
    done < <(find "$d" -type f -name "$nm" 2>/dev/null)
  done
  return 0
}
count_autoload() { local n=0; for nm in $AUTOLOAD_NAMES; do n=$((n + $(find "$1" -name "$nm" 2>/dev/null | wc -l))); done; echo $n; }

# 사람 확인: 비대화형·에이전트 실행 거부. $1=이름, $2..=사유 목록
require_human() {
  local name="$1"; shift
  echo "── 사람 확인 필요 ──"
  for r in "$@"; do echo "  • $r"; done
  if [ ! -t 0 ] || [ ! -t 1 ]; then
    echo "⛔ 비대화형 실행 — 사용자가 터미널에서 직접 실행해야 한다."; return 1
  fi
  if [ -n "${CLAUDECODE:-}" ]; then
    echo "⛔ 에이전트 세션(CLAUDECODE) 안에서는 승인할 수 없다 — 별도 터미널에서 실행."; return 1
  fi
  local p=$$ c i
  for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
    p="$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' ')"; [ -n "$p" ] && [ "$p" -gt 1 ] || break
    c="$(ps -o comm= -p "$p" 2>/dev/null)"; c="${c##*/}"
    if [ "$c" = "claude" ]; then echo "⛔ 상위 프로세스에 claude CLI — 에이전트 경유 승인 거부."; return 1; fi
  done
  printf '위 사유를 확인했으면 스킬 이름(%s)을 그대로 입력: ' "$name"
  local ans; read -r ans
  [ "$ans" = "$name" ] || { echo "❌ 불일치 — 중단"; return 1; }
  return 0
}

# strict 정적 검사. 결과를 $2(json)에 쓰고, 실패면 1 반환(fail-closed)
static_scan() {
  local d="$1" out="$2" rc
  python3 "$SCAN" "$d" --strict --json "$out" >/dev/null 2>&1; rc=$?
  case "$rc" in 0|1|2) ;; *) echo "  ❌ skillscan 비정상 종료(rc=$rc)"; return 1;; esac
  python3 -I - "$out" <<'PY' || return 1
import json, sys
try:
    j = json.load(open(sys.argv[1]))
    assert isinstance(j.get("scanned_files"), int) and "counts" in j and "coverage" in j
except Exception as e:
    print(f"  ❌ skillscan 결과 판독 실패: {type(e).__name__}"); sys.exit(1)
PY
}
scan_field() { python3 -I -c "import json,sys;j=json.load(open(sys.argv[1]));c=j['counts'];cv=j['coverage'];print({'H':c.get('HIGH',0),'M':c.get('MED',0),'L':c.get('LOW',0),'S':j['scanned_files'],'U':len(cv['unscanned']),'UX':cv['unscanned_exec']}[sys.argv[2]])" "$1" "$2"; }
show_scan() {
  python3 -I -c "
import json,sys
j=json.load(open(sys.argv[1]));c=j['counts'];cv=j['coverage']
print(f\"  정적: 파일 {j['scanned_files']}개 검사 · HIGH={c.get('HIGH',0)} MED={c.get('MED',0)} LOW={c.get('LOW',0)} · 미검사 {len(cv['unscanned'])}개(실행 바이너리 {cv['unscanned_exec']})\")
for f in j['findings'][:25]: print(f\"   [{f['severity']}] {f['rule']} {f['file']}:{f['line']}  {f['snippet'][:90]}\")
for u in cv['unscanned'][:15]: print(f\"   (미검사) {u['file']} [{u['reason']}]{' ⚠️실행' if u.get('exec') else ''}\")
" "$1"
}

# dyntrace rc=1 은 '.py 없음'이지만 파이썬이 예외로 죽어도 1 이 나온다 → .py 가 실제로 있으면 통과로 보지 않는다
# (2026-12-05 windows 이식 세션 0001 발견, main 역반영)
has_py() { [ -n "$(find "$1" \( -name .git -o -name node_modules -o -name __pycache__ -o -name .venv -o -name venv -o -name site-packages \) -prune -o -type f -name '*.py' -print 2>/dev/null | head -1)" ]; }

latest_field() { awk -F'\t' -v n="$1" -v s="$2" -v k="$3" '$1==n && $2==s && $k!="-" && $k!=""{v=$k} END{print v}' "$PROV"; }

case "${1:-}" in
  receive)
    SRC="${2:?소스경로 필요}"; NAME="${3:-$(basename "$SRC")}"; SRCDESC="${4:-unspecified}"
    valid_name "$NAME" || { echo "❌ 이름 형식 거부: '$NAME' (영문·숫자·._- 1~120자, .. 금지)"; exit 1; }
    [ -e "$SRC" ] || { echo "❌ 소스 없음: $SRC"; exit 1; }
    DEST="$INTAKE/$NAME"
    [ -e "$DEST" ] && { echo "❌ 이미 intake에 존재: $DEST (reject 후 재시도)"; exit 1; }
    COMMIT=""
    if git -C "$SRC" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      COMMIT="$(git -C "$SRC" rev-parse HEAD 2>/dev/null)"
      [ -n "$(git -C "$SRC" status --porcelain 2>/dev/null)" ] && COMMIT="$COMMIT+dirty"
    fi
    cp -R "$SRC" "$DEST"
    echo "📥 격리완료: $DEST  (출처: $SRCDESC${COMMIT:+ @ $COMMIT})"
    neutralize_autoload "$DEST"
    echo "── 기계 0차검증(symlink gate) ──"
    if ! symlink_gate "$DEST"; then
      prov "$NAME" "PENDING" "$SRCDESC${COMMIT:+@$COMMIT}" "-" "-" "-"
      echo "❌ 수령거부: 트리 밖/깨진 심링크 — 폐기: skill-intake.sh reject $NAME"; exit 5
    fi
    echo "  ✅ 심링크 이탈 없음"
    RH="$(tree_hash "$DEST")"
    prov "$NAME" "PENDING" "$SRCDESC${COMMIT:+@$COMMIT}" "-" "-" "$RH"
    echo "  수령 트리해시: $RH"
    rc=0
    echo "── 기계 1차검증(skillscan --strict: 전 파일 정적 IOC) ──"
    SJ="$(mktemp -t intake_scan.XXXXXX)"
    if static_scan "$DEST" "$SJ"; then
      show_scan "$SJ"
      [ "$(scan_field "$SJ" H)" -gt 0 ] && rc=2
    else
      echo "  ⚠️ 정적 검사 미판정 — 승격 불가 상태"; rc=6
    fi
    rm -f "$SJ"
    echo
    echo "── 기계 2차검증(dyntrace: OS 샌드박스 + audit-hook) ──"
    python3 "$DYN" "$DEST" --timeout 12; drc=$?
    case "$drc" in
      0) ;;
      1) if has_py "$DEST"; then echo "  ⚠️ dyntrace rc=1 인데 .py 가 있음 — 비정상 종료로 봄(미판정)"; [ $rc -lt 3 ] && rc=4; fi ;;
      3) rc=3 ;;
      4) echo "  ⚠️ 동적 검사 미판정(시간초과·강제종료·로드실패 등) — 승격 시 사람 확인 필요"; [ $rc -lt 3 ] && rc=4 ;;
      *) echo "  ⚠️ dyntrace 비정상 종료(rc=$drc)"; [ $rc -lt 3 ] && rc=4 ;;
    esac
    echo
    echo "── 기계 3차검증(inject-detect L1, 승격 시 BLOCK=사람 확인) ──"
    if [ -f "$HOME/.claude/tools/inject-detect/scan_path.py" ]; then
      python3 "$HOME/.claude/tools/inject-detect/scan_path.py" "$DEST" 2>/dev/null || echo "  (inject-detect 실행오류)"
    else echo "  (inject-detect 미설치 — 스킵)"; fi
    echo
    echo "── 기계 4차검증(skill-guard 섀도) ──"
    if [ -f "$HOME/.claude/tools/skill-guard/skill-guard.py" ]; then
      HF_HUB_DISABLE_PROGRESS_BARS=1 python3 "$HOME/.claude/tools/skill-guard/skill-guard.py" "$DEST" --mode shadow 2>/dev/null \
        || echo "  (skill-guard 실행오류 — 승격 시 재판정)"
    else echo "  (skill-guard 미설치 — 스킵)"; fi
    echo
    echo "── 품질 진단(skill-audit substance) ──"
    if [ -f "$HOME/.claude/tools/skill-audit/skill-audit.py" ]; then
      python3 "$HOME/.claude/tools/skill-audit/skill-audit.py" "$DEST" --quality-only 2>/dev/null || echo "  (skill-audit 실행오류)"
    fi
    echo
    echo "── 사람검증 체크리스트(Claude 정독 필수) ──"
    echo "  □ 자연어 지시층: 은닉·정체성파일 접근·인젝션(한국어 포함)"
    echo "  □ 코드층: curl|bash·base64 실행·리버스셸·env 전송·외부 POST"
    echo "  □ 플러그인 구성요소: hooks.json·commands·agents·.mcp.json·설치 스크립트"
    echo "  □ 미검사 파일(바이너리·대용량) 출처·필요성"
    echo "  □ 의존성: venv/바이너리/WASM = 출처고정+해시잠금+샌드박스"
    echo "→ 리빌드 완료 후 사용자가 터미널에서: skill-intake.sh seal $NAME"
    echo "→ 그 다음: skill-intake.sh promote $NAME --via <rebuild|extract|sandbox> --by Claude"
    exit $rc ;;

  seal)
    NAME="${2:?이름 필요}"; valid_name "$NAME" || { echo "❌ 이름 형식 거부"; exit 1; }
    SRCD="$INTAKE/$NAME"
    [ -d "$SRCD" ] || { echo "❌ intake에 없음: $SRCD"; exit 1; }
    [ "$(count_autoload "$SRCD")" -eq 0 ] || { echo "❌ 자동 로드 지시 파일(CLAUDE.md 등)이 다시 생김 — 제거 후 seal"; exit 4; }
    H="$(tree_hash "$SRCD")"
    require_human "$NAME" "정독·리빌드를 마쳤고 현재 내용(tree=$H)을 봉인한다" || exit 7
    printf '%s\n' "$H" > "$INTAKE/.seal.$NAME"
    prov "$NAME" "SEALED" "-" "-" "human" "$H"
    echo "🔏 봉인: $NAME tree=$H — 이후 내용 변경시 promote 거부"
    exit 0 ;;

  promote)
    NAME="${2:?이름 필요}"; VIA=""; BY="Claude"
    valid_name "$NAME" || { echo "❌ 이름 형식 거부"; exit 1; }
    shift 2
    while [ $# -gt 0 ]; do case "$1" in
      --via) VIA="${2:-}"; shift 2;; --by) BY="${2:-}"; shift 2;; *) shift;; esac; done
    case "$VIA" in rebuild|extract|sandbox) ;; *) echo "❌ --via 는 rebuild|extract|sandbox 중 하나"; exit 1;; esac
    SRCD="$INTAKE/$NAME"
    [ -d "$SRCD" ] || { echo "❌ intake에 없음: $SRCD"; exit 1; }
    [ -e "$SKILLS/$NAME" ] && { echo "❌ skills/$NAME 이미 존재"; exit 1; }
    echo "── 봉인해시 대조(TOCTOU 게이트) ──"
    SEALF="$INTAKE/.seal.$NAME"
    [ -f "$SEALF" ] || { echo "❌ 승격거부: 봉인 없음 — 사용자가 터미널에서 'skill-intake.sh seal $NAME' 먼저"; exit 4; }
    CUR="$(tree_hash "$SRCD")"; SEALED="$(cat "$SEALF")"
    [ "$CUR" = "$SEALED" ] || { echo "❌ 승격거부: 봉인해시 불일치 (sealed=$SEALED now=$CUR)"; exit 4; }
    echo "  ✅ 봉인 일치: $CUR"
    RH="$(latest_field "$NAME" PENDING 7)"
    if [ "$VIA" = "rebuild" ]; then
      [ -n "$RH" ] || { echo "❌ via=rebuild 인데 수령 해시 기록이 없음(옛 수령분) — extract/sandbox 로 명시하거나 재수령"; exit 4; }
      [ "$RH" != "$CUR" ] || { echo "❌ via=rebuild 인데 수령 때와 내용이 완전히 같음(tree=$CUR) — 리빌드 안 됨"; exit 4; }
    fi
    echo "── 심링크 게이트 · 자동 로드 파일 ──"
    symlink_gate "$SRCD" || { echo "❌ 승격거부: 트리 밖/깨진 심링크"; exit 5; }
    [ "$(count_autoload "$SRCD")" -eq 0 ] || { echo "❌ 승격거부: CLAUDE.md 류 자동 로드 파일 존재"; exit 5; }
    echo "  ✅ 이상 없음"
    REASONS=()
    echo "── 승격 전 정적 재검증(--strict, fail-closed) ──"
    SJ="$(mktemp -t intake_promote.XXXXXX)"
    static_scan "$SRCD" "$SJ" || { rm -f "$SJ"; echo "❌ 승격거부: 정적 검사 결과 없음/비정상 — 통과로 간주하지 않음"; exit 6; }
    show_scan "$SJ"
    HIGH="$(scan_field "$SJ" H)"; MED="$(scan_field "$SJ" M)"; LOW="$(scan_field "$SJ" L)"; UX="$(scan_field "$SJ" UX)"; UN="$(scan_field "$SJ" U)"
    rm -f "$SJ"
    [ "$HIGH" -gt 0 ] && { echo "❌ 승격거부: 정적 HIGH=$HIGH. 리빌드로 제거 후 재시도."; exit 2; }
    [ "$MED" -gt 0 ] && REASONS+=("정적 MED ${MED}건(위 목록) 수용")
    [ "$UX" -gt 0 ] && REASONS+=("검사 못 한 실행 바이너리 ${UX}개 수용(출처·해시 확인했음)")
    [ "$UN" -gt "$UX" ] && REASONS+=("검사 못 한 비실행 파일 $((UN-UX))개 수용")
    echo "── 승격 전 동적 재검증(dyntrace 샌드박스) ──"
    python3 "$DYN" "$SRCD" --timeout 12; DRC=$?
    case "$DRC" in
      0) ;;
      1) if has_py "$SRCD"; then echo "❌ 승격거부: dyntrace rc=1 인데 .py 가 있음(비정상 종료)"; exit 3; fi ;;
      3) echo "❌ 승격거부: 동적 HIGH (네트워크/프로세스/민감파일/감시 우회)"; exit 3 ;;
      4) REASONS+=("동적 검사 미판정(시간초과·강제종료·로드실패) 수용") ;;
      *) echo "❌ 승격거부: dyntrace 비정상 종료(rc=$DRC)"; exit 3 ;;
    esac
    echo "── 승격 전 inject-detect L1 ──"
    INJ_L1="미설치"; INJ_L2="미실행(--semantic)"
    if [ -f "$HOME/.claude/tools/inject-detect/scan_path.py" ]; then
      INJOUT="$(python3 "$HOME/.claude/tools/inject-detect/scan_path.py" "$SRCD" 2>&1)"; IRC=$?
      printf '%s\n' "$INJOUT" | tail -15
      if [ $IRC -ne 0 ] && ! printf '%s' "$INJOUT" | grep -q 'L1(regex)='; then
        INJ_L1="오류"; REASONS+=("인젝션 검사 실행 오류(rc=$IRC) 수용")
      elif printf '%s' "$INJOUT" | grep -q "신호 없음"; then INJ_L1=0
      else
        INJ_L1="$(printf '%s' "$INJOUT" | sed -nE 's/.*L1\(regex\)=([0-9]+).*/\1/p' | tail -1)"; INJ_L1="${INJ_L1:-?}"
      fi
      printf '%s' "$INJOUT" | grep -q "BLOCK" && REASONS+=("인젝션 검사 BLOCK 등급 신호 수용")
    fi
    echo "── 승격 전 skill-guard(능동, 판정불가=사람 확인) ──"
    if [ -f "$HOME/.claude/tools/skill-guard/skill-guard.py" ]; then
      HF_HUB_DISABLE_PROGRESS_BARS=1 python3 "$HOME/.claude/tools/skill-guard/skill-guard.py" "$SRCD" --mode active >/dev/null 2>&1; GRC=$?
      case "$GRC" in
        0) echo "  ✅ benign" ;;
        2) echo "  🔴 MAL"; REASONS+=("skill-guard 악성 판정(MAL) 수용 — 모델 오탐이라고 판단") ;;
        *) echo "  ⚠️ 판정불가(rc=$GRC)"; REASONS+=("skill-guard 판정불가(rc=$GRC) 수용") ;;
      esac
    fi
    if [ ${#REASONS[@]} -gt 0 ]; then
      require_human "$NAME" "${REASONS[@]}" || { echo "❌ 승격거부: 사람 확인 없음"; exit 7; }
    fi
    echo "── 승격 직전 트리해시 재대조(검사 중 변조 차단) ──"
    NOW="$(tree_hash "$SRCD")"
    [ "$NOW" = "$SEALED" ] || { echo "❌ 승격거부: 검사 도중 내용 변경 (sealed=$SEALED now=$NOW)"; exit 4; }
    echo "  ✅ $NOW"
    mv "$SRCD" "$SKILLS/$NAME"
    rm -f "$SEALF"
    prov "$NAME" "PROMOTED" "-" "$VIA" "$BY" "$NOW"
    echo "✅ 승격: skills/$NAME  (방식: $VIA, 검증: $BY, HIGH=0, tree=$NOW)"
    SRCLINE="$(awk -F'\t' -v n="$NAME" '$1==n && $3!="-"{s=$3} END{print s}' "$PROV")"
    TPL="$DIR/references/skillcard.template.md"; OUT="$SKILLS/$NAME/CARD.md"
    if [ -f "$TPL" ]; then
      SRCS="$(printf '%s' "${SRCLINE:-❓}" | tr -d '\n' | sed 's/[&|]/ /g')"
      case "$DRC" in 0) DS="ok(샌드박스 추적완료)";; 1) DS="n/a(.py 없음)";; 4) DS="미판정(사람 수용)";; *) DS="?";; esac
      sed -e "s|{{NAME}}|$NAME|g" -e "s|{{OWNER}}|❓[VERIFY]|g" -e "s|{{SOURCE}}|$SRCS|g" \
          -e "s|{{LICENSE}}|❓[VERIFY]|g" -e "s|{{TREE_HASH}}|$NOW (tree_hash, CARD.md 제외 전)|g" -e "s|{{DATE}}|$TS|g" \
          -e "s|{{STATUS}}|PROMOTED|g" -e "s|{{VIA}}|$VIA|g" -e "s|{{BY}}|$BY|g" \
          -e "s|{{H}}|$HIGH|g" -e "s|{{M}}|$MED|g" -e "s|{{L}}|$LOW|g" \
          -e "s|{{DYN_EXIT}}|$DS|g" -e "s|{{DYN_VIOL}}|없음|g" \
          -e "s|{{INJ_L1}}|$INJ_L1|g" -e "s|{{INJ_L2}}|$INJ_L2|g" -e "s|{{HUMAN}}|${#REASONS[@]}건 사람 수용|g" \
          -e "s|{{USECASE}}|❓|g" -e "s|{{RISKS}}|❓|g" \
          -e "s|{{EXPORT}}|❓ 수출통제 규정/수출통제 규정 저촉여부|g" -e "s|{{BOUNDARY}}|❓|g" \
          "$TPL" > "$OUT"
      echo "  🪪 카드 생성: $OUT"
    fi
    exit 0 ;;

  reject)
    NAME="${2:?이름 필요}"; valid_name "$NAME" || { echo "❌ 이름 형식 거부"; exit 1; }
    SRCD="$INTAKE/$NAME"
    [ -d "$SRCD" ] || { echo "❌ intake에 없음"; exit 1; }
    mv "$SRCD" "$QDIR/${NAME}.rejected.$(date +%s)"
    rm -f "$INTAKE/.seal.$NAME"
    prov "$NAME" "REJECTED"
    echo "🗑️  폐기→quarantine: $NAME"; exit 0 ;;

  verify)
    # 승격된 스킬이 승격 당시 그대로인지 대조(CARD.md 생성분 제외)
    NAME="${2:?이름 필요}"; valid_name "$NAME" || { echo "❌ 이름 형식 거부"; exit 1; }
    D="$SKILLS/$NAME"; [ -d "$D" ] || { echo "❌ skills/$NAME 없음"; exit 1; }
    WANT="$(latest_field "$NAME" PROMOTED 7)"
    [ -n "$WANT" ] || { echo "⚠️ 장부에 승격 해시 없음(2026-12-05 이전 승격분)"; exit 1; }
    T="$(mktemp -d)"; cp -R "$D" "$T/x"; rm -f "$T/x/CARD.md"; NOW="$(tree_hash "$T/x")"; rm -rf "$T"
    [ "$NOW" = "$WANT" ] && { echo "✅ 승격 당시 그대로: $NOW"; exit 0; } || { echo "❌ 승격 후 변경됨: 장부=$WANT 현재=$NOW"; exit 2; } ;;

  list)
    echo "=== INTAKE 현황 ($INTAKE) ==="
    ls -1 "$INTAKE" 2>/dev/null | grep -v PROVENANCE || echo "(비어있음)"
    echo; echo "=== PROVENANCE (최근 10) ==="
    tail -10 "$PROV" | column -t -s "$(printf '\t')" 2>/dev/null || tail -10 "$PROV"
    exit 0 ;;

  *)
    echo "용법: skill-intake.sh {receive <소스> [이름] [출처] | seal <이름> | promote <이름> --via <rebuild|extract|sandbox> [--by 검증자] | verify <이름> | reject <이름> | list}"
    exit 1 ;;
esac
