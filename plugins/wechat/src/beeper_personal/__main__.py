import argparse
import json
import logging
import os
import sqlite3
import time
from pathlib import Path

from .beeper import Beeper, BeeperError
from .queue import Queue

HOME = Path.home()
CONFIG = HOME / ".config/beeper-personal"
DATA = HOME / ".local/state/beeper-personal"


def secret(path):
    if os.name == "posix" and (path.stat().st_mode & 0o077):
        raise RuntimeError(f"Require owner-only permissions: {path}")
    return path.read_text(encoding="utf-8").strip()


def run_worker(api, q, allowed):
    while True:
        if not q.tick(api, allowed):
            time.sleep(1)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    archive_jobs = ("archive-backup", "archive-append")
    read_only_modes = ("sync", *archive_jobs)
    parser.add_argument(
        "mode",
        choices=(
            "dashboard",
            "stdio-social",
            "social-console",
            "social-tick",
            "social-triage",
            "social-context",
            "social-enable",
            "social-digest",
            "social-digest-enable",
            "social-digest-disable",
            "worker",
            "http",
            "stdio",
            "stdio-write",
            "remote",
            *read_only_modes,
        ),
    )
    args = parser.parse_args()
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.mode in (
        "social-triage",
        "social-enable",
        "social-context",
        "social-digest",
        "social-digest-enable",
        "social-digest-disable",
    ):
        from .followup_store import connect, milliseconds
        from .social_triage import enable, serve

        if "WeChat" not in (CONFIG / "networks").read_text().splitlines():
            parser.exit(1, "WeChat is not enabled on this host.")
        from . import social_buffer, social_digest
        from .wechat_listener import transaction

        if args.mode == "social-digest":
            return social_digest.serve(DATA, CONFIG)
        if args.mode in ("social-digest-enable", "social-digest-disable"):
            with connect(DATA / "archive.sqlite3", write=True) as db, transaction(db):
                if not social_buffer.enabled(db):
                    parser.exit(1, "Run social-enable first.")
                social_digest.configure(
                    db, milliseconds(), "telegram" if args.mode == "social-digest-enable" else "off"
                )
            return
        if args.mode == "social-context":
            from .social_lifecycle import serve as run_context

            return run_context(DATA, CONFIG)
        if args.mode == "social-enable":
            with connect(DATA / "archive.sqlite3", write=True) as db:
                now = milliseconds()
                enable(db, now)
                with transaction(db):
                    social_buffer.install_roles(db, now)
            return
        return serve(DATA, CONFIG)
    if args.mode in ("social-console", "social-tick"):
        from .social_web import serve, tick

        if "WeChat" not in (CONFIG / "networks").read_text().splitlines():
            parser.exit(1, "WeChat is not enabled on this host.")
        return (serve if args.mode == "social-console" else tick)(DATA, CONFIG)
    if args.mode == "stdio-social":
        from .server import build_social

        if "WeChat" not in (CONFIG / "networks").read_text().splitlines():
            parser.exit(1, "WeChat is not enabled on this host.")
        return build_social(DATA / "archive.sqlite3").run(transport="stdio")
    if args.mode == "dashboard":
        import uvicorn

        from .dashboard import PORT, create_app

        if "WeChat" not in (CONFIG / "networks").read_text().splitlines():
            parser.exit(1, "WeChat is not enabled on this host.")
        return uvicorn.run(
            create_app(DATA / "archive.sqlite3"),
            host="127.0.0.1",
            port=PORT,
            ws="none",
            proxy_headers=False,
            access_log=False,
            log_level="warning",
        )
    config = json.loads(secret(HOME / ".beeper/targets/server.json"))
    if config["baseURL"].rstrip("/") != "http://127.0.0.1:23373":
        raise RuntimeError("Expected local server target on 127.0.0.1:23373")
    from .archive_api import ArchiveAPI

    adapter = ArchiveAPI if args.mode in read_only_modes else Beeper
    api = adapter(config["baseURL"], config["auth"]["accessToken"])
    for name in ("httpx", "httpcore", "mcp", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        if args.mode in archive_jobs:
            from .archive_jobs import run_archive_job

            logging.basicConfig(level=logging.INFO, format="%(message)s")
            try:
                result = run_archive_job(
                    api, DATA / "archive.sqlite3", full=args.mode == "archive-backup"
                )
            except BeeperError as exc:
                parser.exit(1, f"Archive job failed: {exc}\n")
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                parser.exit(1, f"Archive job failed: {type(exc).__name__}\n")
            print(json.dumps(result, ensure_ascii=False))
            return
        allowed = {n.strip() for n in (CONFIG / "networks").read_text().splitlines() if n.strip()}
        if args.mode == "sync":
            from .sync import run_sync

            return run_sync(api, DATA / "archive.sqlite3", allowed, config["auth"]["accessToken"])
        q = Queue(DATA / "outbox.sqlite3")
        if args.mode == "worker":
            run_worker(api, q, allowed)
        else:
            from .server import build, http_app

            if args.mode in ("http", "remote"):
                import uvicorn

                if args.mode == "remote":
                    from .remote import remote_app
                    from .remote_admin import settings

                    origin, writable, store = settings()
                    app = remote_app(api, q, allowed, store, origin, writable=writable)
                else:
                    app = http_app(
                        api, q, allowed, secret(CONFIG / "read.token"), secret(CONFIG / "write.token")
                    )
                uvicorn.run(
                    app,
                    host="127.0.0.1",
                    port=8001 if args.mode == "remote" else 8000,
                    ws="none",
                    proxy_headers=False,
                    access_log=False,
                    log_level="warning",
                )
            else:
                build(api, q, allowed, writable=args.mode == "stdio-write").run(transport="stdio")
    finally:
        api.close()


if __name__ == "__main__":
    main()
