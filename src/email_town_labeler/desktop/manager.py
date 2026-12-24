"""Local workbench coordinator: bounded background reads, one shared local model, isolated workflow state."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
import uuid
from collections import OrderedDict, deque
from email.utils import parseaddr
from pathlib import Path

from ..config import Paths, load_config
from ..features import bulk_mail
from ..gmail.auth import save_credentials
from ..models import catalog
from ..models.worker import load_service_model
from ..policy import POLICY_VERSION, decide
from ..taxonomy import LABEL_CLASSES
from . import claude, drafting, tidy
from .accounts import Accounts, display_name, imap_settings, password_store
from .cache import ListCache
from .htmlview import MAX_HTML, remote_count, sanitize
from .images import body_images, valid_image_bytes
from .learning import Learner
from .mail import FOLDERS, MAIL_ACTIONS, MailStore, compose_data, recipient_headers
from .providers import (
    MICROSOFT_TOKEN,
    ImapReader,
    ProviderError,
    create_reader,
    microsoft_device,
    request_json,
    save_microsoft_token,
)
from .setup import MICROSOFT_CLIENT_ID, google_client_config
from .sorter import Sorter
from .state import BUNDLEABLE, RULE_CATEGORIES, LocalState, message_key

log = logging.getLogger("email_town_labeler.desktop")


def short(key) -> str:
    """A message's place in desktop.log: the first 8 hex digits of its opaque key, never mail content."""
    return str(key)[:8]


def shorts(keys, limit=20) -> str:
    keys = list(keys)
    more = f" +{len(keys) - limit}" if len(keys) > limit else ""
    return ",".join(short(k) for k in keys[:limit]) + more


# With no `[model] ref` in config.toml (a fresh desktop app, or a file that only sets e.g. `[learn]`), classify
# with the published on-device model instead of the CLI's keyword-only `rules` default. It is downloaded once
# on first use; a model named in config.toml always wins.
DESKTOP_MODEL = "town-modernbert-int8"

ACCOUNT_DEFAULT_NAMES = {"gmail": "Gmail", "gmail-existing": "Gmail", "microsoft": "Microsoft"}

CATEGORY_NAMES = {
    "action_needed": "Action needed",
    "new_sender": "New sender",
    "newsletters": "Newsletters",
    "orders": "Orders & bills",
    "promotional": "Promotions",
    "travel": "Travel",
    "updates": "Updates",
    # The model's "none of these": mail written by people (colleagues, replies), not a failure to classify.
    "unknown": "Other mail",
}


# Read-ahead: the newest bodies per account are fetched after the list so the first opens are instant.
# A reader can lower it with a `read_ahead` attribute (Gmail does: bodies cost quota, opens are fast).
PREFETCH = 10
# The model triages received mail. Your own Sent mail is not classified: on Gmail a Sent folder
# of 100 would read 100 bodies at 60 quota units each, a whole minute of the per-user budget.
CLASSIFIED_FOLDERS = frozenset({"inbox", "archive", "trash"})
# Bodies per provider round trip; the account lock is released between chunks so a preview can run.
BODY_CHUNK = 10
BODY_CACHE = 300  # bodies kept in memory: the loaded inbox plus what was prefetched around it
PREFETCH_MAX = 8  # bodies one /api/prefetch may ask for (the next few around the open message)
# A preview waits this long for a busy account instead of failing while the list syncs.
PREVIEW_WAIT = 20
# Gmail's own tabs for mail that programs send; other providers have nothing like it.
BULK_LABELS = frozenset({"CATEGORY_PROMOTIONS", "CATEGORY_UPDATES", "CATEGORY_SOCIAL"})
LEAVES_FOLDER = ("trash", "archive", "restore")  # mail actions that take a message out of the open folder
# Archive and Trash wait this long before reaching the mailbox, so Undo can take them back without a provider
# round trip (Gmail's Undo works the same way). Quitting sends them at once. Send is held the same way.
UNDOABLE = ("trash", "archive")
UNDO_SECONDS = 5.0
# Longest a /api/state long-poll is held before it answers "unchanged".
STATE_WAIT = 10.0
# Quitting finishes the mail actions already started (an Archive of 500 runs for minutes) for as long as they
# make progress. One write gives up after 25 s, retried once; nothing finished for this long means offline.
MAIL_STALL = 90.0


GOOGLE_SIGN_IN_EXPIRED = "Google sign-in expired. Reconnect the account from its ⋯ menu"


def sign_in_expired(exc: BaseException | None) -> bool:
    """google-auth's RefreshError that retrying cannot fix (invalid_grant: revoked, or the 7-day expiry of an
    app in Google's Testing status), anywhere in the cause chain. Only reconnecting the account helps."""
    for _ in range(8):  # a bounded walk: a cause chain is short, never trust it to be acyclic
        if exc is None:
            return False
        if type(exc).__name__ == "RefreshError" and not getattr(exc, "retryable", False):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def safe_error(exc: Exception) -> str:
    if sign_in_expired(exc):
        return GOOGLE_SIGN_IN_EXPIRED
    if isinstance(exc, (ProviderError, ValueError)):
        # Our own ValueErrors contain no remote mail content. Callers never pass parse errors through.
        return str(exc)[:240]
    return "Connection unavailable. Check your network or reconnect the account (" + type(exc).__name__ + ")"


