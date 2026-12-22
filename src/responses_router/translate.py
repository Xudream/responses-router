"""Chat Completions <-> Responses API translation.

The router speaks Responses API to upstreams. Clients that only know
``/v1/chat/completions`` (most tools, OpenAI SDK `chat.completions`) are
bridged here.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Dict, Iterable, List, Tuple

# ---------------------------------------------------------------------------
# chat.completions -> responses
# ---------------------------------------------------------------------------


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") in ("text", "input_text", "output_text"):
                    parts.append(str(p.get("text") or ""))
                elif "text" in p:
                    parts.append(str(p.get("text") or ""))
            elif isinstance(p, str):
                parts.append(p)
        return "".join(parts)
    return str(content)


def chat_to_responses(body: Dict[str, Any]) -> Dict[str, Any]:
    """Translate a chat.completions request body into a Responses request."""
    payload: Dict[str, Any] = {"model": body.get("model")}
    instructions: List[str] = []
    items: List[Dict[str, Any]] = []

    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role in ("system", "developer"):
            t = _text_of(msg.get("content"))
            if t:
                instructions.append(t)
            continue
        if role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": msg.get("tool_call_id") or "",
                    "output": _text_of(msg.get("content")),
                }
            )
            continue
        if role == "assistant" and msg.get("tool_calls"):
            text = _text_of(msg.get("content"))
            if text:
                items.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                )
            for tc in msg["tool_calls"] or []:
                fn = (tc or {}).get("function") or {}
                items.append(
                    {
                        "type": "function_call",
                        "call_id": tc.get("id") or "",
                        "name": fn.get("name") or "",
                        "arguments": fn.get("arguments") or "{}",
                    }
                )
            continue
        # user / assistant plain message
        content = msg.get("content")
        if isinstance(content, list):
            parts: List[Dict[str, Any]] = []
            for p in content:
                if isinstance(p, dict) and p.get("type") in (
                    "image_url",
                    "input_image",
                ):
                    url = p.get("image_url")
                    detail = (
                        url.get("detail") if isinstance(url, dict) else p.get("detail")
                    )
                    if isinstance(url, dict):
                        url = url.get("url")
                    parts.append({"type": "input_image", "image_url": url})
                    if detail:
                        parts[-1]["detail"] = detail
                else:
                    if isinstance(p, dict) and "text" not in p:
                        raise ValueError("unsupported Chat content")
                    parts.append(
                        {
                            "type": "output_text"
                            if role == "assistant"
                            else "input_text",
                            "text": _text_of([p]),
                        }
                    )
            parts_out = parts
        else:
            parts_out = [
                {
                    "type": "input_text" if role == "user" else "output_text",
                    "text": _text_of(content),
                }
            ]
        items.append({"type": "message", "role": role, "content": parts_out})

    if instructions:
        payload["instructions"] = "\n\n".join(instructions)
    payload["input"] = items

    if body.get("tools"):
        tools = []
        for t in body["tools"]:
            if isinstance(t, dict) and t.get("type") == "function" and "function" in t:
                fn = t["function"] or {}
                tools.append(
                    {
                        "type": "function",
                        "name": fn.get("name") or "",
                        "description": fn.get("description") or "",
                        **({"strict": fn["strict"]} if "strict" in fn else {}),
                        "parameters": fn.get("parameters")
                        or {"type": "object", "properties": {}},
                    }
                )
            else:
                tools.append(t)
        payload["tools"] = tools

    tc = body.get("tool_choice")
    if tc is not None:
        if isinstance(tc, dict) and tc.get("type") == "function" and "function" in tc:
            payload["tool_choice"] = {
                "type": "function",
                "name": (tc["function"] or {}).get("name") or "",
            }
        else:
            payload["tool_choice"] = tc

    if body.get("max_tokens") is not None:
        payload["max_output_tokens"] = body["max_tokens"]
    if body.get("max_completion_tokens") is not None:
        payload["max_output_tokens"] = body["max_completion_tokens"]
    for k in (
        "temperature",
        "top_p",
        "parallel_tool_calls",
        "top_logprobs",
        "user",
        "metadata",
        "store",
        "truncation",
        "service_tier",
        "safety_identifier",
        "prompt_cache_key",
    ):
        if body.get(k) is not None:
            payload[k] = body[k]
    if body.get("reasoning_effort"):
        payload["reasoning"] = {"effort": body["reasoning_effort"]}
    fmt = body.get("response_format")
    if fmt:
        payload["text"] = {
            "format": (
                {"type": "json_schema", **fmt["json_schema"]}
                if fmt.get("type") == "json_schema"
                else fmt
            )
        }
    payload["stream"] = bool(body.get("stream"))
    return payload


# ---------------------------------------------------------------------------
# responses -> chat.completions
# ---------------------------------------------------------------------------


def responses_to_chat(resp: Dict[str, Any], model: str) -> Dict[str, Any]:
    """convert a completed Responses object into a chat.completion JSON."""
    text_parts: List[str] = []
    tool_calls: List[Dict[str, Any]] = []
    for item in resp.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                    text_parts.append(c.get("text") or "")
        elif item.get("type") == "function_call":
            tool_calls.append(
                {
                    "id": item.get("call_id") or item.get("id") or "",
                    "type": "function",
                    "function": {
                        "name": item.get("name") or "",
                        "arguments": item.get("arguments") or "",
                    },
                }
            )
    finish = "tool_calls" if tool_calls else "stop"
    if resp.get("status") == "incomplete":
        reason = ((resp.get("incomplete_details") or {}).get("reason")) or ""
        if "max_output_tokens" in reason:
            finish = "length"
        elif reason == "content_filter":
            finish = "content_filter"

    usage = resp.get("usage") or {}
    out: Dict[str, Any] = {
        "id": resp.get("id") or "chatcmpl-router",
        "object": "chat.completion",
        "created": int(resp.get("created_at") or time.time()),
        "model": model or resp.get("model") or "",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "".join(text_parts)
                    if text_parts
                    else (None if tool_calls else ""),
                    **({"tool_calls": tool_calls} if tool_calls else {}),
                },
                "finish_reason": finish,
            }
        ],
        "usage": {
            "prompt_tokens": usage.get("input_tokens", 0) or 0,
            "completion_tokens": usage.get("output_tokens", 0) or 0,
            "total_tokens": usage.get("total_tokens", 0) or 0,
        },
    }
    return out


# ---------------------------------------------------------------------------
# SSE: Responses events -> chat.completion.chunk stream
# ---------------------------------------------------------------------------


def iter_sse(lines: Iterable[str]) -> Iterable[Tuple[str, str]]:
    """Yield (event_name, data_str) from SSE text lines."""
    event = ""
    data: List[str] = []
    for raw in lines:
        line = (
            raw.rstrip("\r\n")
            if isinstance(raw, str)
            else raw.decode("utf-8", "replace").rstrip("\r\n")
        )
        if line == "":
            if data and "".join(data).strip():
                yield event, "\n".join(data)
            event, data = "", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
    if data and "".join(data).strip():
        yield event, "\n".join(data)


class ChatStreamTranslator:
    """Stateful translator from Responses SSE events to chat.completion.chunk."""

    def __init__(self, model: str, chat_id: str = "chatcmpl-router"):
        self.model = model
        self.id = (
            chat_id if chat_id != "chatcmpl-router" else "chatcmpl-" + uuid.uuid4().hex
        )
        self.created = int(time.time())
        self._started = False
        self._tool_index = 0
        self._text = ""
        self._args_text: Dict[int, str] = {}
        self._output_to_tool: Dict[int, int] = {}

    def _chunk(
        self, delta: Dict[str, Any], finish: Any = None, usage: Any = None
    ) -> str:
        obj: Dict[str, Any] = {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if usage is not None:
            obj["usage"] = usage
        return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

    def start(self) -> str:
        if self._started:
            return ""
        self._started = True
        return self._chunk({"role": "assistant", "content": ""})

    def process(self, event: str, data: str) -> List[str]:
        try:
            obj = json.loads(data)
        except ValueError:
            raise ValueError("invalid SSE data") from None
        return self.process_object(obj, event)

    def process_object(self, obj, event=""):
        etype = obj.get("type") or event
        out: List[str] = []
        if etype == "response.output_text.delta":
            text = obj.get("delta") or ""
            self._text += text
            out.append(self._chunk({"content": text}))
        elif etype == "response.output_item.added":
            item = obj.get("item") or {}
            if item.get("type") == "function_call":
                idx = self._tool_index
                self._tool_index += 1
                self._output_to_tool[int(obj.get("output_index", 0))] = idx
                args = item.get("arguments") or ""
                if args:
                    self._args_text[idx] = args
                out.append(
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": idx,
                                    "id": item.get("call_id") or item.get("id") or "",
                                    "type": "function",
                                    "function": {
                                        "name": item.get("name") or "",
                                        "arguments": args,
                                    },
                                }
                            ]
                        }
                    )
                )
        elif etype in (
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
        ):
            idx = self._output_to_tool.get(int(obj.get("output_index", 0)))
            if idx is None:
                # 没先见过 output_item.added 的孤立参数事件：忽略，别打断整条流
                return []
            prev = self._args_text.get(idx, "")
            if etype.endswith(".done"):
                full = obj.get("arguments")
                if full is None:
                    full = obj.get("delta") or ""
                if not full or full == prev:
                    return []
                if not full.startswith(prev):
                    raise ValueError("conflicting tool arguments")
                rest = full[len(prev):]
                self._args_text[idx] = full
                return out + [
                    self._chunk(
                        {"tool_calls": [{"index": idx, "function": {"arguments": rest}}]}
                    )
                ]
            args = obj.get("delta") or ""
            if not args:
                return []
            self._args_text[idx] = prev + args
            out.append(
                self._chunk(
                    {
                        "tool_calls": [
                            {
                                "index": idx,
                                "function": {"arguments": args},
                            }
                        ]
                    }
                )
            )
        elif etype in ("response.completed", "response.incomplete"):
            resp = obj["response"]
            if not isinstance(resp, dict):
                raise ValueError("invalid terminal response")
            # 快照里的文本：补齐增量没发完的部分（正常情况等于已发文本）
            content = (
                responses_to_chat(resp, self.model)["choices"][0]["message"]["content"]
                or ""
            )
            if content:
                if not self._text:
                    out.append(self._chunk({"content": content}))
                    self._text = content
                elif content == self._text:
                    pass
                elif content.startswith(self._text):
                    rest = content[len(self._text):]
                    out.append(self._chunk({"content": rest}))
                    self._text = content
                else:
                    raise ValueError("conflicting text snapshot")
            for i, item in enumerate(resp.get("output") or []):
                if not isinstance(item, dict) or item.get("type") != "function_call":
                    continue
                if i not in self._output_to_tool:
                    out.extend(
                        self.process_object(
                            dict(
                                type="response.output_item.added",
                                output_index=i,
                                item=item,
                            )
                        )
                    )
                else:
                    full = item.get("arguments") or ""
                    if full:
                        out.extend(
                            self.process_object(
                                dict(
                                    type="response.function_call_arguments.done",
                                    output_index=i,
                                    arguments=full,
                                )
                            )
                        )
            has_tools = self._tool_index > 0
            finish = "tool_calls" if has_tools else "stop"
            if etype == "response.incomplete":
                finish = (
                    "content_filter"
                    if (resp.get("incomplete_details") or {}).get("reason")
                    == "content_filter"
                    else "length"
                )
            usage = resp.get("usage") or {}
            out.append(
                self._chunk(
                    {},
                    finish=finish,
                    usage={
                        "prompt_tokens": usage.get("input_tokens", 0) or 0,
                        "completion_tokens": usage.get("output_tokens", 0) or 0,
                        "total_tokens": usage.get("total_tokens", 0) or 0,
                    },
                )
            )
            out.append("data: [DONE]\n\n")
        return out
