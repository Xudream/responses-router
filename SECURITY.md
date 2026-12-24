# Security

## Reporting a vulnerability

Please report security issues privately via [GitHub security advisories](https://github.com/Xudream/responses-router/security/advisories/new). Do not open a public issue for suspected vulnerabilities. Include reproduction steps, affected version/commit and what an attacker could do.

Only the latest release receives fixes.

## Security model

`responses-router` is designed to run on loopback (`127.0.0.1`) for a single user:

- The router does not store or refresh upstream credentials. `passthrough` routes forward the client's `Authorization` header; for the `chatgpt` preset the router falls back to `~/.codex/auth.json` only when the client sends no credentials.
- If the router key is supplied via `Authorization: Bearer`, that header is removed before routing and is never forwarded upstream. `X-Router-Key` values are not forwarded either.
- Request logs contain model, route, status, timing and token usage — not request bodies, headers or credentials.
- Binding to a non-loopback address requires configuring `server.token_env`; otherwise startup fails.
- Upstream response headers are limited to a small allow-list (`Retry-After` and rate-limit pacing fields).

## Hardening checklist

- Keep the default loopback bind unless you have a specific need and put the service behind TLS and proper authentication.
- Store API keys in environment variables (`api_key_env`) rather than literal `api_key` values in TOML.
- Keep `~/.config/responses-router/config.toml` readable only by your user (`chmod 600`).
- Do not share a single ChatGPT/API subscription token between users via this gateway; it is a local routing tool, not a multi-tenant proxy.
- Update promptly when a new release is published.

## Out of scope

The unofficial ChatGPT Codex backend and third-party provider APIs are not controlled by this project; changes to those services, account bans, or provider-side rate limits are not security vulnerabilities in the router.
