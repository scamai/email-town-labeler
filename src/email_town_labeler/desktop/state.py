"""Account-scoped local workflow state; never persist headers, snippets or bodies."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from ..taxonomy import LABEL_CLASSES, NEW_SENDER, UNKNOWN
from .tidy import CHOICES

# Categories that can collapse into one Inbox row ("bundle"). Mail that may need you (action needed, new
# senders, people) always stays as its own rows. All five bundle by default, as in Inbox by Gmail.
BUNDLEABLE = ("newsletters", "promotional", "updates", "orders", "travel")
# Pane widths in CSS pixels (desktop/web/panes.js enforces the same minimums against the window).
PANE_LIMITS = {"sidebar": (180, 360), "list": (320, 4000)}
# What a sender rule can choose: a real category ("new sender" and "people" are not decisions).
RULE_CATEGORIES = tuple(c for c in LABEL_CLASSES if c not in (NEW_SENDER, UNKNOWN))


def message_key(account_id: str, provider_id: str) -> str:
    return hashlib.sha256((account_id + "\0" + provider_id).encode()).hexdigest()


class LocalState:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path, self.lock, self.clock = path, threading.RLock(), clock
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS workflow (id TEXT PRIMARY KEY, done INTEGER NOT NULL DEFAULT 0, category TEXT, revision INTEGER NOT NULL DEFAULT 0)"
            )
            # When the category was chosen (seconds; NULL for choices made before this column existed):
            # learning counts recent choices more, since what a category means to you drifts.
            if "category_ts" not in {r["name"] for r in db.execute("PRAGMA table_info(workflow)")}:
                db.execute("ALTER TABLE workflow ADD COLUMN category_ts REAL")
            db.execute("CREATE TABLE IF NOT EXISTS prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            # Sender rules: a keyed hash of the address (never the address) -> the category for its mail.
            db.execute(
                "CREATE TABLE IF NOT EXISTS sender_rules (sender TEXT PRIMARY KEY, category TEXT NOT NULL)"
            )
            # Tidy up: what you chose for one sender's mail of one category (a keyed hash of both).
            db.execute(
                "CREATE TABLE IF NOT EXISTS tidy_choices (sender TEXT PRIMARY KEY, choice TEXT NOT NULL)"
            )
            # Senders whose new mail of one category is archived as it arrives. Unlike the rows above this keeps
            # a readable name: that mail never shows in the Inbox, so the list is where you find and stop it.
            db.execute(
                "CREATE TABLE IF NOT EXISTS auto_archive (sender TEXT PRIMARY KEY, name TEXT NOT NULL, "
                "category TEXT NOT NULL, since INTEGER NOT NULL, count INTEGER NOT NULL DEFAULT 0)"
            )
            # Messages already archived that way (keyed hashes): each once, so one you restore stays.
            db.execute(
                "CREATE TABLE IF NOT EXISTS auto_archived (message TEXT PRIMARY KEY, at INTEGER NOT NULL)"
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

    def read(self, keys: list[str]) -> dict[str, dict]:
        if not keys:
            return {}
        with self.lock, self._connect() as db:
            result = {}
            for start in range(0, len(keys), 400):
                chunk = keys[start : start + 400]
                for row in db.execute(
                    "SELECT * FROM workflow WHERE id IN (" + ",".join("?" for _ in chunk) + ")", chunk
                ):
                    result[row["id"]] = dict(row)
            return result

    def edit(self, keys: list[str], action: str, category: str | None = None) -> list[dict]:
        if action not in ("done", "reopen", "category"):
            raise ValueError("Unknown action")
        if action == "category" and category not in LABEL_CLASSES:
            raise ValueError("Unknown category")
        with self.lock, self._connect() as db:
            before, now = [], self.clock()
            for key in dict.fromkeys(keys):
                db.execute("INSERT OR IGNORE INTO workflow(id) VALUES (?)", (key,))
                old = dict(db.execute("SELECT * FROM workflow WHERE id=?", (key,)).fetchone())
                before.append(old)
                if action == "category":
                    db.execute(
                        "UPDATE workflow SET category=?,category_ts=?,revision=revision+1 WHERE id=?",
                        (category, now, key),
                    )
                else:
                    db.execute(
                        "UPDATE workflow SET done=?,revision=revision+1 WHERE id=?",
                        (int(action == "done"), key),
                    )
            return before

    def undo(self, before: list[dict]) -> None:
        with self.lock, self._connect() as db:
            # Transaction-wide optimistic check: no partial restore if another browser edited an item.
            db.execute("BEGIN IMMEDIATE")
            for old in before:
                row = db.execute("SELECT revision FROM workflow WHERE id=?", (old["id"],)).fetchone()
                if row is None or row["revision"] != old["revision"] + 1:
                    raise ValueError(
                        "These messages have newer changes and cannot be undone. Review them again."
                    )
            for old in before:
                db.execute(
                    "UPDATE workflow SET done=?,category=?,category_ts=?,revision=revision+1 WHERE id=?",
                    (old["done"], old["category"], old.get("category_ts"), old["id"]),
                )

    # ─── Preferences: per-device choices that are not about any one message ───

    def _saved(self, key: str):
        with self.lock, self._connect() as db:
            row = db.execute("SELECT value FROM prefs WHERE key=?", (key,)).fetchone()
        try:
            return json.loads(row["value"]) if row else None
        except ValueError:  # a damaged value falls back to the default, never stops the app
            return None

    def _save(self, key: str, value) -> None:
        with self.lock, self._connect() as db:
            db.execute(
                "INSERT INTO prefs(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )

    def prefs(self) -> dict:
        bundled, panes = self._saved("bundled"), self._saved("panes")
        return {
            "bundled": [c for c in BUNDLEABLE if c in bundled]
            if isinstance(bundled, list)
            else list(BUNDLEABLE),
            # Sorting by Claude sends mail off this device: only an explicit choice counts.
            "sorting": "claude" if self._saved("sorting") == "claude" else "local",
            # Only widths inside the limits; anything else means "the default" to the page.
            "panes": {
                name: panes[name]
                for name, (low, high) in PANE_LIMITS.items()
                if isinstance(panes, dict) and type(panes.get(name)) is int and low <= panes[name] <= high
            },
        }

    def set_panes(self, widths) -> dict:
        """Remember the folder pane and message list widths (the page's origin changes every launch)."""
        if not isinstance(widths, dict):
            raise ValueError("Pane widths must be an object")  # noqa: TRY004 - the page gets it as a 400
        clean = {}
        for name, (low, high) in PANE_LIMITS.items():
            value = widths.get(name)
            if value is None:
                continue
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"The {name} width must be {low}–{high} pixels")
            clean[name] = value
        with self.lock:
            merged = self.prefs()["panes"] | clean
            self._save("panes", merged)
        return {"panes": merged}

    def set_sorting(self, mode: str) -> dict:
        self._save("sorting", mode)
        return {"sorting": mode}

    def set_bundled(self, category: str, bundled: bool) -> dict:
        """Bundle a category in the Inbox or show its messages one by one again."""
        if category not in BUNDLEABLE:
            raise ValueError("This category always stays in the Inbox")
        with self.lock:
            current = self.prefs()["bundled"]
            chosen = [
                c for c in BUNDLEABLE if (c == category and bundled) or (c != category and c in current)
            ]
            self._save("bundled", chosen)
        return {"bundled": chosen}

    # ─── Sender rules: "every message from this sender goes to <category>", decided once ───

    def sender_key(self, address: str) -> str:
        """A keyed hash of an address, so the file holds no readable address. The key is random per install
        (kept in prefs, never sent to the page), so hashes do not match across installs; someone holding the
        whole file, key included, could still test guessed addresses."""
        if getattr(self, "_sender_secret", None) is None:
            with self.lock:
                saved = self._saved("sender_secret")
                if not (isinstance(saved, str) and len(saved) == 64):
                    saved = secrets.token_hex(32)
                    self._save("sender_secret", saved)
                self._sender_secret = bytes.fromhex(saved)
        return hmac.new(self._sender_secret, address.strip().lower().encode(), hashlib.sha256).hexdigest()

    def sender_rules(self) -> dict[str, str]:
        with self.lock, self._connect() as db:
            return {
                row["sender"]: row["category"]
                for row in db.execute("SELECT sender, category FROM sender_rules")
                if row["category"] in RULE_CATEGORIES
            }

    def set_sender_rules(self, keys: list[str], category: str | None) -> list[tuple[str, str | None]]:
        """Set (or, with None, remove) the rule for each sender key; returns what each had before, for Undo."""
        if category is not None and category not in RULE_CATEGORIES:
            raise ValueError("Choose a category for this sender")
        with self.lock, self._connect() as db:
            previous = []
            for key in dict.fromkeys(keys):
                row = db.execute("SELECT category FROM sender_rules WHERE sender=?", (key,)).fetchone()
                previous.append((key, row["category"] if row else None))
                if category is None:
                    db.execute("DELETE FROM sender_rules WHERE sender=?", (key,))
                else:
                    db.execute(
                        "INSERT INTO sender_rules(sender, category) VALUES (?, ?) "
                        "ON CONFLICT(sender) DO UPDATE SET category=excluded.category",
                        (key, category),
                    )
            return previous

    def tidy_choices(self) -> dict[str, str]:
        with self.lock, self._connect() as db:
            rows = db.execute("SELECT sender, choice FROM tidy_choices").fetchall()
        return {row["sender"]: row["choice"] for row in rows if row["choice"] in CHOICES}

    def set_tidy_choices(self, choices: dict[str, str]) -> None:
        if any(choice not in CHOICES for choice in choices.values()):
            raise ValueError("Choose Trash, Archive or Keep")
        with self.lock, self._connect() as db:
            db.executemany(
                "INSERT INTO tidy_choices(sender, choice) VALUES (?, ?) "
                "ON CONFLICT(sender) DO UPDATE SET choice=excluded.choice",
                list(choices.items()),
            )

    # ─── Automatic archiving: only senders you turned on, only mail that arrives after that ───

    def auto_archive(self) -> dict[str, dict]:
        with self.lock, self._connect() as db:
            return {row["sender"]: dict(row) for row in db.execute("SELECT * FROM auto_archive")}

    def set_auto_archive(self, sender: str, name: str = "", category: str = "", *, on: bool) -> None:
        with self.lock, self._connect() as db:
            if on:
                db.execute(
                    "INSERT OR IGNORE INTO auto_archive(sender, name, category, since) VALUES (?, ?, ?, ?)",
                    (sender, name[:200], category, int(self.clock()) * 1000),
                )
            else:
                db.execute("DELETE FROM auto_archive WHERE sender=?", (sender,))

    def claim_auto(self, messages: list[str]) -> set[str]:
        """The ones never claimed before, now claimed. Claimed before the write: a write whose result is
        unknown is not repeated, and a message moved back to the Inbox is left there."""
        now = int(self.clock())
        with self.lock, self._connect() as db:
            return {
                m
                for m in dict.fromkeys(messages)
                if db.execute("INSERT OR IGNORE INTO auto_archived VALUES (?, ?)", (m, now)).rowcount
            }

    def count_auto(self, senders: list[str]) -> None:
        with self.lock, self._connect() as db:
            db.executemany("UPDATE auto_archive SET count=count+1 WHERE sender=?", [(s,) for s in senders])

    def restore_sender_rules(self, previous: list[tuple[str, str | None]]) -> None:
        with self.lock, self._connect() as db:
            for key, category in previous:
                if category is None:
                    db.execute("DELETE FROM sender_rules WHERE sender=?", (key,))
                else:
                    db.execute(
                        "INSERT INTO sender_rules(sender, category) VALUES (?, ?) "
                        "ON CONFLICT(sender) DO UPDATE SET category=excluded.category",
                        (key, category),
                    )
