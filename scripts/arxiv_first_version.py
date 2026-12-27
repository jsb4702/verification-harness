"""arXiv 이전 판(v1~)의 제목·저자 덧붙이기 — cite_lookup.lookup_arxiv 전용 보조 모듈.

왜(2026-12-26 시험): 2505.04171 은 개정판에서 제목이 바뀌고 저자 한 명이 빠졌다. 초판을 보고 쓴
진짜 인용을 최신판하고만 대조해 거짓반증했다. 처음엔 초판만 덧붙였는데, 2404.17153 처럼
중간 판(초판 제목 + 늘어난 저자)을 인용한 경우를 놓쳐서 이전 판 전부를 한 번의 요청으로 받는다.
판정은 호출측(citation-verify.js 규칙)이 한다.

더하는 필드
  raw_version        최신판 번호
  raw_earlier        [{version, title, authors}] — 최신판과 제목이나 저자가 다른 이전 판만. 전부 같으면 []
  raw_earlier_error  이전 판을 못 받았거나 일부만 받음 → 호출측은 불일치를 반증으로 단정하지 않는다

fetch 는 호출측이 넘긴다(반환 = (본문, 상태)). 실패해도 최신판 결과는 그대로 둔다.
"""
import html
import re
import time
import urllib.parse

API = "https://export.arxiv.org/api/query"
PAUSE_S = 3  # arXiv API 연속 호출 간격


def _clean(s):
    return html.unescape(re.sub(r"\s+", " ", s).strip())


def _meta(entry):
    t = re.search(r"<title>(.*?)</title>", entry, re.S)
    return (_clean(t.group(1)) if t else "",
            [_clean(a) for a in re.findall(r"<author>\s*<name>(.*?)</name>", entry, re.S)])


def entry_version(entry):
    """<id>http://arxiv.org/abs/2505.04171v2</id> → ("2505.04171", 2). 없으면 (None, None)."""
    m = re.search(r"<id>\s*https?://arxiv\.org/abs/(\S+?)v(\d+)\s*</id>", entry)
    return (m.group(1), int(m.group(2))) if m else (None, None)


def add_first_version(result, entry, requested_id, fetch, sleep=time.sleep):
    """result(확정된 최신판 조회 결과)에 이전 판 정보를 더해 돌려준다."""
    base, ver = entry_version(entry)
    if ver is None:
        return result
    result["raw_version"] = ver
    if ver < 2 or re.search(r"v\d+$", requested_id):
        return result  # 이전 판이 없거나, 인용이 특정 판을 지목함
    want = range(1, ver)
    got = {}
    try:
        sleep(PAUSE_S)
        ids = ",".join(f"{base}v{v}" for v in want)
        body, _ = fetch(f"{API}?max_results={ver}&id_list={urllib.parse.quote(ids)}")
        for e in re.findall(r"<entry>(.*?)</entry>", body, re.S):  # 응답 순서는 보장되지 않는다
            b, v = entry_version(e)
            title, authors = _meta(e)
            if b == base and v in want and title and authors:
                got[v] = {"version": v, "title": title, "authors": authors}
        missing = [v for v in want if v not in got]
        if missing:
            result["raw_earlier_error"] = f"이전 판 못 받음: {missing}"
    except Exception as ex:
        result["raw_earlier_error"] = f"이전 판 조회실패: {ex}"
    latest = _meta(entry)
    result["raw_earlier"] = [got[v] for v in sorted(got) if (got[v]["title"], got[v]["authors"]) != latest]
    return result
