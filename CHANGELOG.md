# Changelog

All notable changes are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0] - 2026-12-22

### Added

- Interruptible upstream exchange: each request is streamed through a bounded producer/consumer queue so the router can abandon upstream work promptly.
- Client-disconnect detection during both header wait and streaming; the upstream connection is closed instead of waiting for `read_timeout`.
- Per-route `total_timeout` covering connection setup, response headers, retry delays and body reads (HTTP 504 before headers, error event during streaming).
- Per-route `params.drop` / `params.override` and `reasoning_map` (works for Responses `reasoning.effort` and Chat `reasoning_effort`); `model`, `stream`, `input`, `messages` are protected and rejected in overrides/drops.
- `chatgpt` preset forwards client Codex identification headers when present: `User-Agent`, `OpenAI-Beta`, `version`, `session-id` / `session_id`, `thread-id`, `x-client-request-id`, `x-openai-subagent`, `x-responsesapi-include-timing-metrics`.
- Per-request `terminal=` log field alongside `outcome=`: `completed`, `incomplete`, `filtered`, `failed`, `cancelled`, `truncated`, `timeout`, `disconnected`.
- Regression tests for streaming latency, abrupt upstream EOF, cancellation, deadlines, credential isolation and header forwarding.

### Fixed

- Router key sent as `Authorization: Bearer` is stripped even when `X-Router-Key` is also present; ChatGPT `account-id` is only paired with its matching token.
- Stream errors from `read1()` (urllib3 `ProtocolError`, timeouts, decode errors) are normalized to `requests` exceptions so abrupt disconnects log `outcome=error` and return a proper SSE error event instead of a traceback.
- Tool-call argument deltas and text snapshots are completed from `.done`/final snapshots without silent truncation; conflicting snapshots raise a protocol error.
- Streaming reads use `raw.read1()` so Content-Length responses are no longer buffered until EOF (first byte delivered immediately).
- `tool_choice` is resolved before filtering unsupported tools for Chat upstreams.
- SSE scanner bounded memory (incremental bytearray, 1 MB line cap); terminal states distinguish `incomplete`, `filtered`, `truncated` and `[DONE]` on Responses streams.
- Session lifecycle on abnormal producer exit: old `Session` objects are retired and closed once; `new_session()` works outside an active exchange.
- `MissingFinish` handling: Chat streams without a finish reason report `truncated` instead of hanging or recording success.

### Documentation

- Overhauled README (English and Chinese) with comparison, demo, installation from PyPI, examples, security notes and FAQ-style pitfalls.
- Added `CONTRIBUTING.md`, `SECURITY.md`, issue/PR templates, example configs and PyPI Trusted Publishing workflow.

## [0.1.0] - 2026-12-21

### Added

- Initial public release: model-glob routing for OpenAI Responses and Chat Completions, `chatgpt` / `generic` presets, auth modes (`passthrough`, `bearer`, `none`), proxies, aliases, streaming and tool-call bridging, config validation and hot reload, API-key isolation, query/log stats, Apache-2.0 license.
