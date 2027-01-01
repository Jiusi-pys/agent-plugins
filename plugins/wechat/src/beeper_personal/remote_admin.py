"""Owner-only operations. Pairing codes must never enter an HTTP response or service logs."""

import argparse
import json
import os
import sys
from contextlib import closing
from tempfile import NamedTemporaryFile

from .__main__ import CONFIG, DATA, secret
from .oauth_store import Store
from .remote import public_host

SETTINGS = CONFIG / "remote.json"


def settings():
    config = json.loads(secret(SETTINGS))
    origin = config["origin"]
    public_host(origin)
    if config["role"] not in ("read", "write"):
        raise ValueError("Invalid remote role")
    return origin, config["role"] == "write", Store(DATA / "oauth.sqlite3", origin + "/mcp")


def configure(origin, role):
    public_host(origin)
    if SETTINGS.exists():
        old_origin, writable, store = settings()
        if origin != old_origin or writable != (role == "write"):
            store.revoke_all()
    CONFIG.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile("w", dir=CONFIG, delete=False) as f:
        json.dump({"origin": origin, "role": role}, f)
    os.replace(f.name, SETTINGS)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="command", required=True)
    install = subs.add_parser("configure")
    install.add_argument("origin")
    install.add_argument("role", choices=("read", "write"), default="read", nargs="?")
    for action in ("pair", "revoke-all", "status"):
        subs.add_parser(action)
    args = parser.parse_args()
    if args.command == "configure":
        return configure(args.origin, args.role)
    origin, writable, store = settings()
    if args.command == "pair":
        if not sys.stdout.isatty():
            parser.error("Use an interactive SSH terminal (ssh -t)")
        print(f"ChatGPT · {origin} · {'读写' if writable else '只读'}")
        print("一次性配对码，仅限本人授权页使用，10 分钟有效。请勿转发。")
        print(store.pair())
    elif args.command == "revoke-all":
        store.revoke_all()
        print("已撤销所有远程授权和未完成的配对。已入队的任务仍会执行。")
    else:
        import sqlite3

        with closing(sqlite3.connect(store.path)) as db:
            counts = dict(
                db.execute(
                    "SELECT kind, count(*) FROM credentials WHERE resource=? AND expires>unixepoch() "
                    "AND kind IN ('access','refresh','request') GROUP BY kind",
                    (store.resource,),
                )
            )
        print(json.dumps({"resource": store.resource, "writable": writable, "active": counts}))


if __name__ == "__main__":
    main()