class Workbench:
    def __init__(
        self,
        root: Path,
        default_paths: Paths,
        *,
        reader_factory=create_reader,
        classifier=None,
        undo_seconds: float = UNDO_SECONDS,
    ):
        self.root, self.paths = root, default_paths
        self.undo_seconds = undo_seconds
        self.accounts = Accounts(root, default_paths)
        self.state = LocalState(root / "workflow.sqlite")
        self.prefs = self.state.prefs()
        self.sender_rules = self.state.sender_rules()  # sender key -> category
        self.sender_keys: dict[str, str | None] = {}  # From header -> sender key (None: no address)
        self.tidy_choices = self.state.tidy_choices()  # keyed hash of sender and category -> choice
        self.auto_rules = self.state.auto_archive()  # the same hash -> {"name", "category", "since", "count"}
        self.auto_jobs: dict[str, dict[str, str]] = {}  # request id -> {message key: rule}
        self.reply_drafts: OrderedDict[str, dict] = OrderedDict()  # message key -> draft; memory only
        self.draft_slots = threading.BoundedSemaphore(3)
        self.cache = ListCache(root / "cache.sqlite")
        self.sorter = Sorter(self)  # Claude sorts the Inbox, when chosen
        self.mail_store = MailStore(root / "mail")
        self.mail_slots = threading.BoundedSemaphore(3)  # sends; bulk mail actions queue in the outbox
        self.folder = "inbox"
        self.epochs = {}
        self.refresh_again = False
        self.reader_factory, self.model = reader_factory, classifier
        self.cfg = load_config(default_paths.config_file)
        self.model_ref = self.cfg.model_ref if self.cfg.is_explicit("model_ref") else DESKTOP_MODEL
        # What made a "model" category. Cached categories made by anything else (another model, an older
        # policy, other thresholds) are classified again instead of being carried forward forever.
        c = self.cfg
        self.base_stamp = (
            f"{self.model_ref}|policy {POLICY_VERSION}|{c.min_confidence}|{c.action_threshold}"
            f"|{c.promotional_threshold}|{c.bulk_promotional_threshold}"
        )
        # The categories you choose teach a personal head and thresholds (desktop/learning.py); a new one
        # changes the stamp too.
        self.learner = Learner(root, self.model_ref, self.cfg, self.state)
        self.classifier_stamp = self.learner.stamp(self.base_stamp)
        self.model_status = None  # {"state": "downloading", "size": ...} while the model is fetched
        self.lock, self.model_lock = threading.RLock(), threading.RLock()
        # Woken on every visible change so a waiting /api/state answers at once.
        self.changed, self.version, self.seq = threading.Condition(self.lock), 0, 0
        self.reader_locks, self.previews_waiting = {}, {}
        # Set once an account's first list of this process is in; previews of cached rows wait for it.
        self.synced = {}
        self.folder_rows = {}
        self.inbox_listed = {}  # account -> when its Inbox was last read from the mailbox (not the cache)
        self.readers, self.messages, self.account_status = {}, {}, {}
        # Accounts whose sign-in Google ended: the 60 s check skips them (each try is one more rejected token
        # refresh and one more warning) until Refresh, enabling or reconnecting the account asks again.
        self.signed_out: set[str] = set()
        self.predictions, self.bodies = {}, OrderedDict()
        self.jobs, self.undos = {}, OrderedDict()
        # Mail actions, including open-to-read, run one after another in the background ("outbox"). Until
        # a message's action is done it is hidden from the list (archive, trash, restore) or shown with its
        # new flag (read, star), including over a stale list. A failed message returns to the provider state.
        self.outbox, self.outbox_worker = deque(), None
        self.outbox_wake, self.flushing = threading.Event(), False
        self.outbox_jobs: dict[str, dict] = {}
        # Set when the list must be read again once the outbox is empty: a message left the folder, a write
        # failed or went unconfirmed, or a list was thrown away while writes were still queued. Listing again
        # after every message instead (each write makes the list in flight stale) turned one 53-message
        # trash into 47 discarded lists and held the account lock for 27 of its 45 seconds.
        self.relist_after_outbox = False
        # Sends inside their undo window: request id -> (wake event, thread). Undo removes the entry and
        # wakes the thread, which then sends nothing; quitting wakes them all and they send at once.
        self.held_sends: dict[str, tuple[threading.Event, threading.Thread]] = {}
        self.pending_leave: dict[str, str] = {}  # message key -> job id
        self.pending_flags: dict[str, dict[str, tuple[str, bool]]] = {}
        self.limit, self.refreshing, self.last_refresh = 100, False, None
        self.stop = threading.Event()
        self.model_error = None
        self.demo = False

    def start(self):
        self._restore_cache()
        self.refresh()
        threading.Thread(target=self._poll, name="workbench-poll", daemon=True).start()

    def _restore_cache(self):
        """Show the last loaded lists at once; the refresh started next revalidates them."""
        try:
            cached = self.cache.load_rows({a["id"] for a in self.accounts.all()})
        except Exception as e:  # noqa: BLE001 - a damaged cache only costs a cold load
            log.warning("list cache not read (%s)", type(e).__name__)
            return
        stale = 0
        # Model categories with no learning record (decided before learning.sqlite existed, or the file was
        # deleted) are classified once more, so a category you choose for them can teach the model too.
        current = [
            row["id"]
            for _saved, rows in cached.values()
            for row in rows
            if row.get("source") == "model" and row.get("classified_by") == self.classifier_stamp
        ]
        try:
            recorded = self.learner.store.decided(current)
        except Exception as e:  # noqa: BLE001 - without the record, classify again rather than not start
            log.warning("learning records not read (%s)", type(e).__name__)
            recorded = set()
        with self.lock:
            for (aid, folder), (saved_at, rows) in cached.items():
                target = self.messages if folder == self.folder else self.folder_rows.setdefault(folder, {})
                for row in rows:
                    target[row["id"]] = {**row, "done": False}
                    if row.get("source") == "model":
                        # Made by another model or policy: shown until the refresh below classifies it again.
                        if row.get("classified_by") == self.classifier_stamp and row["id"] in recorded:
                            self.predictions[row["id"]] = (row["category"], row.get("confidence"))
                        else:
                            stale += 1
                if folder == self.folder:
                    self.account_status[aid] = {
                        "status": "waiting",
                        "error": None,
                        "loaded": len(rows),
                        "truncated": False,
                        "last_sync": saved_at,
                    }
            self._touch()
        if stale:
            log.info(
                "classifier changed or no learning record: %d cached categories will be classified again",
                stale,
            )

    def _save_cache(self, aid, folder, reader):
        try:
            with self.lock:
                rows = [dict(v) for v in self.messages.values() if v["account_id"] == aid]
                current = folder == self.folder
            if current:
                self.cache.save_rows(aid, folder, rows)
            if hasattr(reader, "export_state"):
                self.cache.save_reader(aid, reader.export_state())
        except Exception as e:  # noqa: BLE001 - the cache is an accelerator; mail stays usable without it
            log.warning("list cache not saved (%s)", type(e).__name__)

    def _poll(self):
        while not self.stop.wait(60):
            self.refresh()  # its end checks whether the model has been idle (_release_idle_model)
            self._learn()

    def _release_idle_model(self):
        """End the model worker after 10 idle minutes. Checked when a refresh has finished classifying: checked
        right after starting one, it ended the worker that refresh was about to need (respawned 1-16 s later)."""
        if self.model_lock.acquire(blocking=False):
            try:
                if self.model is not None and hasattr(self.model, "release_if_idle"):
                    self.model.release_if_idle()
            finally:
                self.model_lock.release()

    def _learn(self):
        """A scheduled learning run; a new head or thresholds re-decide the listed model categories at once."""
        model = self.model
        if model is None:  # nothing classified yet in this process: nothing new to learn from
            return
        try:
            if not self.learner.maybe_learn(getattr(model, "manifest", None)):
                return
            cfg = self.cfg.for_model(getattr(model, "manifest", None), self.learner.policy)
            with self.lock:
                tables = [self.messages, *self.folder_rows.values()]
                keys = list({k for t in tables for k, m in t.items() if m.get("source") == "model"})
            rescored = self.learner.rescore(keys)  # from the stored scores: the model does not run again
        except Exception as e:  # noqa: BLE001 - learning is an improvement; mail stays usable without it
            log.warning("learning run failed (%s)", type(e).__name__)
            return
        with self.lock:  # the tables again: a folder switch may have swapped them meanwhile
            tables = [self.messages, *self.folder_rows.values()]
            self.classifier_stamp = self.learner.stamp(self.base_stamp)
            for key, (pred, bulk) in rescored.items():
                result = decide(
                    pred, known_contact=False, new_address=False, primary=False, cfg=cfg, bulk=bulk
                )
                self.predictions[key] = (result.cls, result.pred.prob)
                for table in tables:
                    if table.get(key, {}).get("source") == "model":
                        table[key].update(
                            category=result.cls,
                            confidence=result.pred.prob,
                            classified_by=self.classifier_stamp,
                        )
            self._touch()
        log.info("learned settings applied to %d listed message(s)", len(rescored))

    def pending_mail(self) -> int:
        """Messages whose mailbox writes are queued or running, plus sends still to go out."""
        with self.lock:
            writes = sum(job["total"] - job["done"] - job["failed"] for job in self.outbox_jobs.values())
            return writes + len(self.held_sends)

    def finish_mail(self, stall: float | None = None) -> int:
        """Send what waits in an undo window now, and wait for the queued writes while they make progress.

        Returns the messages left unfinished: 0, unless nothing finished for `stall` seconds (offline). A fixed
        15 s wait here used to stop a 102-message Trash after 46: quitting must not drop what the user did.
        """
        stall = MAIL_STALL if stall is None else stall
        self.flushing = True
        self.outbox_wake.set()
        with self.lock:
            held = list(self.held_sends.values())
        for wake, _thread in held:
            wake.set()
        left = self.pending_mail()
        if left:
            log.info("finishing %d queued mail message(s) before stopping", left)
        started = last_change = time.monotonic()
        waited, last, stalled = bool(left), left, False
        while left and not self.stop.is_set():
            time.sleep(0.05)
            left = self.pending_mail()
            if left != last:
                last, last_change = left, time.monotonic()
            elif time.monotonic() - last_change > stall:
                stalled = True
                break
        if left:
            why = f"none finished in {stall:.0f} s" if stalled else "the workbench was already stopping"
            log.warning("stopping with %d mail message(s) unfinished: %s", left, why)
        elif waited:
            log.info("queued mail finished in %.0f ms", (time.monotonic() - started) * 1000)
        # The worker writes the last receipt after its count reaches 0; a send runs after leaving held_sends.
        # After a stall the worker is stuck in a network call: waiting longer for it gains nothing.
        for thread in [self.outbox_worker, *(t for _wake, t in held)] if not left else []:
            if thread is not None and thread.is_alive():
                thread.join(timeout=15)
        return left

    def close(self):
        # Archive/Trash and sends still inside their undo window go to the mailbox now, not never.
        self.finish_mail()
        self.stop.set()
        self._touch()
        if self.model_lock.acquire(timeout=1):
            try:
                if self.model is not None and hasattr(self.model, "close"):
                    self.model.close()
            finally:
                self.model_lock.release()
        self.learner.close()

    def snapshot(self) -> dict:
        with self.lock:
            rows = [dict(m) for k, m in self.messages.items() if k not in self.pending_leave]
            for row in rows:
                for field, (_request_id, value) in self.pending_flags.get(row["id"], {}).items():
                    row[field] = value
            states = self.state.read([m["id"] for m in rows])
            for row in rows:
                saved = states.get(row["id"], {})
                row["done"] = bool(saved.get("done", False))
                rule = (
                    self.sender_rules.get(self._sender_key(row.get("sender", "")))
                    if self.sender_rules and row.get("source") != "none"  # sent mail is not classified
                    else None
                )
                if rule:
                    row["sender_rule"] = rule  # the dialog shows the rule even where a message choice wins
                chosen, source = (saved["category"], "manual") if saved.get("category") else (rule, "sender")
                if chosen:
                    if row.get("source") in ("model", "mailbox"):
                        # What classification chose before the user's choice: the sidebar's "wrong" count.
                        row["auto_category"] = row["category"]
                    row["category"], row["source"] = chosen, source
                row.pop("provider_id", None)
            accounts = []
            for a in self.accounts.all():
                status = dict(
                    self.account_status.get(
                        a["id"],
                        {
                            "status": "waiting",
                            "error": None,
                            "last_sync": None,
                            "loaded": 0,
                            "truncated": False,
                        },
                    )
                )
                connection = {
                    k: a["settings"][k]
                    for k in (
                        "host",
                        "port",
                        "username",
                        "client_id",
                        "smtp_host",
                        "smtp_port",
                        "smtp_security",
                    )
                    if k in a["settings"]
                }
                address = getattr(self.readers.get(a["id"]), "address", "")
                accounts.append(
                    {k: a[k] for k in ("id", "provider", "enabled")}
                    | status
                    | {
                        "name": display_name(a["name"], address),
                        "connection": connection,
                        "capabilities": self.account_capabilities(a["id"]),
                        "address": address,
                    }
                )
            result = {
                "accounts": accounts,
                "messages": sorted(rows, key=lambda m: m["date"], reverse=True),
                "categories": [{"id": c, "name": CATEGORY_NAMES[c]} for c in LABEL_CLASSES],
                "refreshing": self.refreshing,
                "last_refresh": self.last_refresh,
                "jobs": list(self.jobs.values()),
                "outbox": [dict(job) for job in self.outbox_jobs.values()],
                "demo": self.demo,
                "model_error": self.model_error,
                "model_status": self.model_status,
                "limit": self.limit,
                "folder": self.folder,
                "undo_seconds": self.undo_seconds,
                "bundleable": list(BUNDLEABLE),
                "prefs": self.prefs,
                "sorting": self.sorter.brief(),
            }
            self.seq += 1
            digest = hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False).encode())
            # seq orders responses that overlap in the browser; etag says whether anything changed.
            return result | {"etag": digest.hexdigest()[:32], "seq": self.seq, "version": self.version}

    def _touch(self):
        with self.lock:
            self.version += 1
            self.changed.notify_all()

    def wait_snapshot(self, etag: str, timeout: float = STATE_WAIT) -> dict:
        """Answer as soon as the snapshot differs from `etag`, or say "unchanged" after `timeout`."""
        deadline = time.monotonic() + timeout
        while True:
            snap = self.snapshot()
            remaining = deadline - time.monotonic()
            if snap["etag"] != etag or remaining <= 0 or self.stop.is_set():
                return snap if snap["etag"] != etag else {"unchanged": True, "etag": etag, "seq": snap["seq"]}
            with self.lock:
                if self.version == snap["version"]:
                    # Local edits and clock-only changes need no notify: re-check at least twice a second.
                    self.changed.wait(min(0.5, remaining))

    def load_more(self, *, folder=None, limit=None, automatic=False):
        """Expand the displayed window once, even when multiple clients reached its end."""
        with self.lock:
            if (
                self.stop.is_set()
                or self.limit >= 1000
                or (folder is not None and folder != self.folder)
                or (limit is not None and limit != self.limit)
                or (automatic and (folder is None or limit is None or self.refreshing))
            ):
                return {"ok": True, "started": False}
            self.refresh(more=True, retry_signed_out=not automatic)
            return {"ok": True, "started": True}

    def refresh(self, *, more=False, retry_signed_out=False):
        with self.lock:
            if more:
                self.limit = min(1000, self.limit + 100)
            if retry_signed_out:
                self.signed_out.clear()
            if self.stop.is_set():
                return
            if self.refreshing:
                self.refresh_again = True
                return
            self.refreshing = True
            self.model_error = None
            self._touch()
        threading.Thread(target=self._refresh, name="workbench-refresh", daemon=True).start()

    def _refresh(self):
        semaphore = threading.Semaphore(3)

        def update(account):
            with semaphore:
                if not self.stop.is_set():
                    self._account(account)

        with self.lock:
            signed_out = set(self.signed_out)
        workers = [
            threading.Thread(target=update, args=(a,), daemon=True)
            for a in self.accounts.all()
            if a["enabled"] and a["id"] not in signed_out
        ]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                while worker.is_alive() and not self.stop.is_set():
                    worker.join(0.2)
            try:
                self._auto_archive()
            except Exception as e:  # noqa: BLE001 - the mail simply stays in the Inbox
                log.warning("automatic archive skipped (%s)", type(e).__name__)
            self.sorter.start()
        finally:
            with self.lock:
                self.refreshing, self.last_refresh = False, int(time.time() * 1000)
                again, self.refresh_again = self.refresh_again, False
                self._touch()
            if again and not self.stop.is_set():
                self.refresh()
            else:
                self._release_idle_model()

    def _account(self, account):
        aid = account["id"]
        with self.lock:
            folder, epoch = self.folder, self.epochs.get(aid, 0)
            self.account_status.setdefault(aid, {"loaded": 0, "last_sync": None, "truncated": False})
            self.account_status[aid].update(status="syncing", error=None)
            reader_lock = self.reader_locks.setdefault(aid, threading.RLock())
            self._touch()
        started = time.perf_counter()
        try:
            with reader_lock:
                locked, connect = time.perf_counter(), ""
                reader = self.readers.get(aid)
                if reader is None:
                    reader = self.reader_factory(account)
                    if hasattr(reader, "restore_state"):
                        try:
                            reader.restore_state(self.cache.load_reader(aid))
                        except Exception as e:  # noqa: BLE001 - unusable saved state: read cold
                            log.warning("saved list state not used (%s)", type(e).__name__)
                    self.readers[aid] = reader
                    connect = f", connect {(time.perf_counter() - locked) * 1000:.0f} ms"
                kwargs = {} if folder == "inbox" else {"folder": folder}
                if getattr(reader, "progressive", False):
                    kwargs["progress"] = lambda partial: self._show_partial(aid, partial, folder, epoch)
                listed = time.perf_counter()
                records, truncated = reader.list(self.limit, **kwargs)
                log.info(
                    "list %s (%s %s): %d messages in %.0f ms (lock wait %.0f ms%s)",
                    folder,
                    account.get("provider", "?"),
                    aid[:8],  # an opaque random id, not mail data: tells two accounts' lines apart
                    len(records),
                    (time.perf_counter() - listed) * 1000,
                    (locked - started) * 1000,
                    connect,
                )
                if getattr(reader, "identity", None):
                    try:
                        self.accounts.bind_identity(aid, reader.identity)
                    except ValueError as exc:
                        raise ProviderError(str(exc)) from exc
            incoming = self._rows(aid, records, folder)
            with self.lock:
                if (
                    not self.accounts.get(aid)["enabled"]
                    or folder != self.folder
                    or epoch != self.epochs.get(aid, 0)
                ):
                    if folder != self.folder or not self.accounts.get(aid)["enabled"] or not self.outbox_jobs:
                        log.info(
                            "list %s: discarded (folder or mailbox changed while loading); loading again",
                            folder,
                        )
                        self.refresh_again = True
                    else:  # a write is still queued or running: read the list once the outbox is empty
                        log.info(
                            "list %s: discarded (mailbox changed while loading); loading after the writes",
                            folder,
                        )
                        self.relist_after_outbox = True
                    return
                removed = {k for k, v in self.messages.items() if v["account_id"] == aid} - incoming.keys()
                for key in removed:
                    self.predictions.pop(key, None)
                    self.bodies.pop(key, None)
                self._log_flag_changes(folder, incoming)
                self.messages = {k: v for k, v in self.messages.items() if v["account_id"] != aid}
                self.messages.update(incoming)
                if folder == "inbox":
                    self.inbox_listed[aid] = self.state.clock()
                self.synced.setdefault(aid, threading.Event()).set()
                self.account_status[aid].update(
                    status="classifying",
                    loaded=len(incoming),
                    truncated=truncated,
                    last_sync=int(time.time() * 1000),
                )
                self._touch()
            saved = self.state.read(list(incoming))
            self._read_ahead(aid, account, reader, reader_lock, records, saved, folder, epoch)
            with reader_lock:
                self._save_cache(aid, folder, reader)
            with self.lock:
                self.account_status[aid].update(
                    status="ready" if self.accounts.get(aid)["enabled"] else "paused", error=None
                )
                self._touch()
        except Exception as e:  # noqa: BLE001 - account isolation boundary; never expose raw provider errors
            # Never include remote exception strings: subjects/addresses can appear in provider errors.
            expired = sign_in_expired(e)
            log.warning(
                "sync %s failed (%s) account %s%s",
                folder,
                type(e).__name__,
                aid[:8],
                "; not checked again until Refresh or Reconnect" if expired else "",
            )
            with self.lock:
                if expired:
                    self.signed_out.add(aid)
                self.account_status[aid].update(
                    status="error",
                    error=safe_error(e)
                    if isinstance(e, ProviderError) or expired
                    else "Sync failed. Check your sign-in and network (" + type(e).__name__ + ")",
                )
                self.readers.pop(aid, None)
                self._touch()

    def _rows(self, aid, records, folder) -> dict:
        incoming = {}
        with self.lock:
            listed = dict(self.messages if folder == self.folder else self.folder_rows.get(folder, {}))
        for rec in records:
            key = message_key(aid, rec["provider_id"])
            category = rec.get("category")
            prediction = self.predictions.get(key)
            old = listed.get(key)
            # A category from an older model or policy stays on screen until the model has classified the
            # message again (it is not in `predictions`, so _read_ahead still does), not "pending" meanwhile.
            stale = not category and not prediction and old is not None and old.get("source") == "model"
            unread = "UNREAD" in rec.get("label_ids", [])
            source = (
                "mailbox"
                if category
                else "model"
                if prediction or stale
                else "none"
                if folder not in CLASSIFIED_FOLDERS
                else "pending"
            )
            if not category:
                category = prediction[0] if prediction else old["category"] if stale else "unknown"
            incoming[key] = {
                "id": key,
                "account_id": aid,
                "provider_id": rec["provider_id"],
                "subject": rec.get("headers", {}).get("subject", "")[:2000] or "(No subject)",
                "sender": rec.get("headers", {}).get("from", "")[:1000],
                "date": rec.get("internal_date", 0),
                "category": category,
                "done": False,
                "unread": unread,
                "bulk": not BULK_LABELS.isdisjoint(rec.get("label_ids", [])),
                "starred": "STARRED" in rec.get("label_ids", []),
                "source": source,
                "confidence": prediction[1] if prediction else old.get("confidence") if stale else None,
                "classified_by": old.get("classified_by")
                if stale
                else self.classifier_stamp
                if source == "model"
                else None,
            }
        return incoming

    def _log_flag_changes(self, folder, incoming):
        """Read/star states the mailbox reports differently from what the list showed (caller holds the lock).
        A change while a local write is still queued is logged as "held": the queued value is shown."""
        changes = []
        for key, row in incoming.items():
            before = self.messages.get(key)
            if before is None:
                continue
            for field, on, off in (("unread", "unread", "read"), ("starred", "starred", "unstarred")):
                if before[field] != row[field]:
                    held = field in self.pending_flags.get(key, {})
                    state = on if row[field] else off
                    changes.append(f"{short(key)} {state}{' (held: local write queued)' if held else ''}")
        if changes:
            log.info("list %s: mailbox changed %d flag(s): %s", folder, len(changes), "; ".join(changes[:20]))

    def _show_partial(self, aid, records, folder, epoch):
        """Rows a long list has already read appear before the rest; the final list replaces them."""
        incoming = self._rows(aid, records, folder)
        with self.lock:
            if folder == self.folder and epoch == self.epochs.get(aid, 0) and not self.stop.is_set():
                self.messages.update(incoming)
                self._touch()

    def _read_ahead(self, aid, account, reader, reader_lock, records, saved, folder, epoch):
        """Fetch bodies the model needs plus the newest few, in chunks, and classify each chunk at once."""
        keys = {rec["provider_id"]: message_key(aid, rec["provider_id"]) for rec in records}
        unlabelled = {
            rec["provider_id"]
            for rec in records
            if folder in CLASSIFIED_FOLDERS
            and not rec.get("category")
            and keys[rec["provider_id"]] not in self.predictions
            and not saved.get(keys[rec["provider_id"]], {}).get("category")
        }
        with self.lock:
            cached = set(self.bodies)
        newest = {rec["provider_id"] for rec in records[: getattr(reader, "read_ahead", PREFETCH)]}
        wanted = [
            rec["provider_id"]
            for rec in records
            if rec["provider_id"] in unlabelled
            or (rec["provider_id"] in newest and keys[rec["provider_id"]] not in cached)
        ]
        for start in range(0, len(wanted), BODY_CHUNK):
            if (
                self.stop.is_set()
                or not self.accounts.get(aid)["enabled"]
                or folder != self.folder
                or epoch != self.epochs.get(aid, 0)
            ):
                return
            chunk = wanted[start : start + BODY_CHUNK]
            self._yield_to_previews(aid)
            try:
                with reader_lock:
                    if hasattr(reader, "details"):
                        fulls = reader.details(chunk)
                    else:
                        fulls = {pid: reader.detail(pid) for pid in chunk}
                for pid, full in fulls.items():
                    self._cache_body(keys[pid], full)
                self._classify(
                    [(keys[pid], fulls[pid]) for pid in chunk if pid in unlabelled and pid in fulls]
                )
            except Exception as e:  # noqa: BLE001 - keep other accounts usable after model/provider failures
                with self.lock:
                    self.model_error = (
                        "Some messages could not be classified locally ("
                        + type(e).__name__
                        + "); you can still view and classify them manually"
                    )
                    self._touch()
                return

    def _classify(self, items):
        if not items:
            return
        with self.model_lock:
            if self.model is None:
                entry = catalog.get(self.model_ref)
                if entry is not None and catalog.installed(entry, self.paths.models_dir) is None:
                    with self.lock:  # tell the UI why categories wait: a one-time download
                        self.model_status = {"state": "downloading", "size": catalog.human_size(entry.size)}
                        self._touch()
                try:
                    self.model = load_service_model(
                        self.model_ref,
                        models_dir=self.paths.models_dir,
                        device=self.cfg.device,
                        allow_remote_endpoint=False,
                        keep_loaded_minutes=self.cfg.keep_loaded_minutes,
                    )
                finally:
                    with self.lock:
                        self.model_status = None
                        self._touch()
            fulls = [full for _key, full in items]
            predictions, scores, feats = self.learner.predict(self.model.predict(fulls), fulls)
            # Never infer new-sender/contact knowledge across unrelated accounts.
            cfg = self.cfg.for_model(self.model.manifest, self.learner.policy)
            results = [
                decide(
                    prediction,
                    known_contact=False,
                    new_address=False,
                    primary=False,
                    cfg=cfg,
                    bulk=bulk_mail(full),
                )
                for (_key, full), prediction in zip(items, predictions, strict=True)
            ]
        try:  # numbers only (scores and yes/no facts), for learning from the categories you choose
            for (key, full), pred, result, z, f in zip(
                items, predictions, results, scores, feats, strict=True
            ):
                self.learner.record(key, result.cls, pred, z, f, full.get("internal_date"))
        except Exception as e:  # noqa: BLE001 - never lose a classification over its learning record
            log.warning("learning record not saved (%s)", type(e).__name__)
        with self.lock:
            for (key, _full), result in zip(items, results, strict=True):
                self.predictions[key] = (result.cls, result.pred.prob)
                if key in self.messages:
                    self.messages[key].update(
                        category=result.cls,
                        confidence=result.pred.prob,
                        source="model",
                        classified_by=self.classifier_stamp,
                    )
            self._touch()

    def _yield_to_previews(self, aid):
        # Background reads step aside while someone waits to open a message on this account.
        deadline = time.monotonic() + PREVIEW_WAIT
        while self.previews_waiting.get(aid) and time.monotonic() < deadline and not self.stop.is_set():
            time.sleep(0.02)

    def _cache_body(self, key, full):
        # Parsed outside the lock: a 256 KB newsletter must not hold up the list.
        entry = {
            "body": str(full.get("body_text") or full.get("snippet") or "(No text available)")[:262144],
            "images": body_images(full.get("body_html"), full.get("attachments", [])),
            # In memory only, for the formatted view; detail() and the disk cache never carry it.
            "html": str(full.get("body_html") or "")[:MAX_HTML],
            "external_images": remote_count(full.get("body_html")),
            "url": full.get("url", ""),
            "headers": full.get("headers", {}),
            "recipients": recipient_headers(full.get("headers", {})),
            "attachments": full.get("attachments", []),
            "thread_id": full.get("thread_id", ""),
        }
        with self.lock:
            self.bodies[key] = entry
            self.bodies.move_to_end(key)
            while len(self.bodies) > BODY_CACHE:
                self.bodies.popitem(last=False)
        return entry

    def prefetch(self, keys) -> dict:
        """Fetch the bodies of the messages next to the open one, in one batch per account, so the next
        open is instant. Best effort: a busy account is skipped rather than waited for.

        `ids` names the asked messages whose body is now cached: the page reads only those, so a skipped
        account never turns into one blocking single-message read per neighbour."""
        if not isinstance(keys, list) or any(not isinstance(k, str) for k in keys):
            raise ValueError("Prefetch takes a list of message ids")
        asked = list(dict.fromkeys(keys[:PREFETCH_MAX]))
        wanted: dict[str, list[tuple[str, str]]] = {}
        with self.lock:
            for key in asked:
                item = self.messages.get(key)
                if item is not None and key not in self.bodies:
                    wanted.setdefault(item["account_id"], []).append((key, item["provider_id"]))
        fetched = skipped = 0
        for aid, items in wanted.items():
            reader, reader_lock = self.readers.get(aid), self.reader_locks.get(aid)
            if reader is None or reader_lock is None or self.previews_waiting.get(aid):
                skipped += len(items)
                continue
            if not reader_lock.acquire(timeout=0.5):
                skipped += len(items)
                continue
            try:
                pids = [pid for _key, pid in items]
                if hasattr(reader, "details"):
                    fulls = reader.details(pids)  # one batched request
                else:
                    fulls = {pid: reader.detail(pid) for pid in pids}
            except Exception as e:  # noqa: BLE001 - prefetch never fails the open it serves
                log.info("prefetch skipped (%s)", type(e).__name__)
                skipped += len(items)
                continue
            finally:
                reader_lock.release()
            for key, pid in items:
                if pid in fulls:
                    self._cache_body(key, fulls[pid])
                    fetched += 1
        with self.lock:
            ready = [key for key in asked if key in self.bodies]
        if fetched or skipped:
            log.info(
                "prefetch: %d asked, %d fetched, %d skipped (account busy or offline), %d ready",
                len(asked),
                fetched,
                skipped,
                len(ready),
            )
        return {"fetched": fetched, "ids": ready}

    def detail(self, key: str) -> dict:
        full = self._detail(key)
        full["has_html"] = bool(full.pop("html", ""))
        return full

    def _detail(self, key: str) -> dict:
        """detail() plus the raw HTML, taken in one step. A mail action drops the cached body at any moment
        (the message may have changed), so nothing reads the cache again after this returns."""
        with self.lock:
            item = self.messages.get(key)
            if item is None:
                raise ValueError("Message is no longer in the loaded list. Refresh and try again.")
            item = dict(item)
            cached = self.bodies.get(key)
            reader = self.readers.get(item["account_id"])
            reader_lock = self.reader_locks.get(item["account_id"])
        if cached is None and reader is None:
            # A row restored from the disk cache: wait for this account's first list of the process.
            with self.lock:
                first = self.synced.setdefault(item["account_id"], threading.Event())
            if first.wait(PREVIEW_WAIT):
                return self._detail(key)
        if cached is None:
            if reader is None or reader_lock is None:
                raise ProviderError("This account is offline. Refresh and try again.")
            aid = item["account_id"]
            with self.lock:
                self.previews_waiting[aid] = self.previews_waiting.get(aid, 0) + 1
            try:
                acquired = reader_lock.acquire(timeout=PREVIEW_WAIT)
            finally:
                with self.lock:
                    self.previews_waiting[aid] -= 1
            if not acquired:
                raise ProviderError("This account is still syncing. Try the preview again shortly.")
            try:
                full = reader.detail(item["provider_id"])
            finally:
                reader_lock.release()
            cached = dict(self._cache_body(key, full))
        with self.lock:
            if key not in self.messages:
                self.bodies.pop(key, None)
                raise ValueError("Message is no longer in the loaded list. Refresh and try again.")
            item = dict(self.messages[key])
            for field, (_request_id, value) in self.pending_flags.get(key, {}).items():
                item[field] = value
        item.pop("provider_id", None)
        saved = self.state.read([key]).get(key, {})
        item["done"] = bool(saved.get("done"))
        if saved.get("category"):
            item.update(category=saved["category"], source="manual")
        return {**item, **cached}

    def html_view(self, key: str, remote: bool, image_base: str) -> tuple[str, int]:
        """The sanitized formatted view of one message (see htmlview.py)."""
        full = self._detail(key)
        if not full.get("html"):
            raise ValueError("This message has no formatted version")
        return sanitize(full["html"], full.get("attachments", []), image_base=image_base, remote=remote)

    def mark_read(self, key: str, read: bool = True) -> dict:
        """Mark one loaded message read or unread now, and write it to its mailbox in the background.

        This is what opening a message does, as in Gmail. Accounts without write permission, or paused,
        are left as they are. A failed write puts the row back.
        """
        if type(read) is not bool:
            raise ValueError("read must be a boolean")
        with self.lock:
            item = self.messages.get(key)
            if item is None:
                raise ValueError("Message is no longer in the loaded list")
            aid = item["account_id"]
            override = self.pending_flags.get(key, {}).get("unread")
            unread = override[1] if override is not None else item["unread"]
            target = "read" if read else "unread"
            if unread is not read:
                log.info(
                    "mark-%s %s: already %s%s, nothing to do",
                    target,
                    short(key),
                    target,
                    " (queued)" if override is not None else "",
                )
                return {"ok": True, "changed": False}
            if not self.accounts.get(aid)["enabled"] or not self.account_capabilities(aid)["write"]:
                log.info("mark-%s %s: skipped, account paused or read-only", target, short(key))
                return {"ok": False, "changed": False}
            log.info("mark-%s %s: queued", target, short(key))
            self.mail_action(
                {
                    "request_id": uuid.uuid4().hex,
                    "ids": [key],
                    "action": "read" if read else "unread",
                }
            )
        with self.lock:
            # Every snapshot numbered above this one carries the queued read flag: the page holds its
            # own "read" until it sees one, so an older answer still in flight cannot flip it back.
            return {"ok": True, "changed": True, "seq": self.seq}

    def account_capabilities(self, aid):
        reader = self.readers.get(aid)
        if reader is None or not hasattr(reader, "capabilities"):
            return {
                "send": False,
                "write": False,
                "attachments": False,
                "max_attachment_bytes": 0,
                "reason": "Wait for the account to connect",
            }
        try:
            return reader.capabilities()
        except Exception:  # noqa: BLE001 - never expose credential data
            return {
                "send": False,
                "write": False,
                "attachments": False,
                "max_attachment_bytes": 0,
                "reason": "Reconnect this account",
            }

    def change_folder(self, folder):
        if folder not in FOLDERS:
            raise ValueError("Unknown mail folder")
        with self.lock:
            if folder != self.folder:
                # Show the folder's last list at once and revalidate it, instead of an empty list.
                self.folder_rows[self.folder] = self.messages
                self.folder = folder
                self.messages = self.folder_rows.pop(folder, {})
                for aid in self.readers:
                    self.epochs[aid] = self.epochs.get(aid, 0) + 1
                self._touch()
        self.refresh()
        return {"ok": True}

    def attachment(self, key, attachment_id):
        with self.lock:
            item = dict(self.messages.get(key) or {})
            if not item:
                raise ValueError("Message is no longer in the loaded list")
            aid = item["account_id"]
            lock = self.reader_locks.get(aid)
        if not lock or not lock.acquire(timeout=1):
            raise ProviderError("Account is busy. Try again shortly")
        try:
            reader = self.readers.get(aid)
            if not reader or not self.accounts.get(aid)["enabled"]:
                raise ProviderError("Account is offline or paused")
            return reader.attachment(item["provider_id"], attachment_id)
        finally:
            lock.release()

    def image(self, key, attachment_id):
        detail = self.detail(key)
        image = next((item for item in detail["images"] if item.get("attachment_id") == attachment_id), None)
        if not image:
            raise ValueError("This image is not available in the message")
        _meta, raw = self.attachment(key, attachment_id)
        if not valid_image_bytes(image["type"], raw):
            raise ValueError("Image format is unsupported or exceeds 8 MB. Download the attachment instead")
        return image["type"], raw

    def mail_action(self, data):
        action, ids = data.get("action"), data.get("ids")
        if action not in MAIL_ACTIONS:
            raise ValueError("Unknown mailbox action")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or any(not isinstance(k, str) for k in ids):
            raise ValueError("Select 1–500 loaded messages")
        ids = list(dict.fromkeys(ids))
        request_id = data.get("request_id")
        payload = {"action": action, "ids": ids}
        # Return the durable receipt before rechecking a list which a completed action changed.
        try:
            self.mail_store.receipt(request_id)
        except ValueError:
            pass
        else:
            self.mail_store.reserve(request_id, payload)
            return {"job_id": request_id}
        with self.lock:
            if any(k not in self.messages or k in self.pending_leave for k in ids):
                raise ValueError("The list changed. Select messages again")
            selected = [dict(self.messages[k]) for k in ids]
            for item in selected:
                aid = item["account_id"]
                if not self.accounts.get(aid)["enabled"] or not self.account_capabilities(aid)["write"]:
                    raise ValueError("A selected account is paused or needs mail-management permission")
        if not self.mail_store.reserve(request_id, payload):
            return {"job_id": request_id}
        log.info("mail action %s queued: %d message(s) %s", action, len(ids), shorts(ids))
        self._enqueue(request_id, action, selected)
        return {"job_id": request_id}

    def _enqueue(self, request_id, action, selected):
        """Hide or re-flag the messages now, and queue the provider writes behind earlier actions."""
        keys = [item["id"] for item in selected]
        with self.lock:
            for key in keys:
                if action in LEAVES_FOLDER:
                    self.pending_leave[key] = request_id
                else:
                    field = "unread" if action in ("read", "unread") else "starred"
                    value = action in ("unread", "star")
                    self.pending_flags.setdefault(key, {})[field] = (request_id, value)
            self.outbox_jobs[request_id] = {
                "id": request_id,
                "action": action,
                "total": len(keys),
                "done": 0,
                "failed": 0,
            }
            delay = self.undo_seconds if action in UNDOABLE else 0.0
            now = time.monotonic()
            self.outbox.append((request_id, action, selected, now + delay, now))
            if self.outbox_worker is None or not self.outbox_worker.is_alive():
                self.outbox_worker = threading.Thread(
                    target=self._drain_outbox, name="workbench-outbox", daemon=True
                )
                self.outbox_worker.start()
            self._touch()

    def _drain_outbox(self):
        while not self.stop.is_set():
            with self.lock:
                if not self.outbox:
                    self.outbox_worker = None
                    return
                wait = 0.0 if self.flushing else self.outbox[0][3] - time.monotonic()
                if wait <= 0:
                    request_id, action, selected, _not_before, queued = self.outbox.popleft()
            if wait > 0:  # inside its undo window: Undo (or quitting) wakes this early
                self.outbox_wake.wait(wait)
                self.outbox_wake.clear()
                continue
            try:
                result = self._mutate_messages(selected, action, request_id, queued=queued)
            except Exception as e:  # noqa: BLE001 - a network failure may follow remote acceptance
                log.warning("mail action %s: result unknown (%s)", action, type(e).__name__)
                result = {
                    "status": "unknown",
                    "succeeded": [],
                    "failed": [],
                    "message": "Could not confirm the result. Check the original mailbox before trying again.",
                }
            finally:
                with self.lock:
                    for item in selected:
                        if self.pending_leave.get(item["id"]) == request_id:
                            del self.pending_leave[item["id"]]
                        overlays = self.pending_flags.get(item["id"], {})
                        for field, (pending_id, _value) in list(overlays.items()):
                            if pending_id == request_id:
                                del overlays[field]
                        if not overlays:
                            self.pending_flags.pop(item["id"], None)
                    self.outbox_jobs.pop(request_id, None)
                    self._touch()
            self.mail_store.finish(request_id, result)
            self._count_auto(request_id, result)
            self.sorter.finished(request_id, action, result)
            with self.lock:
                # A read or star that succeeded is already on the row; only leaving the folder, a failure
                # or a thrown-away list needs the mailbox read again, and then once, after the last write.
                self.relist_after_outbox |= action in LEAVES_FOLDER or result["status"] != "complete"
                relist = self.relist_after_outbox and not self.outbox
                if relist:
                    self.relist_after_outbox = False
            if relist:
                self.refresh()

    def mail_undo(self, request_id) -> dict:
        """Take back an Archive/Trash or a send that has not reached the mailbox yet: nothing is sent."""
        with self.lock:
            held = self.held_sends.pop(request_id, None)
        if held is not None:
            # Finish before waking: the woken thread sees its entry gone and returns without sending.
            self.mail_store.finish(
                request_id, {"status": "cancelled", "succeeded": [], "failed": [], "message": "Not sent"}
            )
            held[0].set()
            log.info("send %s undone: nothing sent, draft kept", request_id[:8])
            return {"ok": True}
        with self.lock:
            entry = next((e for e in self.outbox if e[0] == request_id), None)
            if entry is None or entry[1] not in UNDOABLE:
                raise ValueError("Too late to undo: it already reached your mailbox")
            self.outbox.remove(entry)
            keys = [item["id"] for item in entry[2]]
            for key in keys:
                if self.pending_leave.get(key) == request_id:
                    del self.pending_leave[key]
            self.outbox_jobs.pop(request_id, None)
            self._touch()
        self.mail_store.finish(
            request_id, {"status": "cancelled", "succeeded": [], "failed": [], "message": "Undone"}
        )
        self.outbox_wake.set()
        log.info("mail action %s undone: %d message(s) %s, nothing sent", entry[1], len(keys), shorts(keys))
        return {"ok": True}

    def _mail_job(self, request_id, payload, work, *, hold=0.0):
        if not self.mail_slots.acquire(blocking=False):
            raise ValueError("Three mail operations are already running. Wait for one to finish")
        try:
            if not self.mail_store.reserve(request_id, payload):
                self.mail_slots.release()
                return {"job_id": request_id}
        except BaseException:
            self.mail_slots.release()
            raise

        wake = threading.Event()

        def run():
            try:
                if hold:
                    wake.wait(hold)  # Undo or quitting wakes this early
                    with self.lock:
                        if self.held_sends.pop(request_id, None) is None:
                            return  # Undo took it back and already recorded "Not sent"
                result = work()
                self.mail_store.finish(request_id, result)
            except Exception:  # noqa: BLE001 - a network failure may follow remote acceptance
                self.mail_store.finish(
                    request_id,
                    {
                        "status": "unknown",
                        "succeeded": [],
                        "failed": [],
                        "message": "Could not confirm the result. Check Sent or the original mailbox before trying a new request.",
                    },
                )
            finally:
                self.mail_slots.release()
                self.refresh()

        thread = threading.Thread(target=run, name="workbench-mail-operation", daemon=True)
        if hold:
            with self.lock:
                self.held_sends[request_id] = (wake, thread)
        thread.start()
        return {"job_id": request_id}

    def _progress(self, request_id, field):
        with self.lock:
            job = self.outbox_jobs.get(request_id)
            if job is not None:
                job[field] += 1
                self._touch()

    def _mutate_messages(self, selected, action, request_id, *, queued=None):
        result = {"status": "pending", "succeeded": [], "failed": [], "message": "Working…"}
        started = time.perf_counter()
        queued_ms = (time.monotonic() - queued) * 1000 if queued is not None else 0.0
        reasons = {}  # message key -> exception class, for the log only
        lock_wait = provider = slowest = 0.0
        for item in selected:
            aid, key = item["account_id"], item["id"]
            try:
                waited = time.perf_counter()
                with self.reader_locks[aid]:
                    called = time.perf_counter()
                    lock_wait += called - waited
                    reader = self.readers.get(aid)
                    if not reader or not self.accounts.get(aid)["enabled"]:
                        raise ProviderError("Account is offline or paused")
                    try:
                        reader.mutate(item["provider_id"], action)
                    finally:
                        spent = time.perf_counter() - called
                        provider, slowest = provider + spent, max(slowest, spent)
                    with self.lock:
                        self.epochs[aid] = self.epochs.get(aid, 0) + 1
                        if action in LEAVES_FOLDER:
                            self.bodies.pop(key, None)
                            for table in (self.messages, *self.folder_rows.values()):
                                table.pop(key, None)
                        elif key in self.messages:  # a read or star leaves the body as it was: keep it
                            field = "unread" if action in ("read", "unread") else "starred"
                            self.messages[key][field] = action in ("unread", "star")
                        self._touch()
                result["succeeded"].append(key)
                self._progress(request_id, "done")
            except Exception as exc:  # noqa: BLE001 - preserve successes across independent accounts
                reasons[key] = type(exc).__name__
                self._progress(request_id, "failed")
                result["failed"].append(
                    {
                        "id": key,
                        "error": safe_error(exc)
                        if isinstance(exc, ProviderError)
                        else "Result not confirmed. Refresh the original mailbox before retrying.",
                    }
                )
            self.mail_store.finish(request_id, result)
        result["status"] = (
            "partial"
            if result["failed"] and result["succeeded"]
            else "failed"
            if result["failed"]
            else "complete"
        )
        result["message"] = (
            f"{len(result['succeeded'])} updated in the original mailboxes; {len(result['failed'])} failed or unconfirmed."
        )
        log.info(
            "mail action %s: %d messages, %d ok [%s], %d failed [%s] in %.0f ms "
            "(queued %.0f ms, waiting for the account %.0f ms, provider calls %.0f ms, slowest call %.0f ms)",
            action,
            len(selected),
            len(result["succeeded"]),
            shorts(result["succeeded"]),
            len(result["failed"]),
            ",".join(f"{short(f['id'])}:{reasons.get(f['id'], '?')}" for f in result["failed"][:20]),
            (time.perf_counter() - started) * 1000,
            queued_ms,
            lock_wait * 1000,
            provider * 1000,
            slowest * 1000,
        )
        return result

    def send_mail(self, data):
        clean = compose_data(data)
        aid, request_id = clean["account_id"], data.get("request_id")
        self.accounts.get(aid)
        payload = {"send": clean, "draft_id": data.get("draft_id")}
        try:
            self.mail_store.receipt(request_id)
        except ValueError:
            pass
        else:
            self.mail_store.reserve(request_id, payload)
            return {"job_id": request_id}
        with self.lock:
            caps = self.account_capabilities(aid)
            if not self.accounts.get(aid)["enabled"] or not caps["send"]:
                raise ValueError(caps["reason"] or "Account is paused")
            compose_data(clean, max_bytes=caps["max_attachment_bytes"])
            if clean["reply_to_id"]:
                item = self.messages.get(clean["reply_to_id"])
                if not item or item["account_id"] != aid:
                    raise ValueError("Reply must use the account that received this message")
                reply = dict(item)
            else:
                reply = None
        draft_id = data.get("draft_id")
        if draft_id:
            draft = self.mail_store.draft(draft_id)
            if draft["account_id"] != aid:
                raise ValueError("Draft belongs to another account")

        def work():
            with self.reader_locks[aid]:
                reader = self.readers.get(aid)
                if not reader or not self.accounts.get(aid)["enabled"]:
                    return {
                        "status": "failed",
                        "succeeded": [],
                        "failed": [],
                        "message": "Account is offline or paused. Draft retained.",
                    }
                original = reader.detail(reply["provider_id"]) if reply else None
                if original is not None:
                    original["provider_id"] = reply["provider_id"]
                result = reader.send(clean, original)
            # Draft removal failure must never turn a successful send into an invitation to retry.
            status = result.get("status", "complete")
            if draft_id and status == "complete":
                try:
                    self.mail_store.delete_matching_draft(draft_id, clean)
                except Exception:  # noqa: BLE001 - accepted delivery must not invite a resend
                    result["message"] = (
                        result.get("message", "Accepted for delivery") + " Local draft was retained."
                    )
            return {
                "status": status,
                "succeeded": result.get("accepted", [request_id]),
                "failed": [
                    {
                        "id": address,
                        "error": "SMTP rejected this recipient. Other recipients may have received the message; resend only to rejected recipients.",
                    }
                    for address in result.get("refused", [])
                ],
                "message": result.get("message", "Accepted for delivery"),
            }

        log.info("send %s held %.0f s for Undo", str(request_id)[:8], self.undo_seconds)
        return self._mail_job(request_id, payload, work, hold=self.undo_seconds)

    def _sender_key(self, header: str) -> str | None:
        """The sender key of a From header (caller holds the lock); cached, since snapshots are frequent."""
        if header not in self.sender_keys:
            address = parseaddr(header)[1]
            self.sender_keys[header] = self.state.sender_key(address) if "@" in address else None
            if len(self.sender_keys) > 20000:
                self.sender_keys.clear()
        return self.sender_keys[header]

    # ─── Tidy up: suggestions to approve, and reply drafts (desktop/tidy.py, desktop/drafting.py) ───

    def _tidy_key(self, row) -> str | None:
        address = parseaddr(row.get("sender", ""))[1]
        return self.state.sender_key(address + "\0" + row["category"]) if "@" in address else None

    def tidy(self) -> dict:
        snap = self.snapshot()
        inbox = snap["folder"] == "inbox"
        choices = self.tidy_choices
        result = tidy.plan(
            snap["messages"] if inbox else [],
            (lambda row: choices.get(self._tidy_key(row))) if choices else (lambda _row: None),
            lambda row: bool(self.auto_rules) and self._tidy_key(row) in self.auto_rules,
            own=frozenset(a["address"].lower() for a in snap["accounts"] if a["address"]),
        )
        result["auto"] = self.auto_rule_list()
        return result | {"folder": snap["folder"], "claude": claude.find_claude() is not None}

    def auto_rule_list(self) -> list[dict]:
        return [
            {"key": key, "name": r["name"], "category": r["category"], "count": r["count"]}
            for key, r in sorted(self.auto_rules.items(), key=lambda item: item[1]["name"].casefold())
        ]

    def tidy_remember(self, items) -> dict:
        """Keep what was chosen for each group, so the next Tidy up suggests it. Changes no mail."""
        if not isinstance(items, list) or not 1 <= len(items) <= 1000:
            raise ValueError("Choose what to do with 1–1000 senders")
        rows, chosen = {m["id"]: m for m in self.snapshot()["messages"]}, {}
        for item in items:
            choice = item.get("choice") if isinstance(item, dict) else None
            if choice not in tidy.CHOICES:
                raise ValueError("Choose Trash, Archive or Keep")
            row = rows.get(item.get("id")) if isinstance(item.get("id"), str) else None
            if row is None or row["category"] not in tidy.DEFAULTS:
                continue  # it left the Inbox or changed category meanwhile: nothing to remember
            key = self._tidy_key(row)
            if key:
                chosen[key] = choice
        self.state.set_tidy_choices(chosen)
        with self.lock:
            self.tidy_choices = self.tidy_choices | chosen
        log.info("tidy up: remembered %d sender choice(s) (local, mailbox unchanged)", len(chosen))
        return {"ok": True, "remembered": len(chosen)}

    def set_auto_archive(self, data) -> dict:
        """Archive new mail like one loaded message as it arrives, or stop (by message or by rule key)."""
        on, rule = data.get("on"), data.get("key")
        if not isinstance(on, bool):
            raise ValueError("Choose whether to archive automatically")  # noqa: TRY004 - the page gets a 400
        name = category = ""
        if rule is None or on:
            row = next((m for m in self.snapshot()["messages"] if m["id"] == data.get("id")), None)
            if row is None:
                raise ValueError("The list changed. Try again")
            if row["category"] not in tidy.DEFAULTS:
                raise ValueError("Mail that may need you is never archived automatically")
            rule, category = self._tidy_key(row), row["category"]
            if rule is None:
                raise ValueError("This mail has no sender address to remember")
            shown, address = parseaddr(row["sender"])
            name = f"{shown} ({address})" if shown else address
        elif rule not in self.auto_rules:
            raise ValueError("This is already off")
        self.state.set_auto_archive(rule, name, category, on=on)
        if on:
            self.state.set_tidy_choices({rule: "archive"})
        with self.lock:
            self.auto_rules = self.state.auto_archive()
            self.tidy_choices = self.state.tidy_choices()
            self._touch()
        log.info(
            "automatic archive turned %s for one sender (%d in all)",
            "on" if on else "off",
            len(self.auto_rules),
        )
        return {"ok": True}

    def _auto_archive(self) -> None:
        """Archive what arrived since a rule was turned on, through the outbox like any other Archive.
        Never starred mail. A rule matches one category, and mail still being sorted has none yet."""
        rules = self.auto_rules
        if not rules or self.stop.is_set():
            return
        snap = self.snapshot()
        if snap["folder"] != "inbox":
            return
        ready = {
            a["id"] for a in snap["accounts"]
            if a["enabled"] and a["status"] == "ready" and a["capabilities"].get("write")
        }  # fmt: skip
        stays, due = self.sorter.log.stays(), {}
        for row in snap["messages"]:
            if (
                row["account_id"] not in ready
                or row["starred"]
                or self.sorter.stays_key(row["sender"]) in stays
            ):
                continue
            rule = rules.get(self._tidy_key(row))
            if rule and row["date"] >= rule["since"]:
                # Not the message key: an IMAP or Microsoft message gets a new one each time it moves.
                parts = (row["account_id"], str(row["date"]), row["sender"], row["subject"])
                due[self.state.sender_key("\0".join(parts))] = (row["id"], rule["sender"])
        claimed = self.state.claim_auto(list(due)) if due else set()
        moves = [due[mark] for mark in due if mark in claimed]
        for start in range(0, len(moves), 500):
            chunk, request_id = dict(moves[start : start + 500]), str(uuid.uuid4())
            with self.lock:
                self.auto_jobs[request_id] = chunk
            log.info("automatic archive: %d message(s)", len(chunk))
            self.mail_action({"action": "archive", "ids": list(chunk), "request_id": request_id})

    def _count_auto(self, request_id, result) -> None:
        with self.lock:
            job = self.auto_jobs.pop(request_id, None)
        if job:
            self.state.count_auto([job[key] for key in result["succeeded"] if key in job])
            with self.lock:
                self.auto_rules = self.state.auto_archive()
                self._touch()

    def draft_reply(self, key, *, again=False) -> dict:
        """A reply draft for one loaded message. Saved nowhere and sent to nobody but Claude."""
        if not isinstance(key, str):
            raise ValueError("Choose a message")  # noqa: TRY004 - the page gets a 400
        if not self.sorter.on:
            raise ValueError("Let Claude sort your Inbox first")
        with self.lock:
            if not again and key in self.reply_drafts:
                return self.reply_drafts[key]
        message = self.detail(key)
        started = time.perf_counter()
        with self.draft_slots:
            if self.stop.is_set() or not self.sorter.on:  # turned off while this one waited
                raise ValueError("Claude is not sorting your Inbox any more")
            try:
                result = drafting.write(message | {"body_text": message["body"]})
            except claude.ClaudeError:
                log.warning("reply draft %s failed after %.0f s", short(key), time.perf_counter() - started)
                raise
        with self.lock:
            if self.sorter.on:
                self.reply_drafts[key] = result
                while len(self.reply_drafts) > 100:
                    self.reply_drafts.popitem(last=False)
        log.info(
            "reply draft %s: %s in %.1f s",
            short(key),
            "drafted" if result["needs_reply"] else "no reply needed",
            time.perf_counter() - started,
        )
        return result

    def set_bundled(self, category, bundled) -> dict:
        """Collapse a category into one Inbox row, or list its messages one by one again (this device only)."""
        if not isinstance(bundled, bool):
            raise ValueError("Choose whether to bundle this category")  # noqa: TRY004 - the page gets it as a 400
        with self.lock:
            self.prefs = self.prefs | self.state.set_bundled(category, bundled)
            log.info("bundle %s: %s (local preference)", category, "on" if bundled else "off")
            self._touch()
            return {"ok": True, "prefs": self.prefs}

    def set_panes(self, widths) -> dict:
        """Remember pane widths on this device; the page asks for them again after every launch."""
        with self.lock:
            self.prefs = self.prefs | self.state.set_panes(widths)
            return {"ok": True, "panes": self.prefs["panes"]}

    def action(self, data: dict):
        ids = data.get("ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or any(not isinstance(k, str) for k in ids):
            raise ValueError("Select 1–500 messages")
        with self.lock:
            if any(k not in self.messages for k in ids):
                raise ValueError("The list changed. Select the messages again.")
            rule = data.get("sender_rule")  # "set": every message from these senders; "clear": stop that
            if rule not in (None, "set", "clear") or (rule and data.get("action") != "category"):
                raise ValueError("Unknown sender rule")
            senders = [
                key
                for key in dict.fromkeys(self._sender_key(self.messages[k].get("sender", "")) for k in ids)
                if key
            ]
            if rule and not senders:
                raise ValueError("These messages have no sender address to remember")
            if rule == "set" and data.get("category") not in RULE_CATEGORIES:
                # Checked before anything is saved: a refused rule must not leave the category half-changed.
                raise ValueError("Choose a category for this sender")
            before = self.state.edit(ids, data.get("action"), data.get("category"))
            # Local only: Done / Reopen / category never touch the mailbox, so this line is their whole record.
            log.info(
                "workflow %s%s: %d message(s) %s (local, mailbox unchanged)",
                data.get("action"),
                f" {data.get('category')}" if data.get("action") == "category" else "",
                len(ids),
                shorts(ids),
            )
            previous = []
            if rule:
                previous = self.state.set_sender_rules(
                    senders, data.get("category") if rule == "set" else None
                )
                self.sender_rules = self.state.sender_rules()
                log.info(
                    "sender rule %s%s: %d sender(s) (local, mailbox unchanged)",
                    rule,
                    f" {data.get('category')}" if rule == "set" else "",
                    len(senders),
                )
            token = secrets.token_urlsafe(24)
            self.undos[token] = {"messages": before, "senders": previous}
            while len(self.undos) > 50:
                self.undos.popitem(last=False)
            self._touch()
            return {"ok": True, "undo": token, "senders": len(senders) if rule else 0}

    def undo(self, token: str):
        with self.lock:
            entry = self.undos.get(token)
            if entry is None:
                raise ValueError("Undo expired. Review the messages again.")
            before = entry["messages"]
            self.state.undo(before)
            if entry["senders"]:
                self.state.restore_sender_rules(entry["senders"])
                self.sender_rules = self.state.sender_rules()
            self.undos.pop(token)
            log.info(
                "workflow undo: %d message(s) %s restored%s",
                len(before),
                shorts(r["id"] for r in before),
                f", {len(entry['senders'])} sender rule(s)" if entry["senders"] else "",
            )
            self._touch()
        return {"ok": True}

    def enable(self, account_id: str, enabled: bool):
        self.accounts.enable(account_id, enabled)
        with self.lock:
            self.signed_out.discard(account_id)
            self.account_status.setdefault(account_id, {}).update(status="waiting" if enabled else "paused")
            self._touch()
        if enabled:
            self.refresh()
        return {"ok": True}

    def connect(self, data: dict):
        provider = data.get("provider")
        if provider not in ("gmail", "gmail-existing", "imap", "microsoft"):
            raise ValueError("Choose an email provider")
        # The name is optional: generated names are shown as the mailbox address once it connects.
        default = data.get("username") if provider == "imap" else ACCOUNT_DEFAULT_NAMES[provider]
        name = Accounts.name(str(data.get("name") or "").strip() or default)
        reconnect_id = data.get("reconnect_id")
        if reconnect_id:
            existing = self.accounts.get(reconnect_id)
            if existing["provider"] != provider:
                raise ValueError("Choose the original provider when reconnecting")
        elif len(self.accounts.all()) >= 32:
            raise ValueError("You can connect up to 32 accounts")
        job = uuid.uuid4().hex
        with self.lock:
            pending = next((key for key, j in self.jobs.items() if j["status"] == "pending"), None)
            if pending:
                log.info("account connection %s: another attempt is already active", pending[:8])
                raise ValueError("Finish connecting the current account first")
            details = {"id": job, "status": "pending", "message": "Connecting account"}
            if provider == "gmail":
                details.update(message="Finish Google sign-in in your browser", cancellable=True)
            self.jobs = {job: details}
            log.info("account connection %s: started provider=%s", job[:8], provider)
            self._touch()
        threading.Thread(target=self._connect, args=(job, name, provider, dict(data)), daemon=True).start()
        return {"ok": True, "job": job}

    def cancel_connection(self, job: str):
        with self.lock:
            if not isinstance(job, str) or not self.jobs.get(job, {}).get("cancellable"):
                raise ValueError("This sign-in is no longer waiting in your browser")
            self.jobs[job] = {"id": job, "status": "cancelled", "message": "Google sign-in cancelled"}
            log.info("account connection %s: cancelled", job[:8])
            self._touch()
        return {"ok": True}

    def _enroll_verified(self, name, provider, settings, aid, existing):
        candidate = {"id": aid, "provider": provider, "settings": settings}
        reader = self.reader_factory(candidate)
        reader.list(1)
        identity = getattr(reader, "identity", None)
        if not identity:
            raise ProviderError("Could not verify the mailbox identity. Reconnect the account.")
        if existing and existing.get("identity") and existing["identity"] != identity:
            raise ProviderError("This is not the original mailbox. Use Add account for another mailbox.")
        for account in self.accounts.all():
            if (
                account["id"] != aid
                and account["provider"] == provider
                and account.get("identity") == identity
            ):
                raise ProviderError("This mailbox is already connected. Use Reconnect beside that account.")
        if existing:
            self.accounts.replace_settings(aid, name, settings)
        else:
            self.accounts.add(name, provider, settings, account_id=aid)
        self.accounts.bind_identity(aid, identity)

    def _connect(self, job: str, name: str, provider: str, data: dict):
        aid = None
        phase = "setup"
        try:
            existing = self.accounts.get(data["reconnect_id"]) if data.get("reconnect_id") else None
            aid = existing["id"] if existing else uuid.uuid4().hex
            if provider == "gmail-existing":
                self.accounts.enroll_home(name, str(data.get("home", "")))
            elif provider == "imap":
                settings = imap_settings(data)
                if existing and any(
                    settings[k] != existing["settings"][k] for k in ("host", "port", "username")
                ):
                    raise ValueError(
                        "Reconnect requires the original IMAP server and username. Use Add account for another mailbox."
                    )
                password = data.pop("password", None)
                if not isinstance(password, str) or not password or len(password) > 2048:
                    raise ValueError("Enter an app-specific password")
                account = {"id": aid, "settings": settings, "provider": "imap"}
                test = ImapReader(account, password=password)
                phase = "verify-mailbox"
                try:
                    test.list(1)
                finally:
                    test.password = None
                password_store(aid, password)
                password = None
                if existing:
                    self.accounts.replace_settings(aid, name, settings)
                else:
                    self.accounts.add(name, "imap", settings, account_id=aid)
            elif provider == "gmail":
                from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError

                client = google_client_config(self.paths)
                if client is None:
                    raise ValueError(
                        "Google sign-in is not set up in this copy. Import a Google OAuth client file,"
                        " or add Gmail as Other email with an app password"
                    )
                flow = InstalledAppFlow.from_client_config(
                    client[0], ["https://www.googleapis.com/auth/gmail.modify"]
                )
                phase = "browser-sign-in"
                log.info("account connection %s: waiting for Google browser sign-in", job[:8])
                try:
                    credentials = flow.run_local_server(
                        port=0,
                        open_browser=True,
                        timeout_seconds=180,
                        authorization_prompt_message="",
                        success_message="Return to Email Town to check the status of your sign-in.",
                    )
                except WSGITimeoutError as error:
                    phase = "browser-timeout"
                    raise ValueError(
                        "Google sign-in timed out. Choose Add account or Reconnect to try again."
                    ) from error
                with self.lock:
                    # Cancellation wins until verification starts. A late callback must never save credentials.
                    details = self.jobs.get(job)
                    if details is None or details["status"] != "pending":
                        return
                    self.jobs[job] = {"id": job, "status": "pending", "message": "Verifying Google mailbox"}
                    phase = "verify-mailbox"
                    log.info("account connection %s: verifying Google mailbox", job[:8])
                    self._touch()
                paths = Paths.default(self.root / "accounts" / uuid.uuid4().hex).ensure()
                save_credentials(credentials, paths.token)
                self._enroll_verified(
                    name,
                    "gmail",
                    {"config_dir": str(paths.config_dir), "data_dir": str(paths.data_dir)},
                    aid,
                    existing,
                )
            elif provider == "microsoft":
                client_id = str(
                    data.get("client_id")
                    or (existing or {}).get("settings", {}).get("client_id", "")
                    or MICROSOFT_CLIENT_ID
                ).strip()
                flow = microsoft_device(client_id)
                verification_url = flow.get("verification_uri", "")
                # Never turn an arbitrary provider response into an authentication link.
                if verification_url not in (
                    "https://microsoft.com/devicelogin",
                    "https://www.microsoft.com/devicelogin",
                ):
                    raise ProviderError("Microsoft returned an unexpected sign-in URL. Try again.")
                with self.lock:
                    phase = "device-sign-in"
                    log.info("account connection %s: waiting for Microsoft device sign-in", job[:8])
                    self.jobs[job].update(
                        message="Enter the code on the Microsoft page and grant permission to read, send and manage mail",
                        user_code=flow["user_code"],
                        verification_url=verification_url,
                    )
                deadline, interval = (
                    time.monotonic() + min(int(flow["expires_in"]), 900),
                    max(5, int(flow.get("interval", 5))),
                )
                result = {}
                while time.monotonic() < deadline and not self.stop.wait(interval):
                    result = request_json(
                        MICROSOFT_TOKEN,
                        data={
                            "client_id": client_id,
                            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                            "device_code": flow["device_code"],
                        },
                    )
                    if result.get("error") == "slow_down":
                        interval += 5
                    elif result.get("error") != "authorization_pending":
                        break
                token_path = self.root / "accounts" / uuid.uuid4().hex / "microsoft-token.json"
                save_microsoft_token(token_path, result)
                phase = "verify-mailbox"
                self._enroll_verified(
                    name, "microsoft", {"client_id": client_id, "token_path": str(token_path)}, aid, existing
                )
            with self.lock:
                self.readers.pop(aid, None)
                self.signed_out.discard(aid)
                self.jobs[job] = {
                    "id": job,
                    "status": "complete",
                    "message": "Account connected. Loading mail",
                }
                log.info("account connection %s: connected provider=%s", job[:8], provider)
                self._touch()
            self.refresh()
        except Exception as e:  # noqa: BLE001 - async connection jobs report safe errors in the UI
            with self.lock:
                details = self.jobs.get(job)
                if details is None or details["status"] != "pending":
                    return
                log.warning(
                    "account connection %s: failed provider=%s phase=%s (%s)",
                    job[:8],
                    provider,
                    phase,
                    type(e).__name__,
                )
                if aid is not None:
                    self.readers.pop(aid, None)
                self.jobs[job] = {
                    "id": job,
                    "status": "error",
                    "retry_google": provider == "gmail",
                    "reconnect_id": data.get("reconnect_id"),
                    "message": safe_error(e)
                    if isinstance(e, (ProviderError, ValueError))
                    else "Connection did not complete. Try again (" + type(e).__name__ + ")",
                }
                self._touch()
