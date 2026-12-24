"""Claude sorts the Inbox: what it is sent, what its answers may do, and taking them back. Synthetic mail only."""

import json
import threading
from types import SimpleNamespace

import pytest

from email_town_labeler.config import Paths
from email_town_labeler.desktop import claude, sorting
from email_town_labeler.desktop.manager import Workbench
from email_town_labeler.desktop.providers import ProviderError
from email_town_labeler.desktop.sortlog import KEEP_DAYS, SortLog

SHOP, BOT = "Shop <shop@store.example>", "Bot <bot@ci.example>"
DANA, SAM = "Dana <dana.fixture@gmail.com>", "Sam <sam@work.example>"
OWN = frozenset({"work.example"})
NOW = 1_800_000_000


def verdict(to, sure=5, what="Words"):
    return {"to": to, "what": what, "sure": sure}


# ─── Answers and the rules in code ───


def test_only_well_formed_answers_for_known_messages_count():
    good = {"n": 0, "to": "archive", "what": " a \n b ", "sure": 4}
    bad = [
        {"n": 0, "to": "trash", "what": "again", "sure": 5},
        {"n": 7, "to": "trash", "what": "", "sure": 5},
        {"n": True, "to": "trash", "what": "", "sure": 5},
        {"n": 1, "to": "delete", "what": "", "sure": 5},
        "text",
    ]
    vague = {"n": 2, "to": "know", "what": 3, "sure": "very"}
    text = "Here:\n```json\n" + json.dumps([good, *bad, vague]) + "\n```"
    assert sorting.parse(text, 3, with_text=False) == {
        0: {"to": "archive", "what": "a b", "sure": 4},
        2: {"to": "know", "what": "", "sure": 1},
    }
    assert sorting.parse('[{"n":0,"to":"read","sure":5}]', 1, with_text=True) == {}
    for broken in ("", "no list", "{}", "[1,"):
        with pytest.raises(ValueError):
            sorting.parse(broken, 1, with_text=False)


@pytest.mark.parametrize(
    ("sender", "is_person"),
    [
        (DANA, True), (SAM, True), ("sam@WORK.example", True), (SHOP, False),
        ("No reply <no-reply@work.example>", False), ("donotreply@work.example", False),
        ("notifications@work.example", False), ("", False), ("nonsense", False),
    ],
)  # fmt: skip
def test_who_counts_as_a_person(sender, is_person):
    assert sorting.person(sender, OWN) is is_person


def test_your_own_personal_address_does_not_make_the_mail_service_your_organisation():
    assert sorting.own_domains({"me@gmail.com", "me@work.example", ""}) == OWN


@pytest.mark.parametrize(
    ("answer", "sender", "expected"),
    [
        (None, SHOP, True), (verdict("read"), SHOP, True), (verdict("reply"), SHOP, True),
        (verdict("trash", 2), SHOP, True), (verdict("trash"), SHOP, False), (verdict("do"), DANA, False),
        (verdict("archive"), DANA, True), (verdict("trash"), SAM, True), (verdict("know"), SAM, True),
    ],
)  # fmt: skip
def test_what_must_be_read_before_it_is_decided(answer, sender, expected):
    assert sorting.must_read(answer, sender, OWN, bulk=True) is expected


@pytest.mark.parametrize(
    ("sender", "bulk", "read_first"),
    [
        ("Alice <alice@client.example>", False, True),  # a customer: an unknown organisation, but a person
        ("Alice <alice@client.example>", True, False),
        ("Shop <no-reply@store.example>", False, False),
        (DANA, True, True), ("Kim <kim@yahoo.co.uk>", True, True), ("Kim <kim@live.nation.example>", True, False),
    ],
)  # fmt: skip
def test_mail_leaves_unread_only_when_a_program_plainly_sent_it(sender, bulk, read_first):
    for to in ("archive", "trash", "know"):
        assert sorting.must_read(verdict(to), sender, OWN, bulk) is read_first
        left_alone = sorting.settle(verdict(to), sender, OWN, read=False, bulk=bulk)["to"] == "unsure"
        assert left_alone is read_first


