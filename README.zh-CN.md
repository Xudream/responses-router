# responses-router

一个很小的本地网关：按**模型名**把 **OpenAI Responses API**（以及 **Chat Completions**）请求转发到不同的厂商端点。一个 `base_url` 同时覆盖 ChatGPT 订阅、DeepSeek 或任意 OpenAI 兼容端点，让 Codex 之类的客户端可以在**同一个会话里跨厂商切模型**。

单依赖（`requests`），无数据库、不需要 Docker。

## 为什么

Codex（CLI / 桌面端）每个 thread 绑定一个 `model_provider`。在模型选择器里把 `deepseek-*` 切成 `gpt-*`，请求还是会发到原来的 provider 端点，于是报错（`The 'deepseek-flash' model is not supported when using Codex with a ChatGPT account`，或 DeepSeek 返回的等价 400）。

`responses-router` 让 Codex 只连**一个** provider（`router`），由路由器按模型名分发：

```
Codex ──► http://127.0.0.1:8799 ──┬─ deepseek-*  ──► https://api.deepseek.com/responses
                                   ├─ gpt-*, codex-* ──► https://chatgpt.com/backend-api/codex/responses
                                   └─ 你配置的任意其他端点（OpenAI / Ark / 本地 vLLM …）
```

其他说 OpenAI Responses / Chat Completions 协议的客户端也可以直接把 `base_url` 指过来用。

## 功能

- `POST /v1/responses` — 透传到命中的上游
- `POST /v1/chat/completions` — **桥接**到 Responses 上游（支持流式/非流式，支持 tools / tool_calls）
- `GET /v1/models` — 返回路由里声明的模型
- `GET /health`
- 按模型名 glob 路由（`deepseek-*`、`gpt-*`、`o[1-9]*` …）
- 三种鉴权：`passthrough`（转发客户端的 `Authorization` 头）、`bearer`（`api_key` / `api_key_env`）、`none`
- 每个路由可单独设置 HTTP 代理
- 内置 preset：
  - `chatgpt` — 处理 ChatGPT 订阅后端的坑：强制 `store:false`、丢弃非它生成的 reasoning 项（历史来自别的厂商时会被后端 400）、透传 `originator` / `session-id` / `thread-id`
  - `generic` — 其余原样透传
- SSE 流式 chunked 转发

## 安装

```bash
git clone https://github.com/Xudream/responses-router.git
cd responses-router
pipx install .
# 或: pip install .
```

要求 Python >= 3.9 与 `requests`。Python < 3.11 需要 `tomli`：`pip install "responses-router[toml]"`，否则用标准库 `tomllib`。

## 快速开始

```bash
responses-router init          # 生成 ~/.config/responses-router/config.toml
# 编辑配置：写路由和 key 的环境变量名（不要写明文密钥）
responses-router serve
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

[[routes]]
name = "chatgpt"
match = ["gpt-*", "codex-*", "o[1-9]*"]
url = "https://chatgpt.com/backend-api/codex/responses"
preset = "chatgpt"
auth = "passthrough"

# 任意 OpenAI 兼容的 Responses 端点
# [[routes]]
# name = "openai"
# match = ["gpt-5*"]
# url = "https://api.openai.com/v1/responses"
# auth = "bearer"
# api_key_env = "OPENAI_API_KEY"
# proxy = "system"
```

### 配合 Codex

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

### 配合 OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8799/v1", api_key="unused")

r = client.responses.create(model="deepseek-flash", input="hello")            # Responses API
r = client.chat.completions.create(model="gpt-6.1-sol",
                                   messages=[{"role": "user", "content": "hello"}])  # Chat Completions（桥接）
```

（走 ChatGPT 订阅路由时，客户端需自带 ChatGPT 的 `Authorization` 头——例如 Codex 的 `requires_openai_auth`；或者路由器回退读 `~/.codex/auth.json` 里的 token。）

## 配置项

### `[server]`
| 键 | 默认 | 说明 |
|---|---|---|
| `host` | `127.0.0.1` | 监听地址（没有鉴权，保持回环） |
| `port` | `8799` | 端口 |
| `codex_home` | `$CODEX_HOME` 或 `~/.codex` | 读 `auth.json` 回退 token 的位置 |
| `log_level` | `info` | `debug`/`info`/`warning` |

### `[[routes]]`
| 键 | 说明 |
|---|---|
| `name` | 日志里的路由名 |
| `match` | 模型名 glob 列表（不区分大小写，命中的第一个路由生效） |
| `url` | 上游完整 URL（路由器不拼路径，写完整的 `/responses` 端点） |
| `preset` | `generic`（默认）或 `chatgpt`（store=false + reasoning 清理 + 头部透传） |
| `auth` | `passthrough`（转发客户端 Authorization；`chatgpt` 下无头时回退 `~/.codex/auth.json`）、`bearer`、`none` |
| `api_key_env` | 存 key 的环境变量名（推荐） |
| `api_key` | 字面 key（不推荐提交到配置） |
| `proxy` | `"system"`/`"env"` 走环境代理；URL 如 `http://127.0.0.1:7890`；不写则直连 |
| `models` | `/v1/models` 返回的模型 id（可选） |
| `headers` | 追加给上游的静态请求头（可选表） |

## 注意 / 踩坑

- **ChatGPT 后端没有公开文档。** 路由器用的是 Codex 自己在用的端点（`https://chatgpt.com/backend-api/codex/responses`），配合 ChatGPT 订阅登录使用。OpenAI 改规则时可能失效。
- **跨厂商 reasoning 项**：历史里有其他厂商（DeepSeek 等）生成的 reasoning 项、再切到 ChatGPT 时，后端会返回 `Invalid 'input[N].content': array too long... max length 0` 或 `invalid_encrypted_content`。`chatgpt` preset 会自动丢弃这类 reasoning 项（只保留 `content` 为空且 `encrypted_content` 很长的）。
- ChatGPT Codex 后端**要求 `store: false`**，且 `input` 必须是 list。
- generic 路由原样透传，只有 `chatgpt` 路由做上述变换。
- 本工具无鉴权，仅供本机单用户使用；务必绑在 `127.0.0.1`。

## 开发

```bash
PYTHONPATH=src python -m unittest discover -s tests -v    # 14 个测试
```

## License

Apache-2.0 — 见 [LICENSE](LICENSE)。
