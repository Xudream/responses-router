# responses-router

[![CI](https://github.com/Xudream/responses-router/actions/workflows/ci.yml/badge.svg)](https://github.com/Xudream/responses-router/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/responses-router.svg)](https://pypi.org/project/responses-router/)
[![Python](https://img.shields.io/pypi/pyversions/responses-router.svg)](https://pypi.org/project/responses-router/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[English](README.md) | [简体中文](README.zh-CN.md)

一个 `base_url` 同时覆盖 **ChatGPT 订阅**、**DeepSeek**、**GLM**、本地 vLLM 以及任意 OpenAI 兼容端点。在**同一个 Codex 会话里跨厂商切模型**——不用改 provider、不用新开会话、不用复制粘贴历史。

![终端演示：一个本地网关按模型名路由 deepseek、chatgpt 和本地模型](docs/demo.gif)

一个小型单包项目：仅依赖 `requests`，无数据库、不需要 Docker，默认只监听回环地址，几千行可审计的 Python。

## 为什么

Codex（CLI / 桌面端）每个 thread 绑定一个 `model_provider`。在模型选择器里把 `deepseek-*` 切成 `gpt-*`，请求还是会发到原来的 provider 端点，于是报错（`The 'deepseek-flash' model is not supported when using Codex with a ChatGPT account`，或 DeepSeek 返回的等价 400）。

`responses-router` 让 Codex 只连**一个** provider（`router`），由路由器按模型名分发：

```
Codex ──► http://127.0.0.1:8799 ──┬─ deepseek-*  ──► https://api.deepseek.com/responses
                                   ├─ gpt-*, codex-* ──► https://chatgpt.com/backend-api/codex/responses
                                   └─ 你配置的任意其他端点（OpenAI / Ark / 本地 vLLM …）
```

其他说 OpenAI Responses / Chat Completions 协议的客户端也可以直接把 `base_url` 指过来用。

## 对比

| | 原生 Codex | LiteLLM Proxy | responses-router |
|---|---|---|---|
| 同一会话内切换厂商 | 不行——每个 thread 绑定一个 `model_provider` | 可以 | 可以 |
| ChatGPT 订阅登录（`requires_openai_auth`） | 内置 | 通过 provider 配置 | 透传，缺失时回退 `~/.codex/auth.json` |
| ChatGPT 特殊兼容（`store:false`、跨厂商 reasoning 清理） | 内置 | 需手工配置 | `chatgpt` preset 自动处理 |
| 体积/部署 | 仅客户端 | 功能更全（预算、密钥、面板等），安装更重 | 单个包、仅一个依赖（`requests`），默认仅回环 |
| 适合 | 单一 provider | 团队、多供应商运营与观测 | 想要一个小而可审计的本地 Codex 路由器的开发者 |

## 功能

- `POST /v1/responses` — 支持原生 Responses 和仅提供 Chat Completions 的上游
- `POST /v1/chat/completions` — 原生转发或桥接到 Responses，支持流式和函数调用
- `GET /v1/models` — 返回路由里声明的模型
- `GET /health`
- 按模型名 glob 路由（`deepseek-*`、`gpt-*`、`o[1-9]*` …）
- 三种鉴权：`passthrough`（转发客户端的 `Authorization` 头）、`bearer`（`api_key` / `api_key_env`）、`none`
- 每个路由可单独设置 HTTP 代理
- 内置 preset：
  - `chatgpt` — 处理 ChatGPT 订阅后端的坑：强制 `store:false`、丢弃非它生成的 reasoning 项（历史来自别的厂商时会被后端 400）、透传客户端的 `originator` 以及 Codex 识别头（`User-Agent`、`OpenAI-Beta`、`version`、`session-id`/`session_id`、`thread-id`、`x-client-request-id`、`x-openai-subagent`、`x-responsesapi-include-timing-metrics`，存在才透传）
  - `generic` — 其余原样透传
- SSE 流式 chunked 转发，首包即时输出不缓冲
- 取消、超时与重试 — 客户端断开或 `total_timeout` 到期会尽快中止上游请求；输出前对 HTTP 429/503 重试
- 路由级参数适配：`params.drop`、`params.override`、`reasoning_map`
- 日志记录每次请求的 `outcome` / `terminal` / `first_chunk_ms` / token 用量

## 安装

```bash
pipx install responses-router        # 或: uv tool install responses-router
# 或从源码安装:
#   git clone https://github.com/Xudream/responses-router.git
#   cd responses-router && pipx install .
```

要求 Python >= 3.9。运行时只依赖 `requests`；Python < 3.11 会额外安装 `tomli`。

## 快速开始

### 1. 生成配置

```bash
responses-router init          # 生成 ~/.config/responses-router/config.toml
# 编辑配置：写路由和 key 的环境变量名（不要写明文密钥）
responses-router validate      # 可选：校验配置
responses-router serve         # 监听 127.0.0.1:8799
```

配置示例：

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

# 任意 OpenAI 兼容的 Responses 端点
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

### 2. 让 Codex 指向路由器

`~/.codex/config.toml`：

```toml
model = "deepseek-flash"
model_provider = "router"

[model_providers.router]
name = "responses-router"
base_url = "http://127.0.0.1:8799"
wire_api = "responses"
supports_websockets = false
requires_openai_auth = true   # Codex 会附带并刷新它的 ChatGPT Authorization
```

`requires_openai_auth = true` 让 Codex 在请求里带上 ChatGPT token（路由器在 `chatgpt` 路由转发它，其他路由忽略它）。模型列表可以用 `model_catalog_json` 指向合并后的模型目录，或在 Codex >= 0.159 里用 `model_catalog_url = "http://127.0.0.1:8799/v1/models"` + `api_key_model_discovery` 特性。

之后在任意 Codex 线程里，`deepseek-*` 与 `gpt-*` 之间切模型直接可用，不用换 provider。

### 3. 在会话里切换模型

在同一个 Codex 线程里直接从模型选择器选 `deepseek-flash`、`gpt-*` 或任意路由别名。路由器按模型名分发；`chatgpt` preset 会处理跨厂商历史兼容（reasoning 项清理、`store:false`），来回切换不会报 HTTP 400。

### 配合 OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8799/v1", api_key="unused")

r = client.responses.create(model="deepseek-flash", input="hello")            # Responses API
r = client.chat.completions.create(model="deepseek-flash",
                                   messages=[{"role": "user", "content": "hello"}])  # Chat Completions（桥接）
```

（ChatGPT 路由会优先转发客户端的 Authorization。SDK 的占位密钥也会被转发，只有未发送该头时才会回退到本地 Codex 登录。）

## 接入仅支持 Chat Completions 的模型

在配置末尾追加以下路由。将 URL 和 `local-v1` 改成实际端点和模型名。Codex 继续使用 `wire_api = "responses"`，选择模型 `fast` 即可。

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

同协议请求直接转发。跨协议支持文本、图片 URL、函数工具、并行调用和流式参数。Chat 上游需要完整历史，无法解析 `previous_response_id`、`conversation` 或加密推理。命名空间函数会转换为 `namespace__name`。自动选择工具时，如有可用函数，会跳过网页搜索等不兼容工具。强制使用不支持的工具时返回 400。切换厂商时，请确认目标厂商可以接收会话历史。

### 升级和诊断

- 配置按 `--config`、`RESPONSES_ROUTER_CONFIG`、用户配置文件的顺序选择。显式指定的文件不存在会报错。项目目录配置请使用 `serve -c ./responses-router.toml`。
- 普通路由默认 `auth = "none"`。如需转发客户端令牌，显式选择 `passthrough`。ChatGPT 预设仍默认透传。未设置 `proxy` 时直连。
- 首个匹配的路由生效。别名也参与匹配并显示在模型列表中。将具体规则放在宽泛规则前。配置检查会提示常见遮挡，不能穷举所有 glob 交集。
- 默认使用回环地址。非回环监听必须配置 `[server]` 的 `token_env`，值为保存密钥的环境变量名。启用后所有端点都要求路由密钥：`X-Router-Key` 请求头或 `Authorization: Bearer <key>`。外部网络请另外配置 TLS。用 `Authorization: Bearer` 提供路由密钥时，该请求头会在路由前被剥离（不会转发给上游）。默认 `max_body_bytes = 33554432`，`max_connections = 64`。
- `read_timeout` 限制上游连续无数据的秒数。`total_timeout` 从请求开始计时，连接、等待响应头、重试等待和读取响应体共享这一时限（秒，默认 0 表示关闭）。超时时，未发出响应头的请求返回 HTTP 504，已开始的流发送错误事件。`attempts` 可设为 1 到 3，仅重试尚未向客户端输出的 HTTP 429 和 503。若上游指定超过 10 秒或日期形式的 Retry-After，直接返回给客户端。不会自动切换厂商。等待响应头或流式输出期间客户端断开连接时，上游请求都会尽快中止（日志 outcome 记为 `disconnected`）。
- 每次请求的日志包含 `outcome` 与 `terminal`：`ok`/`completed`、`incomplete`（`response.incomplete` 或 chat `finish_reason=length`）、`filtered`（`content_filter`）、`error`（`failed`/`cancelled`/HTTP 错误）、`truncated`（流结束时缺少终止事件，包括 Responses 流只发送了 `[DONE]`）、`timeout`、`disconnected`。
- Responses 路由的 `reasoning` 可选 `auto`（默认，ChatGPT 使用启发式过滤）、`drop`（移除所有历史推理项）或 `keep`（保留）。
- Unix 下使用 `kill -HUP <PID>` 重新加载路由。配置无效时继续使用原配置。监听地址、端口、连接上限和鉴权环境变量名变动需重启。以下诊断命令只检查本地配置，不调用厂商。

```bash
responses-router validate
responses-router doctor
responses-router models
responses-router explain fast
```

## 配置项

### `[server]`
| 键 | 默认 | 说明 |
|---|---|---|
| `host` | `127.0.0.1` | 监听地址（推荐保持回环） |
| `port` | `8799` | 端口 |
| `codex_home` | `$CODEX_HOME` 或 `~/.codex` | 读 `auth.json` 回退 token 的位置 |
| `log_level` | `info` | `debug`/`info`/`warning` |

### `[[routes]]`
| 键 | 说明 |
|---|---|
| `name` | 日志里的路由名 |
| `match` | 模型名 glob 列表（不区分大小写，命中的第一个路由生效） |
| `url` | 上游完整 URL（路由器不拼路径，写完整的 `/responses` 或 `/chat/completions` 端点） |
| `preset` | `generic`（默认）或 `chatgpt`（store=false + reasoning 清理 + 头部透传） |
| `auth` | `passthrough`（转发客户端 Authorization；`chatgpt` 下无头时回退 `~/.codex/auth.json`）、`bearer`、`none` |
| `api_key_env` | 存 key 的环境变量名（推荐） |
| `api_key` | 字面 key（不推荐提交到配置） |
| `proxy` | `"system"`/`"env"` 走环境代理；URL 如 `http://127.0.0.1:7890`；不写则直连 |
| `models` | `/v1/models` 返回的模型 id（可选） |
| `headers` | 追加给上游的静态请求头（可选表） |
| `params.drop` | 发给上游前要删除的顶层请求字段（字符串列表）。与 `params.override` 一样，不能修改 `model`、`stream`、`input` 或 `messages` |
| `params.override` | 强制写入上游请求体的字段表，如 `store = false`（`model`、`stream`、`input`、`messages` 为受保护字段会被拒绝；ChatGPT 预设的 `store=false` 仍会生效） |
| `reasoning_map` | 推理等级映射（同时作用于 Responses `reasoning.effort` 与 Chat `reasoning_effort`），如 `minimal = "low"` |
| `total_timeout` | 整个请求的总时限秒数，`0` 表示关闭（默认 `0`） |

## 注意 / 踩坑

- **ChatGPT 后端没有公开文档。** 路由器用的是 Codex 自己在用的端点（`https://chatgpt.com/backend-api/codex/responses`），配合 ChatGPT 订阅登录使用。OpenAI 改规则时可能失效。
- **跨厂商 reasoning 项**：历史里有其他厂商（DeepSeek 等）生成的 reasoning 项、再切到 ChatGPT 时，后端会返回 `Invalid 'input[N].content': array too long... max length 0` 或 `invalid_encrypted_content`。`chatgpt` preset 会自动丢弃这类 reasoning 项（只保留 `content` 为空且 `encrypted_content` 很长的）。
- ChatGPT Codex 后端**要求 `store: false`**，且 `input` 必须是 list。
- **客户端断开检测依赖下游 FIN/EOF。** 发完请求立刻半关闭写侧的客户端（少见：`nc -N`、个别自写代理）会被当作取消处理；Codex、curl、requests、nginx 等标准客户端会保持连接，不受影响。
- **Chat Completions → Responses 参数映射**：透传 `temperature`、`top_p`、`max_tokens`/`max_completion_tokens` → `max_output_tokens`、`tools`、`tool_choice`、`parallel_tool_calls`、`top_logprobs`、`user`、`metadata`、`store`、`truncation`、`service_tier`、`reasoning_effort`、`response_format` → `text.format`；Responses 没有标准对应字段的 Chat 参数（`stop`、`logit_bias`、`logprobs`、`presence_penalty`、`frequency_penalty`、`seed`）不会透传，可用路由级 `params.override` / `params.drop` 按上游需要强制设置或剔除字段。

## 开发

```bash
pip install -e ".[dev]"
ruff check src tests
PYTHONPATH=src python -m unittest discover -s tests -v
```

更多文档：[CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md) · [examples/](examples/)

## License

Apache-2.0 — 见 [LICENSE](LICENSE)。
