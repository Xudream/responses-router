# Examples

| File | Purpose |
|---|---|
| `config.toml` | Full router config with DeepSeek + ChatGPT routes (copy to `~/.config/responses-router/config.toml`) |
| `codex-config.toml` | Codex (`~/.codex/config.toml`) provider snippet pointing at the router |
| `local-vllm.toml` | Route a local Chat Completions server (vLLM / Ollama / llama.cpp) under an alias like `fast` |
| `python_sdk.py` | Call Responses and Chat Completions through the router with the OpenAI Python SDK |
| `responses-router.service` | `systemd --user` unit for Linux |

Quick start:

```bash
responses-router init -c ./router.toml   # or copy examples/config.toml
export DEEPSEEK_API_KEY=...
responses-router validate -c ./router.toml
responses-router serve -c ./router.toml
```

On macOS create `~/Library/LaunchAgents/com.<you>.responses-router.plist` with
`ProgramArguments = ["/opt/homebrew/bin/responses-router", "serve"]` (or the path from
`which responses-router`) and `KeepAlive = true`. The current maintainer setup uses
`uv tool install .` + `launchctl bootstrap gui/$(id -u) ...`.