@pytest.mark.parametrize(
    ("answer", "sender", "read", "expected"),
    [
        (verdict("trash"), SHOP, False, "trash"),
        (verdict("archive"), DANA, False, "unsure"),  # a person's mail never leaves unread by Claude
        (verdict("trash"), DANA, False, "unsure"),
        (verdict("archive"), DANA, True, "archive"),
        (verdict("trash"), DANA, True, "archive"),  # and is never called trash
        (verdict("trash", 2), SHOP, True, "unsure"),
        (verdict("know", 2), SHOP, True, "unsure"),
        (verdict("do", 1), SHOP, True, "do"),
        (None, SHOP, True, "unsure"),
        (verdict("read"), SHOP, False, "unsure"),
    ],
)
def test_what_an_answer_may_do(answer, sender, read, expected):
    result = sorting.settle(answer, sender, OWN, read=read, bulk=True)
    assert (result["to"], result["read"]) == (expected, read)


def logged(key, sender, to="archive", what=None, read=False, date=1):
    return {
        "id": key,
        "sender": sender,
        "subject": f"S{key}",
        "to": to,
        "what": what or key,
        "read": read,
        "date": date,
    }


def test_one_line_per_sender_with_the_ones_worth_checking_first():
    rows = [
        logged("1", "a@mail.store.example"), logged("2", "b@store.example", what="1"), logged("3", "Shop <c@store.example>"),
        logged("4", DANA, read=True), logged("5", "Other <other.fixture@gmail.com>", read=True),
        logged("6", "Asked <x@y.example>", read=True),
    ]  # fmt: skip
    got = sorting.lines(rows)
    assert {line["name"] for line in got[:3]} == {"Dana", "Other", "Asked"} and all(
        g["check"] for g in got[:3]
    )
    assert (got[3]["name"], len(got[3]["items"]), got[3]["what"]) == ("store.example", 2, ["1"])
    assert got[4]["name"] == "Shop"
    assert sorting.who("x@news.shop.co.uk")[1] == "shop.co.uk"


def test_people_come_first_and_a_day_of_failed_builds_is_one_entry():
    rows = [logged(f"b{i}", BOT, "do", date=100 + i) for i in range(sorting.TOGETHER)]
    rows += [logged("p", DANA, "do", read=True, date=5), logged("u", SHOP, "unsure", date=999)]
    rows += [logged(f"r{i}", DANA, "reply", read=True, date=i) for i in range(4)]
    got = [(n["to"], n["name"], len(n["items"])) for n in sorting.needs(rows)]
    assert got == [("reply", "Dana", 1)] * 4 + [("do", "Dana", 1), ("do", "Bot", 3), ("unsure", "Shop", 1)]


# ─── The workbench ───

MAIL = {
    "ad": (SHOP, "Sale", "trash"),
    "build": (BOT, "Build passed", "archive"),
    "outage": (BOT, "Outage over", "know"),
    "ask": (DANA, "Lunch on Friday?", "reply"),
    "note": (SAM, "Minutes", "archive"),
    "sign": ("Sign <sign@forms.example>", "Sign the lease", "do"),
}


class Mailbox:
    restores_by_id = True
    address = "me@work.example"
    can_write = True

    def __init__(self, _account):
        self.identity = None

    def capabilities(self):
        return {
            "send": True,
            "write": self.can_write,
            "attachments": False,
            "max_attachment_bytes": 0,
            "reason": "",
        }

    def list(self, _limit, folder="inbox"):
        return [
            {"provider_id": k, "headers": {"subject": s, "from": f}, "internal_date": 1_000 * n, "category": "updates",
             "label_ids": ["STARRED"] * (k in self.stars) + ["CATEGORY_UPDATES"] * (f in (SHOP, BOT))}
            for n, (k, (f, s, _to)) in enumerate(self.mail.items(), 1) if self.at[k] == folder
        ], False  # fmt: skip

    def detail(self, provider_id):
        return {"body_text": f"secret-body {provider_id}", "headers": {}, "attachments": []}

    def mutate(self, provider_id, action):
        self.moves.append((provider_id, action))
        if self.fail:
            raise OSError("offline")
        self.at[provider_id] = {"restore": "inbox"}.get(action, action)


