"""Unit + end-to-end tests for responses-router (run with `python -m unittest` or pytest)."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from responses_router.config import Config, ConfigError, Route, parse_config
from responses_router.server import make_server
from responses_router.transforms import match_route, prepare_request
from responses_router.translate import (ChatStreamTranslator, chat_to_responses,
                                        iter_sse, responses_to_chat)


class TestRouting(unittest.TestCase):
    def setUp(self):
        self.cfg = parse_config({
            "routes": [
                {"name": "deepseek", "match": ["deepseek-*"], "url": "http://x/ds"},
                {"name": "chatgpt", "match": ["gpt-*", "codex-*", "o[1-9]*"], "url": "http://x/cg",
                 "preset": "chatgpt"},
            ]
        })

    def test_match_first_wins(self):
        self.assertEqual(match_route(self.cfg.routes, "deepseek-flash").name, "deepseek")
        self.assertEqual(match_route(self.cfg.routes, "gpt-6.1-sol").name, "chatgpt")
        self.assertEqual(match_route(self.cfg.routes, "codex-auto-review").name, "chatgpt")
        self.assertEqual(match_route(self.cfg.routes, "o3-mini").name, "chatgpt")
        self.assertIsNone(match_route(self.cfg.routes, "glm-5.3"))

    def test_bad_config_raises(self):
        from responses_router.config import ConfigError
        with self.assertRaises(ConfigError):
            parse_config({"routes": [{"name": "x", "url": "http://x"}]})


class TestTransforms(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(codex_home="/nonexistent")
        self.cg = Route(name="chatgpt", match=["gpt-*"], url="http://x", preset="chatgpt")

    def test_chatgpt_preset_sets_store_false_and_drops_foreign_reasoning(self):
        payload = {
            "model": "gpt-6.1-sol",
            "input": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                {"type": "reasoning", "summary": [], "content": [{"type": "reasoning_text", "text": "thinking..."}],
                 "encrypted_content": "e124efe0-82ce-49cc-bbf7-ee17b2fdaef3-0"},
                {"type": "reasoning", "summary": [], "content": [],
                 "encrypted_content": "A" * 400},
            ],
        }
        _body, headers, _px = prepare_request(self.cg, payload, {"authorization": "Bearer x"}, self.cfg)
        self.assertFalse(payload["store"])
        types = [i.get("type") for i in payload["input"]]
        self.assertEqual(types, ["message", "reasoning"])
        self.assertGreaterEqual(len(payload["input"][1]["encrypted_content"]), 100)
        self.assertEqual(headers["originator"], "codex_cli_rs")

    def test_chatgpt_auth_passthrough_and_account_header(self):
        payload = {"model": "gpt-6.1-sol", "input": []}
        headers_in = {"authorization": "Bearer incoming-token", "chatgpt-account-id": "acct-1",
                      "originator": "codex_exec"}
        _b, headers, _px = prepare_request(self.cg, payload, headers_in, self.cfg)
        self.assertEqual(headers["Authorization"], "Bearer incoming-token")
        self.assertEqual(headers["chatgpt-account-id"], "acct-1")
        self.assertEqual(headers["originator"], "codex_exec")

    def test_missing_chatgpt_auth_raises(self):
        with self.assertRaises(ValueError):
            prepare_request(self.cg, {"model": "gpt-6.1-sol", "input": []}, {}, self.cfg)

    def test_bearer_auth_from_env(self):
        import os
        os.environ["RR_TEST_KEY"] = "sk-test"
        route = Route(name="ds", match=["deepseek-*"], url="http://x", auth="bearer", api_key_env="RR_TEST_KEY")
        _b, headers, _px = prepare_request(route, {"model": "deepseek-flash", "input": []}, {}, self.cfg)
        self.assertEqual(headers["Authorization"], "Bearer sk-test")


class TestTranslate(unittest.TestCase):
    def test_chat_to_responses(self):
        body = {
            "model": "mock-1",
            "messages": [
                {"role": "system", "content": "be nice"},
                {"role": "user", "content": "hi"},
                {"role": "assistant", "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "call_1", "content": "result"},
            ],
            "tools": [{"type": "function", "function": {"name": "get", "parameters": {"type": "object"}}}],
            "max_tokens": 50,
            "stream": True,
        }
        out = chat_to_responses(body)
        self.assertEqual(out["instructions"], "be nice")
        self.assertEqual(out["max_output_tokens"], 50)
        self.assertTrue(out["stream"])
        kinds = [i.get("type") for i in out["input"]]
        self.assertEqual(kinds, ["message", "function_call", "function_call_output"])
        self.assertEqual(out["tools"][0]["name"], "get")

    def test_responses_to_chat(self):
        resp = {
            "id": "resp_1", "created_at": 1, "status": "completed", "model": "mock-1",
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "hello"}]}],
            "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        }
        chat = responses_to_chat(resp, "mock-1")
        self.assertEqual(chat["choices"][0]["message"]["content"], "hello")
        self.assertEqual(chat["choices"][0]["finish_reason"], "stop")
        self.assertEqual(chat["usage"]["total_tokens"], 5)

    def test_stream_translator(self):
        tr = ChatStreamTranslator("mock-1")
        self.assertIn("role", tr.start())
        p1 = tr.process("response.output_text.delta", json.dumps({"type": "response.output_text.delta", "delta": "hel"}))
        p2 = tr.process("response.output_text.delta", json.dumps({"type": "response.output_text.delta", "delta": "lo"}))
        p3 = tr.process("response.completed", json.dumps({
            "type": "response.completed",
            "response": {"usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3}}}))
        self.assertTrue(any("hel" in x for x in p1))
        self.assertTrue(any("lo" in x for x in p2))
        self.assertEqual(len(p3), 2)
        self.assertIn("data: [DONE]", p3[1])
        self.assertIn('"finish_reason": "stop"', p3[0])


class _FakeUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        _FakeUpstream.received.append({"path": self.path, "body": body, "headers": dict(self.headers)})
        model = body.get("model")
        completed = {
            "id": "resp_1", "object": "response", "created_at": 1, "model": model,
            "status": "completed",
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "hello"}]}],
            "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        }
        if not body.get("stream"):
            data = json.dumps(completed).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        events = [
            ("response.created", {"type": "response.created", "response": {"id": "resp_1"}}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "hel"}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "lo"}),
            ("response.completed", {"type": "response.completed", "response": completed}),
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for name, obj in events:
            chunk = ("event: %s\ndata: %s\n\n" % (name, json.dumps(obj))).encode()
            self.wfile.write(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), _FakeUpstream)
        cls.up_port = cls.up.server_address[1]
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cfg = Config(routes=[
            Route(name="mock", match=["mock-*"], url="http://127.0.0.1:%d/responses" % cls.up_port,
                  auth="none", models=["mock-1"]),
        ])
        cls.router = make_server(cfg, host="127.0.0.1", port=0)
        cls.base = "http://127.0.0.1:%d" % cls.router.server_address[1]
        threading.Thread(target=cls.router.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.router.shutdown()
        cls.up.shutdown()

    def setUp(self):
        _FakeUpstream.received.clear()

    def test_health_and_models(self):
        self.assertEqual(requests.get(self.base + "/health").json()["ok"], True)
        data = requests.get(self.base + "/v1/models").json()
        self.assertEqual([m["id"] for m in data["data"]], ["mock-1"])

    def test_responses_stream_bridge_to_chat(self):
        body = {"model": "mock-1", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        r = requests.post(self.base + "/v1/chat/completions", json=body, stream=True)
        self.assertEqual(r.status_code, 200)
        text = "".join(chunk.decode() for chunk in r.iter_content(chunk_size=None))
        self.assertIn('"content": "hel"', text)
        self.assertIn('"content": "lo"', text)
        self.assertIn("data: [DONE]", text)
        sent = _FakeUpstream.received[0]
        self.assertTrue(sent["body"]["stream"])
        self.assertEqual(sent["body"]["input"][0]["role"], "user")

    def test_chat_non_stream(self):
        body = {"model": "mock-1", "messages": [{"role": "user", "content": "hi"}]}
        r = requests.post(self.base + "/v1/chat/completions", json=body)
        self.assertEqual(r.status_code, 200)
        j = r.json()
        self.assertEqual(j["choices"][0]["message"]["content"], "hello")
        self.assertEqual(j["object"], "chat.completion")

    def test_responses_non_stream_aggregated(self):
        body = {"model": "mock-1", "input": [{"role": "user", "content": "hi"}]}
        r = requests.post(self.base + "/v1/responses", json=body)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["output"][0]["content"][0]["text"], "hello")

    def test_unknown_model_400(self):
        r = requests.post(self.base + "/v1/responses", json={"model": "nope", "input": []})
        self.assertEqual(r.status_code, 400)


class TestReviewFixes(unittest.TestCase):
    def test_chatgpt_account_id_fallback_with_incoming_auth(self):
        from unittest.mock import patch

        cfg = Config(routes=[])
        route = Route(name="chatgpt", match=["gpt-*"], url="http://x", preset="chatgpt")
        with patch(
            "responses_router.transforms._codex_tokens",
            return_value=("tok-from-file", "acct-from-file"),
        ):
            # 外来 token 不能配本机 account_id，也不该覆盖它
            _b, headers, _px = prepare_request(
                route, {"model": "gpt-x", "input": []},
                {"authorization": "Bearer client-token"}, cfg,
            )
            self.assertEqual(headers["Authorization"], "Bearer client-token")
            self.assertNotIn("chatgpt-account-id", headers)
            # 客户端带的就是本机 codex 登录 token 时，才补成对的 account_id
            _b, headers, _px = prepare_request(
                route, {"model": "gpt-x", "input": []},
                {"authorization": "Bearer tok-from-file"}, cfg,
            )
            self.assertEqual(headers["Authorization"], "Bearer tok-from-file")
            self.assertEqual(headers["chatgpt-account-id"], "acct-from-file")
            _b, headers2, _px = prepare_request(
                route, {"model": "gpt-x", "input": []}, {}, cfg
            )
            self.assertEqual(headers2["Authorization"], "Bearer tok-from-file")
            self.assertEqual(headers2["chatgpt-account-id"], "acct-from-file")

    def test_tool_arguments_done_completes_partial_delta(self):
        tr = ChatStreamTranslator("m")
        tr.start()
        tr.process_object({"type": "response.output_item.added", "output_index": 0,
                           "item": {"type": "function_call", "call_id": "c1", "name": "f",
                                    "arguments": ""}})
        out = tr.process_object({"type": "response.function_call_arguments.delta",
                                 "output_index": 0, "delta": '{"a":'})
        out += tr.process_object({"type": "response.function_call_arguments.done",
                                  "output_index": 0, "arguments": '{"a":1}'})
        args = ""
        for piece in out:
            obj = json.loads(piece[6:])
            for tc in obj["choices"][0]["delta"].get("tool_calls") or []:
                args += tc["function"].get("arguments") or ""
        self.assertEqual(args, '{"a":1}')
        with self.assertRaises(ValueError):
            tr.process_object({"type": "response.function_call_arguments.done",
                               "output_index": 0, "arguments": '{"b":2}'})

    def test_text_snapshot_completes_partial_delta(self):
        tr = ChatStreamTranslator("m")
        tr.start()
        out = tr.process_object({"type": "response.output_text.delta", "delta": "hel"})
        resp = {"output": [{"type": "message", "role": "assistant",
                            "content": [{"type": "output_text", "text": "hello"}]}],
                "usage": {}}
        out += tr.process_object({"type": "response.completed", "response": resp})
        content = "".join(
            json.loads(p[6:])["choices"][0]["delta"].get("content", "")
            for p in out
            if p.startswith("data: {")
        )
        self.assertEqual(content, "hello")

    def test_route_params_drop_override_reasoning_map(self):
        cfg = parse_config({"routes": [{
            "name": "r", "match": ["m-*"], "url": "http://x", "auth": "none",
            "params": {"drop": ["seed"], "override": {"store": False}},
            "reasoning_map": {"minimal": "low"},
        }]})
        route = cfg.routes[0]
        payload = {"model": "m-1", "seed": 1, "store": True,
                   "reasoning": {"effort": "minimal"}}
        body, _headers, _px = prepare_request(route, payload, {}, cfg)
        out = json.loads(body)
        self.assertNotIn("seed", out)
        self.assertIs(out["store"], False)
        self.assertEqual(out["reasoning"]["effort"], "low")
        with self.assertRaises(Exception):
            parse_config({"routes": [{"name": "b", "match": ["x"], "url": "http://x",
                                      "params": {"bogus": []}}]})

    def test_tool_choice_selective_filtering(self):
        from responses_router.bridge import chat_tools

        tools = [{"type": "function", "name": "read", "parameters": {}},
                 {"type": "web_search"}]
        out = chat_tools({"tools": tools,
                          "tool_choice": {"type": "function", "name": "read"}}, {})
        self.assertEqual([t["function"]["name"] for t in out], ["read"])
        with self.assertRaises(ValueError):
            chat_tools({"tools": tools, "tool_choice": {"type": "web_search"}}, {})
        with self.assertRaises(ValueError):
            chat_tools({"tools": [{"type": "web_search"}], "tool_choice": "required"}, {})
        self.assertEqual(chat_tools({"tools": tools, "tool_choice": "none"}, {}), [])
        self.assertEqual(
            len(chat_tools({"tools": tools, "tool_choice": "required"}, {})), 1
        )

    def test_orphan_tool_arguments_delta_is_ignored(self):
        tr = ChatStreamTranslator("m")
        tr.start()
        self.assertEqual(
            tr.process_object(
                {"type": "response.function_call_arguments.delta",
                 "output_index": 5, "delta": "{"}
            ),
            [],
        )
        out = tr.process_object(
            {"type": "response.completed", "response": {"output": [], "usage": {}}}
        )
        self.assertTrue(any("data: [DONE]" in x for x in out))

    def test_iter_sse_skips_empty_data(self):
        lines = ["event: x", "data: ", "", 'data: {"a": 1}', ""]
        self.assertEqual(list(iter_sse(lines)), [("", '{"a": 1}')])

    def test_single_without_usage(self):
        from responses_router.server import Handler

        captured = []

        class Dummy:
            model = "m"

            def _chunk(self, d):
                captured.append(d)

        Handler._single(
            Dummy(),
            {"choices": [{"message": {"role": "assistant", "content": "hi"},
                          "finish_reason": "stop"}]},
        )
        text = b"".join(captured).decode()
        self.assertIn("hi", text)
        self.assertIn("[DONE]", text)


    def test_chat_to_responses_forwards_more_params(self):
        out = chat_to_responses({
            "model": "m", "messages": [{"role": "user", "content": "hi"}],
            "presence_penalty": 0.5, "frequency_penalty": -0.2, "seed": 7,
            "top_logprobs": 3, "store": False, "service_tier": "auto",
        })
        # 非 Responses 标准参数不再透传（上游可能严格校验）
        self.assertNotIn("presence_penalty", out)
        self.assertNotIn("frequency_penalty", out)
        self.assertNotIn("seed", out)
        self.assertEqual(out["top_logprobs"], 3)
        self.assertIs(out["store"], False)
        self.assertEqual(out["service_tier"], "auto")

    def test_bridge_stream_tolerates_duplicate_finish_and_null_choices(self):
        from responses_router.bridge import ResponseStream

        chunks = [
            {"choices": None},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "c1", "function": {"name": "f", "arguments": "{}"}}]},
                "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "function_call"}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "function_call"}]},
            {"choices": []},
        ]
        events = list(ResponseStream("m", {}).events(chunks))
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["output"][0]["type"], "function_call")


if __name__ == "__main__":
    unittest.main()


class TestFinalFixes(unittest.TestCase):
    def _cfg(self, **extra):
        return parse_config(
            {"routes": [dict(name="c", match=["c-*"], url="https://example.test/x", **extra)]}
        )

    def test_reasoning_map_chat_upstream(self):
        from responses_router.bridge import to_chat

        cfg = self._cfg(protocol="chat_completions", reasoning_map={"xhigh": "high"})
        payload = to_chat(
            {"model": "c-1", "input": "hi", "reasoning": {"effort": "xhigh"}}, {}
        )
        out, _, _ = prepare_request(cfg.routes[0], payload, {}, cfg)
        self.assertEqual(json.loads(out)["reasoning_effort"], "high")

    def test_reasoning_map_responses_upstream(self):
        cfg = self._cfg(reasoning_map={"xhigh": "high"})
        out, _, _ = prepare_request(
            cfg.routes[0],
            {"model": "c-1", "input": "hi", "reasoning": {"effort": "xhigh"}},
            {},
            cfg,
        )
        self.assertEqual(json.loads(out)["reasoning"]["effort"], "high")

    def test_params_override_protected_rejected(self):
        for key, val in (
            ("model", "x"),
            ("stream", True),
            ("input", "x"),
            ("messages", []),
        ):
            with self.assertRaises(ConfigError):
                self._cfg(params={"override": {key: val}})

    def test_params_drop_protected_rejected(self):
        for key in ("model", "stream", "input", "messages"):
            with self.subTest(key=key), self.assertRaises(ConfigError):
                self._cfg(params={"drop": ["seed", key]})

    def test_nested_override_is_request_local(self):
        cfg = self._cfg(
            params={"override": {"reasoning": {"effort": "xhigh"}}},
            reasoning_map={"xhigh": "high", "high": "medium"},
        )
        route = cfg.routes[0]
        for _ in range(2):
            body, _, _ = prepare_request(route, {"model": "c-1"}, {}, cfg)
            self.assertEqual(json.loads(body)["reasoning"]["effort"], "high")
        self.assertEqual(route.params_override["reasoning"]["effort"], "xhigh")

    def test_chatgpt_preset_wins_over_override(self):
        cfg = parse_config(
            {
                "routes": [
                    dict(
                        name="g",
                        match=["gpt-*"],
                        url="https://example.test/responses",
                        preset="chatgpt",
                        auth="passthrough",
                        params={"override": {"store": True}},
                    )
                ]
            }
        )
        out, _, _ = prepare_request(
            cfg.routes[0],
            {"model": "gpt-x", "input": "hi", "stream": True},
            {"Authorization": "Bearer client-token"},
            cfg,
        )
        self.assertFalse(json.loads(out)["store"])

    def test_total_timeout_validated(self):
        self.assertEqual(self._cfg(total_timeout=30).routes[0].total_timeout, 30)
        self.assertEqual(self._cfg().routes[0].total_timeout, 0)
        with self.assertRaises(ConfigError):
            self._cfg(total_timeout=-1)
        with self.assertRaises(ConfigError):
            self._cfg(total_timeout=True)


class TestTransportLifecycle(unittest.TestCase):
    def test_new_session_works_outside_exchange(self):
        from responses_router.transport import new_session

        class Ping(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Ping)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        session = new_session()
        self.addCleanup(session.close)
        r = session.get("http://127.0.0.1:%d/" % srv.server_port, timeout=3)
        self.assertEqual(r.text, "ok")

    def test_abnormal_producer_retires_and_closes_session(self):
        import socket
        import time

        from responses_router.transport import new_session, upstream

        class FakeHandler:
            deadline = None

            def __init__(self):
                a, b = socket.socketpair()
                self.connection = a
                self._peer = b
                self.session = new_session()

        handler = FakeHandler()
        self.addCleanup(handler._peer.close)
        self.addCleanup(handler.connection.close)
        old = handler.session
        closed = []
        orig_close = old.close
        old.close = lambda: (closed.append(1), orig_close())

        tmp = socket.socket()
        tmp.bind(("127.0.0.1", 0))
        port = tmp.getsockname()[1]
        tmp.close()
        route = Route(
            name="bad",
            match=["bad-*"],
            url="http://127.0.0.1:%d/x" % port,
            read_timeout=1,
        )
        with self.assertRaises(requests.RequestException):
            with upstream(handler, route, (b"{}", {}, None)):
                pass
        self.assertIsNot(handler.session, old)
        deadline = time.time() + 2
        while not closed and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(closed), 1)
