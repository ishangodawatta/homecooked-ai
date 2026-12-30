"""homecooked-ai serve | keys add|list|revoke."""

from __future__ import annotations

import argparse
import sys

from .keys import KeyStore
from .settings import Settings, load_env_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="homecooked-ai")
    parser.add_argument("--env-file", metavar="PATH",
                        help="read settings from this .env file first (for running without Docker)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the gateway")
    keys = sub.add_parser("keys", help="manage caller keys").add_subparsers(
        dest="action", required=True)
    add = keys.add_parser("add", help="make a key and print it once")
    add.add_argument("name")
    add.add_argument("--models", default="*", help="comma-separated model names, or *")
    add.add_argument("--rpm", type=int, default=None, help="requests per minute, 0: no limit")
    add.add_argument("--priority", type=int, default=0)
    keys.add_parser("list", help="names, prefixes and limits; never keys")
    revoke = keys.add_parser("revoke")
    revoke.add_argument("name")
    args = parser.parse_args(argv)
    if args.env_file:
        try:
            load_env_file(args.env_file)
        except (OSError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    try:
        settings = Settings.from_env()
    except ValueError as e:
        print(f"error: bad setting: {e}", file=sys.stderr)
        return 1

    if args.command == "serve":
        import uvicorn

        from .app import create_app
        from .logs import Log, capture
        from .server import Connection

        capture(Log(settings.log_level, settings.log_format))
        uvicorn.run(create_app(settings), host=settings.host, port=settings.port,
                    http=Connection, log_level="warning", access_log=False,
                    log_config=None)  # its own would print tracebacks
        return 0

    store = KeyStore(settings.keys_file)
    if args.action == "add":
        models = [m.strip() for m in args.models.split(",") if m.strip()] or ["*"]
        try:
            key = store.add(args.name, models, args.rpm, args.priority)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"Key for {args.name} (shown once, store it now):")
        print(key)
        return 0
    if args.action == "list":
        rows = store.keys()
        if not rows:
            print("No keys.")
        for k in rows:
            rpm = "default" if k.rpm is None else ("none" if k.rpm == 0 else k.rpm)
            print(f"{k.name}\t{k.prefix}...\tmodels={','.join(k.models)}\trpm={rpm}"
                  f"\tpriority={k.priority}\tcreated={k.created}")
        return 0
    if args.action == "revoke":
        if store.revoke(args.name):
            print(f"Revoked {args.name}.")
            return 0
        print(f"error: no key named {args.name!r}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
