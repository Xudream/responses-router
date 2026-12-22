"""Config loading for responses-router.

Config is a TOML file, by default ``~/.config/responses-router/config.toml``.
Lookup order: --config flag, $RESPONSES_ROUTER_CONFIG,
``~/.config/responses-router/config.toml``.
"""

from __future__ import annotations

import fnmatch
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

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
    auth: Optional[str] = None
    api_key_env: Optional[str] = None
    api_key: Optional[str] = None
    proxy: Optional[str] = None
    models: List[str] = field(default_factory=list)
    headers: Dict[str, str] = field(default_factory=dict)

    protocol: str = "responses"
    aliases: Dict[str, str] = field(default_factory=dict)
    reasoning: str = "auto"
    read_timeout: int = 900
    total_timeout: int = 0
    attempts: int = 1
    params_drop: List[str] = field(default_factory=list)
    params_override: Dict[str, Any] = field(default_factory=dict)
    reasoning_map: Dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        if self.auth is None:
            self.auth = "passthrough" if self.preset == "chatgpt" else "none"

    def target(self, model):
        return self.aliases.get(model.lower(), model)

    def patterns(self) -> List[str]:
        return [str(p) for p in self.match if p]


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    log_level: str = "info"
    routes: List[Route] = field(default_factory=list)
    codex_home: Optional[str] = None

    max_body_bytes: int = 32 * 1024 * 1024
    max_connections: int = 64
    token_env: Optional[str] = None

    def models(self):
        return list(
            dict.fromkeys(m for r in self.routes for m in [*r.models, *r.aliases])
        )

    def warnings(self):
        for i, r in enumerate(self.routes):
            for m in [*r.models, *r.aliases, *r.match]:
                for earlier in self.routes[:i]:
                    if m.lower() in earlier.aliases or any(
                        fnmatch.fnmatchcase(m.lower(), p.lower()) for p in earlier.match
                    ):
                        yield f"{r.name}: {m} may be shadowed by {earlier.name}"
                        break
            for m in r.models:
                if m.lower() not in r.aliases and not any(
                    fnmatch.fnmatchcase(m.lower(), p.lower()) for p in r.match
                ):
                    yield f"{r.name}: advertised model {m} does not match this route"

    def resolve_codex_home(self) -> str:
        return (
            self.codex_home
            or os.environ.get("CODEX_HOME")
            or os.path.expanduser("~/.codex")
        )


def default_config_path() -> str:
    return os.path.join("~", ".config", "responses-router", "config.toml")


def find_config(explicit: Optional[str] = None) -> Optional[str]:
    selected = explicit or os.environ.get("RESPONSES_ROUTER_CONFIG")
    path = os.path.expanduser(selected or default_config_path())
    if os.path.isfile(path):
        return path
    if selected:
        raise ConfigError(f"config not found: {path}")
    return None


def positive(value, name):
    if type(value) is not int or value < 1:
        raise ConfigError(f"{name} must be a positive integer")
    return value