@pytest.fixture
def box(tmp_path, monkeypatch):
    class Live(Mailbox):
        mail, at, stars, moves, fail = dict(MAIL), dict.fromkeys(MAIL, "inbox"), set(), [], False

    asked = []

    def ask(_system, items, *, timeout):
        asked.append(items)
        if isinstance(items, dict):
            return json.dumps({"needs_reply": True, "why": "", "draft": "Hi"})
        by_subject = {s: to for _f, s, to in Live.mail.values()}
        return json.dumps(
            [
                {
                    "n": i["n"],
                    "to": by_subject[i["subject"]],
                    "what": "secret-words " + i["subject"],
                    "sure": 5,
                }
                for i in items
            ]
        )

    monkeypatch.setattr(claude, "find_claude", lambda: "/x/claude")
    monkeypatch.setattr(claude, "ask", ask)
    clock = [NOW]

    def make():
        paths = Paths.default(tmp_path / "home").ensure()
        made = Workbench(tmp_path / "w", paths, reader_factory=Live, classifier=object(), undo_seconds=0)
        made.state.clock = lambda: clock[0]
        if not made.accounts.all():
            made.accounts.add("One", "imap", {"host": "one.example", "username": "u", "port": 993})
        benches.append(made)
        return made

    benches = []
    yield SimpleNamespace(live=Live, asked=asked, make=make, clock=clock, bench=make())
    for made in benches:
        made.close()


def settle(bench, refresh=True):
    """One refresh, the sorting it starts, and the mailbox writes that follows."""
    if refresh:
        bench._refresh()
    for _ in range(3):
        for thread in threading.enumerate():
            if thread.name.startswith("workbench-") and thread.name != "workbench-poll":
                thread.join(5)


def turn_on(box):
    settle(box.bench)
    box.bench.sorter.turn("claude")
    settle(box.bench, refresh=False)
    settle(box.bench)


def names(lines):
    return sorted(item["subject"] for line in lines for item in line["items"])


def test_nothing_is_sent_or_moved_until_claude_is_chosen(box, monkeypatch):
    settle(box.bench)
    box.bench.sorter.start()
    settle(box.bench, refresh=False)
    assert box.asked == [] and box.live.moves == [] and box.bench.prefs["sorting"] == "local"
    assert box.bench.sorter.status["total"] == 0
    key = next(iter(box.bench.messages))
    with pytest.raises(ValueError):
        box.bench.draft_reply(key)
    with monkeypatch.context() as gone:
        gone.setattr(claude, "find_claude", lambda: None)
        with pytest.raises(ValueError, match="not found"):
            box.bench.sorter.turn("claude")
    with pytest.raises(ValueError):
        box.bench.sorter.turn("everyone")
    assert box.bench.prefs["sorting"] == "local"


def test_routine_mail_is_archived_the_rest_waits_and_nothing_goes_to_trash(box, caplog):
    caplog.set_level("INFO")
    turn_on(box)
    assert sorted(box.live.moves) == [("build", "archive"), ("note", "archive"), ("outage", "archive")]
    view = box.bench.sorter.view()
    assert [(n["to"], n["items"][0]["subject"]) for n in view["needs"]] == [
        ("reply", "Lunch on Friday?"), ("do", "Sign the lease"),
    ]  # fmt: skip
    assert names(view["know"]) == ["Outage over"] and names(view["to_trash"]) == ["Sale"]
    assert names(view["archived"]) == ["Build passed", "Minutes"] and view["to_archive"] == []
    assert view["archived"][0]["name"] == "Sam" and view["archived"][0]["check"]
    assert "secret" not in caplog.text and "Lunch" not in caplog.text and "dana" not in caplog.text
    # A second refresh asks nothing more.
    count = len(box.asked)
    settle(box.bench)
    assert len(box.asked) == count


