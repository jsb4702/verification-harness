# 교차검증 실행법
언제 하는지는 CLAUDE.md 절대게이트가 정하고, 여기는 어떻게 부르는지를 적는다.

- **순서**: 민감 여부부터 정한다. 민감건은 복잡도와 무관하게 `sensitive:true` 없이는 어떤 검증도 부르지 않는다.
- 안전임계 결론 또는 사용자 "환각 아니냐"(G6) → **agy Skill 검증모드 이종 교차검증**(턴당 1회, 구독 CLI 경유 외부 모델). **민감건은 agy 금지** → `parallel-verify` `args:{sensitive:true}`(로컬 Hermes+qwen3). 복잡 설계판단은 `Workflow({scriptPath:"~/.claude/workflows/safety-parallel.js"})` 우선 — 민감건이면 여기에도 `args:{sensitive:true}` 를 넣는다. 넣지 않으면 안쪽에서 부르는 `parallel-verify` 가 외부 모델(agy·cdx)을 쓴다.
- 다중 사실주장 검증, 또는 **답의 뼈대인 인과/메커니즘 주장이 🟡↓·비민감(이종반박)** → `Workflow({scriptPath:"~/.claude/workflows/parallel-verify.js"})` (기본 3계열=agy+로컬 Hermes+cdx — 계보가 서로 달라 탈상관 성립. 민감건은 args:{sensitive:true}로 외부 슬롯 전량 자동 차단→로컬 2계열 Hermes+qwen3만, allow_cdx:false로 수동 제외 가능).
- 다중 인용(DOI·풀PN·규격·arXiv 2건↑) 직후 또는 "이 인용들 진짜냐" → `Workflow({scriptPath:"~/.claude/workflows/citation-verify.js"})` (병렬 실조회·문제 인용만 반환·G4 회피→확정 격상·args:{citations:[{type,value,claimed}]}). 단발 1건은 `pn-verify` Skill.
