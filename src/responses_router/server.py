"""HTTP server: /v1/responses, /v1/chat/completions, /v1/models, /health."""
from __future__ import annotations

import json
import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

import requests

from .config import Config, Route
from .translate import (ChatStreamTranslator, chat_to_responses, iter_sse,
                        responses_to_chat)
from .transforms import match_route, prepare_request

log = logging.getLogger("responses_router")

UPSTREAM_TIMEOUT = (20, 900)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "responses-router"

    # -- plumbing ----------------------------------------------------------
    @property
    def cfg(self) -> Config:
        return self.server.cfg  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s %s", self.address_string(), fmt % args)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _send_json(self, code: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, code: int, message: str, etype: str = "invalid_request_error",
               param: Optional[str] = None) -> None:
        self._send_json(code, {"error": {"message": message, "type": etype, "param": param}})

    def _write_chunk(self, chunk: bytes) -> None:
        self.wfile.write(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n")
        self.wfile.flush()

    def _end_chunked(self) -> None:
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- routes ------------------------------------------------------------
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/health":
            return self._send_json(200, {"ok": True, "service": "responses-router"})
        if path in ("/models", "/v1/models"):
            return self._models()
        self._error(404, "not found: %s" % self.path, "not_found_error")

    def _models(self) -> None:
        seen = []
        for route in self.cfg.routes:
            for m in route.models:
                if m not in seen:
                    seen.append(m)
        data = [{"id": m, "object": "model", "created": 0, "owned_by": "responses-router"} for m in seen]
        self._send_json(200, {"object": "list", "data": data})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/")
        raw = self._read_body()
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            return self._error(400, "request body is not valid JSON")
        if not isinstance(body, dict):
            return self._error(400, "request body must be a JSON object")
        if path in ("/responses", "/v1/responses"):
            return self._handle_responses(body)
        if path in ("/chat/completions", "/v1/chat/completions"):
            return self._handle_chat(body)
        self._error(404, "not found: %s" % self.path, "not_found_error")

    # -- helpers -----------------------------------------------------------
    def _route_and_prepare(self, model: str, payload: dict) -> Optional[Tuple[Route, bytes, Dict[str, str], Optional[dict]]]:
        route = match_route(self.cfg.routes, model)
        if route is None:
            self._error(400, "no route for model %r (check [[routes]] match patterns)" % model)
            return None
        try:
            body, headers, proxies = prepare_request(route, payload, dict(self.headers.items()), self.cfg)
        except ValueError as e:
            self._error(401, str(e), "authentication_error")
            return None
        return route, body, headers, proxies

    def _post_upstream(self, route: Route, body: bytes, headers: Dict[str, str],
                       proxies: Optional[dict]) -> Optional[requests.Response]:
        try:
            return requests.post(route.url, data=body, headers=headers, stream=True,
                                 timeout=UPSTREAM_TIMEOUT, proxies=proxies)
        except Exception as e:  # network error / proxy down
            log.warning("upstream %s error: %r", route.name, e)
            self._error(502, "upstream %s unreachable: %s" % (route.name, e), "api_error")
            return None

    def _relay_error(self, r: requests.Response) -> None:
        try:
            text = r.content.decode("utf-8", "replace")
        except Exception:
            text = ""
        self.send_response(r.status_code)
        self.send_header("Content-Type", r.headers.get("Content-Type", "application/json"))
        self.send_header("Content-Length", str(len(text.encode())))
        self.end_headers()
        try:
            self.wfile.write(text.encode())
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _start_chunked_sse(self, code: int) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    # -- /responses --------------------------------------------------------
    def _handle_responses(self, body: dict) -> None:
        model = str(body.get("model") or "")
        prepared = self._route_and_prepare(model, body)
        if not prepared:
            return
        route, payload_bytes, headers, proxies = prepared
        payload = json.loads(payload_bytes)
        client_stream = bool(payload.get("stream"))
        force_stream = route.preset == "chatgpt"  # that backend is SSE-friendly
        if force_stream and not payload.get("stream"):
            payload["stream"] = True
            payload_bytes = json.dumps(payload).encode("utf-8")

        r = self._post_upstream(route, payload_bytes, headers, proxies)
        if r is None:
            return
        if r.status_code >= 400:
            log.info("model=%s route=%s status=%s", model, route.name, r.status_code)
            self._relay_error(r)
            r.close()
            return
        ctype = r.headers.get("Content-Type", "")
        log.info("model=%s route=%s status=%s", model, route.name, r.status_code)

        if client_stream and "text/event-stream" in ctype:
            self._relay_sse(r)
            return

        if "text/event-stream" in ctype:
            # client asked non-stream but upstream is SSE -> aggregate
            completed = self._collect_completed(r)
            r.close()
            if completed is None:
                return self._error(502, "upstream stream ended without a response.completed event", "api_error")
            return self._send_json(200, completed)

        # plain JSON pass-through
        data = r.content
        r.close()
        self.send_response(r.status_code)
        self.send_header("Content-Type", ctype or "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _relay_sse(self, r: requests.Response) -> None:
        self._start_chunked_sse(r.status_code)
        try:
            for chunk in r.iter_content(chunk_size=None):
                if chunk:
                    self._write_chunk(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._end_chunked()
            r.close()

    @staticmethod
    def _collect_completed(r: requests.Response) -> Optional[dict]:
        completed = None
        try:
            for event, data in iter_sse(r.iter_lines(decode_unicode=True)):
                if not data:
                    continue
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                if (obj.get("type") or event) == "response.completed":
                    completed = obj.get("response") or {}
        except Exception:
            pass
        return completed

    # -- /chat/completions bridge -----------------------------------------
    def _handle_chat(self, body: dict) -> None:
        model = str(body.get("model") or "")
        client_stream = bool(body.get("stream"))
        resp_payload = chat_to_responses(body)
        resp_payload["model"] = model
        resp_payload["stream"] = True  # always stream upstream, aggregate if needed

        prepared = self._route_and_prepare(model, resp_payload)
        if not prepared:
            return
        route, payload_bytes, headers, proxies = prepared

        r = self._post_upstream(route, payload_bytes, headers, proxies)
        if r is None:
            return
        if r.status_code >= 400:
            log.info("model=%s route=%s status=%s", model, route.name, r.status_code)
            self._relay_error(r)
            r.close()
            return
        log.info("model=%s route=%s status=%s (chat bridge)", model, route.name, r.status_code)
        ctype = r.headers.get("Content-Type", "")

        if "text/event-stream" not in ctype:
            # upstream returned a plain JSON response
            try:
                resp = json.loads(r.content.decode("utf-8", "replace"))
            finally:
                r.close()
            chat = responses_to_chat(resp, model)
            if client_stream:
                self._stream_single_completion(chat)
            else:
                self._send_json(200, chat)
            return

        if not client_stream:
            completed = self._collect_completed(r)
            r.close()
            if completed is None:
                return self._error(502, "upstream stream ended without a response.completed event", "api_error")
            return self._send_json(200, responses_to_chat(completed, model))

        # streaming bridge
        self._start_chunked_sse(200)
        tr = ChatStreamTranslator(model)
        try:
            first = tr.start()
            if first:
                self._write_chunk(first.encode())
            done = False
            for event, data in iter_sse(r.iter_lines(decode_unicode=True)):
                if not data:
                    continue
                for piece in tr.process(event, data):
                    self._write_chunk(piece.encode())
                    if "[DONE]" in piece:
                        done = True
            if not done:
                self._write_chunk(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._end_chunked()
            r.close()

    def _stream_single_completion(self, chat: dict) -> None:
        self._start_chunked_sse(200)
        tr = ChatStreamTranslator(chat.get("model") or "")
        try:
            first = tr.start()
            if first:
                self._write_chunk(first.encode())
            msg = chat["choices"][0]["message"]
            if msg.get("content"):
                piece = tr._chunk({"content": msg["content"]})
                self._write_chunk(piece.encode())
            for i, tc in enumerate(msg.get("tool_calls") or []):
                piece = tr._chunk({"tool_calls": [{
                    "index": i, "id": tc["id"], "type": "function",
                    "function": {"name": tc["function"]["name"], "arguments": tc["function"]["arguments"]},
                }]})
                self._write_chunk(piece.encode())
            fin = tr._chunk({}, finish=chat["choices"][0]["finish_reason"],
                            usage=chat.get("usage"))
            self._write_chunk(fin.encode())
            self._write_chunk(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._end_chunked()


class RouterHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg: Config, host: Optional[str] = None, port: Optional[int] = None):
        self.cfg = cfg
        super().__init__((host or cfg.host, cfg.port if port is None else port), Handler)


def make_server(cfg: Config, host: Optional[str] = None, port: Optional[int] = None) -> RouterHTTPServer:
    return RouterHTTPServer(cfg, host, port)