def test_text_is_sent_only_for_mail_from_people_and_answers(box):
    turn_on(box)
    first, second = box.asked
    assert "secret-body" not in json.dumps(first) and set(first[0]) == {"n", "date", "from", "subject"}
    assert sorted(i["subject"] for i in second) == ["Lunch on Friday?", "Minutes"]
    assert all(i["text"].startswith("secret-body") for i in second)


def test_mail_whose_text_cannot_be_read_stays(box, monkeypatch):
    monkeypatch.setattr(box.live, "detail", lambda _self, _pid: (_ for _ in ()).throw(OSError("offline")))
    turn_on(box)
    sorter = box.bench.sorter
    assert ("note", "archive") not in box.live.moves
    assert {n["to"] for n in sorter.view()["needs"]} == {"do"} and sorter.view()["waiting"] == 2
    for _ in range(2):  # the third time it is given up, and says so
        box.clock[0] += 61
        settle(box.bench)
    assert {n["to"] for n in sorter.view()["needs"]} == {"do", "unsure"} and sorter.view()["waiting"] == 0


def test_a_text_that_could_not_be_read_for_a_moment_is_tried_again(box, monkeypatch):
    with monkeypatch.context() as busy:
        busy.setattr(box.live, "detail", lambda _self, _pid: (_ for _ in ()).throw(OSError("busy")))
        settle(box.bench)
        box.bench.sorter.turn("claude")
        settle(box.bench, refresh=False)
    box.clock[0] += 61
    settle(box.bench)
    assert box.live.at["note"] == "archive"
    assert [n["to"] for n in box.bench.sorter.view()["needs"]] == ["reply", "do"]


def test_a_customer_at_an_unknown_organisation_is_read_before_anything_happens(box):
    box.live.mail["alice"] = ("Alice <alice@client.example>", "Our contract", "trash")
    box.live.at["alice"] = "inbox"
    turn_on(box)
    assert "Our contract" in [i["subject"] for i in box.asked[1]]


def test_starred_mail_your_own_action_needed_and_senders_asked_to_stay_never_leave(box):
    box.live.stars = {"build"}
    settle(box.bench)
    ids = {m["subject"]: k for k, m in box.bench.messages.items()}
    box.bench.state.edit([ids["Outage over"]], "category", "action_needed")
    box.bench.sorter.log.set_stays(
        {box.bench.sorter.stays_key(SAM): "Sam", box.bench.sorter.stays_key(SHOP): "Shop"}
    )
    turn_on(box)
    assert box.live.moves == []
    view = box.bench.sorter.view()
    assert view["to_trash"] == view["to_archive"] == view["archived"] == []


@pytest.mark.parametrize("change", [{"restores_by_id": False}, {"can_write": False}])
def test_a_mailbox_that_cannot_put_mail_back_only_offers(box, monkeypatch, change):
    for name, value in change.items():
        monkeypatch.setattr(box.live, name, value)
    turn_on(box)
    assert box.live.moves == []
    offered = box.bench.sorter.view()["to_archive"]
    assert names(offered) == ["Build passed", "Minutes", "Outage over"]
    if "can_write" not in change:  # you press Archive: done and looked at
        ids = [i["id"] for line in offered for i in line["items"]]
        box.bench.mail_action({"action": "archive", "ids": ids, "request_id": "b" * 20})
        settle(box.bench, refresh=False)
        assert len(box.live.moves) == 3
        view = box.bench.sorter.view()
        assert view["archived"] == view["know"] == view["to_archive"] == []