def parse_config(data: dict) -> Config:
    unknown = set(data) - {"server", "routes", "codex_home"}
    if unknown:
        raise ConfigError(f"unknown top-level options {sorted(unknown)}")
    server = data.get("server", {})
    if not isinstance(server, dict):
        raise ConfigError("server must be a table")
    port = positive(server.get("port", DEFAULT_PORT), "port")
    if port > 65535:
        raise ConfigError("invalid port")
    unknown = set(server) - (set(Config.__dataclass_fields__) - {"routes"})
    if unknown:
        raise ConfigError(f"unknown server options {sorted(unknown)}")
    for key in ("host", "token_env", "codex_home", "log_level"):
        if key in server and (
            not isinstance(server[key], str) or not server[key].strip()
        ):
            raise ConfigError(f"invalid server.{key}")
    if "codex_home" in data and not isinstance(data["codex_home"], str):
        raise ConfigError("invalid codex_home")
    if server.get("log_level", "info").lower() not in (
        "debug",
        "info",
        "warning",
        "error",
        "critical",
    ):
        raise ConfigError("invalid server.log_level")
    cfg = Config(
        host=server.get("host", "127.0.0.1"),
        port=port,
        token_env=server.get("token_env"),
        max_body_bytes=positive(
            server.get("max_body_bytes", 33554432), "max_body_bytes"
        ),
        max_connections=positive(server.get("max_connections", 64), "max_connections"),
        log_level=str(server.get("log_level", "info")),
        codex_home=server.get("codex_home") or data.get("codex_home"),
    )
    raw_routes = data.get("routes") or []
    if not isinstance(raw_routes, list):
        raise ConfigError("[[routes]] must be an array of tables")
    for i, r in enumerate(raw_routes):
        if not isinstance(r, dict):
            raise ConfigError("route #%d is not a table" % (i + 1))
        unknown = set(r) - (
            (set(Route.__dataclass_fields__) - {"params_drop", "params_override"})
            | {"params"}
        )
        if unknown:
            raise ConfigError(f"route #{i + 1}: unknown options {sorted(unknown)}")
        if not r.get("name"):
            raise ConfigError("route #%d is missing 'name'" % (i + 1))
        if not r.get("url"):
            raise ConfigError("route %s is missing 'url'" % r.get("name"))
        match = r.get("match") or []
        if isinstance(match, str):
            match = [match]
        if not match:
            raise ConfigError(
                "route %s is missing 'match' (model glob patterns)" % r.get("name")
            )
        if any(existing.name == r["name"] for existing in cfg.routes):
            raise ConfigError("duplicate route name")
        for field_name in ("name", "url", "api_key", "api_key_env", "proxy"):
            if field_name in r and (
                not isinstance(r[field_name], str) or not r[field_name].strip()
            ):
                raise ConfigError(f"invalid route {field_name}")
        try:
            url = urlsplit(r["url"])
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username is not None
                or url.port == 0
            ):
                raise ValueError()
        except ValueError:
            raise ConfigError(f"invalid URL for route {r['name']}") from None
        for items in (match, r.get("models", [])):
            if not isinstance(items, list) or not all(
                isinstance(m, str) and m.strip() for m in items
            ):
                raise ConfigError("match and models must be lists of strings")
        for mapping in (r.get("aliases", {}), r.get("headers", {})):
            if not isinstance(mapping, dict) or not all(
                k and isinstance(v, str) and v for k, v in mapping.items()
            ):
                raise ConfigError("aliases and headers must be string tables")
        aliases = r.get("aliases", {})
        if len({k.lower() for k in aliases}) != len(aliases):
            raise ConfigError("duplicate alias ignoring case")
        params = r.get("params") or {}
        if not isinstance(params, dict):
            raise ConfigError("params must be a table")
        unknown = set(params) - {"drop", "override"}
        if unknown:
            raise ConfigError(
                f"route {r['name']}: unknown params keys {sorted(unknown)}"
            )
        drop = params.get("drop") or []
        if not isinstance(drop, list) or not all(
            isinstance(x, str) and x.strip() for x in drop
        ):
            raise ConfigError("params.drop must be a list of strings")
        override = params.get("override") or {}
        if not isinstance(override, dict):
            raise ConfigError("params.override must be a table")
        protected = {"model", "stream", "input", "messages"} & (set(override) | set(drop))
        if protected:
            raise ConfigError(
                f"route {r['name']}: params.drop and params.override cannot modify protected keys {sorted(protected)}"
            )
        rmap = r.get("reasoning_map") or {}
        if not isinstance(rmap, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in rmap.items()
        ):
            raise ConfigError("reasoning_map must be a string table")
        protocol = r.get("protocol", "responses")
        if protocol not in ("responses", "chat_completions") or (
            protocol != "responses" and r.get("preset") == "chatgpt"
        ):
            raise ConfigError("invalid upstream protocol or preset combination")
        reasoning = r.get("reasoning", "auto")
        if reasoning not in ("auto", "drop", "keep"):
            raise ConfigError("invalid reasoning policy")
        total_timeout = r.get("total_timeout", 0)
        if type(total_timeout) is not int or total_timeout < 0:
            raise ConfigError("total_timeout must be a non-negative integer")
        attempts = positive(r.get("attempts", 1), "attempts")
        if attempts > 3:
            raise ConfigError("attempts must be 1..3")
        auth = r.get("auth", "passthrough" if r.get("preset") == "chatgpt" else "none")
        if auth != "bearer" and ("api_key" in r or "api_key_env" in r):
            raise ConfigError("api_key and api_key_env require bearer auth")
        if auth not in ("passthrough", "bearer", "none"):
            raise ConfigError("route %s: unknown auth %r" % (r.get("name"), auth))
        preset = r.get("preset", "generic")
        if preset not in ("generic", "chatgpt"):
            raise ConfigError("route %s: unknown preset %r" % (r.get("name"), preset))
        cfg.routes.append(
            Route(
                name=str(r["name"]),
                match=[str(x) for x in match],
                url=str(r["url"]),
                preset=preset,
                auth=auth,
                protocol=protocol,
                reasoning=reasoning,
                aliases={k.lower(): v for k, v in r.get("aliases", {}).items()},
                read_timeout=positive(r.get("read_timeout", 900), "read_timeout"),
                total_timeout=total_timeout,
                attempts=attempts,
                params_drop=[str(x) for x in drop],
                params_override=dict(override),
                reasoning_map=dict(rmap),
                api_key_env=r.get("api_key_env"),
                api_key=r.get("api_key"),
                proxy=r.get("proxy"),
                models=[str(x) for x in (r.get("models") or [])],
                headers={str(k): str(v) for k, v in (r.get("headers") or {}).items()},
            )
        )
    if not cfg.routes:
        raise ConfigError("no [[routes]] configured")
    return cfg


def load_config(path: Optional[str] = None) -> Config:
    resolved = find_config(path)
    if not resolved:
        raise ConfigError(
            "no config file found. Run `responses-router init` to create "
            "~/.config/responses-router/config.toml, or pass --config PATH."
        )
    if _toml is None:
        raise ConfigError(
            "Python < 3.11 requires the 'tomli' package: pip install tomli"
        )
    try:
        with open(resolved, "rb") as f:
            data = _toml.load(f)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {resolved}: {exc}") from exc
    return parse_config(data)


def example_config() -> str:
    return EXAMPLE_CONFIG


EXAMPLE_CONFIG = """# responses-router config example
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

# ---- Any OpenAI-compatible /v1/responses endpoint ----
# [[routes]]
# name = "openai"
# match = ["gpt-5*", "o4*"]
# url = "https://api.openai.com/v1/responses"
# auth = "bearer"
# api_key_env = "OPENAI_API_KEY"
# proxy = "system"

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

# ---- Another provider with its own key ----
# [[routes]]
# name = "ark"
# match = ["glm-*"]
# url = "https://ark.cn-beijing.volces.com/api/coding/v3/responses"
# auth = "bearer"
# api_key_env = "ARK_API_KEY"

# Optional Chat Completions upstream
# [[routes]]
# name = "local"
# match = ["local-*"]
# protocol = "chat_completions"
# url = "http://127.0.0.1:8000/v1/chat/completions"
# auth = "none"
# aliases = { fast = "local-v1" }
# read_timeout = 900
# attempts = 1
"""
