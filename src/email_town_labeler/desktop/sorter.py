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
from .sortlog import SortLog

log = logging.getLogger("email_town_labeler.desktop")
PER_RUN = 1000  # the most the Inbox window can hold
RETRY_AFTER = 600  # seconds before asking again by itself after Claude failed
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
        self.failed_at = None
        self._changed(state="idle", message="")
        log.info("Inbox sorted by: %s", mode)
        if mode == "claude":
            self.start()
        return {"ok": True, "sorting": mode}

    def _own(self) -> frozenset[str]:
        addresses = {str(getattr(r, "address", "")).lower() for r in list(self.bench.readers.values())}
        return sorting.own_domains(addresses)

    def _stays_key(self, sender: str) -> str:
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
        self._put_back_elsewhere(snap["messages"], known)
        new = [m for m in snap["messages"] if m["id"] not in known][:PER_RUN]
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
        unread = [i for i, row in enumerate(rows) if sorting.must_read(first.get(i), row["sender"], own)]
        final = {
            i: sorting.settle(first[i], row["sender"], own, read=False)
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
            final = {i: sorting.settle(None, rows[i]["sender"], own, read=False) for i in chunk}
            for n, i in enumerate(readable):
                final[i] = sorting.settle(answers.get(n), rows[i]["sender"], own, read=True)
            self._record(rows, final)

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
        return not message["starred"] and not yours and self._stays_key(message["sender"]) not in stays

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
        with self.bench.lock:
            self.jobs[request_id] = due
        log.info("sorted by Claude: archiving %d message(s)", len(due))
        self.bench.mail_action({"action": "archive", "ids": due, "request_id": request_id})

    def finished(self, request_id: str, action: str, result: dict) -> None:
        """An outbox job ended: what really moved counts as archived, whoever asked for it."""
        with self.bench.lock:
            by_itself = self.jobs.pop(request_id, None) is not None
        if self.on and action in ("archive", "trash") and result["succeeded"]:
            self.log.moved(result["succeeded"])
            if not by_itself:  # you moved it: nothing to look over
                self.log.seen(result["succeeded"])
            self._changed()

    def _put_back_elsewhere(self, messages: list[dict], known: dict) -> None:
        """Archived mail that is in the Inbox again was moved back by you, here or in another mail app."""
        old = int(self.bench.state.clock()) - SETTLED
        back = [m["id"] for m in messages if 0 < known.get(m["id"], {}).get("moved", 0) < old]
        if back:
            self.log.keep(back)
            self._changed()

    def keep(self, ids) -> dict:
        """Put archived mail back in the Inbox, or keep mail that was waiting for Trash; its sender stays too."""
        known = self.log.rows()
        rows = [known[i] for i in dict.fromkeys(ids) if i in known] if isinstance(ids, list) else []
        if not rows or len(rows) > 500:
            raise ValueError("Choose 1–500 sorted messages")
        gone = [r for r in rows if r["moved"]]
        for row in gone:
            reader = self.bench.readers.get(row["account_id"])
            if not getattr(reader, "restores_by_id", False):
                raise ValueError(
                    "Email Town cannot put this back by itself. Open Archive or Trash to restore it"
                )
        named = {self._stays_key(r["sender"]): sorting.who(r["sender"])[0] for r in rows if r["sender"]}
        fresh = {k: v for k, v in named.items() if k not in self.log.stays()}
        self.log.set_stays(fresh)
        self.log.keep([r["id"] for r in rows])
        request_id = None
        if gone:
            request_id = str(uuid.uuid4())
            self.bench.mail_store.reserve(request_id, {"action": "restore", "ids": [r["id"] for r in gone]})
            self.bench._enqueue(
                request_id, "restore", [{k: r[k] for k in ("id", "account_id", "provider_id")} for r in gone]
            )
        self._changed()
        log.info("sorted mail kept: %d message(s), %d put back", len(rows), len(gone))
        return {"ok": True, "job_id": request_id, "put_back": len(gone), "stays": list(fresh)}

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
        for key, row in known.items():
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