def test_put_back_returns_the_mail_and_its_sender_stays_until_let_go(box):
    turn_on(box)
    (line,) = [x for x in box.bench.sorter.view()["archived"] if x["name"] == "Bot"]
    result = box.bench.sorter.keep([i["id"] for i in line["items"]])
    settle(box.bench, refresh=False)
    settle(box.bench)
    assert box.live.at["build"] == "inbox" and result["put_back"] == 1
    box.live.mail["build2"] = (BOT, "Build 2 passed", "archive")
    box.live.at["build2"] = "inbox"
    settle(box.bench)
    settle(box.bench)
    assert box.live.at["build2"] == box.live.at["build"] == "inbox"
    assert [s["name"] for s in box.bench.sorter.view()["stays"]] == ["Bot"]
    box.bench.sorter.let_go(result["stays"])
    assert names(box.bench.sorter.view()["to_archive"]) == [
        "Build 2 passed"
    ]  # offered, not moved behind your back
    with pytest.raises(ValueError):
        box.bench.sorter.let_go(result["stays"])
    for bad in ([], ["x"], None, "x"):
        with pytest.raises(ValueError):
            box.bench.sorter.keep(bad)


def test_a_put_back_that_fails_stays_on_the_page_and_can_be_tried_again(box):
    turn_on(box)
    sorter = box.bench.sorter
    ids = [i["id"] for line in sorter.view()["archived"] for i in line["items"]]
    box.live.fail = True
    sorter.keep(ids)
    settle(box.bench, refresh=False)
    settle(box.bench)
    assert names(sorter.view()["archived"]) == ["Build passed", "Minutes"]
    assert sorter.view()["not_returned"] == 2
    box.live.fail = False
    sorter.keep(ids)
    settle(box.bench, refresh=False)
    assert sorter.view()["archived"] == [] and sorter.view()["not_returned"] == 0
    assert box.live.at["build"] == box.live.at["note"] == "inbox"


def test_more_than_one_action_can_take_are_put_back_together(box, monkeypatch):
    monkeypatch.setattr("email_town_labeler.desktop.sorter.PER_ACTION", 1)
    turn_on(box)
    ids = [i["id"] for line in box.bench.sorter.view()["archived"] for i in line["items"]]
    assert box.bench.sorter.keep(ids)["put_back"] == 2
    settle(box.bench, refresh=False)
    assert box.live.at["build"] == box.live.at["note"] == "inbox"


def test_one_failed_part_of_a_put_back_is_not_hidden_by_the_next(box, monkeypatch):
    monkeypatch.setattr("email_town_labeler.desktop.sorter.PER_ACTION", 1)
    turn_on(box)
    ids = [i["id"] for line in box.bench.sorter.view()["archived"] for i in line["items"]]
    real, calls = box.live.mutate, []

    def first_fails(self, provider_id, action):
        calls.append(provider_id)
        if len(calls) == 1:
            raise OSError("offline")
        real(self, provider_id, action)

    monkeypatch.setattr(box.live, "mutate", first_fails)
    box.bench.sorter.keep(ids)
    settle(box.bench, refresh=False)
    assert box.bench.sorter.view()["not_returned"] == 1


def test_mail_pushed_out_of_a_long_list_is_not_called_archived(box, monkeypatch):
    box.live.fail = True
    turn_on(box)
    real = box.live.list

    def newest(self, limit, folder="inbox"):
        rows, _ = real(self, limit, folder)
        return [r for r in rows if r["internal_date"] > 3_000], True  # "build" and "outage" are older

    monkeypatch.setattr(box.live, "list", newest)
    box.clock[0] += 60
    settle(box.bench)
    view = box.bench.sorter.view()
    assert view["archived"] == view["know"] == [] and box.live.at["build"] == "inbox"


def test_an_archive_that_certainly_failed_is_not_later_called_archived(box, monkeypatch):
    def refused(_self, _provider_id, _action):
        raise ProviderError("Reconnect this account")

    monkeypatch.setattr(box.live, "mutate", refused)
    turn_on(box)
    box.live.at["build"] = "trash"  # you deleted it elsewhere
    box.clock[0] += 60
    settle(box.bench)
    assert box.bench.sorter.view()["archived"] == []


