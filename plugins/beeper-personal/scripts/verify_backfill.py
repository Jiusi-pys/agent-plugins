"""Produce a content-free audit of the initial backfill on the Ubuntu host."""

import argparse
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path


def audit(db):
    db.execute("BEGIN")
    try:
        meta = dict(db.execute("SELECT key,value FROM meta"))
        result = {
            "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "healthy": not meta.get("last_error")
            and 0 <= time.time() - int(meta.get("heartbeat", 0)) < 120,
            "ws": meta.get("ws", "offline"),
            "accounts": [],
        }
        for account, network, error in db.execute(
            "SELECT account_id,network,error FROM accounts ORDER BY network"
        ):
            chats, remaining, errors = db.execute(
                """
                SELECT count(*),count(*) FILTER(WHERE backfilled=0),count(error)
                FROM chats WHERE account_id=? AND active=1""",
                (account,),
            ).fetchone()
            result["accounts"].append(
                {
                    "network": network,
                    "active_chats": chats,
                    "remaining": remaining,
                    "chat_errors": errors,
                    "account_error": bool(error),
                }
            )
        complete = bool(result["accounts"]) and all(
            not a["remaining"] and not a["account_error"] and not a["chat_errors"]
            for a in result["accounts"]
        )
        result["complete"] = complete and result["healthy"]
        if result["complete"]:
            result["visible_messages"] = dict(
                db.execute("""SELECT network,count(*) FROM messages
                JOIN accounts USING(account_id) WHERE deleted=0 GROUP BY network""")
            )
            result["duplicate_keys"] = db.execute("""SELECT count(*) FROM
              (SELECT 1 FROM messages GROUP BY account_id,chat_id,id HAVING count(*)>1)""").fetchone()[0]
            result["integrity_ok"] = (
                db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                and not db.execute("PRAGMA foreign_key_check").fetchone()
                and not db.execute("""SELECT 1 FROM messages WHERE deleted!=0 AND
                     (text IS NOT NULL OR attachments!='[]') LIMIT 1""").fetchone()
            )
            result["passed"] = not result["duplicate_keys"] and result["integrity_ok"]
        return result
    finally:
        db.rollback()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--wait",
        action="store_true",
        help="Write backfill.json and poll until the first pass is complete",
    )
    wait = parser.parse_args().wait
    root = Path.home() / ".local/state/beeper-personal"
    uri = (root / "archive.sqlite3").as_uri() + "?mode=ro"
    while True:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            report = audit(db)
        summary = json.dumps(report, indent=2)
        if wait:
            tmp = root / f".audit-{os.getpid()}.tmp"
            tmp.write_text(summary + "\n")
            tmp.replace(root / "backfill.json")
        if report["complete"] or not wait:
            print(summary)
            return 0 if report.get("passed") else 1
        time.sleep(30)


if __name__ == "__main__":
    raise SystemExit(main())
