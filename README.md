# responses-router

[![CI](https://github.com/Xudream/responses-router/actions/workflows/ci.yml/badge.svg)](https://github.com/Xudream/responses-router/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/responses-router.svg)](https://pypi.org/project/responses-router/)
[![Python](https://img.shields.io/pypi/pyversions/responses-router.svg)](https://pypi.org/project/responses-router/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[English](README.md) | [简体中文](README.zh-CN.md)

One `base_url` for your **ChatGPT subscription**, **DeepSeek**, **GLM**, local vLLM and any OpenAI-compatible endpoint. Switch models across providers **inside the same Codex thread** — no provider change, no new conversation, no copy-pasting history.

![Terminal demo: one local gateway routing deepseek, chatgpt and a local model](docs/demo.gif)

Small single-package project: one runtime dependency (`requests`), no database, no Docker, loopback-only by default, a few thousand lines of auditable Python.

## Why

**Codex** (CLI / desktop app) binds every thread to one `model_provider`. If you switch the model in the picker from `deepseek-*` to `gpt-*`, the request still goes to the old provider's endpoint and fails (`The 'deepseek-flash' model is not supported when using Codex with a ChatGPT account`, or an equivalent 400 from DeepSeek).

`responses-router` solves this by making Codex talk to **one** provider (`router`) that dispatches on the model name:

```
Codex ──► http://127.0.0.1:8799 ──┬─ deepseek-*  ──► https://api.deepseek.com/responses
                                   ├─ gpt-*, codex-* ──► https://chatgpt.com/backend-api/codex/responses
                                   └─ anything you configure (OpenAI, Ark, local vLLM, …)
```

It also works for any other client that speaks the OpenAI Responses or Chat Completions API — point its `base_url` at the router.

## How it compares

| | Native Codex | LiteLLM Proxy | responses-router |
|---|---|---|---|
| Switch providers inside one thread | No — a thread is bound to one `model_provider` | Yes | Yes |
| ChatGPT subscription login (`requires_openai_auth`) | Built in | Via provider config | Passthrough, with `~/.codex/auth.json` fallback |
| ChatGPT quirks (`store:false`, foreign reasoning cleanup) | Built in | Manual config | Handled by the `chatgpt` preset |
| Footprint | Client only | Larger feature set (budgets, keys, dashboards), heavier install | One package, one dependency (`requests`), loopback only by default |
| Great for | Single provider | Teams, multi-provider operations and observability | A developer who wants a small, auditable local router for Codex |

## Features

- `POST /v1/responses` — native Responses or Chat Completions upstreams
- `POST /v1/chat/completions` — native Chat or bridged Responses, with streaming and function calls
- `GET /v1/models` — models declared in your routes
- `GET /health`
- Routing by glob patterns on the model name (`deepseek-*`, `gpt-*`, `o[1-9]*`, …)
- Three auth modes: `passthrough` (forward the client's `Authorization` header), `bearer` (`api_key` / `api_key_env`), `none`
- Per-route HTTP proxy setting
- Built-in presets:
  - `chatgpt` — ChatGPT-subscription quirks handled: forces `store:false`, drops reasoning items that backend did not generate (they cause HTTP 400 when the history came from another provider), forwards client `originator` and Codex identification headers (`User-Agent`, `OpenAI-Beta`, `version`, `session-id`/`session_id`, `thread-id`, `x-client-request-id`, `x-openai-subagent`, `x-responsesapi-include-timing-metrics`) when present
  - `generic` — everything else
- Streaming SSE relay with chunked transfer; unbuffered first-byte delivery
- Cancellation, timeouts and retries — client disconnect or an expired `total_timeout` aborts the upstream request promptly; HTTP 429/503 retries before output
- Per-route parameter compatibility: `params.drop`, `params.override`, `reasoning_map`
- Logging with per-request `outcome` / `terminal` / `first_chunk_ms` / usage

## Install

```bash
pipx install responses-router        # or: uv tool install responses-router
# from source instead:
#   git clone https://github.com/Xudream/responses-router.git
#   cd responses-router && pipx install .
```

Requires Python >= 3.9. One runtime dependency (`requests`); Python < 3.11 also installs `tomli`.

## Quick start

### 1. Create a config

```bash
responses-router init          # writes ~/.config/responses-router/config.toml
# edit it: set your routes and API key env var names (no secrets in the file)
responses-router validate      # optional: check the config
responses-router serve         # listens on 127.0.0.1:8799
```

Example `~/.config/responses-router/config.toml`:

```toml
[server]
host = "127.0.0.1"
port = 8799

[[routes]]
name = "deepseek"
match = ["deepseek-*"]
url = "https://api.deepseek.com/responses"
auth = "bearer"
api_key_env = "DEEPSEEK_API_KEY"
models = ["deepseek-flash", "deepseek-v4-pro"]

# any OpenAI-compatible Responses endpoint
# [[routes]]
# name = "openai"
# match = ["gpt-5*"]
# url = "https://api.openai.com/v1/responses"
# auth = "bearer"
# api_key_env = "OPENAI_API_KEY"
# proxy = "system"

[[routes]]
name = "chatgpt"
match = ["gpt-*", "codex-*", "o[1-9]*"]
url = "https://chatgpt.com/backend-api/codex/responses"
preset = "chatgpt"
auth = "passthrough"
```

### 2. Point Codex at the router

`~/.codex/config.toml`:

```toml
model = "deepseek-flash"
model_provider = "router"

[model_providers.router]
name = "responses-router"
base_url = "http://127.0.0.1:8799"
wire_api = "responses"
supports_websockets = false
requires_openai_auth = true   # Codex attaches its ChatGPT Authorization + refreshes it
```

`requires_openai_auth = true` makes Codex send its ChatGPT token on requests (the router forwards it for the `chatgpt` route and ignores it for other routes). Also list models for the picker via `model_catalog_json` pointing at a merged model list, or `model_catalog_url = "http://127.0.0.1:8799/v1/models"` with the `api_key_model_discovery` feature in Codex >= 0.159.

Then in any Codex thread, switching the model between `deepseek-*` and `gpt-*` just works — no provider change needed.

### 3. Switch models mid-thread

Pick `deepseek-flash`, `gpt-*`, or any alias from your routes inside the same Codex thread. Requests are routed by model name; the `chatgpt` preset also translates history quirks (foreign reasoning items, `store:false`) so switching back and forth does not fail with HTTP 400.

### Use with the OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8799/v1", api_key="unused")

# Responses API
r = client.responses.create(model="deepseek-flash", input="hello")
# Chat Completions (bridged)
r = client.chat.completions.create(model="deepseek-flash", messages=[{"role": "user", "content": "hello"}])
```

The ChatGPT route forwards any incoming Authorization header, including SDK placeholder keys. Local Codex login fallback only applies when the header is absent.

## Chat Completions upstreams

Append this route and replace the endpoint and `local-v1` with the upstream model ID. Keep Codex on `wire_api = "responses"` and select `fast`.

```toml
[[routes]]
name = "local"
match = ["local-*"]
protocol = "chat_completions"
url = "http://127.0.0.1:8000/v1/chat/completions"
auth = "none"
aliases = { fast = "local-v1" }
read_timeout = 900
attempts = 1
```

Matching protocols pass through. The bridge supports text, image URLs, parallel function calls and streamed arguments. Chat upstreams require full history and cannot resolve `previous_response_id`, `conversation` or encrypted reasoning. Namespaced functions use `namespace__name`. With automatic tool selection and compatible functions available, the bridge omits unsupported tools such as hosted web search. Forced unsupported tools return 400. Check that the selected provider may receive the conversation history.

### Migration and diagnostics

- Config precedence is `--config`, `RESPONSES_ROUTER_CONFIG`, then the user config. Missing explicit paths fail. Use `serve -c ./responses-router.toml` for project configs.
- Generic routes default to `auth = "none"`. Set `passthrough` explicitly to forward credentials. The ChatGPT preset still defaults to passthrough. Omitting `proxy` selects a direct connection.
- First match wins, including aliases. Aliases appear in the model list. Place specific patterns first. Validation warns about common shadowing cases but cannot detect every glob overlap.
- Prefer loopback. Other binds require `[server]` option `token_env` naming an environment variable. When configured, every endpoint requires the router key in the `X-Router-Key` header or `Authorization: Bearer <key>`. Use TLS for external access. When the router key arrives as `Authorization: Bearer`, that header is stripped before routing (never forwarded upstream). Defaults are `max_body_bytes = 33554432` and `max_connections = 64`.
- Per route, `read_timeout` limits upstream idle time in seconds. The `total_timeout` budget starts at request entry and covers connection setup, response headers, retry delays and body reads (seconds, default 0 disables it). Expiry returns HTTP 504 before headers or an error event during streaming. Set `attempts` to 1–3. Only HTTP 429 and 503 are retried before output. A Retry-After date or delay over 10 seconds is relayed immediately. No automatic provider switching. If the client disconnects while waiting for headers or while streaming, the upstream request is aborted promptly (outcome `disconnected`).
- Each request logs `outcome` and `terminal`: `ok`/`completed`, `incomplete` (`response.incomplete` or chat `finish_reason=length`), `filtered` (`content_filter`), `error` (`failed`/`cancelled`/HTTP error), `truncated` (stream ended without a terminal event, including a Responses stream that only sent `[DONE]`), `timeout`, or `disconnected`.
- Responses routes support `reasoning` policies `auto` (default ChatGPT heuristic), `drop` (remove all historical reasoning items), and `keep`.
- Reload routes with `kill -HUP <PID>` on Unix. Invalid config leaves active routes unchanged. Restart to change host, port, connection limit or token variable name. These commands only inspect local configuration.

```bash
responses-router validate
responses-router doctor
responses-router models
responses-router explain fast
```

## Config reference

### `[server]`
| key | default | meaning |
|---|---|---|
| `host` | `127.0.0.1` | bind address (keep loopback unless you add your own auth) |
| `port` | `8799` | listen port |
| `codex_home` | `$CODEX_HOME` or `~/.codex` | where to read `auth.json` fallback tokens |
| `log_level` | `info` | `debug`/`info`/`warning` |

### `[[routes]]`
| key | meaning |
|---|---|
| `name` | route name for logs |
| `match` | list of glob patterns matched against the model name (case-insensitive, first matching route wins) |
| `url` | full upstream URL (the router does not append paths; include `/responses` or `/chat/completions`) |
| `preset` | `generic` (default) or `chatgpt` (store=false + reasoning cleanup + header forwarding) |
| `auth` | `passthrough` (forward client `Authorization`, for `chatgpt` preset falls back to `~/.codex/auth.json`), `bearer` (use `api_key` / `api_key_env`), `none` |
| `api_key_env` | env var name holding the key (recommended over `api_key`) |
| `api_key` | literal key (avoid committing config with this) |
| `proxy` | `"system"`/`"env"` to use env proxy, a URL like `http://127.0.0.1:7890`, or omit for direct |
| `models` | model ids returned by `/v1/models` (optional, for UIs) |
| `headers` | extra static headers sent upstream (optional table) |
| `params.drop` | top-level request fields removed before sending upstream (list of strings). Both drop and override reject `model`, `stream`, `input` and `messages` |
| `params.override` | table of fields forcibly set on the upstream request body, e.g. `store = false` |
| `reasoning_map` | map effort names for this upstream (Responses `reasoning.effort` and Chat `reasoning_effort`), e.g. `minimal = "low"` |
| `total_timeout` | total request deadline in seconds, `0` disables (default `0`) |

## Notes & pitfalls

- **ChatGPT backend is not officially documented.** The router targets the same endpoint Codex uses (`https://chatgpt.com/backend-api/codex/responses`) and works with a ChatGPT subscription login. Endpoints and validation rules may change with OpenAI releases; follow Codex updates.
- **Foreign reasoning items** — when a thread's history was produced by another provider (DeepSeek etc.) and you continue it on ChatGPT, the backend returns `Invalid 'input[N].content': array too long... max length 0` or `invalid_encrypted_content`. The `chatgpt` preset drops such reasoning items automatically (keeps only items with empty `content` and long `encrypted_content`).
- **`store: false` is required** by the ChatGPT Codex backend; `input` must be a list of items.
- **Client disconnect detection uses the downstream FIN/EOF.** Clients that half-close the write side right after sending the request (rare: `nc -N`, some custom proxies) are treated as cancelled; standard clients (Codex, curl, requests, nginx) keep the socket open and are unaffected.
- **Chat Completions → Responses parameter mapping** — forwarded: `temperature`, `top_p`, `max_tokens`/`max_completion_tokens` → `max_output_tokens`, `tools`, `tool_choice`, `parallel_tool_calls`, `top_logprobs`, `user`, `metadata`, `store`, `truncation`, `service_tier`, `reasoning_effort`, `response_format` → `text.format`. Chat-only fields without a standard Responses equivalent (`stop`, `logit_bias`, `logprobs`, `presence_penalty`, `frequency_penalty`, `seed`) are not forwarded; use `params.override` / `params.drop` per route when an upstream needs specific values or rejects certain fields.

## Development

```bash
pip install -e ".[dev]"
ruff check src tests
PYTHONPATH=src python -m unittest discover -s tests -v
```

Layout:

```
src/responses_router/
  config.py      TOML config loading & validation
  transforms.py  route matching, auth headers, chatgpt preset
  translate.py   chat.completions <-> Responses translation & SSE translator
  bridge.py      Responses clients on Chat upstreams
  transport.py   interruptible upstream exchange: streaming, cancellation, deadlines, pooling, retries
  server.py      ThreadingHTTPServer handler
  cli.py         `responses-router serve|init`
docs/demo.gif    README terminal demo
examples/        ready-to-copy configs (Codex, local vLLM, SDK, systemd)
```

More: [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md)

## License

Apache-2.0 — see [LICENSE](LICENSE).
