#!/usr/bin/env python3
"""stp-analyzer 로컬 서버 — WASM brotli 사전압축 서빙 + 네이티브 분석 API.

`python3 -m http.server` 대체:
- `.wasm` 요청에 `.wasm.br`가 있고 클라이언트가 br 지원하면 Content-Encoding: br 전송.
- `/native/*` — 대형 STEP(브라우저 WASM 힙 2GB 초과) 네이티브 OCC 분석 API.
  파일은 localhost 밖으로 안 나감(127.0.0.1 바인딩 — LAN 노출 수리 2026-07-21).

사용: python3 br_server.py [PORT]   (기본 8742, root=$HOME)
"""
import http.server
import json
import os
import sys
import tempfile
import threading
import urllib.parse

ROOT = os.path.expanduser("~")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8742
# 앱 전용 경로분석 토큰 (argv[2]) — 미지정 시 /native/analyze_path 비활성 (기존 인스턴스 무영향)
APP_TOKEN = sys.argv[2] if len(sys.argv) > 2 else None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _self_sha():
    import hashlib
    try:
        with open(os.path.abspath(__file__), 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


# 세션 0001-perf: 다시 열기 캐시 열쇠에 넣는 이 서버의 소스 해시 — 뜰 때 잰 값(실행 중 파일이 바뀌어도 돌고 있는 코드와 맞게)
BR_SRC_SHA = _self_sha()


def _static_ok(rp):
    """정적 서빙 허용 판정(정규화 실경로 rp) — 허용목록 안이거나 STP_DEV=1."""
    if os.environ.get("STP_DEV") == "1":      # '0'도 truthy이던 것 수리 — 정확히 "1"만
        return True
    allow_roots = [os.path.realpath(os.path.join(ROOT, x))
                   for x in ("stp-analyzer.html", "stp-worker.js", "favicon.ico", "stp-assets")]
    return any(rp == r or rp.startswith(r + os.sep) for r in allow_roots)


# 세션 0003: 색·트리 캐시의 코드 판(wtag) — 페이지 옆 워커·리더 파일 해시. (실경로·크기·수정 시각·inode) 가 같으면 다시 안 잼.
_WTAG_MEMO = {}
_WTAG_FILES = ("stp-worker.js", "stp-assets/occt-import-js.js", "stp-assets/occt-import-js.wasm")
MAX_COLORS = 32 * 1048576                   # /native/colors 본문 상한(면 수십만 개)

_native_lock = threading.Lock()
_native_ses = None          # native_analyze.Session — 마지막 분석 1건 상주(완료본)
_native_uploading = False   # 업로드 중 예약플래그 (락은 짧게, 업로드는 락 밖)
# 면 검사 작업 1건 상주 — 번호(job)로 결과 결박. 검사는 분석과 동시에 돌리지 않는다.
_check = dict(job=0, status=dict(stage='대기', done=True, error=None, job=0), result=None)


def _check_busy():
    return not _check['status'].get('done')


def _start_check(fn, cleanup=None):
    """fn(st) → 결과 dict. 호출측이 _native_lock 안에서 busy 검사 후 부른다."""
    _check['job'] += 1
    job = _check['job']
    st = dict(stage='면 검사 시작', done=False, error=None, job=job)
    _check['status'], _check['result'] = st, None

    def run():
        try:
            res = fn(st)
            res['job'] = job
            if _check['job'] == job:
                _check['result'] = res
            st['stage'] = f'면 검사 완료 ({res.get("elapsed", 0) / 1000:.1f}s)'
        except Exception as e:
            st['error'] = f'{type(e).__name__}: {e}'
        finally:
            st['done'] = True
            if cleanup:
                cleanup()

    threading.Thread(target=run, daemon=True).start()
    return job


def _start_native_path(tmp: str, unlink: bool = True, fname=None):
    """디스크의 파일로 분석 스레드 시작. busy 검사는 호출측 락 안에서.
    unlink=True(업로드 임시파일)만 분석 후 삭제 — 경로분석(원본)은 보존."""
    global _native_ses
    import native_analyze
    ses = native_analyze.Session()
    ses.fname = fname                          # 세션 0001-perf: 캐시 목록에 남길 원래 파일 이름
    ses.status['stage'] = '파일 수신 완료 · 분석 시작'
    _native_ses = ses

    def run():
        native_analyze.analyze(tmp, ses)
        if unlink:
            try:
                os.unlink(tmp)                 # 분석 후 임시파일 즉시 삭제
            except OSError:
                pass

    threading.Thread(target=run, daemon=True).start()


class BrHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=ROOT, **k)

    def log_message(self, *a):               # 대형 버퍼 GET 로그 소음 억제
        pass

    def _host_ok(self):
        # DNS rebinding 가드 — 루프백 바인딩이어도 Host가 외부 도메인이면 거부
        raw = (self.headers.get("Host") or "").strip().lower()
        if raw.startswith("["):                       # [::1]:8742 형태 (검수 지적: 파싱 수리)
            h = raw[1:raw.index("]")] if "]" in raw else raw
        else:
            h = raw.split(":")[0]
        return h in ("127.0.0.1", "localhost", "::1")

    # ---- 공통 응답 ----
    def _send_all(self, data):
        """세션 0015(2026-11-28): 본문을 1 MB 씩 socket.send 로. 배 전체(면 44.9만) meta 58 MB 를 sendall 한 번에 보내면
        macOS 루프백이 ENOBUFS(Errno 55 'No buffer space available')로 거절해 연결이 끊기고 페이지는 'Load failed' 였다.
        send 는 보낸 만큼만 돌려주고 실패하면 아무것도 안 보낸 것이라 그 자리부터 다시 보내면 된다(sendall 은 일부 보낸 뒤 실패할 수 있어 재시도 불가).
        ENOBUFS·EAGAIN 은 잠깐 쉬었다 다시(연속 300번 = 약 1분까지)."""
        import errno
        import time
        mv = memoryview(data)
        n, i, tries = len(mv), 0, 0
        sock = self.connection
        while i < n:
            try:
                i += sock.send(mv[i:i + 1048576])
                tries = 0
            except OSError as e:
                if e.errno not in (errno.ENOBUFS, errno.EAGAIN) or tries >= 300:
                    raise
                tries += 1
                time.sleep(min(0.005 * tries, 0.2))

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        try:
            self.end_headers()
            self._send_all(body)
        except (BrokenPipeError, ConnectionResetError):
            pass                                   # 세션 0015: 페이지가 10 s 넘게 기다리다 끊은 상태 질의 — 소음 줄임

    def _bytes(self, data: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        try:
            self.end_headers()
            self._send_all(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_br(self, br_path):
        try:
            with open(br_path, "rb") as f:
                data = f.read()
        except OSError:
            return False
        self.send_response(200)
        self.send_header("Content-Type", "application/wasm")
        self.send_header("Content-Encoding", "br")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=31536000")
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass
        return True

    def _colors_wtag(self, page):
        """세션 0003: 페이지(location.pathname, 퍼센트 인코딩 그대로)가 부르는 워커·occt-import-js 의 해시 →
        '워커-리더js-리더wasm' 16자씩. 정적 서빙과 같은 경로 풀이(translate_path)·허용목록을 지나야 함, 아니면 None."""
        import hashlib
        try:
            if not isinstance(page, str) or not page.startswith("/") or "?" in page or "#" in page:
                return None
            base = os.path.dirname(self.translate_path(page))
            out = []
            for rel in _WTAG_FILES:
                rp = os.path.realpath(os.path.join(base, rel))
                if not _static_ok(rp):
                    return None
                st = os.stat(rp)
                k = (rp, st.st_size, st.st_mtime_ns, st.st_ino)
                h = _WTAG_MEMO.get(k)
                if h is None:
                    with open(rp, "rb") as f:
                        h = hashlib.file_digest(f, "sha256").hexdigest()[:16]
                    _WTAG_MEMO[k] = h
                out.append(h)
            return "-".join(out)
        except (OSError, ValueError):
            return None

    # ---- 네이티브 API ----
    MAX_UPLOAD = 4 * 1024 ** 3               # 4GB 상한 (디스크 폭주 가드)
    MAX_JSON = 1048576                       # 측정류 body 1MB 상한

    def do_POST(self):
        try:
            self._do_post()
        except Exception as e:               # malformed 입력이 핸들러 스레드 죽이지 않게 (검수 지적)
            try:
                self._json(dict(error=f'{type(e).__name__}: {e}'), 400)
            except Exception:
                pass

    def _do_post(self):
        if not self._host_ok():
            self._json(dict(error="forbidden host"), 403)
            return
        try:
            n = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            self._json(dict(error='Content-Length 형식 오류'), 400)
            return
        if self.path == "/native/analyze":
            # 락은 busy검사+예약만 — 업로드 스트리밍 동안 락 미보유 (stalled client 점유 방지)
            global _native_uploading
            with _native_lock:
                if _native_uploading or (_native_ses is not None and not _native_ses.status.get('done')):
                    self._json(dict(error='busy — 이전 분석 진행 중(세션 1개 정책), 완료 후 재시도'), 409)
                    return
                if n <= 0:
                    self._json(dict(error='Content-Length 필요(청크 전송 미지원)'), 411)
                    return
                if n > self.MAX_UPLOAD:
                    self._json(dict(error=f'{n}B > 상한 {self.MAX_UPLOAD}B'), 413)
                    return
                _native_uploading = True
            try:
                # 청크 스트리밍 수신 → 임시파일 직행 (전량 RAM 적재 제거)
                fd, tmp = tempfile.mkstemp(suffix='.step', prefix='stp_native_')
                remain = n
                try:
                    with os.fdopen(fd, 'wb') as f:
                        while remain > 0:
                            chunk = self.rfile.read(min(8 * 1048576, remain))
                            if not chunk:
                                break
                            f.write(chunk)
                            remain -= len(chunk)
                except OSError:
                    remain = -1
                if remain != 0:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    self._json(dict(error=f'수신 불완전 (잔여 {remain}B)'), 400)
                    return
                # 세션 0001-perf: 페이지가 파일 이름을 encodeURIComponent 로 보냄(머리글 값은 ASCII 만 됨 — 한글 이름이면 요청이 안 나가던 것)
                try:
                    fname = urllib.parse.unquote(self.headers.get("X-Filename") or "") or None
                except Exception:
                    fname = None
                with _native_lock:
                    _start_native_path(tmp, fname=fname)
                self._json(dict(ok=True, size=n, sid=_native_ses.sid))
            finally:
                with _native_lock:
                    _native_uploading = False
            return
        if self.path == "/native/analyze_path":
            # 앱 전용: 로컬 경로 직접분석 (업로드 생략 — 대형파일 더블클릭 경로).
            # 토큰은 앱↔서버 프로세스만 공유(페이지 미노출), 미설정 서버에선 403.
            if not APP_TOKEN or self.headers.get("X-App-Token") != APP_TOKEN:
                self._json(dict(error='forbidden'), 403)
                return
            if n <= 0:
                self._json(dict(error='Content-Length 필요'), 411)
                return
            if n > self.MAX_JSON:
                self._json(dict(error='body 과대'), 413)
                return
            try:
                preq = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                self._json(dict(error='bad json'), 400)
                return
            rp = os.path.realpath(str(preq.get('path') or ''))
            if not (os.path.isfile(rp) and rp.lower().endswith(('.stp', '.step', '.igs', '.iges'))):
                self._json(dict(error='유효한 .stp/.step/.igs/.iges 경로 아님'), 400)
                return
            with _native_lock:
                if _native_uploading or (_native_ses is not None and not _native_ses.status.get('done')):
                    self._json(dict(error='busy — 이전 분석 진행 중(세션 1개 정책), 완료 후 재시도'), 409)
                    return
                _start_native_path(rp, unlink=False, fname=os.path.basename(rp))
            self._json(dict(ok=True, size=os.path.getsize(rp), sid=_native_ses.sid))
            return
        if self.path.split("?")[0] == "/native/check_upload":
            # 브라우저 엔진으로 연 모델의 면 검사 — 파일을 받아 서버가 직접 읽는다 (분석 세션은 건드리지 않음)
            # 검사 옵션은 본문이 파일이라 쿼리로 받는다: ?smooth=1&ripple=1
            q = dict(kv.split("=", 1) for kv in self.path.partition("?")[2].split("&") if "=" in kv)
            copts = dict(smooth=q.get("smooth") == "1", ripple=q.get("ripple") == "1")
            if n <= 0:
                self._json(dict(error='Content-Length 필요(청크 전송 미지원)'), 411)
                return
            if n > self.MAX_UPLOAD:
                self._json(dict(error=f'{n}B > 상한 {self.MAX_UPLOAD}B'), 413)
                return
            with _native_lock:
                if _check_busy() or _native_uploading or (_native_ses is not None and not _native_ses.status.get('done')):
                    self._json(dict(error='busy — 분석 또는 면 검사 진행 중, 끝난 뒤 다시'), 409)
                    return
                _check['status'] = dict(stage='면 검사 — 파일 받는 중', done=False, error=None, job=_check['job'])
            fd, tmp = tempfile.mkstemp(suffix='.model', prefix='stp_check_')
            remain = n
            try:
                with os.fdopen(fd, 'wb') as f:
                    while remain > 0:
                        chunk = self.rfile.read(min(8 * 1048576, remain))
                        if not chunk:
                            break
                        f.write(chunk)
                        remain -= len(chunk)
            except OSError:
                remain = -1
            if remain != 0:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                _check['status'] = dict(stage='대기', done=True, error=f'수신 불완전 (잔여 {remain}B)', job=_check['job'])
                self._json(dict(error=f'수신 불완전 (잔여 {remain}B)'), 400)
                return
            import native_check

            def _rm():
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            with _native_lock:
                job = _start_check(lambda st: native_check.check_path(tmp, st, copts), cleanup=_rm)
            self._json(dict(ok=True, job=job))
            return
        if self.path == "/native/colors":
            # 세션 0003: 첫 열기 때 페이지가 만든 면 색·소속·구조 트리를 다시 열기 캐시 항목(colors.json)에 — native_analyze.colors_put
            if n <= 0 or n > MAX_COLORS:
                self._json(dict(error='본문 크기'), 413)
                return
            try:
                creq = json.loads(self.rfile.read(n))
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._json(dict(error='bad json'), 400)
                return
            ses = _native_ses
            if (not isinstance(creq, dict) or ses is None or not ses.status.get('done') or ses.status.get('error')
                    or creq.get('sid') != ses.sid):
                self._json(dict(error='세션 교체됨'), 409)
                return
            import native_analyze
            ok, why = native_analyze.colors_put(ses, creq, self._colors_wtag(creq.get('page')))
            self._json(dict(ok=ok, why=why), 200 if ok else 409)
            return
        if n > self.MAX_JSON:
            self._json(dict(error='body 과대'), 413)
            return
        body = self.rfile.read(n) if n else b"{}"
        try:
            req = json.loads(body or b"{}")
        except json.JSONDecodeError:
            self._json(dict(error="bad json"), 400)
            return
        ses = _native_ses
        ok_ses = ses is not None and ses.status.get('done') and not ses.status.get('error')
        # sid 결박: 클라이언트가 보낸 sid와 현 세션 불일치 = 세션 교체됨 (혼합 방지 — 검수 지적)
        want_sid = req.get('sid')
        if ok_ses and want_sid is not None and want_sid != ses.sid:
            self._json(dict(error=f'세션 교체됨 (요청 sid {want_sid} ≠ 현재 {ses.sid}) — 파일 다시 로드'), 409)
            return
        if self.path == "/native/check":
            # 네이티브로 연 모델의 면 검사 — 세션에 남은 형상을 그대로 쓴다
            import native_check
            if not ok_ses or ses.shape is None or ses.meta is None:
                self._json(dict(error="분석 세션 없음"), 409)
                return
            with _native_lock:
                if _check_busy() or _native_uploading:
                    self._json(dict(error='busy — 면 검사 진행 중'), 409)
                    return
                shape, defl = ses.shape, float(ses.meta.get('linDefl') or 0.1)
                diag = float(ses.meta['geom'].get('diag') or 100.0)
                copts = dict(smooth=bool(req.get('smooth')), ripple=bool(req.get('ripple')))
                job = _start_check(lambda st: native_check.run_check(shape, st, defl, diag, copts))
            self._json(dict(ok=True, job=job, sid=ses.sid))
            return
        if self.path == "/native/measure":
            import native_analyze
            if not ok_ses:
                self._json(dict(error="분석 세션 없음"))
                return
            self._json(native_analyze.measure(ses, dict(req["a"]), dict(req["b"])))
        elif self.path == "/native/edgeinfo":
            import native_analyze
            if not ok_ses:
                self._json(dict(error="분석 세션 없음"))
                return
            self._json(native_analyze.edge_info(ses, int(req["id"])))
        elif self.path == "/native/section":      # 단면 — 평면 하나의 정밀 단면선·단면 면·단면 수치 (세션 0000-단면)
            import native_section
            if not ok_ses:
                self._json(dict(error="분석 세션 없음"))
                return
            try:
                self._json(native_section.section(ses, dict(req["P"])))
            except Exception as e:
                self._json(dict(error=f"{type(e).__name__}: {e}"))
        elif self.path == "/native/entinfo":      # 측정 — 점·선·면 하나의 정밀 정보
            import native_analyze
            if not ok_ses:
                self._json(dict(error="분석 세션 없음"))
                return
            self._json(native_analyze.ent_info(ses, str(req.get("kind")), int(req["id"])))
        else:
            self._json(dict(error="unknown"), 404)

    def do_GET(self):
        if not self._host_ok():
            self._json(dict(error="forbidden host"), 403)
            return
        if self.path == "/native/status":
            ses = _native_ses
            # session 플래그: 서버 재시작 후 클라 폴링이 유한 종료하도록 (검수 지적 수리)
            self._json(dict(**ses.status, session=True) if ses
                       else dict(stage='세션 없음', done=False, error=None, session=False))
            return
        if self.path == "/native/check_status":
            self._json(dict(_check['status']))
            return
        if self.path.startswith("/native/check_result"):
            _, _, q = self.path.partition("?")
            res = _check['result']
            if res is None:
                self._json(dict(error="결과 없음"), 404)
                return
            if q.startswith("job="):
                try:
                    if int(q[4:]) != res.get('job'):
                        self._json(dict(error="검사 교체됨"), 409)
                        return
                except ValueError:
                    self._json(dict(error="job 형식"), 400)
                    return
            self._json(res)
            return
        if self.path == "/native/meta":
            ses = _native_ses
            if ses is None or ses.meta is None:
                self._json(dict(error="no meta"), 404)
                return
            self._json(ses.meta)
            return
        if self.path.startswith("/native/buf/"):
            ses = _native_ses
            tail = self.path.rsplit("/", 1)[1]
            name, _, q = tail.partition("?")
            if ses is None or name not in ses.bufs:
                self._json(dict(error="no buf"), 404)
                return
            # ?sid=N 결박 — 세션 교체 후 스테일 버퍼 수신 차단 (검수 지적 수리)
            if q.startswith("sid="):
                try:
                    if int(q[4:]) != ses.sid:
                        self._json(dict(error="세션 교체됨"), 409)
                        return
                except ValueError:
                    self._json(dict(error="sid 형식"), 400)
                    return
            ses_served = getattr(ses, 'served', None)
            self._bytes(ses.bufs[name])
            if ses_served is not None:
                ses_served.add(name)               # 세션 0001-perf: 다 받아 간 뒤 캐시를 씀(이진 쓰기가 요청을 막지 않게)
            return
        if self.path.split("?")[0] == "/native/colors":
            # 세션 0003: 다시 열기 캐시로 연 세션의 면 색·소속·구조 트리(?sid=N&page=<location.pathname>) — 판이 안 맞으면 404
            q = urllib.parse.parse_qs(self.path.partition("?")[2])
            ses = _native_ses
            try:
                csid = int((q.get('sid') or [''])[0])
            except ValueError:
                self._json(dict(error="sid 형식"), 400)
                return
            if ses is None or csid != ses.sid or not ses.status.get('done') or ses.status.get('error'):
                self._json(dict(error="세션 교체됨"), 409)
                return
            import native_analyze
            rec, why = native_analyze.colors_get(ses, self._colors_wtag((q.get('page') or [None])[0]))
            if rec is None:
                self._json(dict(error=why), 404)
                return
            self._json(rec)
            return
        # 루트 → 앱 진입점 리라이트 (검수 3R: '/' 404 회귀 수리)
        if self.path in ("/", ""):
            self.path = "/stp-analyzer.html"
        # 정적 서빙 허용목록 — translate_path 후 실경로로 판정 (검수 3R: ../ 우회로 $HOME 시크릿 노출 수리).
        # base 문자열 매칭은 /stp-assets/../.zshrc 를 통과시켰음 → 정규화 실경로가 허용트리 안인지 검사(_static_ok).
        path = self.translate_path(self.path)
        rp = os.path.realpath(path)
        if not _static_ok(rp):
            self._json(dict(error="not served (allowlist)"), 404)
            return
        accept = self.headers.get("Accept-Encoding", "")
        if path.endswith(".wasm") and "br" in accept:
            br_path = path + ".br"
            if os.path.exists(br_path) and self._serve_br(br_path):
                return
        super().do_GET()

    def guess_type(self, path):
        if str(path).endswith(".wasm"):
            return "application/wasm"
        return super().guess_type(path)


def _prewarm():
    """세션 0001-perf: 분석 엔진(OCP 약 0.45 s)을 미리 불러 둠 — 앱은 창마다 서버를 새로 띄우므로 첫 파일이 이 시간을 안 기다리게.
    앱이 띄운 서버(토큰 있음)만, STP_NO_PREWARM=1 이면 안 함."""
    try:
        import native_analyze  # noqa: F401
        from OCP.STEPControl import STEPControl_Reader  # noqa: F401
        from OCP.IGESControl import IGESControl_Reader  # noqa: F401
        from OCP.BRepMesh import BRepMesh_IncrementalMesh  # noqa: F401
        from OCP.BRepAdaptor import BRepAdaptor_Surface  # noqa: F401
        from OCP.BRepGProp import BRepGProp  # noqa: F401
        from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape  # noqa: F401
        from OCP.GCPnts import GCPnts_TangentialDeflection  # noqa: F401
        from OCP.BinTools import BinTools  # noqa: F401
        native_analyze._engine_tag()
    except Exception:
        pass


if __name__ == "__main__":
    if APP_TOKEN and os.environ.get("STP_NO_PREWARM") != "1":   # 앱이 띄운 서버만(브라우저 분석기 서버는 네이티브를 안 쓸 때가 많아 메모리 아낌)
        threading.Thread(target=_prewarm, daemon=True).start()
    # ThreadingHTTPServer: 네이티브 분석(수분) 중에도 정적 서빙·status 폴링 응답
    # 127.0.0.1 바인딩: $HOME 서빙 서버의 LAN 노출 차단 (기존 전인터페이스 바인딩 수리)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), BrHandler)
    httpd.daemon_threads = True
    print(f"stp-analyzer br-server on 127.0.0.1:{PORT} (root={ROOT}, native API on)", flush=True)
    httpd.serve_forever()