def test_an_archive_that_was_never_queued_leaves_no_trace(box, monkeypatch):
    monkeypatch.setattr(
        box.bench, "mail_action", lambda _data: (_ for _ in ()).throw(ValueError("The list changed"))
    )
    turn_on(box)
    assert box.live.moves == [] and not box.bench.sorter.jobs
    assert not any(r["tried"] for r in box.bench.sorter.log.rows().values())


def test_a_reply_you_trashed_and_restored_still_needs_you(box):
    turn_on(box)
    before = box.bench.sorter.view()["needs"][0]
    key = before["items"][0]["id"]
    selected = [dict(box.bench.messages[key])]
    for n, action in enumerate(("trash", "restore")):
        request_id = str(n) * 20
        box.bench.mail_store.reserve(request_id, {"action": action, "ids": [key]})
        box.bench._enqueue(request_id, action, selected)
        settle(box.bench, refresh=False)
    settle(box.bench)
    assert before["to"] == "reply" and box.bench.sorter.view()["needs"][0]["items"][0]["id"] == key


def test_an_inbox_shown_from_before_the_move_is_not_mail_you_put_back(box, monkeypatch):
    turn_on(box)
    stale = {k: dict(r) for k, r in box.bench.messages.items()}
    for key, row in box.bench.sorter.log.rows().items():
        stale.setdefault(
            key,
            next(iter(stale.values())) | {k: row[k] for k in ("id", "account_id", "provider_id", "subject")},
        )
    box.clock[0] += 3600
    monkeypatch.setattr(box.live, "list", lambda *_a, **_k: (_ for _ in ()).throw(OSError("offline")))
    box.bench.messages = stale  # as the disk cache or a folder switch can show it
    settle(box.bench)
    assert names(box.bench.sorter.view()["archived"]) == ["Build passed", "Minutes"]


def test_archiving_while_another_folder_is_open_leaves_no_ghost_in_the_inbox(box):
    settle(box.bench)
    key = next(k for k, m in box.bench.messages.items() if m["subject"] == "Sale")
    selected = [dict(box.bench.messages[key])]
    box.bench.change_folder("archive")
    settle(box.bench, refresh=False)
    box.bench.mail_store.reserve("c" * 20, {"action": "archive", "ids": [key]})
    box.bench._enqueue("c" * 20, "archive", selected)
    settle(box.bench, refresh=False)
    assert box.live.at["ad"] == "archive" and key not in box.bench.folder_rows["inbox"]


def test_turning_it_off_cancels_what_still_waits(box):
    box.bench.undo_seconds = 30
    settle(box.bench)
    box.bench.sorter.turn("claude")
    deadline = threading.Event()
    for _ in range(100):
        if box.bench.sorter.jobs and box.bench.sorter.status["state"] == "idle":
            break
        deadline.wait(0.02)
    assert box.bench.sorter.jobs
    box.bench.sorter.turn("local")
    assert not box.bench.outbox and box.live.moves == [] and not box.bench.sorter.jobs
    assert len(box.bench.snapshot()["messages"]) == len(MAIL)
    assert not any(r["tried"] for r in box.bench.sorter.log.rows().values())


def test_what_left_after_it_was_turned_off_or_without_an_answer_is_still_recorded(box):
    settle(box.bench)
    real = box.live.mutate

    def lost(self, provider_id, action):
        real(self, provider_id, action)
        raise OSError("the answer was lost")

    box.live.mutate = lost
    turn_on(box)
    assert box.live.at["build"] == "archive"
    box.clock[0] += 60
    settle(box.bench)
    assert names(box.bench.sorter.view()["archived"]) == ["Build passed", "Minutes"]
    # And one already on its way when Claude is turned off.
    box.live.mutate = real
    box.live.mail["b2"], box.live.at["b2"] = (BOT, "Build 2 passed", "archive"), "inbox"
    box.bench.sorter.finished, finish = (
        (lambda *a: (box.bench.sorter.turn("local"), finish(*a))),
        box.bench.sorter.finished,
    )
    settle(box.bench)
    del box.bench.sorter.finished
    assert box.bench.prefs["sorting"] == "local"
    assert "Build 2 passed" in names(box.bench.sorter.view()["archived"])


