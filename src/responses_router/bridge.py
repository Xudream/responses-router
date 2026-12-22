"""Responses clients using a Chat Completions upstream."""

import logging
import time
import uuid


def message_content(parts):
    if isinstance(parts, str):
        return parts
    content = []
    for part in parts:
        if part["type"] in ("input_text", "output_text", "text"):
            content.append(dict(type="text", text=part["text"]))
        elif part["type"] == "input_image" and part.get("image_url"):
            image = {"url": part["image_url"]}
            if part.get("detail"):
                image["detail"] = part["detail"]
            content.append(dict(type="image_url", image_url=image))
        else:
            raise ValueError("unsupported message content for chat upstream")
    if all(x["type"] == "text" for x in content):
        return "".join(x["text"] for x in content)
    return content


def tool_name(item):
    if item.get("namespace"):
        return item["namespace"] + "__" + item["name"]
    return item["name"]


def chat_tools(body, namespaces):
    names = set()
    tools = []
    skipped = []
    choice = body.get("tool_choice")
    if choice is None:
        choice = "auto"
    selected = None
    if isinstance(choice, dict):
        if choice.get("type") == "function":
            selected = tool_name(choice)
        else:
            # 例如 {"type": "web_search"}：客户端明确选了 Chat 上游不支持的工具
            raise ValueError("unsupported tool choice for chat upstream")
    if choice == "none":
        return []
    for group in body.get("tools") or []:
        namespace = group["name"] if group.get("type") == "namespace" else None
        for tool in group["tools"] if namespace else [group]:
            if tool["type"] != "function":
                skipped.append(tool["type"])
                continue
            name = tool_name(dict(name=tool["name"], namespace=namespace))
            if name in names:
                raise ValueError("duplicate tool name after namespace conversion")
            names.add(name)
            if namespace:
                namespaces[name] = (namespace, tool["name"])
            fn = {
                k: tool[k] for k in ("description", "parameters", "strict") if k in tool
            }
            tools.append(dict(type="function", function=dict(name=name, **fn)))
    if selected is not None and selected not in names:
        raise ValueError("unsupported or unknown tool choice for chat upstream")
    if skipped:
        if not tools and choice != "none":
            raise ValueError("no compatible tools for chat upstream")
        logging.getLogger("responses_router").debug(
            "skipping optional tools: %r", skipped
        )
    return tools


def to_chat(body, namespaces):
    if body.get("previous_response_id") or body.get("conversation"):
        raise ValueError(
            "Chat upstream requires full input history instead of a response or conversation ID"
        )
    messages = []
    if body.get("instructions"):
        messages.append(dict(role="system", content=body["instructions"]))
    items = body.get("input", [])
    if isinstance(items, str):
        items = [dict(role="user", content=items)]
    pending = set()
    for item in items:
        kind = item.get("type", "message")
        if kind == "reasoning":
            continue
        if kind == "function_call":
            if not pending:
                messages.append(dict(role="assistant", content=None, tool_calls=[]))
            elif messages[-1]["role"] != "assistant":
                raise ValueError("missing tool results")
            cid = item["call_id"]
            if not cid or cid in pending:
                raise ValueError("missing or duplicate call_id")
            pending.add(cid)
            messages[-1]["tool_calls"].append(
                dict(
                    type="function",
                    id=cid,
                    function=dict(name=tool_name(item), arguments=item["arguments"]),
                )
            )
        elif kind == "function_call_output":
            cid = item["call_id"]
            if cid not in pending:
                raise ValueError("unmatched tool output")
            pending.remove(cid)
            messages.append(
                dict(
                    role="tool",
                    tool_call_id=cid,
                    content=message_content(item["output"]),
                )
            )
        elif kind == "message":
            if pending:
                raise ValueError("missing tool results")
            role = item["role"]
            messages.append(
                dict(
                    role="system" if role == "developer" else role,
                    content=message_content(item["content"]),
                )
            )
        else:
            raise ValueError(f"unsupported input item for chat upstream: {kind}")
    if pending:
        raise ValueError("missing tool results")
    out = dict(model=body["model"], messages=messages, stream=body.get("stream", False))
    if out["stream"]:
        out["stream_options"] = {"include_usage": True}
    for key in ("temperature", "top_p", "parallel_tool_calls", "user"):
        if key in body:
            out[key] = body[key]
    if "max_output_tokens" in body:
        out["max_tokens"] = body["max_output_tokens"]
    if (body.get("reasoning") or {}).get("effort"):
        out["reasoning_effort"] = body["reasoning"]["effort"]
    tools = chat_tools(body, namespaces)
    if tools:
        out["tools"] = tools
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        if choice["type"] != "function":
            raise ValueError("unsupported tool choice")
        choice = dict(type="function", function=dict(name=tool_name(choice)))
    if choice is not None and not (choice == "none" and not tools):
        out["tool_choice"] = choice
    fmt = (body.get("text") or {}).get("format")
    if fmt and fmt["type"] != "text":
        out["response_format"] = (
            dict(
                type="json_schema",
                json_schema={k: v for k, v in fmt.items() if k != "type"},
            )
            if fmt["type"] == "json_schema"
            else fmt
        )
    return out


def uid(prefix):
    return prefix + "_" + uuid.uuid4().hex


class MissingFinish(ValueError):
    """Chat stream ended without a finish reason."""


