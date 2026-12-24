"""Claude sorts the Inbox: asks (desktop/sorting.py), records (desktop/sortlog.py), archives what may leave.

Off until the user picks it. While on, each refresh of the open Inbox sorts the mail that is new to it, off
the refresh thread. Archiving goes through the same outbox as any other Archive. It happens by itself only in
mailboxes where a message can be put back later by its id; elsewhere, and for Trash, the page asks first.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from email.utils import parseaddr

from . import claude, sorting
from .providers import UNCONFIRMED
from .sortlog import SortLog

log = logging.getLogger("email_town_labeler.desktop")
PER_RUN = 1000  # the most the Inbox window can hold
PER_ACTION = 500  # messages one mail action may take
RETRY_AFTER = 600  # seconds before asking again by itself after Claude failed
READ_TRIES, READ_PAUSE = 3, 60  # a text that could not be read: tries, and seconds between them
SETTLED = 120  # seconds after which an archived message seen in the Inbox was put there by the user


class Sorter:
    def __init__(self, bench):
        self.bench = bench
        self.log = SortLog(bench.root / "sorted.sqlite", clock=lambda: bench.state.clock())
        self.log.tidy({a["id"] for a in bench.accounts.all()})
        self.running = threading.Lock()
        self.status = {"state": "idle", "done": 0, "total": 0, "message": ""}
        self.revision, self.failed_at = 0, None
        self.jobs: dict[str, list[str]] = {}  # request id -> message keys archived by themselves
        self.returning: dict[str, list[str]] = {}  # request id -> message keys on their way back
        self.unread: dict[str, tuple[int, float]] = {}  # message key -> failed reads, and when to try again
        self.not_returned = 0  # messages the last Put back could not move

    @property
    def on(self) -> bool:
        return self.bench.prefs["sorting"] == "claude"

    def _changed(self, **status) -> None:
        with self.bench.lock:
            self.status = self.status | status
            self.revision += 1
            self.bench._touch()

    def brief(self) -> dict:
        """Part of every snapshot, so the page hears about each change."""
        return self.status | {"revision": self.revision}

    def turn(self, mode) -> dict:
        if mode not in ("local", "claude"):
            raise ValueError("Choose who sorts your Inbox")
        if mode == "claude" and claude.find_claude() is None:
            raise ValueError("Claude Code was not found on this computer")
        with self.bench.lock:
            self.bench.prefs = self.bench.prefs | self.bench.state.set_sorting(mode)
            if mode == "local":
                self.bench.reply_drafts.clear()
        if mode == "local":
            self._cancel()
        self.failed_at = None
        self._changed(state="idle", message="")
        log.info("Inbox sorted by: %s", mode)
        if mode == "claude":
            self.start()
        return {"ok": True, "sorting": mode}

    def _own(self) -> frozenset[str]:
        addresses = {str(getattr(r, "address", "")).lower() for r in list(self.bench.readers.values())}
        return sorting.own_domains(addresses)

    def stays_key(self, sender: str) -> str:
        name, address = parseaddr(sender)
        return self.bench.state.sender_key(address + "\0" + name.casefold())

    # ─── Sorting ───

    def start(self, *, again: bool = False) -> None:
        """Sort what is new, unless a run is going or Claude failed a moment ago."""
        self.log.tidy({a["id"] for a in self.bench.accounts.all()})
        if again:
            self.failed_at = None
        waiting = self.failed_at is not None and time.monotonic() - self.failed_at < RETRY_AFTER
        if self.on and not waiting and not self.bench.stop.is_set():
            threading.Thread(target=self._run, name="workbench-sort", daemon=True).start()

    def _run(self) -> None:
        if not self.running.acquire(blocking=False):
            return
        try:
            self.sort()
        except claude.ClaudeError as e:
            self.failed_at = time.monotonic()
            log.warning("sorting by Claude stopped: Claude did not answer")
            self._changed(state="error", message=str(e))
        except Exception as e:  # noqa: BLE001 - the mail simply stays in the Inbox
            self.failed_at = time.monotonic()
            log.warning("sorting by Claude stopped (%s)", type(e).__name__)
            self._changed(state="error", message="Sorting stopped. Your mail was left where it is")
        finally:
            self.running.release()

    def sort(self) -> None:
        snap, known = self.bench.snapshot(), self.log.rows()
        if snap["folder"] != "inbox":
            return
        if self._settle(snap, known):
            known = self.log.rows()
        now = self.bench.state.clock()
        new = [
            m for m in snap["messages"] if m["id"] not in known and self.unread.get(m["id"], (0, 0))[1] <= now
        ][:PER_RUN]
        if not new:
            return
        started = time.monotonic()
        self._changed(state="sorting", done=0, total=len(new), message="")
        problems: list[Exception] = []
        parts = [new[i : i + sorting.BATCH] for i in range(0, len(new), sorting.BATCH)]
        with ThreadPoolExecutor(sorting.AT_ONCE, thread_name_prefix="workbench-sort") as pool:

            def part(rows):
                if problems or not self._going():
                    return  # stop asking at the first failure: the next part would fail as well
                try:
                    self._part(rows)
                except Exception as e:  # noqa: BLE001 - reported once, below
                    problems.append(e)

            list(pool.map(part, parts))
        if problems:
            raise problems[0]
        self._changed(state="idle")
        log.info("sorted by Claude: %d message(s) in %.0f s", len(new), time.monotonic() - started)

    def _going(self) -> bool:
        return self.on and not self.bench.stop.is_set()

    def _part(self, rows: list[dict]) -> None:
        own = self._own()
        first = self._ask(rows, None)
        unread = [
            i
            for i, row in enumerate(rows)
            if sorting.must_read(first.get(i), row["sender"], own, self._bulk(row))
        ]
        final = {
            i: sorting.settle(first[i], row["sender"], own, read=False, bulk=self._bulk(row))
            for i, row in enumerate(rows)
            if i not in unread
        }
        self._record(rows, final)
        for start in range(0, len(unread), sorting.TEXT_BATCH):
            chunk = unread[start : start + sorting.TEXT_BATCH]
            if not self._going():
                return
            texts = self._texts([rows[i]["id"] for i in chunk])
            readable = [i for i in chunk if texts.get(rows[i]["id"])]
            answers = self._ask([rows[i] for i in readable], texts) if readable else {}
            final = {
                n: sorting.settle(None, rows[n]["sender"], own, read=False)
                for n in chunk
                if rows[n]["id"] in texts or self._give_up(rows[n]["id"])
            }
            for n, i in enumerate(readable):
                final[i] = sorting.settle(
                    answers.get(n), rows[i]["sender"], own, read=True, bulk=self._bulk(rows[i])
                )
            self._record(rows, final)

    @staticmethod
    def _bulk(row: dict) -> bool:
        return bool(row.get("bulk"))

    def _give_up(self, key: str) -> bool:
        """A mailbox that was busy or offline for a moment: leave the message unsorted, to be tried again."""
        tries = self.unread.get(key, (0, 0))[0] + 1
        self.unread[key] = (tries, self.bench.state.clock() + READ_PAUSE)
        return tries >= READ_TRIES

    def _ask(self, rows: list[dict], texts: dict[str, str] | None) -> dict[int, dict]:
        items = []
        for n, row in enumerate(rows):
            item = {
                "n": n,
                "date": time.strftime("%Y-%m-%d", time.localtime(row["date"] / 1000)),
                "from": row["sender"][:200],
                "subject": row["subject"][:300],
            }
            items.append(item | {"text": texts[row["id"]]} if texts is not None else item)
        if not self._going():
            return {}
        system = sorting.prompt(time.strftime("%Y-%m-%d"), with_text=texts is not None)
        answer = claude.ask(system, items, timeout=sorting.TIMEOUT)
        try:
            return sorting.parse(answer, len(items), with_text=texts is not None)
        except ValueError:
            raise claude.ClaudeError("Claude's answer could not be read. Try again") from None

    def _texts(self, keys: list[str]) -> dict[str, str]:
        self.bench.prefetch(keys)
        texts = {}
        for key in keys:
            try:
                texts[key] = self.bench._detail(key)["body"][: sorting.TEXT]
            except Exception as e:  # noqa: BLE001 - it left the Inbox or could not be read: it stays where it is
                log.info("text not read for sorting (%s)", type(e).__name__)
        return texts

    def _record(self, rows: list[dict], final: dict[int, dict]) -> None:
        if not final or not self._going():
            return
        with self.bench.lock:
            places = {
                rows[i]["id"]: self.bench.messages[rows[i]["id"]]["provider_id"]
                for i in final
                if rows[i]["id"] in self.bench.messages
            }
        self.log.add(
            [
                {k: rows[i][k] for k in ("id", "account_id", "sender", "subject", "date")}
                | {"provider_id": places[rows[i]["id"]]}
                | verdict
                for i, verdict in final.items()
                if rows[i]["id"] in places
            ]
        )
        self._changed(done=self.status["done"] + len(final))
        self._archive([rows[i]["id"] for i, verdict in final.items() if verdict["to"] in sorting.LEAVES])

    # ─── Moving ───

    def _free_to_leave(self, message: dict, stays: dict) -> bool:
        """Never starred mail, mail you called Action needed yourself, or a sender you asked to stay."""
        yours = message["source"] in ("manual", "sender") and message["category"] == "action_needed"
        return not message["starred"] and not yours and self.stays_key(message["sender"]) not in stays

    def _archive(self, ids: list[str]) -> None:
        """Asked once per message, right after it was first recorded: a failed or uncertain move is not repeated."""
        snap, stays = self.bench.snapshot(), self.log.stays()
        if snap["folder"] != "inbox" or not self._going():
            return
        ready = {
            a["id"]
            for a in snap["accounts"]
            if a["enabled"]
            and a["capabilities"].get("write")
            and getattr(self.bench.readers.get(a["id"]), "restores_by_id", False)
        }
        due = [
            m["id"]
            for m in snap["messages"]
            if m["id"] in set(ids) and m["account_id"] in ready and self._free_to_leave(m, stays)
        ]
        if not due:
            return
        request_id = str(uuid.uuid4())
        with self.bench.lock:  # together, so turning Claude off either stops this here or finds it in `jobs`
            if not self.on:
                return
            self.log.tried(due)
            self.jobs[request_id] = due
            log.info("sorted by Claude: archiving %d message(s)", len(due))
            try:
                self.bench.mail_action({"action": "archive", "ids": due, "request_id": request_id})
            except Exception:
                self.jobs.pop(request_id)
                self.log.stayed(due)
                raise

    def _cancel(self) -> None:
        """Turned off: what has not reached the mailbox yet stays in the Inbox."""
        with self.bench.lock:
            waiting = list(self.jobs)
        for request_id in waiting:
            try:
                self.bench.mail_undo(request_id)
            except ValueError:
                continue  # already on its way: `finished` records it
            with self.bench.lock:
                stayed = self.jobs.pop(request_id, [])
            self.log.stayed(stayed)

    def finished(self, request_id: str, action: str, result: dict) -> None:
        """An outbox job ended: what really moved counts as archived, whoever asked for it."""
        with self.bench.lock:
            by_itself = self.jobs.pop(request_id, None) is not None
            returning = self.returning.pop(request_id, [])
        if action == "restore":
            self.log.keep(result["succeeded"])  # kept only once it really is back
            left = len(set(returning) - set(result["succeeded"]))
            with self.bench.lock:
                self.not_returned += left  # one Put back can take several jobs
            self._changed()
        self.log.stayed([f["id"] for f in result["failed"] if f["error"] != UNCONFIRMED] if by_itself else [])
        if action in ("archive", "trash") and result["succeeded"]:
            self.log.moved(result["succeeded"])
            if not by_itself:  # you moved it: nothing to look over
                self.log.seen(result["succeeded"])
            self._changed()

    def _settle(self, snap: dict, known: dict) -> bool:
        """Compare with the Inbox. Only a list read after the move says anything: one shown from before it, or
        from the disk cache while offline, still holds what has left.

        Archived mail that is there again was moved back by you, here or in another mail app. Mail that is gone
        after an archive whose result never came back was archived after all, unless it is older than what a
        long Inbox lists."""
        there = {m["id"] for m in snap["messages"]}
        since = {a["id"]: 0 for a in snap["accounts"]}
        for account in snap["accounts"]:
            if account["truncated"]:
                dates = [m["date"] for m in snap["messages"] if m["account_id"] == account["id"]]
                since[account["id"]] = min(dates, default=float("inf"))
        with self.bench.lock:
            listed = dict(self.bench.inbox_listed)
            there |= set(self.bench.messages)  # with those hidden while their own move is waiting
        back, gone = [], []
        for key, row in known.items():
            read_at = listed.get(row["account_id"], 0)
            if row["moved"] and key in there and row["moved"] < read_at - SETTLED:
                back.append(key)
            elif 0 < row["tried"] < read_at and not row["moved"] and key not in there:
                if row["date"] < since.get(row["account_id"], float("inf")):
                    continue
                gone.append(key)
        self.log.keep(back)
        self.log.moved(gone)
        if back or gone:
            self._changed()
        return bool(back or gone)

    def keep(self, ids) -> dict:
        """Put archived mail back in the Inbox, or keep mail that was waiting for Trash; its sender stays too."""
        known = self.log.rows()
        rows = [known[i] for i in dict.fromkeys(ids) if i in known] if isinstance(ids, list) else []
        if not rows:
            raise ValueError("Choose sorted messages")
        gone = [r for r in rows if r["moved"]]
        for row in gone:
            reader = self.bench.readers.get(row["account_id"])
            if not getattr(reader, "restores_by_id", False):
                raise ValueError(
                    "Email Town cannot put this back by itself. Open Archive or Trash to restore it"
                )
        named = {self.stays_key(r["sender"]): sorting.who(r["sender"])[0] for r in rows if r["sender"]}
        fresh = {k: v for k, v in named.items() if k not in self.log.stays()}
        self.log.set_stays(fresh)
        self.log.keep([r["id"] for r in rows if not r["moved"]])
        self.not_returned = 0
        for start in range(0, len(gone), PER_ACTION):
            chunk, request_id = gone[start : start + PER_ACTION], str(uuid.uuid4())
            ids = [r["id"] for r in chunk]
            self.bench.mail_store.reserve(request_id, {"action": "restore", "ids": ids})
            with self.bench.lock:
                self.returning[request_id] = ids
            self.bench._enqueue(
                request_id, "restore", [{k: r[k] for k in ("id", "account_id", "provider_id")} for r in chunk]
            )
        self._changed()
        log.info("sorted mail kept: %d message(s), %d put back", len(rows), len(gone))
        return {"ok": True, "put_back": len(gone), "stays": list(fresh)}

    def let_go(self, keys) -> dict:
        """Claude may sort these senders again."""
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ValueError("Choose a sender")
        dropped = [self.log.drop_stays(k) for k in keys]
        if not any(dropped):
            raise ValueError("This sender was not on the list")
        self._changed()
        return {"ok": True}

    def seen(self, ids) -> dict:
        if not isinstance(ids, list) or len(ids) > 5000 or not all(isinstance(i, str) for i in ids):
            raise ValueError("Choose what you looked at")
        self.log.seen(ids)
        self._changed()
        return {"ok": True}

    # ─── The page ───

    def view(self, *, earlier: bool = False) -> dict:
        """What needs you, what is worth knowing, and what was sorted away. `earlier`: also what you have
        already looked at."""
        snap = self.bench.snapshot()
        own = self._own()
        inbox = {m["id"]: m for m in snap["messages"]} if snap["folder"] == "inbox" else {}
        stays, known = self.log.stays(), self.log.rows()
        needs, know, archived, to_archive, to_trash = [], [], [], [], []
        with self.bench.lock:
            returning = {key for keys in self.returning.values() for key in keys}
        for key, row in known.items():
            if key in returning:
                continue
            message = inbox.get(key)
            if message:  # still listed, so it can be named even after the kept words were cleared
                row = row | {k: message[k] for k in ("sender", "subject", "date")}
                row["what"] = row["what"] or row["subject"]
            if row["moved"]:
                if row["subject"] and row["to"] in sorting.LEAVES and (earlier or not row["seen"]):
                    (know if row["to"] == "know" else archived).append(row)
            elif message is None or message["done"]:
                continue
            elif row["to"] in sorting.NEEDS:
                needs.append(row)
            elif row["to"] != "kept" and self._free_to_leave(message, stays):
                (to_trash if row["to"] == "trash" else to_archive).append(row)
        with self.bench.lock:
            drafts = {
                r["id"]: self.bench.reply_drafts[r["id"]] for r in needs if r["id"] in self.bench.reply_drafts
            }
        return {
            "folder": snap["folder"],
            "status": self.brief(),
            "not_returned": self.not_returned,
            "available": claude.find_claude() is not None,
            "needs": sorting.needs(needs, own),
            "drafts": drafts,
            "know": sorting.lines(know, own),
            "archived": sorting.lines(archived, own),
            "to_archive": sorting.lines(to_archive, own),
            "to_trash": sorting.lines(to_trash, own),
            "waiting": sum(key not in known for key in inbox),
            "seen_before": sum(
                bool(r["moved"] and r["seen"] and r["subject"] and r["to"] in sorting.LEAVES)
                for r in known.values()
            ),
            "auto": self.bench.auto_rule_list(),
            "stays": [{"key": key, "name": name} for key, name in stays.items()],
        }
