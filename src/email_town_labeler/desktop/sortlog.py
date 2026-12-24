"""What Claude decided, kept on this device so it can be looked over and taken back later.

Mail that was archived is no longer in the Inbox list, so this file keeps what the look-over shows: sender,
subject, date and Claude's few words. Never bodies. Those words go after KEEP_DAYS; the message id and the
decision stay, so no message is sorted twice and mail you put back is not sorted away again.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from pathlib import Path

KEEP_DAYS = 14
FIELDS = ("id", "account_id", "provider_id", "sender", "subject", "date", "to", "what", "sure", "read")


class SortLog:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path, self.lock, self.clock = path, threading.RLock(), clock
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS sorted (id TEXT PRIMARY KEY, account_id TEXT NOT NULL, provider_id TEXT "
                'NOT NULL, sender TEXT NOT NULL, subject TEXT NOT NULL, date INTEGER NOT NULL, "to" TEXT NOT NULL, '
                "what TEXT NOT NULL, sure INTEGER NOT NULL, read INTEGER NOT NULL, at INTEGER NOT NULL, "
                "tried INTEGER NOT NULL DEFAULT 0, moved INTEGER NOT NULL DEFAULT 0, seen INTEGER NOT NULL DEFAULT 0)"
            )
            # Senders whose mail always stays in the Inbox: a keyed hash, and the name to show and remove it by.
            db.execute(
                "CREATE TABLE IF NOT EXISTS stays (sender TEXT PRIMARY KEY, name TEXT NOT NULL, at INTEGER NOT NULL)"
            )
        path.chmod(0o600)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _set(self, change: str, ids: Iterable[str], *values) -> None:
        with self.lock, self._connect() as db:
            db.executemany(f"UPDATE sorted SET {change} WHERE id=?", [(*values, i) for i in ids])

    def add(self, rows: list[dict]) -> None:
        marks = ",".join("?" for _ in FIELDS)
        with self.lock, self._connect() as db:
            db.executemany(
                f"INSERT OR IGNORE INTO sorted({','.join(chr(34) + f + chr(34) for f in FIELDS)},at) "
                f"VALUES ({marks},?)",
                [(*(row[f] for f in FIELDS), int(self.clock())) for row in rows],
            )

    def rows(self) -> dict[str, dict]:
        with self.lock, self._connect() as db:
            return {row["id"]: dict(row) for row in db.execute("SELECT * FROM sorted")}

    def tried(self, ids) -> None:
        """Before the write, so an archive whose result never came back can still be found (`Sorter._settle`)."""
        self._set("tried=?", ids, int(self.clock()))

    def moved(self, ids) -> None:
        self._set("moved=?", ids, int(self.clock()))

    def seen(self, ids) -> None:
        self._set("seen=1", ids)

    def stayed(self, ids) -> None:
        """The archive certainly did not happen."""
        self._set("tried=0", ids)

    def keep(self, ids) -> None:
        """Back in the Inbox because you said so: never sorted away again. What needs you still does."""
        self._set(
            "\"to\"=CASE WHEN \"to\" IN ('reply','do','unsure') THEN \"to\" ELSE 'kept' END, "
            "moved=0, tried=0, seen=1",
            ids,
        )

    def stays(self) -> dict[str, str]:
        with self.lock, self._connect() as db:
            return {
                row["sender"]: row["name"] for row in db.execute("SELECT sender, name FROM stays ORDER BY at")
            }

    def set_stays(self, senders: dict[str, str]) -> None:
        with self.lock, self._connect() as db:
            db.executemany(
                "INSERT OR IGNORE INTO stays VALUES (?, ?, ?)",
                [(key, name[:200], int(self.clock())) for key, name in senders.items()],
            )

    def drop_stays(self, sender: str) -> bool:
        with self.lock, self._connect() as db:
            return db.execute("DELETE FROM stays WHERE sender=?", (sender,)).rowcount > 0

    def tidy(self, accounts: set[str]) -> None:
        """Forget old words, and everything of accounts that are no longer connected."""
        with self.lock, self._connect() as db:
            for (account,) in db.execute("SELECT DISTINCT account_id FROM sorted").fetchall():
                if account not in accounts:
                    db.execute("DELETE FROM sorted WHERE account_id=?", (account,))
            db.execute(
                "UPDATE sorted SET sender='', subject='', what='', seen=1 WHERE at<? AND subject<>''",
                (int(self.clock()) - KEEP_DAYS * 86400,),
            )
