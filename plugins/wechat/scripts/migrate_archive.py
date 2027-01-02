"""Offline upgrade with a restored, verified pre-migration backup and row-by-row audit."""

import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from beeper_personal.migration import migrate, verify


def snapshot(path, backup):
    with (
        closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(backup)) as dest,
    ):
        src.backup(dest)
        dest.execute("pragma journal_mode=delete")
        with (
            TemporaryDirectory(dir=backup.parent) as tmp,
            closing(sqlite3.connect(Path(tmp) / "test.sqlite3")) as test,
        ):
            dest.backup(test)
            if (
                test.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or test.execute("PRAGMA foreign_key_check").fetchone()
            ):
                raise RuntimeError("Pre-migration restore check failed")


def audit(path, backup):
    with closing(sqlite3.connect(path, uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS old", (backup.as_uri() + "?mode=ro",))
        verify(db)
        counts = {}
        for name in ("accounts", "chats", "messages", "cursors", "meta"):
            columns = [x[1] for x in db.execute(f"PRAGMA old.table_info({name})")]
            fields = ",".join(f'"{col}"' for col in columns)
            src = db.execute(
                f"SELECT {fields} FROM old.{name} ORDER BY rowid"
                if name != "cursors"
                else "SELECT * FROM old.cursors ORDER BY account_id,chat_id,mode,cursor"
            )
            order = "msg_pk" if name == "messages" else "rowid"
            dst = db.execute(
                f"SELECT {fields} FROM main.{name} ORDER BY {order}"
                if name != "cursors"
                else "SELECT * FROM main.cursors ORDER BY account_id,chat_id,mode,cursor"
            )
            count = 0
            while True:
                chunk = src.fetchmany(500)
                if chunk != dst.fetchmany(500):
                    raise RuntimeError("Historical row mismatch in " + name)
                if not chunk:
                    break
                count += len(chunk)
            counts[name] = count
        if db.execute(
            "SELECT 1 FROM messages GROUP BY account_id,chat_id,id HAVING count(*)>1"
        ).fetchone():
            raise RuntimeError("Duplicate message")
        return counts


def upgrade(root):
    root = root.resolve()
    path, legacy = root / "archive.sqlite3", root / "wechat-listener.sqlite3"
    if not path.is_file():
        raise RuntimeError("Expected an existing archive")
    dest = root / "backups" / datetime.now().strftime("before-upgrade-%Y%m%d-%H%M%S-%f")
    dest.mkdir(mode=0o700, parents=True)
    snapshot(path, dest / path.name)
    if legacy.is_file():
        snapshot(legacy, dest / legacy.name)
    print("Verified backup", dest, flush=True)
    summary = migrate(path, dest / legacy.name if legacy.exists() else None)
    summary["identical"] = audit(path, dest / path.name)
    return summary


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] != ["--offline"]:
        sys.exit("Stop archive writers first, then use --offline")
    print(json.dumps(upgrade(Path.home() / ".local/state/beeper-personal")))
