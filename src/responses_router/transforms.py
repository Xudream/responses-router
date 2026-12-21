"""Route matching, auth headers and per-preset request transforms."""
from __future__ import annotations

import fnmatch
import json
import os
from typing import Dict, List, Optional, Tuple

from .config import Config, Route


def match_route(routes: List[Route], model: str) -> Optional[Route]:
    """Return the first route whose glob patterns match ``model``."""
    m = (model or "").lower()
    for route in routes:
        for pat in route.patterns():
            if fnmatch.fnmatchcase(m, pat.lower()):
                return route
    return None


def _codex_tokens(codex_home: str) -> Tuple[Optional[str], Optional[str]]:
    try:
        with open(os.path.join(os.path.expanduser(codex_home), "auth.json"), encoding="utf-8") as f:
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
        proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
                 or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy"))
        if not proxy and os.name == "posix":
            proxy = None  # requests already honors env when proxies is None
        return {"http": proxy, "https": proxy} if proxy else None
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


def prepare_request(route: Route, payload: dict, incoming: Dict[str, str],
                    cfg: Config) -> Tuple[bytes, Dict[str, str], Optional[Dict[str, str]]]:
    """Apply auth + preset transforms.

    Returns (body_bytes, upstream_headers, proxies). Raises ValueError with a
    client-facing message when credentials are missing.
    """
    hdrs_l = {k.lower(): v for k, v in (incoming or {}).items()}
    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    for k, v in route.headers.items():
        headers[k] = v

    if route.preset == "chatgpt":
        payload["store"] = False
        _strip_foreign_reasoning(payload)
        headers["originator"] = hdrs_l.get("originator") or "codex_cli_rs"
        for h in ("session-id", "thread-id", "x-client-request-id"):
            if hdrs_l.get(h):
                headers[h] = hdrs_l[h]

    if route.auth == "none":
        pass
    elif route.auth == "bearer":
        key = route.api_key or (os.environ.get(route.api_key_env) if route.api_key_env else None)
        if not key:
            raise ValueError("route %s: missing API key (set %s or api_key)" % (
                route.name, route.api_key_env or "api_key_env"))
        headers["Authorization"] = "Bearer " + key
    else:  # passthrough
        auth = hdrs_l.get("authorization") or ""
        if not auth and route.preset == "chatgpt":
            tok, _acct = _codex_tokens(cfg.resolve_codex_home())
            if tok:
                auth = "Bearer " + tok
        if auth:
            headers["Authorization"] = auth
        elif route.preset == "chatgpt":
            raise ValueError(
                "route %s: no ChatGPT authorization. Set requires_openai_auth=true "
                "on the Codex provider or sign in with `codex login`." % route.name)
        if route.preset == "chatgpt":
            acct = hdrs_l.get("chatgpt-account-id")
            if not acct:
                _tok, acct = _codex_tokens(cfg.resolve_codex_home())
            if acct:
                headers["chatgpt-account-id"] = acct

    body = json.dumps(payload).encode("utf-8")
    return body, headers, _proxy_for(route)
