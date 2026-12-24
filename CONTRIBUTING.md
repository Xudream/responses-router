# Contributing

Thanks for helping make `responses-router` better. This project is intentionally small: one runtime dependency (`requests`), no database, no Docker. Please keep changes in that spirit.

## Reporting issues

- Use the **Bug report** issue form and include a minimal config (redact keys and tokens), the router version (`responses-router --version`), the client (Codex CLI/desktop, OpenAI SDK, curl), and the relevant log lines.
- Configuration questions, setup screenshots and "does this work with X?" belong in Discussions.
- Do **not** open public issues for security problems — use [GitHub private vulnerability reporting](https://github.com/Xudream/responses-router/security/advisories/new) instead.

## Development setup

```bash
git clone https://github.com/Xudream/responses-router.git
cd responses-router
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
```

Run the checks locally before opening a PR:

```bash
ruff check src tests
PYTHONPATH=src python -m unittest discover -s tests -v
```

CI runs the same tests on Python 3.9, 3.11 and 3.13.

## Making changes

- **Add a regression test.** Bug fixes should come with a test in `tests/` that fails before the fix; new routes/protocol behaviour should cover both streaming and non-streaming where applicable.
- **Keep Python 3.9 compatibility** in `src/` (no `match`, no `X | Y` type syntax without `from __future__ import annotations`, etc.).
- **Avoid new runtime dependencies** unless there is a strong reason; test-only tools belong in `[project.optional-dependencies]`.
- **Never commit real API keys, ChatGPT tokens or `~/.codex/auth.json` contents.** Use environment variable names in configs and synthetic values in tests.
- **Don't add hidden network calls to tests**; use local `ThreadingHTTPServer` mocks like the existing tests.
- Keep scope focused: this is a local, auditable protocol router for Codex-style clients, not a multi-tenant gateway. Features like auth dashboards, databases or budget tracking are out of scope unless discussed first in an issue.

## Pull requests

1. Fork and create a focused branch.
2. Keep commits readable; explain *why* in the commit message and PR description.
3. Update `README.md`, `README.zh-CN.md` and `CHANGELOG.md` when behaviour or configuration changes.
4. Confirm `ruff check` and the unit tests pass locally.
