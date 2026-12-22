"""Route matching, auth headers and per-preset request transforms."""

from __future__ import annotations

import fnmatch
import json
import os
from copy import deepcopy
from typing import Dict, List, Optional, Tuple

from .config import Config, Route


def match_route(routes: List[Route], model: str) -> Optional[Route]:
    """Return the first route whose glob patterns match ``model``."""
    m = (model or "").lower()
    for route in routes:
        if m in route.aliases:
            return route
        for pat in route.patterns():
            if fnmatch.fnmatchcase(m, pat.lower()):
                return route
    return None


def _codex_tokens(codex_home: str) -> Tuple[Optional[str], Optional[str]]:
    try:
        with open(
            os.path.join(os.path.expanduser(codex_home), "auth.json"), encoding="utf-8"
        ) as f:
            data = json.load(f)
        tokens = data.get("tokens") or {}
        return tokens.get("access_token"), tokens.get("account_id")
    except Exception:
        return None, None


def _proxy_for(route: Route) -> Optional[Dict[str, str]]:
    if not route.proxy:
        return None
    val = route.proxy.strip()
    if val.lower() in ("system", "env", "default"):
        return None
    return {"http": val, "https": val}


def _strip_foreign_reasoning(payload: dict) -> None:
    """Drop reasoning items the ChatGPT backend would reject.

    The ChatGPT Codex backend only accepts reasoning items it generated itself:
    ``content`` must be empty and ``encrypted_content`` must be its real
    ciphertext (long base64 blob). Other providers (DeepSeek etc.) put readable
    ``reasoning_text`` in ``content`` and a short pseudo id in
    ``encrypted_content``; forwarding those yields HTTP 400
    ``array_above_max_length`` / ``invalid_encrypted_content``.
    """
    inp = payload.get("input")
    if not isinstance(inp, list):
        return
    kept = []
    for it in inp:
        if isinstance(it, dict) and it.get("type") == "reasoning":
            if it.get("content"):
                continue
            if len(str(it.get("encrypted_content") or "")) < 100:
                continue
        kept.append(it)
    payload["input"] = kept


def prepare_request(
    route: Route, payload: dict, incoming: Dict[str, str], cfg: Config
) -> Tuple[bytes, Dict[str, str], Optional[Dict[str, str]]]:
    """Apply auth + preset transforms.

    Returns (body_bytes, upstream_headers, proxies). Raises ValueError with a
    client-facing message when credentials are missing.
    """
    hdrs_l = {k.lower(): v for k, v in (incoming or {}).items()}
    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if payload.get("stream") else "application/json",
    }
    for k, v in route.headers.items():
        headers[k] = v

    if "model" in payload:
        payload["model"] = route.target(payload["model"])
    for key in route.params_drop:
        payload.pop(key, None)
    if route.params_override:
        payload.update(deepcopy(route.params_override))
    if route.reasoning_map:
        if isinstance(payload.get("reasoning"), dict):
            effort = payload["reasoning"].get("effort")
            if isinstance(effort, str) and effort in route.reasoning_map:
                payload["reasoning"]["effort"] = route.reasoning_map[effort]
        effort = payload.get("reasoning_effort")
        if isinstance(effort, str) and effort in route.reasoning_map:
            payload["reasoning_effort"] = route.reasoning_map[effort]
    if route.reasoning == "drop" and isinstance(payload.get("input"), list):
        payload["input"] = [
            x
            for x in payload["input"]
            if not isinstance(x, dict) or x.get("type") != "reasoning"
        ]
    if route.preset == "chatgpt":
        payload["store"] = False
        if isinstance(payload.get("input"), str):
            payload["input"] = [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": payload["input"]}],
                }
            ]
        if route.reasoning == "auto":
            _strip_foreign_reasoning(payload)
        headers["originator"] = hdrs_l.get("originator") or "codex_cli_rs"
        # 透传 Codex 客户端的识别/会话头（保持客户端原始头名大小写），避免上游只看到 python-requests 指纹
        orig_names = {k.lower(): k for k in (incoming or {})}
        for h in (
            "user-agent",
            "openai-beta",
            "version",
            "session-id",
            "session_id",
            "thread-id",
            "x-client-request-id",
            "x-openai-subagent",
            "x-responsesapi-include-timing-metrics",
        ):
            if hdrs_l.get(h):
                headers[orig_names.get(h, h)] = hdrs_l[h]

    if route.auth == "none":
        pass
    elif route.auth == "bearer":
        key = route.api_key or (
            os.environ.get(route.api_key_env) if route.api_key_env else None
        )
        if not key:
            raise ValueError(
                "route %s: missing API key (set %s or api_key)"
                % (route.name, route.api_key_env or "api_key_env")
            )
        headers["Authorization"] = "Bearer " + key
    else:  # passthrough
        auth = hdrs_l.get("authorization") or ""
        acct = hdrs_l.get("chatgpt-account-id")
        if route.preset == "chatgpt":
            tok, codex_acct = _codex_tokens(cfg.resolve_codex_home())
            if not auth and tok:
                auth = "Bearer " + tok
                if not acct:
                    acct = codex_acct
            elif auth and not acct and tok and auth == "Bearer " + tok:
                # account_id 必须和对应的 token 成对使用，只有 token 就是本机 codex 登录那个时才补
                acct = codex_acct
        if auth:
            headers["Authorization"] = auth
        elif route.preset == "chatgpt":
            raise ValueError(
                "route %s: no ChatGPT authorization. Set requires_openai_auth=true "
                "on the Codex provider or sign in with `codex login`." % route.name
            )
        if route.preset == "chatgpt" and acct:
            headers["chatgpt-account-id"] = acct

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return body, headers, _proxy_for(route)
