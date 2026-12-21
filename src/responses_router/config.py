"""Config loading for responses-router.

Config is a TOML file, by default ``~/.config/responses-router/config.toml``.
Lookup order: --config flag, $RESPONSES_ROUTER_CONFIG, ./responses-router.toml,
``~/.config/responses-router/config.toml``.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional

if sys.version_info >= (3, 11):
    import tomllib as _toml
else:  # pragma: no cover
    try:
        import tomli as _toml  # type: ignore
    except ImportError:  # pragma: no cover
        _toml = None  # type: ignore

DEFAULT_PORT = 8799


class ConfigError(Exception):
    pass


@dataclass
class Route:
    """One routing rule: models matching any glob in ``match`` go to ``url``.

    preset:
      - ``generic``  pass request body through untouched
      - ``chatgpt``  OpenAI ChatGPT-subscription backend quirks: force
                     ``store=false`` and drop reasoning items that backend did
                     not generate (they make it return HTTP 400)
    auth:
      - ``passthrough`` forward the client's Authorization header; for the
                        chatgpt preset fall back to ~/.codex/auth.json tokens
      - ``bearer``      send ``Authorization: Bearer <key>`` from api_key or
                        the env var named by api_key_env
      - ``none``        send no Authorization header
    proxy:
      - ``None``       connect directly
      - ``"system"`` / ``"env"``  use HTTPS_PROXY / ALL_PROXY / HTTP_PROXY
      - a URL string   e.g. ``http://127.0.0.1:7890``
    """

    name: str
    match: List[str]
    url: str
    preset: str = "generic"
    auth: str = "passthrough"
    api_key_env: Optional[str] = None
    api_key: Optional[str] = None
    proxy: Optional[str] = None
    models: List[str] = field(default_factory=list)
    headers: Dict[str, str] = field(default_factory=dict)

    def patterns(self) -> List[str]:
        return [str(p) for p in self.match if p]


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    log_level: str = "info"
    routes: List[Route] = field(default_factory=list)
    codex_home: Optional[str] = None

    def resolve_codex_home(self) -> str:
        return self.codex_home or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def default_config_path() -> str:
    return os.path.join("~", ".config", "responses-router", "config.toml")


def find_config(explicit: Optional[str] = None) -> Optional[str]:
    candidates = [explicit, os.environ.get("RESPONSES_ROUTER_CONFIG"),
                  os.path.join(".", "responses-router.toml"), default_config_path()]
    for path in candidates:
        if path:
            p = os.path.expanduser(path)
            if os.path.isfile(p):
                return p
    return None


def parse_config(data: dict) -> Config:
    server = data.get("server") or {}
    cfg = Config(
        host=server.get("host", "127.0.0.1"),
        port=int(server.get("port", DEFAULT_PORT)),
        log_level=str(server.get("log_level", "info")),
        codex_home=server.get("codex_home") or data.get("codex_home"),
    )
    raw_routes = data.get("routes") or []
    if not isinstance(raw_routes, list):
        raise ConfigError("[[routes]] must be an array of tables")
    for i, r in enumerate(raw_routes):
        if not isinstance(r, dict):
            raise ConfigError("route #%d is not a table" % (i + 1))
        if not r.get("name"):
            raise ConfigError("route #%d is missing 'name'" % (i + 1))
        if not r.get("url"):
            raise ConfigError("route %s is missing 'url'" % r.get("name"))
        match = r.get("match") or []
        if isinstance(match, str):
            match = [match]
        if not match:
            raise ConfigError("route %s is missing 'match' (model glob patterns)" % r.get("name"))
        auth = r.get("auth", "passthrough")
        if auth not in ("passthrough", "bearer", "none"):
            raise ConfigError("route %s: unknown auth %r" % (r.get("name"), auth))
        preset = r.get("preset", "generic")
        if preset not in ("generic", "chatgpt"):
            raise ConfigError("route %s: unknown preset %r" % (r.get("name"), preset))
        cfg.routes.append(Route(
            name=str(r["name"]),
            match=[str(x) for x in match],
            url=str(r["url"]),
            preset=preset,
            auth=auth,
            api_key_env=r.get("api_key_env"),
            api_key=r.get("api_key"),
            proxy=r.get("proxy"),
            models=[str(x) for x in (r.get("models") or [])],
            headers={str(k): str(v) for k, v in (r.get("headers") or {}).items()},
        ))
    if not cfg.routes:
        raise ConfigError("no [[routes]] configured")
    return cfg


def load_config(path: Optional[str] = None) -> Config:
    resolved = find_config(path)
    if not resolved:
        raise ConfigError(
            "no config file found. Run `responses-router init` to create "
            "~/.config/responses-router/config.toml, or pass --config PATH.")
    if _toml is None:
        raise ConfigError("Python < 3.11 requires the 'tomli' package: pip install tomli")
    with open(resolved, "rb") as f:
        data = _toml.load(f)
    return parse_config(data)


def example_config() -> str:
    return EXAMPLE_CONFIG


EXAMPLE_CONFIG = '''# responses-router config example
# Copy to ~/.config/responses-router/config.toml and edit.

[server]
host = "127.0.0.1"
port = 8799
log_level = "info"

# ---- DeepSeek (native Responses API) ----
[[routes]]
name = "deepseek"
match = ["deepseek-*"]
url = "https://api.deepseek.com/responses"
auth = "bearer"
api_key_env = "DEEPSEEK_API_KEY"
models = ["deepseek-flash", "deepseek-v4-pro"]

# ---- OpenAI ChatGPT subscription backend (Codex login) ----
# auth = "passthrough": the client (e.g. Codex with requires_openai_auth=true)
# sends its own ChatGPT Authorization header; if absent the router falls back
# to ~/.codex/auth.json tokens.
[[routes]]
name = "chatgpt"
match = ["gpt-*", "codex-*", "o[1-9]*"]
url = "https://chatgpt.com/backend-api/codex/responses"
preset = "chatgpt"
auth = "passthrough"

# ---- Any OpenAI-compatible /v1/responses endpoint ----
# [[routes]]
# name = "openai"
# match = ["gpt-5*", "o4*"]
# url = "https://api.openai.com/v1/responses"
# auth = "bearer"
# api_key_env = "OPENAI_API_KEY"
# proxy = "system"

# ---- Another provider with its own key ----
# [[routes]]
# name = "ark"
# match = ["glm-*"]
# url = "https://ark.cn-beijing.volces.com/api/coding/v3/responses"
# auth = "bearer"
# api_key_env = "ARK_API_KEY"
'''
