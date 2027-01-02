"""Read the Beeper history and publish verified, independent SQLite snapshots."""

import fcntl
import json
import logging
import os
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from .archive import ARCHIVE_ZONE, Archive, read_catalog, recent_cutoff
from .archive_api import PageNotReady
from .beeper import BeeperError, Unavailable
from .migration import business_counts, verify

LOG = logging.getLogger(__name__)
FULL_SCOPE = "backup_scan_scope"


def retry(read):
    for delay in (2, 5, 15, 30, 60, 60):
        try:
            return read()
        except (PageNotReady, Unavailable):
            time.sleep(delay)
    return read()


def catalog(api):
    result = {}
    for account in retry(api.accounts):
        network = account.get("network")
        aid = account.get("accountID")
        if not aid or not network or account.get("status") != "connected":
            raise BeeperError("A Beeper account is offline or incomplete")
        result[aid, network] = retry(partial(read_catalog, api, aid, network))
    if not result:
        raise BeeperError("No connected Beeper account in the archive scope")
    return result


def scope(catalog_rows):
    return {(aid, cid) for (aid, _), chats in catalog_rows.items() for cid in chats}


def sync_catalog(store, catalog_rows):
    for (aid, network), chats in catalog_rows.items():
        store.update_catalog(aid, network, chats)


def prepare_full_scan(store, keys):
    with store.db:
        row = store.db.execute("SELECT value FROM meta WHERE key=?", (FULL_SCOPE,)).fetchone()
        previous = {tuple(key) for key in json.loads(row[0])} if row else set()
        fresh = sorted(keys - previous)
        store.db.executemany(
            "DELETE FROM cursors WHERE account_id=? AND chat_id=? AND mode='history'", fresh
        )
        store.db.executemany(
            "UPDATE chats SET older=NULL,backfilled=0,last_deep=0 WHERE account_id=? AND id=?", fresh
        )
        store.db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (FULL_SCOPE, json.dumps(sorted(keys)))
        )


def scan_full(api, path, key):
    with closing(Archive(path)) as store:
        pages = 0
        while True:
            try:
                more = retry(lambda: store.page(api, key, history=True))
            except BeeperError as exc:
                if "pagination" in str(exc) or str(exc) in ("Beeper HTTP 400", "Beeper HTTP 422"):
                    store.reset_scan(key, history=True)
                raise
            pages += 1
            if pages % 250 == 0:
                LOG.info("One chat reached %d new history pages in this run", pages)
            if not more:
                if not backfilled(store.db, key):
                    raise BeeperError("A chat disappeared before reaching its final page")
                return


def scan_recent(api, path, key, since):
    with closing(Archive(path)) as store:
        _, cid = key
        cursor = None
        seen = set()
        while True:
            items, cursor = retry(partial(api.message_page, cid, cursor))
            if cursor in seen:
                raise BeeperError("Cyclic recent message pagination")
            past_window = store.upsert(key, items, since=since)
            if cursor is None or past_window:
                return
            seen.add(cursor)


def backfilled(db, key):
    row = db.execute(
        "SELECT active=1 AND backfilled=1 AND last_deep>0 AND older IS NULL "
        "FROM chats WHERE account_id=? AND id=?",
        key,
    ).fetchone()
    return row is not None and row[0] == 1


def scan_chats(store, keys, scan):
    # Put long histories first so other conversations can finish alongside them.
    local_sizes = {
        (aid, cid): size
        for aid, cid, size in store.db.execute(
            "SELECT account_id,chat_id,count(*) FROM messages GROUP BY account_id,chat_id"
        )
    }
    ordered = sorted(keys, key=lambda key: (-local_sizes.get(key, 0), key))
    with ThreadPoolExecutor(max_workers=4) as workers:
        jobs = [workers.submit(scan, key) for key in ordered]
        try:
            for finished, job in enumerate(as_completed(jobs), start=1):
                job.result()
                if finished == len(jobs) or finished % 10 == 0:
                    LOG.info("Completed %d/%d chats scheduled for this scan", finished, len(jobs))
        except BaseException:
            for job in jobs:
                job.cancel()
            raise


