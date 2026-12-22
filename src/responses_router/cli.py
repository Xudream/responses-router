"""Command line entry point: `responses-router serve|init`."""

from __future__ import annotations

import argparse
import fnmatch
import logging
import os
import signal
import sys

from . import __version__
from .config import EXAMPLE_CONFIG, ConfigError, default_config_path, load_config
from .server import make_server
from .transforms import match_route


def cmd_init(args: argparse.Namespace) -> int:
    path = os.path.expanduser(args.path or default_config_path())
    if os.path.exists(path) and not args.force:
        print("config already exists: %s (use --force to overwrite)" % path)
        return 0
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(EXAMPLE_CONFIG)
    print("wrote %s\nEdit it, then run: responses-router serve" % path)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    logging.basicConfig(
        level=getattr(logging, (args.log_level or cfg.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    for warning in cfg.warnings():
        logging.warning("%s", warning)
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    server = make_server(cfg)

    def reload_config(*_):
        try:
            updated = load_config(args.config)
            if args.host:
                updated.host = args.host
            if args.port:
                updated.port = args.port
            for key in ("host", "port", "token_env", "max_connections"):
                if getattr(updated, key) != getattr(server.cfg, key):
                    raise ConfigError(f"changing {key} requires restart")
            for warning in updated.warnings():
                logging.warning("%s", warning)
            server.cfg = updated
            logging.getLogger().setLevel((args.log_level or updated.log_level).upper())
            logging.info("reloaded %d routes", len(updated.routes))
        except ConfigError as exc:
            logging.error("keeping current configuration: %s", exc)

    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, reload_config)
    print(
        "responses-router %s listening on http://%s:%d  (%d route(s))"
        % (__version__, cfg.host, cfg.port, len(cfg.routes))
    )
    for r in cfg.routes:
        print(
            "  route %-12s %-28s preset=%s auth=%s"
            % (r.name, ",".join(r.match), r.preset, r.auth)
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        server.server_close()
    return 0


def cmd_inspect(args):
    cfg = load_config(args.config)
    for warning in cfg.warnings():
        print("warning:", warning, file=sys.stderr)
    if args.cmd == "models":
        for m in cfg.models():
            print(m)
    elif args.cmd == "explain":
        route = match_route(cfg.routes, args.model)
        if not route:
            raise ConfigError("no matching route")
        key = args.model.lower()
        pattern = (
            "alias"
            if key in route.aliases
            else next(p for p in route.match if fnmatch.fnmatchcase(key, p.lower()))
        )
        print(
            f"model={args.model} route={route.name} match={pattern} target={route.target(args.model)} protocol={route.protocol} preset={route.preset} auth={route.auth}"
        )
    elif args.cmd == "doctor":
        missing = []
        if cfg.token_env and not os.getenv(cfg.token_env):
            missing.append("server: missing router key")
        if cfg.host not in ("127.0.0.1", "localhost") and not cfg.token_env:
            missing.append("server: non-loopback host requires token_env")
        for r in cfg.routes:
            if r.auth == "bearer" and not (r.api_key or os.getenv(r.api_key_env or "")):
                missing.append(f"{r.name}: missing bearer key")
            print(f"{r.name}: {r.protocol} auth={r.auth}")
        if missing:
            raise ConfigError(", ".join(missing))
        print("local configuration OK (no network requests)")
    else:
        print(f"valid: {len(cfg.routes)} routes")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="responses-router",
        description="Route OpenAI Responses / Chat Completions requests to multiple providers by model name.",
    )
    p.add_argument(
        "--version", action="version", version="responses-router " + __version__
    )
    sub = p.add_subparsers(dest="cmd")

    for cmd in ("validate", "models", "explain", "doctor"):
        check = sub.add_parser(cmd)
        check.add_argument("-c", "--config")
        if cmd == "explain":
            check.add_argument("model")
        check.set_defaults(func=cmd_inspect)

    s = sub.add_parser("serve", help="start the gateway (default)")
    s.add_argument("-c", "--config", help="path to config.toml")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.add_argument(
        "--log-level",
        type=str.lower,
        choices=("debug", "info", "warning", "error", "critical"),
    )
    s.set_defaults(func=cmd_serve)

    i = sub.add_parser("init", help="write an example config file")
    i.add_argument(
        "--path",
        help="where to write the config (default ~/.config/responses-router/config.toml)",
    )
    i.add_argument("--force", action="store_true")
    i.set_defaults(func=cmd_init)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        # default command = serve
        args = parser.parse_args(
            ["serve"] + (argv if argv is not None else sys.argv[1:])
        )
    try:
        return args.func(args)
    except (ConfigError, OSError) as exc:
        print("error:", exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