def test_mail_moved_back_in_another_app_is_left_there(box):
    turn_on(box)
    box.live.at["build"] = "inbox"
    box.clock[0] += 3600
    settle(box.bench)
    settle(box.bench)
    assert box.live.at["build"] == "inbox" and names(box.bench.sorter.view()["archived"]) == ["Minutes"]
    assert box.bench.sorter.view()["to_archive"] == []


def test_a_failed_archive_is_offered_and_never_repeated(box):
    box.live.fail = True
    turn_on(box)
    settle(box.bench)
    assert len(box.live.moves) == 3
    view = box.bench.sorter.view()
    assert len(names(view["to_archive"])) == 3 and view["archived"] == view["know"] == []
    box.bench.sorter.turn("local")
    turn_on(box)
    assert len(box.live.moves) == 3  # not after turning it off and on either
    assert len(names(box.bench.sorter.view()["to_archive"])) == 3


def test_other_folders_are_never_sorted(box):
    turn_on(box)
    asked = len(box.asked)
    box.bench.change_folder("archive")
    settle(box.bench)
    box.live.mail["old"], box.live.at["old"] = (BOT, "Old build", "archive"), "archive"
    settle(box.bench)
    assert any(m["subject"] == "Old build" for m in box.bench.messages.values())
    assert len(box.asked) == asked and len(box.live.moves) == 3


def test_old_words_are_forgotten_while_running_and_waiting_mail_keeps_its_name(box):
    turn_on(box)
    sorter = box.bench.sorter
    box.clock[0] += (KEEP_DAYS + 1) * 86400
    sorter.turn("local")
    sorter.start()  # no restart needed, and also while this computer sorts
    assert not any(r["sender"] or r["what"] for r in sorter.log.rows().values())
    view = sorter.view(earlier=True)
    assert view["archived"] == [] and view["seen_before"] == 0
    # What still waits in the Inbox keeps its name, from the Inbox itself.
    assert [(n["name"], n["items"][0]["what"]) for n in view["needs"]] == [
        ("Dana", "Lunch on Friday?"), ("Sign", "Sign the lease"),
    ]  # fmt: skip


def test_a_failure_stops_asking_until_tried_again_and_moves_nothing(box, monkeypatch):
    calls, works = [], claude.ask

    def broken(*_a, **_k):
        calls.append(1)
        raise claude.ClaudeError("Check that Claude Code is signed in")

    monkeypatch.setattr(claude, "ask", broken)
    turn_on(box)
    settle(box.bench)
    assert len(calls) == 1 and box.live.moves == []
    assert box.bench.snapshot()["sorting"]["state"] == "error"
    assert "signed in" in box.bench.sorter.view()["status"]["message"]
    monkeypatch.setattr(claude, "ask", works)
    box.bench.sorter.start(again=True)
    settle(box.bench, refresh=False)
    assert len(box.live.moves) == 3 and box.bench.snapshot()["sorting"]["state"] == "idle"


def test_after_the_first_failure_the_remaining_parts_are_not_asked(box, monkeypatch):
    calls = []

    def broken(*_a, **_k):
        calls.append(1)
        raise claude.ClaudeError("no")

    monkeypatch.setattr(sorting, "BATCH", 1)
    monkeypatch.setattr(sorting, "AT_ONCE", 1)
    monkeypatch.setattr(claude, "ask", broken)
    turn_on(box)
    assert len(calls) == 1


def test_an_unreadable_answer_moves_nothing(box, monkeypatch):
    monkeypatch.setattr(claude, "ask", lambda *_a, **_k: "secret-words, no list")
    turn_on(box)
    assert box.live.moves == [] and "secret" not in box.bench.sorter.status["message"]


def test_turning_it_off_mid_way_sends_and_moves_nothing_more(box, monkeypatch):
    works = claude.ask

    def then_off(*a, **k):
        answer = works(*a, **k)
        box.bench.sorter.turn("local")
        return answer

    monkeypatch.setattr(claude, "ask", then_off)
    turn_on(box)
    assert len(box.asked) == 1 and box.live.moves == []