def visible_counts(db):
    return dict(
        db.execute(
            "SELECT network,count(*) FROM messages JOIN accounts USING(account_id) "
            "WHERE deleted=0 GROUP BY network"
        )
    )


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def snapshot(path, keys):
    directory = path.parent / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    with TemporaryDirectory(prefix=".archive-", dir=directory) as staging:
        staged = Path(staging) / "snapshot.sqlite3"
        restored = Path(staging) / "restore-check.sqlite3"
        with closing(readonly(path)) as source, closing(sqlite3.connect(staged)) as copy:
            # Pin one SQLite snapshot including committed WAL pages.
            source.execute("BEGIN")
            if not all(backfilled(source, key) for key in keys):
                raise BeeperError("Archive scope no longer has complete history")
            expected = visible_counts(source)
            expected_business = business_counts(source)
            source.backup(copy)
            copy.execute("DELETE FROM meta WHERE key=?", (FULL_SCOPE,))
            copy.commit()
            copy.execute("PRAGMA journal_mode=DELETE")
        with closing(readonly(staged)) as copy, closing(sqlite3.connect(restored)) as test:
            copy.backup(test)
            verify(test)
        with closing(readonly(restored)) as test:
            if (
                business_counts(test) != expected_business
                or visible_counts(test) != expected
                or not all(backfilled(test, key) for key in keys)
            ):
                raise BeeperError("The isolated restore did not pass verification")
        stamp = datetime.now(ARCHIVE_ZONE).strftime("%Y-%m-%d_%H%M%S_%f")
        final = directory / f"archive-{stamp}.sqlite3"
        staged.chmod(0o600)
        with staged.open("rb") as stream:
            os.fsync(stream.fileno())
        os.link(staged, final)
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    return final.name, expected


def run_archive_job(api, path, *, full):
    # The real-time process uses separate head cursors and keeps serving while this runs.
    with (path.parent / "archive-job.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BeeperError("Another archive job is running") from None
        with closing(Archive(path)) as store:
            return archive_job(store, api, path, full=full)


def archive_job(store, api, path, *, full):
    catalog_rows = catalog(api)
    if not full:
        keys = scope(catalog_rows)
        since = recent_cutoff(store.now())
        sync_catalog(store, catalog_rows)
        scan_chats(store, keys, partial(scan_recent, api, path, since=since))
        return {"mode": "append", "chats": len(keys), "since": since}

    for _ in range(3):
        keys = scope(catalog_rows)
        sync_catalog(store, catalog_rows)
        prepare_full_scan(store, keys)
        pending = {key for key in keys if not backfilled(store.db, key)}
        LOG.info("Weekly scan has %d/%d chats to read", len(pending), len(keys))
        scan_chats(store, pending, partial(scan_full, api, path))
        # Close the gap between the first history pages and the end of a long scan.
        LOG.info("Rechecking recent pages before taking the snapshot")
        since = recent_cutoff(store.now())
        scan_chats(store, keys, partial(scan_recent, api, path, since=since))
        latest = catalog(api)
        if catalog_rows.keys() != latest.keys():
            raise BeeperError("Beeper account scope changed during the full scan")
        if keys == scope(latest):
            break
        catalog_rows = latest
    else:
        raise BeeperError("Beeper conversation scope did not stabilize during the full scan")

    file, counts = snapshot(path, keys)
    with store.db:
        store.db.execute("DELETE FROM meta WHERE key=?", (FULL_SCOPE,))
    chat_counts = Counter()
    for (_, network), chats in catalog_rows.items():
        chat_counts[network] += len(chats)
    return {
        "mode": "full",
        "backup": file,
        "restore_verified": True,
        "chats": dict(chat_counts),
        "archived_visible_messages": counts,
    }
