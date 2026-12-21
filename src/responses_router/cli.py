"""Command line entry point: `responses-router serve|init`."""
from __future__ import annotations

import argparse
import logging
import os
import sys

from . import __version__
from .config import (EXAMPLE_CONFIG, ConfigError, default_config_path,
                     load_config)
from .server import make_server


def cmd_init(args: argparse.Namespace) -> int:
    path = os.path.expanduser(args.path or default_config_path())
    if os.path.exists(path) and not args.force:
        print("config already exists: %s (use --force to overwrite)" % path)
        return 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(EXAMPLE_CONFIG)
    print("wrote %s\nEdit it, then run: responses-router serve" % path)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    server = make_server(cfg)
    print("responses-router %s listening on http://%s:%d  (%d route(s))" % (
        __version__, cfg.host, cfg.port, len(cfg.routes)))
    for r in cfg.routes:
        print("  route %-12s %-28s preset=%s auth=%s" % (r.name, ",".join(r.match), r.preset, r.auth))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="responses-router",
                                description="Route OpenAI Responses / Chat Completions requests to multiple providers by model name.")
    p.add_argument("--version", action="version", version="responses-router " + __version__)
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", help="start the gateway (default)")
    s.add_argument("-c", "--config", help="path to config.toml")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.add_argument("--log-level", default="info")
    s.set_defaults(func=cmd_serve)

    i = sub.add_parser("init", help="write an example config file")
    i.add_argument("--path", help="where to write the config (default ~/.config/responses-router/config.toml)")
    i.add_argument("--force", action="store_true")
    i.set_defaults(func=cmd_init)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        # default command = serve
        args = parser.parse_args(["serve"] + (argv if argv is not None else sys.argv[1:]))
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