def test_what_you_looked_at_or_moved_yourself_leaves_the_look_over(box):
    turn_on(box)
    sorter = box.bench.sorter
    trash = [i["id"] for line in sorter.view()["to_trash"] for i in line["items"]]
    box.bench.mail_action({"action": "archive", "ids": trash, "request_id": "a" * 20})
    settle(box.bench, refresh=False)
    assert names(sorter.view()["archived"]) == ["Build passed", "Minutes"]
    sorter.seen([i["id"] for line in sorter.view()["archived"] for i in line["items"]])
    view = sorter.view()
    assert view["archived"] == [] and names(view["know"]) == ["Outage over"] and view["seen_before"] >= 2
    assert names(sorter.view(earlier=True)["archived"]) == ["Build passed", "Minutes"]


def test_a_restart_keeps_the_choice_and_the_record_and_does_not_sort_again(box):
    turn_on(box)
    asked = len(box.asked)
    box.bench.close()
    again = box.make()
    settle(again)
    assert again.prefs["sorting"] == "claude" and len(box.asked) == asked
    assert names(again.sorter.view()["archived"]) == ["Build passed", "Minutes"]
    path = again.sorter.log.path
    assert path.stat().st_mode & 0o077 == 0 or path.drive  # POSIX permissions do not exist on Windows


def test_switching_keeps_the_look_over_and_a_removed_account_takes_its_rows(box):
    turn_on(box)
    log, sorter = box.bench.sorter.log, box.bench.sorter
    asked = len(box.asked)
    sorter.turn("local")
    turn_on(box)
    assert len(box.asked) == asked and names(sorter.view()["archived"]) == ["Build passed", "Minutes"]
    assert b"secret-body" not in log.path.read_bytes()
    log.add([logged("new", SHOP) | {"account_id": "x", "provider_id": "p", "sure": 5}])
    log.tidy({"x"})
    assert list(SortLog(log.path).rows()) == ["new"]


def test_senders_archived_automatically_are_listed_here_too(box):
    settle(box.bench)
    build = next(k for k, m in box.bench.messages.items() if m["subject"] == "Build passed")
    box.bench.set_auto_archive({"id": build, "on": True})
    turn_on(box)
    assert [r["name"] for r in box.bench.sorter.view()["auto"]] == ["Bot (bot@ci.example)"]


def test_a_sender_you_asked_to_stay_is_not_archived_by_an_older_automatic_rule(box):
    settle(box.bench)
    build = next(k for k, m in box.bench.messages.items() if m["subject"] == "Build passed")
    box.bench.set_auto_archive({"id": build, "on": True})
    later = (NOW + 60) * 1000
    listed = box.live.list
    box.live.list = lambda self, limit, folder="inbox": (
        [
            r | ({"internal_date": later} if r["provider_id"].startswith("new") else {})
            for r in listed(self, limit, folder)[0]
        ],
        False,
    )
    for name, stays in (("new1", True), ("new2", False)):
        box.bench.sorter.log.set_stays({box.bench.sorter.stays_key(BOT): "Bot"})
        if not stays:
            box.bench.sorter.log.drop_stays(box.bench.sorter.stays_key(BOT))
        box.live.mail[name], box.live.at[name] = (BOT, name, "archive"), "inbox"
        settle(box.bench)
        assert (box.live.at[name] == "inbox") is stays


def test_drafts_come_only_while_claude_sorts(box):
    turn_on(box)
    ask = box.bench.sorter.view()["needs"][0]["items"][0]["id"]
    assert box.bench.draft_reply(ask)["draft"] == "Hi"
    assert box.bench.sorter.view()["drafts"][ask]["draft"] == "Hi"
    box.bench.sorter.turn("local")
    with pytest.raises(ValueError):
        box.bench.draft_reply(ask)
    assert not box.bench.reply_drafts
