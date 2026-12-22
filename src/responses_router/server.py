"""HTTP server: /v1/responses, /v1/chat/completions, /v1/models, /health."""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from .bridge import MissingFinish, ResponseStream, to_chat
from .config import ConfigError
from .transforms import match_route, prepare_request
from .translate import (
    ChatStreamTranslator,
    chat_to_responses,
    iter_sse,
    responses_to_chat,
)
from .transport import ClientGone, StreamTimeout, iter_lines, new_session, upstream

log = logging.getLogger("responses_router")


class UpstreamError(Exception):
    def __init__(self, detail, terminal="failed"):
        self.terminal = terminal
        self.detail = (
            detail
            if isinstance(detail, dict) and detail.get("message")
            else {"message": "upstream failed", "type": "api_error"}
        )


def decoded(r, chat):
    # SSE is always UTF-8, including text/event-stream without a charset.
    for event, data in iter_sse(iter_lines(r.chunks())):
        if data == "[DONE]":
            break
        obj = json.loads(data)
        if not isinstance(obj, dict):
            raise ValueError("invalid event")
        kind = obj.get("type") or event
        if kind in ("error", "response.failed", "response.cancelled") or obj.get(
            "error"
        ):
            raise UpstreamError(
                obj.get("error")
                or (obj.get("response") or {}).get("error")
                or {"message": obj.get("message")},
                terminal="cancelled" if kind == "response.cancelled" else "failed",
            )
        if not chat and event and not obj.get("type"):
            obj["type"] = event
        yield obj


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "responses-router"
    timeout = 60

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    def setup(self):
        super().setup()
        self.session = new_session()

    def finish(self):
        self.session.close()
        super().finish()

    def log_message(self, fmt, *args):
        log.debug("client=%s method=%s", self.address_string(), self.command)

    def _json(self, code, obj):
        self._send(code, encode(obj), "application/json")

    def _send(self, code, data, ctype, headers=None):
        self.status = code
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self._metadata(headers)
        self.end_headers()
        self.wfile.write(data)

    def _metadata(self, headers):
        for name in (
            "Retry-After",
            "x-request-id",
            "x-ratelimit-remaining-requests",
            "x-ratelimit-remaining-tokens",
        ):
            if headers and name in headers:
                self.send_header(name, headers[name])

    def _error(self, code, msg):
        self.status = code
        self.outcome = "error"
        kind = (
            "api_error"
            if code >= 500
            else "authentication_error"
            if code == 401
            else "invalid_request_error"
        )
        self._json(code, dict(error=dict(message=msg, type=kind, param=None)))

    def _authorize(self):
        self.cfg = self.server.cfg
        self._strip_auth = False
        if self.cfg.token_env:
            token = os.getenv(self.cfg.token_env) or ""
            supplied = self.headers.get("X-Router-Key") or ""
            auth = self.headers.get("Authorization") or ""
            bearer = ""
            if auth.lower().startswith("bearer "):
                bearer = auth[7:].strip()
            if not supplied:
                supplied = bearer
            if not token or not hmac.compare_digest(token.encode(), supplied.encode()):
                self.close_connection = True
                self._error(401, "invalid router key")
                return False
            # 路由器密钥只用于网关鉴权：只要 Authorization 里就是路由密钥，就一律剥离
            # （即使本次是通过 X-Router-Key 头通过的鉴权）
            if bearer and hmac.compare_digest(token.encode(), bearer.encode()):
                self._strip_auth = True
        return True

    def do_GET(self):
        if not self._authorize():
            return
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/health":
            return self._json(200, dict(ok=True, service="responses-router"))
        if path in ("/models", "/v1/models"):
            data = [
                dict(id=m, object="model", created=0, owned_by="responses-router")
                for m in self.cfg.models()
            ]
            return self._json(200, dict(object="list", data=data))
        self._error(404, "not found")

    def _read(self):
        if (
            self.headers.get("Transfer-Encoding")
            or len(self.headers.get_all("Content-Length", [])) != 1
        ):
            raise ValueError("a single Content-Length is required")
        n = self.headers["Content-Length"]
        if not n.isascii() or not n.isdigit() or len(n) > 12:
            raise ValueError("invalid Content-Length")
        if int(n) > self.cfg.max_body_bytes:
            raise OverflowError()
        data = self.rfile.read(int(n))
        if len(data) != int(n):
            raise ValueError("incomplete body")
        body = json.loads(data.decode("utf-8"))
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("model"), str)
            or not body["model"].strip()
        ):
            raise ValueError("model must be a nonempty string")
        if not isinstance(body.get("stream", False), bool):
            raise ValueError("stream must be boolean")
        return body

    def do_POST(self):
        if not self._authorize():
            return
        self.status = None
        self.started = time.monotonic()
        self.streaming = False
        self.first = None
        self.usage = {}
        self.outcome = "ok"
        self.model = None
        self.route_name = "-"
        self.up_stream = False
        self.sse_terminal = None
        self.deadline = None
        self._scanbuf = bytearray()
        self._skip_scan = False
        try:
            self._post()
        except (ClientGone, BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
            self.outcome = self.sse_terminal = "disconnected"
        except StreamTimeout:
            log.warning("route=%s exceeded total_timeout", self.route_name)
            try:
                self._failure(
                    {"message": "upstream request timed out", "type": "api_error"},
                    status=504,
                    terminal="timeout",
                )
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True
                self.outcome = self.sse_terminal = "disconnected"
        finally:
            if not isinstance(self.usage, dict):
                self.usage = {}
            duration = time.monotonic() - self.started
            log.info(
                "model=%r route=%s status=%s outcome=%s terminal=%s first_chunk_ms=%s duration_ms=%d input_tokens=%s output_tokens=%s",
                self.model,
                self.route_name,
                self.status,
                self.outcome,
                self.sse_terminal,
                self.first,
                int(duration * 1000),
                self.usage.get("input_tokens"),
                self.usage.get("output_tokens"),
            )

    def _post(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        try:
            body = self._read()
        except OverflowError:
            self.close_connection = True
            return self._error(413, "request too large")
        except (ValueError, RecursionError):
            self.close_connection = True
            return self._error(
                400, "invalid JSON body, Content-Length, model or stream"
            )
        if path not in (
            "/responses",
            "/v1/responses",
            "/chat/completions",
            "/v1/chat/completions",
        ):
            return self._error(404, "not found")
        self.chat = path.endswith("/chat/completions")
        self.model = body["model"]
        self.stream = body.get("stream", False)
        route = match_route(self.cfg.routes, self.model)
        if not route:
            return self._error(400, "no route for model")
        self.route_name = route.name
        self.namespaces = {}
        self.up_chat = route.protocol == "chat_completions"
        try:
            if self.chat and not isinstance(body.get("messages"), list):
                raise ValueError("messages must be a list")
            if self.chat and not self.up_chat:
                if body.get("n", 1) != 1:
                    raise ValueError("only n=1 supported on Responses routes")
                body = chat_to_responses(body)
                body["stream"] = True
            elif not self.chat and self.up_chat:
                body = to_chat(body, self.namespaces)
            if route.preset == "chatgpt":
                body["stream"] = True
            self.up_stream = bool(body.get("stream"))
        except ValueError as exc:
            return self._error(400, str(exc))
        except (KeyError, TypeError, AttributeError, IndexError):
            return self._error(400, "invalid message or tool format")
        try:
            incoming = dict(self.headers.items())
            if getattr(self, "_strip_auth", False):
                incoming = {
                    k: v for k, v in incoming.items() if k.lower() != "authorization"
                }
            prepared = prepare_request(route, body, incoming, self.cfg)
        except ValueError as exc:
            return self._error(401, str(exc))
        self.up_stream = bool(body.get("stream"))
        if route.total_timeout:
            self.deadline = self.started + route.total_timeout
        try:
            with upstream(self, route, prepared) as r:
                self.status = r.status_code
                self._forward(r)
        except UpstreamError as exc:
            self._failure(exc.detail, terminal=exc.terminal)
        except MissingFinish as exc:
            self._failure(
                {"message": str(exc), "type": "api_error"}, terminal="truncated"
            )
        except (
            requests.RequestException,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
            RecursionError,
        ) as exc:
            log.warning(
                "route=%s upstream exception=%s", route.name, type(exc).__name__
            )
            self._failure(
                {
                    "message": "upstream unavailable, invalid or truncated response",
                    "type": "api_error",
                }
            )

    def _failure(self, error, status=502, terminal="failed"):
        self._terminal(terminal)
        if self.streaming:
            if self.chat:
                self._chunk(b"data: " + encode({"error": error}) + b"\n\n")
            else:
                self._event(
                    dict(
                        type="error",
                        code=error.get("code") or "server_error",
                        message=error["message"],
                        param=None,
                        sequence_number=self.seq,
                    )
                )
            self._end()
        else:
            self._json(status, {"error": error})

    def _start(self, headers):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        if self.close_connection:
            self.send_header("Connection", "close")
        self._metadata(headers)
        self.end_headers()
        self.streaming = True
        self.seq = 0

    def _chunk(self, data):
        if not data:
            return
        if self.first is None:
            self.first = int((time.monotonic() - self.started) * 1000)
        self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
        self.wfile.flush()

    def _event(self, event):
        self._chunk(
            b"event: " + event["type"].encode() + b"\ndata: " + encode(event) + b"\n\n"
        )
        self.seq += 1

    def _end(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        self.streaming = False

    def _set_usage(self, usage):
        if not isinstance(usage, dict):
            return
        if "input_tokens" in usage or "output_tokens" in usage:
            self.usage = usage
        elif "prompt_tokens" in usage or "completion_tokens" in usage:
            self.usage = {
                "input_tokens": usage.get("prompt_tokens", 0) or 0,
                "output_tokens": usage.get("completion_tokens", 0) or 0,
                "total_tokens": usage.get("total_tokens", 0) or 0,
            }

    MAX_SCAN_LINE = 1024 * 1024

    def _feed_scan(self, chunk):
        """Incremental SSE scanner for passthrough: usage + terminal state."""
        buf = self._scanbuf
        buf.extend(chunk)
        if self._skip_scan:
            idx = buf.find(b"\n")
            if idx < 0:
                if len(buf) > 4096:
                    buf.clear()
                return
            del buf[: idx + 1]
            self._skip_scan = False
        while True:
            idx = buf.find(b"\n")
            if idx < 0:
                if len(buf) > self.MAX_SCAN_LINE:
                    buf.clear()
                    self._skip_scan = True
                break
            line = bytes(buf[:idx])
            del buf[: idx + 1]
            self._scan_sse_line(line)

    def _scan_sse_line(self, line):
        s = line.strip()
        if not s.startswith(b"data:"):
            return
        payload = s[5:].strip()
        if payload == b"[DONE]":
            # [DONE] is only a terminal marker for Chat Completions streams.
            # Responses streams end with response.completed/incomplete/...
            if self.up_chat and self.sse_terminal is None:
                self._terminal("completed")
            return
        if not any(
            marker in payload
            for marker in (
                b'"usage"',
                b'"response.completed"',
                b'"response.incomplete"',
                b'"response.failed"',
                b'"response.cancelled"',
                b'"error"',
                b'"type":"error"',
                b'"finish_reason"',
            )
        ):
            return
        try:
            obj = json.loads(payload)
        except Exception:
            return
        if not isinstance(obj, dict):
            return
        self._record_terminal(obj)
        usage = obj.get("usage")
        if not isinstance(usage, dict):
            resp = obj.get("response")
            usage = resp.get("usage") if isinstance(resp, dict) else None
        self._set_usage(usage)

    def _terminal(self, state):
        self.sse_terminal = state
        if state == "completed":
            self.outcome = "ok"
        elif state in ("failed", "cancelled"):
            self.outcome = "error"
        else:
            self.outcome = state

    def _record_terminal(self, obj):
        """Classify both Responses events/snapshots and Chat finish reasons."""
        kind = obj.get("type")
        status = (
            kind.removeprefix("response.")
            if isinstance(kind, str) and kind.startswith("response.")
            else obj.get("status")
        )
        if status in ("failed", "cancelled"):
            self._terminal(status)
        elif kind == "error" or obj.get("error"):
            self._terminal("failed")
        elif status == "completed":
            self._terminal("completed")
        elif status == "incomplete":
            resp = obj.get("response") or obj
            details = resp.get("incomplete_details") if isinstance(resp, dict) else None
            reason = details.get("reason") if isinstance(details, dict) else None
            self._terminal("filtered" if reason == "content_filter" else "incomplete")
        for choice in obj.get("choices") or []:
            if (
                isinstance(choice, dict)
                and choice.get("finish_reason")
                and not self.sse_terminal
            ):
                self._terminal(
                    {"length": "incomplete", "content_filter": "filtered"}.get(
                        choice["finish_reason"], "completed"
                    )
                )

    def _scan_json_usage(self, data):
        try:
            obj = json.loads(data)
        except Exception:
            return
        if isinstance(obj, dict):
            self._record_terminal(obj)
            self._set_usage(obj.get("usage"))

    def _forward(self, r):
        ctype = r.headers.get("Content-Type") or ""
        if r.status_code >= 400:
            self.outcome = "error"
            return self._send(
                r.status_code, r.content, ctype or "application/json", r.headers
            )
        if not 200 <= r.status_code < 300:
            raise ValueError("redirect not allowed")
        # ChatGPT 后端有些响应不带 Content-Type（实际是 text/event-stream），
        # 这时按我们发给上游的 stream 标志判断
        if ctype:
            sse = "text/event-stream" in ctype.lower()
        else:
            sse = bool(self.up_stream)
        if self.chat == self.up_chat and sse == self.stream:
            if not sse:
                data = r.content
                self._scan_json_usage(data)
                return self._send(
                    r.status_code, data, ctype or "application/json", r.headers
                )
            self._start(r.headers)
            for chunk in r.chunks():
                self._chunk(chunk)
                self._feed_scan(chunk)
            if self._scanbuf:
                self._feed_scan(b"\n")
            if self.sse_terminal is None:
                self._terminal("truncated")
                log.warning(
                    "route=%s sse stream ended without a terminal event",
                    self.route_name,
                )
            return self._end()
        if self.stream:
            self._start(r.headers)
        if sse:
            chunks = decoded(r, self.up_chat)
        else:
            obj = json.loads(r.content)
            self._record_terminal(obj)
            if self.outcome == "error":
                raise UpstreamError(obj.get("error"), terminal=self.sse_terminal)
            chunks = iter([obj])
        if self.up_chat:
            if self.chat:
                raise ValueError("unexpected chat response format")
            tr = ResponseStream(self.model, self.namespaces)
            for event in tr.events(chunks):
                self._record_terminal(event)
                if self.stream:
                    self._event(event)
            self.usage = tr.response.get("usage") or {}
            if not self.stream:
                return self._json(200, tr.response)
        elif not sse:
            if not self.chat:
                raise ValueError("expected SSE")
            chat = responses_to_chat(obj, self.model)
            self._record_terminal(chat)
            self.usage = obj.get("usage") or {}
            if not self.stream:
                return self._json(200, chat)
            self._single(chat)
        else:
            tr = ChatStreamTranslator(self.model)
            if self.stream:
                self._chunk(tr.start().encode())
            for event in chunks:
                self._record_terminal(event)
                if self.stream:
                    for piece in tr.process_object(event):
                        self._chunk(piece.encode())
                if event.get("type") in ("response.completed", "response.incomplete"):
                    self.usage = event["response"].get("usage") or {}
                    if self.stream:
                        break
                    resp = event["response"]
                    return self._json(
                        200, responses_to_chat(resp, self.model) if self.chat else resp
                    )
            else:
                raise MissingFinish("missing Responses terminal event")
        self._end()

    def _single(self, chat):
        tr = ChatStreamTranslator(self.model)
        self._chunk(tr.start().encode())
        choice = (chat.get("choices") or [{}])[0] or {}
        msg = choice.get("message") or {}
        for i, tc in enumerate(msg.get("tool_calls") or []):
            tc["index"] = i
        self._chunk(tr._chunk(msg).encode())
        usage = chat.get("usage") or {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        self._chunk(
            tr._chunk(
                {}, finish=choice.get("finish_reason") or "stop", usage=usage
            ).encode()
        )
        self._chunk(b"data: [DONE]\n\n")


class RouterHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg, host=None, port=None):
        self.cfg = cfg
        host = host or cfg.host
        if host not in ("localhost", "127.0.0.1") and not cfg.token_env:
            raise ConfigError(
                "non-loopback binding requires server.token_env and X-Router-Key"
            )
        if cfg.token_env and not os.getenv(cfg.token_env):
            raise ConfigError("missing router key environment variable")
        self.slots = threading.BoundedSemaphore(cfg.max_connections)
        super().__init__((host, cfg.port if port is None else port), Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
                )
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def make_server(cfg, host=None, port=None):
    return RouterHTTPServer(cfg, host, port)
