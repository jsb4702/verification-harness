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
newhash=""
if [ "$1" = "--if-changed" ]; then
  newhash="$(find "${targets[@]}" -type f \
      ! -path '*/.venv/*' ! -path '*/site-packages/*' ! -path '*/node_modules/*' ! -path '*/.git/*' \
      -exec stat -f '%m %z %N' {} + 2>/dev/null | sort | shasum | cut -d' ' -f1)"
  oldhash="$(cat "$HASHFILE" 2>/dev/null)"
  if [ "$newhash" = "$oldhash" ]; then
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
