"""챙김 MCP 서버 — 배포용 (Streamable HTTP).

- HTTP 모드: python -m chaenggim.server --http [--port 8000]  (PORT 환경변수 우선)
- stdio 모드(로컬 Claude·MCP 클라이언트): python -m chaenggim.server

엔드포인트
- POST /mcp          : MCP Streamable HTTP (initialize · tools/list · tools/call · ping)
                       Accept: text/event-stream 이면 SSE 한 건으로 응답, 그 외 JSON
- GET  /mcp          : 서버→클라이언트 스트림 미지원 → 405 (MCP 규격 허용)
- DELETE /mcp        : 세션 미사용 → 405
- GET  /health       : 상태 확인(도구 목록 포함)
- POST /api/analyze  : {text, base_date} → 도구 묶음 실행(시연 화면·단건 정리)
- POST /api/diff     : {old_text, new_text, base_date} → diff_notices 결과(안내문 비교)
- POST /api/merge    : {notices:[…], base_date} → merge_notices 결과(여러 안내문 통합)
- GET  /             : 로컬 시연 화면(3개 탭)

원칙: 무상태(stateless). 입력 원문을 저장하지 않고 로그에도 남기지 않는다.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__
from . import agent, tools

SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
LATEST_PROTOCOL = "2025-06-18"
# 요청 본문 상한 1MB — 이보다 큰 본문은 읽지 않고 돌려보낸다(메모리·연결 보호).
MAX_BODY_BYTES = 1024 * 1024
SERVER_INFO = {"name": "chaenggim", "title": "챙김 — 안내문 정리 MCP", "version": __version__}
INSTRUCTIONS = (
    "한국어 안내문·공고문 원문에서 일정·마감(D-day)·준비물·제출서류·납부·장소를 추출해 "
    "구조화 JSON과 캘린더(.ics·구글 캘린더 링크)로 반환하는 도구 모음입니다. "
    "유치원·어린이집 알림장, 초등학교 가정통신문, 공모전 요강, 지원사업 공고, 아파트 관리공고를 "
    "지원하며, 안내문 2~5건을 시간순으로 합치는 통합 도구(merge_notices)도 포함합니다. "
    "'매주 화·목 수업', '매월 15일 납부'처럼 주기가 적힌 줄은 반복 일정으로 해석해 "
    "rrule(예: FREQ=WEEKLY;BYDAY=TU,TH)과 캘린더 RRULE 줄로 돌려줍니다. "
    "반복 일정의 구글 캘린더 링크에는 recur=RRULE 값이 함께 붙고, '매주 화·목 14:00 (12/29~1/22)'처럼 "
    "기간이 적힌 반복은 기간 첫 해당일부터 종료일(UNTIL)까지 반복됩니다. "
    "종료일(UNTIL)은 종일 일정이면 DATE(YYYYMMDD), 시간 지정 일정이면 UTC(YYYYMMDDT145959Z = "
    "한국시각 23:59:59)로 적으며, '2027년 1월 22일까지'처럼 종료일만 적힌 반복도 지원합니다. "
    "반복 일정에는 기간 표기 끝(until)과 실제 마지막 회차 날짜(last, 예: 12/29~1/22 매주 화·목이면 "
    "2027-01-21 목요일)를 함께 계산해 담습니다. "
    "한 줄에 마침표로 이어진 '참가신청은 12월 10일까지' 같은 문장형 마감과 "
    "'준비물: 실내화, 필기도구' 같은 한 줄 목록도 일정·항목으로 나눠 돌려줍니다."
)
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


# ---------------------------------------------------------------------------
# JSON-RPC 처리
# ---------------------------------------------------------------------------

def _result(msg_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def handle_rpc(msg) -> dict | None:
    """JSON-RPC 한 건 처리. 알림(notification)·응답(response)은 None."""
    if not isinstance(msg, dict):
        return _error(None, -32600, "Invalid Request")

    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # 응답(클라이언트가 보낸 result/error)은 처리할 것이 없다.
    if method is None:
        return None
    if str(method).startswith("notifications/"):
        return None

    if method == "initialize":
        asked = str(params.get("protocolVersion") or "")
        version = asked if asked in SUPPORTED_PROTOCOLS else LATEST_PROTOCOL
        return _result(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        })

    if method == "ping":
        return _result(msg_id, {})

    if method == "tools/list":
        return _result(msg_id, {"tools": tools.TOOLS})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        result = tools.call_tool(str(name) if name else "", args)
        return _result(msg_id, {
            # 도구 응답은 들여쓰기 없이 직렬화한다(같은 내용을 더 짧게 전달해 잘림을 막는다).
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, separators=(",", ":"))}],
            "structuredContent": result,
            "isError": not bool(result.get("ok", False)),
        })

    return _error(msg_id, -32601, f"Method not found: {method}")


def handle_payload(payload):
    """단건 또는 배치. (reply, is_notification) 반환."""
    if isinstance(payload, list):
        if not payload:
            return None, True
        replies = [r for r in (handle_rpc(m) for m in payload) if r is not None]
        if not replies:
            return None, True
        return replies, False
    reply = handle_rpc(payload)
    return reply, reply is None


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "Chaenggim/" + __version__
    protocol_version = "HTTP/1.1"

    # -- 공통 ---------------------------------------------------------------
    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS, DELETE")
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _no_content(self, code: int = 202) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def _accepts_sse_only(self) -> bool:
        accept = (self.headers.get("Accept") or "").lower()
        return "text/event-stream" in accept and "application/json" not in accept and "*/*" not in accept

    def _reply_mcp(self, reply) -> None:
        body = json.dumps(reply, ensure_ascii=False).encode("utf-8")
        if self._accepts_sse_only():
            frame = b"event: message\ndata: " + body + b"\n\n"
            return self._send(200, frame, "text/event-stream; charset=utf-8", {"Cache-Control": "no-cache"})
        return self._send(200, body, "application/json; charset=utf-8")

    def _read_chunked(self) -> tuple[bytes | None, str]:
        """Transfer-Encoding: chunked 본문을 읽는다(1MB 상한 유지).

        상한을 넘으면 남은 본문을 읽지 않고 연결을 끊어 too_large로 돌려준다.
        """
        total, chunks = 0, []
        while True:
            line = self.rfile.readline(1024)
            if not line:
                return None, "bad"
            try:
                size = int(line.split(b";", 1)[0].strip() or b"0", 16)
            except ValueError:
                return None, "bad"
            if size < 0:
                return None, "bad"
            if size == 0:
                # 마지막 청크 뒤 트레일러는 빈 줄까지 비운다.
                while True:
                    trailer = self.rfile.readline(1024)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            total += size
            if total > MAX_BODY_BYTES:
                self.close_connection = True
                return None, "too_large"
            chunk = self.rfile.read(size)
            if not chunk:
                return None, "bad"
            chunks.append(chunk)
            # 청크 끝의 개행은 CRLF·LF 어느 쪽일 수 있으므로 readline으로 비운다.
            if self.rfile.readline(1024) not in (b"\r\n", b"\n"):
                return None, "bad"
        raw = b"".join(chunks)
        if not raw:
            return None, "empty"
        try:
            return json.loads(raw.decode("utf-8")), "ok"
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, "bad"

    def _read_json(self) -> tuple[object, str]:
        """(payload, 상태) — 상태는 ok·empty·bad·too_large."""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            return self._read_chunked()
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len or 0)
        except (TypeError, ValueError):
            return None, "bad"
        if length < 0:
            return None, "bad"
        if length > MAX_BODY_BYTES:
            # 본문을 읽지 않고 바로 끊는다(읽으면 그만큼 메모리를 쓴다).
            self.close_connection = True
            return None, "too_large"
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return None, "empty"
        try:
            return json.loads(raw.decode("utf-8")), "ok"
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, "bad"

    def log_message(self, fmt, *args):  # 원문·헤더 값은 남기지 않는다
        sys.stderr.write("[chaenggim] " + (fmt % args) + "\n")

    # -- 메서드 -------------------------------------------------------------
    def do_OPTIONS(self):  # noqa: N802
        self._send(204, b"", "text/plain")

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/health", "/healthz"):
            return self._json(200, {
                "ok": True,
                "service": "chaenggim",
                "version": __version__,
                "transport": "streamable-http",
                "endpoint": "/mcp",
                "tools": [t["name"] for t in tools.TOOLS],
            })
        if path == "/mcp":
            # 서버가 먼저 보내는 SSE 스트림은 제공하지 않는다(규격상 405 허용).
            return self._send(
                405,
                json.dumps({"jsonrpc": "2.0", "id": None,
                            "error": {"code": -32000, "message": "SSE stream not offered. Use POST /mcp"}},
                           ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
                {"Allow": "POST, DELETE"},
            )
        if path == "/api/samples":
            return self._json(200, {"samples": [{"id": k, "label": l} for k, _, l in agent.SAMPLES]})
        if path == "/api/sample":
            qs = parse_qs(urlparse(self.path).query)
            n = (qs.get("n") or ["1"])[0]
            revised = (qs.get("revised") or ["0"])[0] not in ("0", "", "false")
            try:
                body, label, applied = agent.load_sample(n, revised=revised)
            except FileNotFoundError:
                return self._json(404, {"ok": False, "error": {"code": "not_found"}})
            return self._json(200, {"ok": True, "id": n, "label": label, "revised": applied, "text": body})
        if path in ("/", "/index.html"):
            fp = os.path.join(STATIC_DIR, "index.html")
            if os.path.exists(fp):
                with open(fp, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            return self._send(200, b"<h1>chaenggim</h1>", "text/html; charset=utf-8")
        return self._json(404, {"ok": False, "error": {"code": "not_found", "path": path}})

    def do_DELETE(self):  # noqa: N802
        if urlparse(self.path).path == "/mcp":
            return self._send(
                405,
                json.dumps({"jsonrpc": "2.0", "id": None,
                            "error": {"code": -32000, "message": "No session to delete (stateless server)"}},
                           ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
                {"Allow": "POST"},
            )
        return self._json(404, {"ok": False, "error": {"code": "not_found"}})

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        payload, body_state = self._read_json()

        if body_state == "too_large":
            return self._json(413, {
                "ok": False,
                "error": {"code": "payload_too_large",
                          "message": f"요청 본문은 {MAX_BODY_BYTES}바이트(1MB)까지 받습니다"},
            })

        if path == "/mcp":
            if body_state != "ok":
                return self._json(400, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32700, "message": "Parse error"}})
            try:
                reply, is_notification = handle_payload(payload)
            except Exception as e:  # noqa: BLE001 — 어떤 경우에도 응답한다
                return self._json(200, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32603, "message": f"Internal error: {type(e).__name__}"}})
            if is_notification or reply is None:
                return self._no_content(202)
            return self._reply_mcp(reply)

        if payload is None:
            return self._json(400, {"ok": False, "error": {"code": "bad_json"}})

        if path == "/api/analyze":
            text = payload.get("text") or ""
            base_date = payload.get("base_date") or None
            if payload.get("mode") == "chat":
                out = agent.respond(text, base_date)
                return self._json(200, {"ok": True, "reply": out["reply"], "result": out["result"]})
            result = tools.run_all({"text": text, "base_date": base_date})
            return self._json(200, result)

        if path == "/api/diff":
            result = tools.call_tool("diff_notices", {
                "old_text": payload.get("old_text") or "",
                "new_text": payload.get("new_text") or "",
                "base_date": payload.get("base_date") or None,
            })
            return self._json(200, result)

        if path == "/api/merge":
            result = tools.call_tool("merge_notices", {
                "notices": payload.get("notices") or [],
                "base_date": payload.get("base_date") or None,
            })
            return self._json(200, result)

        return self._json(404, {"ok": False, "error": {"code": "not_found", "path": path}})


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------

def serve_stdio() -> None:
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                         "error": {"code": -32700, "message": "Parse error"}}) + "\n")
            sys.stdout.flush()
            continue
        reply = handle_rpc(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def serve_http(port: int) -> None:
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    httpd.daemon_threads = True
    serving = threading.Event()
    stopping = threading.Event()

    def _stop(signum, frame):  # noqa: ARG001
        sys.stderr.write(f"[chaenggim] signal {signum} → shutdown\n")
        sys.stderr.flush()
        stopping.set()
        if serving.is_set():
            # httpd.shutdown()은 serve_forever() 스레드가 끝나기를 기다린다.
            # 신호 핸들러는 메인(=serve_forever) 스레드에서 돌기 때문에 그 자리에서 부르면 교착된다.
            # 별도 스레드에 넘기면 serve_forever가 빠져나오면서 종료된다.
            threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass

    sys.stderr.write(f"[chaenggim] listening on 0.0.0.0:{port} (MCP: POST /mcp · health: /health)\n")
    sys.stderr.flush()
    if stopping.is_set():
        httpd.server_close()
        return
    serving.set()
    try:
        httpd.serve_forever(poll_interval=0.2)
    finally:
        serving.clear()
        httpd.server_close()


def main() -> None:
    ap = argparse.ArgumentParser(description="챙김 MCP 서버")
    ap.add_argument("--http", action="store_true", help="HTTP(Streamable HTTP) 모드로 실행")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = ap.parse_args()
    if args.http:
        serve_http(args.port)
    else:
        serve_stdio()


if __name__ == "__main__":
    main()
