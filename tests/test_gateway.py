import json
import logging
import os
import socket
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import requests

from responses_router.config import ConfigError, load_config, parse_config
from responses_router.server import make_server
from responses_router.translate import chat_to_responses


@contextmanager
def request_logs(case):
    """Wait for the handler's finally block, which can run after the last byte."""
    done = threading.Event()

    class Completion(logging.Handler):
        def emit(self, record):
            if "duration_ms=" in record.getMessage():
                done.set()

    logger = logging.getLogger("responses_router")
    with case.assertLogs(logger, level="INFO") as captured:
        handler = Completion()
        logger.addHandler(handler)
        try:
            yield captured
            case.assertTrue(done.wait(2), "missing request completion log")
        finally:
            logger.removeHandler(handler)


class Mock(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.received.append((self.path, body, self.headers))
        status, events = self.server.reply
        self.send_response(status)
        if isinstance(events, list):
            data = "".join(
                "data: "
                + (json.dumps(x, ensure_ascii=False) if isinstance(x, dict) else x)
                + "\n\n"
                for x in events
            ).encode()
            if not getattr(self.server, "omit_ctype", False):
                self.send_header("Content-Type", "text/event-stream")
        else:
            data = json.dumps(events).encode()
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Retry-After", "3")
        self.end_headers()
        self.wfile.write(data)


class Gateway(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def start(s):
            threading.Thread(target=s.serve_forever, daemon=True).start()
            cls.addClassCleanup(s.server_close)
            cls.addClassCleanup(s.shutdown)
            return "http://127.0.0.1:%d" % s.server_port

        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        url = start(cls.up)
        cls.cfg = parse_config(
            {
                "routes": [
                    dict(
                        name="native",
                        match=["gpt-*"],
                        url=url + "/responses",
                        models=["gpt-x"],
                    ),
                    dict(
                        name="local",
                        match=["local-*"],
                        url=url + "/chat/completions",
                        protocol="chat_completions",
                        aliases={"fast": "local-v1"},
                    ),
                    dict(
                        name="pass",
                        match=["pass-*"],
                        url=url + "/responses",
                        auth="passthrough",
                    ),
                    dict(
                        name="cmap",
                        match=["cmap-*"],
                        url=url + "/chat/completions",
                        protocol="chat_completions",
                        reasoning_map={"xhigh": "high"},
                    ),
                ]
            }
        )
        cls.base = start(make_server(cls.cfg, port=0))
        cls.client = requests.Session()
        cls.client.trust_env = False
        cls.addClassCleanup(cls.client.close)

    def setUp(self):
        self.up.received = []
        self.up.reply = (200, {})
        self.up.omit_ctype = False

    def post(self, path="chat/completions", model="gpt-x", **args):
        return self.client.post(
            self.base + "/v1/" + path,
            json=dict(model=model, **args),
            headers={"Authorization": "Bearer dummy"},
            timeout=3,
        )

    def test_utf8_and_length(self):
        resp = {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "你好"}],
                }
            ],
        }
        self.up.reply = (
            200,
            [
                {"type": "response.output_text.delta", "delta": "你好"},
                {"type": "response.incomplete", "response": resp},
            ],
        )
        choice = self.post(messages=[]).json()["choices"][0]
        self.assertEqual(choice["message"]["content"], "你好")
        self.assertEqual(choice["finish_reason"], "length")
        data = self.post(messages=[], stream=True).content.decode()
        self.assertIn("你好", data)
        self.assertIn('"length"', data)

    def test_failure(self):
        for events in [
            [
                {
                    "type": "response.failed",
                    "response": {"error": {"message": "failed!"}},
                }
            ],
            [],
            ["bad json"],
        ]:
            self.up.reply = (200, events)
            data = self.post(messages=[], stream=True).content.decode()
            self.assertNotIn("[DONE]", data)
            self.assertIn('"error"', data)
            self.assertEqual(self.post(messages=[]).status_code, 502)

    def test_isolation(self):
        self.up.reply = (429, {"error": {"message": "busy"}})
        r = self.post("responses", input="test")
        self.assertEqual(r.status_code, 429)
        self.assertNotIn("Authorization", self.up.received[-1][2])
        self.assertEqual(r.headers["Retry-After"], "3")

    def test_parts(self):
        msg = dict(role="user", content=[dict(type="text", text="你好")])
        self.assertEqual(
            chat_to_responses({"messages": [msg]})["input"][0]["content"][0]["text"],
            "你好",
        )

    def test_bad_explicit_path(self):
        with patch.dict(os.environ, RESPONSES_ROUTER_CONFIG="examples/config.toml"):
            with self.assertRaises(ConfigError):
                load_config("/nonexistent/missing.toml")

    def test_parallel_tools_and_history(self):
        def chunk(delta, finish=None):
            return dict(choices=[dict(index=0, delta=delta, finish_reason=finish)])

        calls = [
            dict(
                index=i,
                id=f"call{i}",
                type="function",
                function=dict(name="read", arguments='{"n":'),
            )
            for i in (0, 1)
        ]
        args = [dict(index=i, function=dict(arguments=str(i) + "}")) for i in (1, 0)]
        self.up.reply = (
            200,
            [
                chunk(dict(content="读文件")),
                chunk(dict(tool_calls=calls)),
                chunk(dict(tool_calls=args)),
                chunk({}, "tool_calls"),
                dict(choices=[], usage=dict(prompt_tokens=12, completion_tokens=8)),
                "[DONE]",
            ],
        )
        result = self.post(
            "responses",
            "FAST",
            stream=True,
            input="go",
            tools=[dict(type="function", name="read", parameters={"type": "object"})],
        )
        events = [
            json.loads(line[6:])
            for line in result.content.decode().splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual(
            [e["sequence_number"] for e in events], list(range(len(events)))
        )
        self.assertEqual(events[0]["response"]["output"], [])
        self.assertEqual(events[-1]["type"], "response.completed")
        response = events[-1]["response"]
        self.assertEqual(response["usage"]["total_tokens"], 20)
        items = response["output"]
        self.assertEqual([json.loads(c["arguments"])["n"] for c in items[1:]], [0, 1])
        path, sent, headers = self.up.received[-1]
        self.assertEqual(path, "/chat/completions")
        self.assertEqual(sent["model"], "local-v1")
        self.assertEqual(sent["tools"][0]["function"]["name"], "read")
        self.up.reply = (
            200,
            dict(choices=[dict(message=dict(content="完成"), finish_reason="stop")]),
        )
        history = items + [
            dict(type="function_call_output", call_id=f"call{i}", output="ok")
            for i in (1, 0)
        ]
        r = self.post("responses", "fast", input=history)
        self.assertEqual(r.json()["output"][0]["content"][0]["text"], "完成")
        msgs = self.up.received[-1][1]["messages"]
        self.assertEqual(len(msgs[1]["tool_calls"]), 2)
        self.assertEqual([m["tool_call_id"] for m in msgs[2:]], ["call1", "call0"])

    def test_invalid_history(self):
        for args in (
            dict(previous_response_id="foreign"),
            dict(
                input=[dict(type="function_call_output", call_id="lost", output="ok")]
            ),
            dict(tools=[dict(type="web_search")]),
        ):
            self.assertEqual(self.post("responses", "fast", **args).status_code, 400)
        self.assertFalse(self.up.received)

    def test_chat_truncation(self):
        self.up.reply = (
            200,
            [
                dict(choices=[dict(delta=dict(content="partial"), finish_reason=None)]),
                "[DONE]",
            ],
        )
        data = self.post("responses", "fast", stream=True, input="go").content.decode()
        self.assertIn("event: error", data)
        self.assertNotIn("response.completed", data)

    def test_native_chat(self):
        self.up.reply = (
            200,
            dict(choices=[dict(message=dict(content="test"), finish_reason="stop")]),
        )
        self.assertEqual(self.post(model="fast", messages=[]).json(), self.up.reply[1])
        self.assertNotIn("input", self.up.received[0][1])

    def test_models(self):
        models = self.client.get(self.base + "/v1/models", timeout=3).json()["data"]
        self.assertEqual([x["id"] for x in models], ["gpt-x", "fast"])

    def test_validation(self):
        for extra in (
            dict(protocol="unknown"),
            dict(models="x"),
            dict(auth="bad"),
            dict(typo=True),
            dict(attempts=10),
        ):
            with self.assertRaises(ConfigError):
                parse_config(
                    dict(
                        routes=[
                            dict(
                                name="bad",
                                match=["*"],
                                url="http://example.test",
                                **extra,
                            )
                        ]
                    )
                )
        with self.assertRaises(ConfigError):
            make_server(self.cfg, host="0.0.0.0", port=0)

    def test_namespace_roundtrip(self):
        tools = [
            dict(
                type="namespace",
                name="files",
                tools=[dict(type="function", name="read")],
            ),
            dict(type="web_search"),
        ]
        fn = dict(name="files__read", arguments="{}")
        self.up.reply = (
            200,
            dict(
                choices=[
                    dict(
                        message=dict(tool_calls=[dict(id="call1", function=fn)]),
                        finish_reason="tool_calls",
                    )
                ]
            ),
        )
        item = self.post(
            "responses", "fast", input="hi", tools=tools, tool_choice="auto"
        ).json()["output"][0]
        self.assertEqual((item["namespace"], item["name"]), ("files", "read"))
        self.assertEqual(
            self.up.received[-1][1]["tools"][0]["function"]["name"], "files__read"
        )
        self.post(
            "responses",
            "fast",
            input=[
                item,
                dict(type="function_call_output", call_id="call1", output="ok"),
            ],
            tools=tools,
        )
        self.assertEqual(
            self.up.received[-1][1]["messages"][0]["tool_calls"][0]["function"], fn
        )
        self.assertEqual(
            self.post(
                "responses",
                "fast",
                input="hi",
                tools=tools,
                tool_choice=dict(type="web_search"),
            ).status_code,
            400,
        )

    def test_chatgpt_input(self):
        with patch.object(self.cfg.routes[0], "preset", "chatgpt"):
            self.up.reply = (
                200,
                [dict(type="response.completed", response=dict(output=[]))],
            )
            self.assertEqual(self.post("responses", input="hello").status_code, 200)
            payload = self.up.received[-1][1]
            self.assertEqual(payload["input"][0]["content"][0]["text"], "hello")
            self.assertTrue(payload["stream"])
            self.assertFalse(payload["store"])

    def test_chatgpt_forwards_client_headers(self):
        headers = {
            "User-Agent": "codex_cli_rs/1.2.3 (Mac OS 26.6.1; arm64)",
            "OpenAI-Beta": "responses=experimental",
            "version": "1.2.3",
            "session_id": "sess-abc",
            "x-client-request-id": "req-1",
            "x-openai-subagent": "1",
            "x-responsesapi-include-timing-metrics": "true",
            "Authorization": "Bearer dummy",
        }
        with patch.object(self.cfg.routes[0], "preset", "chatgpt"):
            self.up.reply = (
                200,
                [dict(type="response.completed", response=dict(output=[]))],
            )
            r = self.client.post(
                self.base + "/v1/responses",
                json=dict(model="gpt-x", input="hi", stream=True),
                headers=headers,
                timeout=3,
            )
            self.assertEqual(r.status_code, 200)
            got = self.up.received[-1][2]
            for key, value in headers.items():
                if key == "Authorization":
                    continue
                self.assertEqual(got.get(key), value, key)
            self.assertEqual(got.get("originator"), "codex_cli_rs")

    def test_limits_and_key(self):
        with patch.object(self.cfg, "max_body_bytes", 2):
            self.assertEqual(self.post("responses", input="hi").status_code, 413)
        with (
            patch.dict(os.environ, TEST_ROUTER_TOKEN="mock"),
            patch.object(self.cfg, "token_env", "TEST_ROUTER_TOKEN"),
        ):
            denied = self.post("responses", input="hi")
            self.assertEqual(denied.status_code, 401)
            self.assertEqual(denied.headers["Connection"], "close")
            r = self.client.post(
                self.base + "/responses",
                json=dict(model="gpt-x", input="hi"),
                headers={"X-Router-Key": "mock"},
                timeout=3,
            )
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("X-Router-Key", self.up.received[-1][2])

    def test_retry_policy(self):
        with (
            patch.object(self.cfg.routes[0], "attempts", 2),
            patch("responses_router.transport.Exchange.wait_retry", return_value=False) as sleep,
        ):
            self.up.reply = (429, dict(error=dict(message="busy")))
            self.assertEqual(self.post("responses", input="hi").status_code, 429)
            self.assertEqual(len(self.up.received), 2)
            sleep.assert_called_once_with(3)

    def test_deadline_during_backoff(self):
        route = self.cfg.routes[0]
        self.up.reply = (429, {"error": {"message": "busy"}})
        with patch.object(route, "attempts", 2), patch.object(route, "total_timeout", 1):
            with request_logs(self) as cm:
                response = self.post("responses", input="hi")
        self.assertEqual(response.status_code, 504)
        self.assertIn("outcome=timeout", cm.output[-1])
        self.assertEqual(len(self.up.received), 1)

    def test_snapshot_only(self):
        item = dict(
            type="function_call",
            call_id="tool-id",
            name="read",
            arguments='{"path":"test"}',
        )
        self.up.reply = (
            200,
            [dict(type="response.completed", response=dict(output=[item]))],
        )
        parts = self.post(stream=True, messages=[]).content.decode().splitlines()
        first = json.loads(parts[2][6:])["choices"][0]["delta"]["tool_calls"][0]
        self.assertEqual(first["function"]["arguments"], item["arguments"])
        self.assertEqual(first["id"], item["call_id"])

    def test_early_error_logged(self):
        with request_logs(self) as cm:
            r = self.post("responses", "no-such-model", input="hi")
        self.assertEqual(r.status_code, 400)
        self.assertTrue(
            any("status=400" in line and "outcome=error" in line for line in cm.output),
            cm.output,
        )

    def test_passthrough_usage_logged(self):
        self.up.reply = (
            200,
            [{"type": "response.completed", "response": {
                "output": [], "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}}}],
        )
        with request_logs(self) as cm:
            r = self.post("responses", input="hi", stream=True)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(
            any("input_tokens=5" in line and "output_tokens=2" in line for line in cm.output),
            cm.output,
        )

    def test_sse_without_content_type(self):
        self.up.omit_ctype = True
        self.up.reply = (
            200,
            [
                {"type": "response.output_text.delta", "delta": "hi"},
                {"type": "response.completed", "response": {
                    "output": [], "usage": {"input_tokens": 1, "output_tokens": 1}}},
            ],
        )
        data = self.post("responses", input="hi", stream=True).content.decode()
        self.assertIn("response.output_text.delta", data)
        self.assertIn("response.completed", data)

    def test_router_key_bearer_not_forwarded(self):
        self.up.reply = (200, {"ok": True})
        with (
            patch.dict(os.environ, TEST_ROUTER_TOKEN="mock3"),
            patch.object(self.cfg, "token_env", "TEST_ROUTER_TOKEN"),
        ):
            r = self.client.post(
                self.base + "/responses",
                json=dict(model="pass-x", input="hi"),
                headers={"Authorization": "Bearer mock3"},
                timeout=3,
            )
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("Authorization", self.up.received[-1][2])

    def test_sse_terminal_state_logged(self):
        cases = [
            ([{"type": "response.completed", "response": {"output": [], "usage": {}}}], "outcome=ok"),
            ([{"type": "response.failed", "response": {"error": {"message": "boom"}}}], "outcome=error"),
            ([{"type": "response.output_text.delta", "delta": "hi"}], "outcome=truncated"),
        ]
        for events, expected in cases:
            self.up.reply = (200, events)
            with request_logs(self) as cm:
                r = self.post("responses", input="hi", stream=True)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(any(expected in line for line in cm.output), cm.output)

    def test_dual_router_key_headers_not_forwarded(self):
        self.up.reply = (200, {"ok": True})
        with (
            patch.dict(os.environ, TEST_ROUTER_TOKEN="mock4"),
            patch.object(self.cfg, "token_env", "TEST_ROUTER_TOKEN"),
        ):
            r = self.client.post(
                self.base + "/responses",
                json=dict(model="pass-x", input="hi"),
                headers={
                    "X-Router-Key": "mock4",
                    "Authorization": "Bearer mock4",
                },
                timeout=3,
            )
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("Authorization", self.up.received[-1][2])

    def test_reasoning_map_chat_upstream_end_to_end(self):
        self.up.reply = (
            200,
            [dict(choices=[dict(delta=dict(content="ok"), finish_reason="stop")]), "[DONE]"],
        )
        r = self.post(
            "responses", "cmap-1", stream=True, input="hi",
            reasoning=dict(effort="xhigh"),
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.up.received[-1][1]["reasoning_effort"], "high")

    def test_sse_terminal_incomplete_and_filtered(self):
        cases = [
            (
                [{"type": "response.incomplete", "response": {
                    "output": [], "incomplete_details": {"reason": "max_output_tokens"}}}],
                "outcome=incomplete",
                "terminal=incomplete",
            ),
            (
                [{"type": "response.incomplete", "response": {
                    "output": [], "incomplete_details": {"reason": "content_filter"}}}],
                "outcome=filtered",
                "terminal=filtered",
            ),
            (
                [{"type": "response.output_text.delta", "delta": "hi"}, "[DONE]"],
                "outcome=truncated",
                "terminal=truncated",
            ),
        ]
        for events, expected_outcome, expected_terminal in cases:
            self.up.reply = (200, events)
            with request_logs(self) as cm:
                r = self.post("responses", input="hi", stream=True)
            self.assertEqual(r.status_code, 200)
            joined = "\n".join(cm.output)
            self.assertIn(expected_outcome, joined)
            self.assertIn(expected_terminal, joined)

    def test_bridge_outcomes(self):
        for stream in (True, False):
            for reason, expected in [("length", "incomplete"), ("content_filter", "filtered")]:
                response = dict(status="incomplete", output=[], incomplete_details={
                    "reason": "max_output_tokens" if reason == "length" else reason})
                self.up.reply = (200, [dict(type="response.incomplete", response=response)])
                with request_logs(self) as cm:
                    self.post(messages=[], stream=stream)
                self.assertIn(f"outcome={expected} terminal={expected}", cm.output[-1])
                self.up.reply = (200, [dict(choices=[dict(delta={}, finish_reason=reason)]), "[DONE]"])
                with request_logs(self) as cm:
                    self.post("responses", "fast", input="hi", stream=stream)
                self.assertIn(f"outcome={expected} terminal={expected}", cm.output[-1])

    def test_bridge_snapshot_and_abnormal_end(self):
        for response, expected in [
            (dict(status="incomplete", output=[], incomplete_details={"reason":"max_output_tokens"}), "outcome=incomplete terminal=incomplete"),
            ([dict(type="response.cancelled")], "outcome=error terminal=cancelled"),
            ([dict(type="response.output_text.delta", delta="partial")], "outcome=truncated terminal=truncated"),
        ]:
            self.up.reply = (200, response)
            with request_logs(self) as cm:
                self.post(messages=[], stream=True)
            self.assertIn(expected, cm.output[-1])

    def test_chat_finish_reason_maps_to_terminal_state(self):
        cases = [("length", "outcome=incomplete", "terminal=incomplete"),
                 ("content_filter", "outcome=filtered", "terminal=filtered"),
                 ("stop", "outcome=ok", "terminal=completed")]
        for reason, expected_outcome, expected_terminal in cases:
            self.up.reply = (
                200,
                [
                    dict(choices=[dict(delta=dict(content="x"), finish_reason=None)]),
                    dict(choices=[dict(delta={}, finish_reason=reason)]),
                    "[DONE]",
                ],
            )
            with request_logs(self) as cm:
                r = self.post(model="fast", messages=[], stream=True)
            self.assertEqual(r.status_code, 200)
            joined = "\n".join(cm.output)
            self.assertIn(expected_outcome, joined)
            self.assertIn(expected_terminal, joined)

    def test_router_key_bearer(self):
        with (
            patch.dict(os.environ, TEST_ROUTER_TOKEN="mock2"),
            patch.object(self.cfg, "token_env", "TEST_ROUTER_TOKEN"),
        ):
            r = self.client.post(
                self.base + "/responses",
                json=dict(model="gpt-x", input="hi"),
                headers={"Authorization": "Bearer mock2"},
                timeout=3,
            )
            self.assertEqual(r.status_code, 200)

    def test_shadow_warning(self):
        cfg = parse_config(
            {
                "routes": [
                    dict(name="broad", match=["gpt-*"], url="https://example.test"),
                    dict(name="specific", match=["gpt-5*"], url="https://example.test"),
                ]
            }
        )
        self.assertTrue(
            any("shadowed by broad" in warning for warning in cfg.warnings())
        )

    def test_cli_alias(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from responses_router.cli import main

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.toml"
            path.write_text(
                '[[routes]]\nname="local"\nurl="http://127.0.0.1:8000/v1/chat/completions"\nprotocol="chat_completions"\nmatch=["local-*"]\naliases={ fast="local-v1" }\n',
                encoding="utf-8",
            )
            output = StringIO()
            with redirect_stdout(output):
                for cmd in (["validate"], ["doctor"], ["models"], ["explain", "FAST"]):
                    self.assertEqual(main([*cmd, "-c", str(path)]), 0)
            self.assertIn("target=local-v1", output.getvalue())
            self.assertIn("protocol=chat_completions", output.getvalue())


class SlowUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        e1 = b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        e2 = b'event: response.completed\ndata: {"type":"response.completed","response":{"output":[],"usage":{"input_tokens":1,"output_tokens":1}}}\n\n'
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(e1) + len(e2)))
        self.end_headers()
        self.wfile.write(e1)
        self.wfile.flush()
        self.server.prefetched = not self.server.ev.wait(1.5)
        try:
            self.wfile.write(e2)
            self.wfile.flush()
        finally:
            self.server.done.set()


class SlowStreamTests(unittest.TestCase):
    def test_content_length_stream_is_not_buffered(self):
        up = ThreadingHTTPServer(("127.0.0.1", 0), SlowUpstream)
        up.ev = threading.Event()
        up.done = threading.Event()
        up.prefetched = True
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)
        cfg = parse_config({"routes": [{"name": "slow", "match": ["slow-*"],
                                        "url": "http://127.0.0.1:%d/x" % up.server_port}]})
        router = make_server(cfg, port=0)
        threading.Thread(target=router.serve_forever, daemon=True).start()
        self.addCleanup(router.server_close)
        self.addCleanup(router.shutdown)
        session = requests.Session()
        session.trust_env = False
        t0 = time.time()
        r = session.post("http://127.0.0.1:%d/v1/responses" % router.server_port,
                         json={"model": "slow-1", "input": "hi", "stream": True},
                         stream=True, timeout=10)
        it = r.iter_content(chunk_size=1)
        first = next(it)
        elapsed = time.time() - t0
        up.ev.set()
        rest = b"".join(it)
        r.close()
        self.assertTrue(up.done.wait(2))
        self.assertTrue(first)
        self.assertLess(elapsed, 1.0)
        self.assertFalse(up.prefetched)
        self.assertIn(b"response.completed", rest)


class AbruptUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        e1 = b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(e1) + 1000))
        self.end_headers()
        self.wfile.write(e1)
        self.wfile.flush()
        time.sleep(0.05)
        self.connection.shutdown(2)
        self.connection.close()


class CancelUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            e1 = b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hi"}\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(e1) + 200))
            self.end_headers()
            self.wfile.write(e1)
            self.wfile.flush()
            self.connection.settimeout(3)
            if self.connection.recv(1) == b"":
                self.server.peer_closed.set()
        except socket.timeout:
            pass  # no EOF observed
        except (BrokenPipeError, ConnectionResetError):
            self.server.peer_closed.set()


class SilentHeaders(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.connection.settimeout(3)
        try:
            if not self.connection.recv(1):
                self.server.peer_closed.set()
        except socket.timeout:
            pass


class DripUpstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "6")
        self.end_headers()
        try:
            for part in (b"{ ", b"  ", b" }"):
                self.wfile.write(part)
                time.sleep(0.8)
        except OSError:
            pass


class RobustnessTests(unittest.TestCase):
    def _run(self, handler, model, timeout=0):
        up = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        up.peer_closed = threading.Event()
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)
        cfg = parse_config({"routes": [{"name": "m", "total_timeout": timeout, "match": [model.split("-")[0] + "-*"],
                                        "url": "http://127.0.0.1:%d/x" % up.server_port}]})
        router = make_server(cfg, port=0)
        threading.Thread(target=router.serve_forever, daemon=True).start()
        self.addCleanup(router.server_close)
        self.addCleanup(router.shutdown)
        session = requests.Session()
        session.trust_env = False
        self.addCleanup(session.close)
        return up, session, "http://127.0.0.1:%d" % router.server_port

    def test_abrupt_upstream_recorded_as_error(self):
        up, session, base = self._run(AbruptUpstream, "abrupt-1")
        with request_logs(self) as cm:
            with session.post(
                base + "/v1/responses",
                json={"model": "abrupt-1", "input": "hi", "stream": True},
                stream=True,
                timeout=5,
            ) as r:
                data = b"".join(r.iter_content(chunk_size=None))
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"event: error", data)
        joined = "\n".join(cm.output)
        self.assertIn("outcome=error", joined)
        self.assertNotIn("outcome=ok", joined)

    def test_client_cancel_releases_upstream_promptly(self):
        up, session, base = self._run(CancelUpstream, "cancel-1")
        with request_logs(self) as cm:
            with session.post(
                base + "/v1/responses",
                json={"model": "cancel-1", "input": "hi", "stream": True},
                stream=True, timeout=5,
            ) as r:
                self.assertTrue(next(r.iter_content(chunk_size=None)))
            self.assertTrue(up.peer_closed.wait(1.5), "upstream never received EOF")
        self.assertIn("outcome=disconnected", cm.output[-1])

    def test_deadline_before_headers(self):
        up, session, base = self._run(SilentHeaders, "slow-1", timeout=1)
        with request_logs(self) as cm:
            r = session.post(base + "/responses", json={"model":"slow-1","input":"hi"}, timeout=4)
        self.assertEqual(r.status_code, 504)
        self.assertTrue(up.peer_closed.wait(1))
        self.assertIn("outcome=timeout", cm.output[-1])

    def test_deadline_on_dripping_json(self):
        _, session, base = self._run(DripUpstream, "slow-1", timeout=1)
        with request_logs(self) as cm:
            r = session.post(base + "/responses", json={"model":"slow-1","input":"hi"}, timeout=4)
        self.assertEqual(r.status_code, 504)
        self.assertIn("outcome=timeout", cm.output[-1])

    def test_deadline_during_silent_stream(self):
        up, session, base = self._run(CancelUpstream, "slow-1", timeout=1)
        with request_logs(self) as cm:
            r = session.post(base + "/responses", json={"model":"slow-1","input":"hi","stream":True}, timeout=4)
        self.assertIn(b"event: error", r.content)
        self.assertTrue(up.peer_closed.wait(1))
        self.assertIn("outcome=timeout", cm.output[-1])