class ResponseStream:
    """Generate ordered Responses events from either Chat chunks or a full completion."""

    def __init__(self, model, namespaces):
        self.namespaces = namespaces
        self.response = dict(
            id=uid("resp"),
            object="response",
            created_at=int(time.time()),
            model=model,
            status="in_progress",
            output=[],
            error=None,
            incomplete_details=None,
            usage=None,
        )
        self.sequence = 0
        self.message = None
        self.calls = {}
        self.finish = None

    def event(self, kind, **values):
        event = dict(type="response." + kind, sequence_number=self.sequence, **values)
        self.sequence += 1
        return event

    def events(self, chunks):
        yield self.event("created", response=self.response)
        yield self.event("in_progress", response=self.response)
        for chunk in chunks:
            if chunk.get("usage"):
                u = chunk["usage"]
                i, o = u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
                self.response["usage"] = dict(
                    input_tokens=i,
                    output_tokens=o,
                    total_tokens=u.get("total_tokens", i + o),
                    input_tokens_details=dict(
                        cached_tokens=(u.get("prompt_tokens_details") or {}).get(
                            "cached_tokens", 0
                        )
                    ),
                    output_tokens_details=dict(
                        reasoning_tokens=(u.get("completion_tokens_details") or {}).get(
                            "reasoning_tokens", 0
                        )
                    ),
                )
            for choice in chunk.get("choices") or []:
                if choice.get("index", 0) != 0:
                    continue
                delta = choice.get("delta") or choice.get("message") or {}
                if self.finish:
                    # 有些服务端在 finish 后会重复发空 delta 的 chunk：忽略；有内容才算异常
                    if not delta:
                        continue
                    raise ValueError("data after finish")
                text = delta.get("content") or delta.get("refusal")
                if text:
                    yield from self.text_delta(text)
                for n, tc in enumerate(delta.get("tool_calls") or []):
                    yield from self.tool_delta(tc.get("index", n), tc)
                finish = choice.get("finish_reason")
                self.finish = "tool_calls" if finish == "function_call" else finish
        if self.finish is None:
            raise MissingFinish("missing Chat finish reason")
        if self.finish not in ("stop", "length", "tool_calls", "content_filter"):
            raise ValueError("missing or unsupported Chat finish reason")
        incomplete = self.finish in ("length", "content_filter")
        if self.finish == "tool_calls" and not self.calls:
            raise ValueError("missing calls")
        if any("index" not in c for c in self.calls.values()):
            raise ValueError("missing tool metadata")
        for index, item in enumerate(self.response["output"]):
            info = dict(output_index=index, item_id=item["id"])
            item["status"] = "incomplete" if incomplete else "completed"
            if item["type"] == "message":
                part = item["content"][0]
                yield self.event(
                    "output_text.done",
                    **info,
                    content_index=0,
                    text=part["text"],
                    logprobs=[],
                )
                yield self.event(
                    "content_part.done", **info, content_index=0, part=part
                )
            else:
                yield self.event(
                    "function_call_arguments.done",
                    **info,
                    name=item["name"],
                    arguments=item["arguments"],
                )
            yield self.event("output_item.done", output_index=index, item=item)
        if incomplete:
            self.response["incomplete_details"] = dict(
                reason="max_output_tokens"
                if self.finish == "length"
                else "content_filter"
            )
        self.response["status"] = "incomplete" if incomplete else "completed"
        yield self.event(self.response["status"], response=self.response)

    def text_delta(self, text):
        if self.message is None:
            self.message = len(self.response["output"])
            item = dict(
                id=uid("msg"),
                type="message",
                role="assistant",
                content=[],
                status="in_progress",
            )
            self.response["output"].append(item)
            yield self.event("output_item.added", output_index=self.message, item=item)
            part = dict(type="output_text", text="", annotations=[], logprobs=[])
            item["content"].append(part)
            yield self.event(
                "content_part.added",
                output_index=self.message,
                item_id=item["id"],
                content_index=0,
                part=part,
            )
        item = self.response["output"][self.message]
        item["content"][0]["text"] += text
        yield self.event(
            "output_text.delta",
            output_index=self.message,
            item_id=item["id"],
            content_index=0,
            delta=text,
            logprobs=[],
        )

    def tool_delta(self, n, tc):
        state = self.calls.setdefault(n, {})
        fn = tc.get("function") or {}
        args = fn.get("arguments") or ""
        if "index" not in state:
            if tc.get("id"):
                state["id"] = tc["id"]
            if fn.get("name"):
                state["name"] = fn["name"]
            args = state.get("args", "") + args
            if not state.get("id") or not state.get("name"):
                state["args"] = args
                return
            state["index"] = len(self.response["output"])
            item = dict(
                id=uid("fc"),
                type="function_call",
                name=state["name"],
                call_id=state["id"],
                arguments="",
                status="in_progress",
            )
            if item["name"] in self.namespaces:
                item["namespace"], item["name"] = self.namespaces[item["name"]]
            self.response["output"].append(item)
            yield self.event(
                "output_item.added", output_index=state["index"], item=item
            )
        item = self.response["output"][state["index"]]
        if tc.get("id") and tc["id"] != item["call_id"]:
            raise ValueError("conflicting tool index")
        if args:
            item["arguments"] += args
            yield self.event(
                "function_call_arguments.delta",
                output_index=state["index"],
                item_id=item["id"],
                delta=args,
            )
