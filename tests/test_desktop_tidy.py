"""Tidy up: what is suggested, what is remembered, and what may leave the device. Synthetic mail only."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from email_town_labeler.config import Paths
from email_town_labeler.desktop import drafting, tidy
from email_town_labeler.desktop.manager import Workbench
from email_town_labeler.desktop.state import LocalState


def row(key, sender="Shop <shop@example.test>", category="promotional", **more):
    return {
        "id": key, "account_id": "a", "sender": sender, "subject": f"Subject {key}", "date": 1, "unread": True,
        "starred": False, "done": False, "category": category, "source": "model",
    } | more  # fmt: skip


def plan(*rows, choice=lambda _row: None):
    return tidy.plan(list(rows), choice)


# ─── The plan ───


def test_mail_is_grouped_by_sender_and_category_with_the_largest_group_first():
    result = plan(
        row("1"),
        row("2", category="orders"),
        row("3", sender="Bot <bot@example.test>", category="updates"),
        row("4", sender="BOT <Bot@example.test>", category="updates", unread=False),
        row("5", account_id="b"),
    )
    got = [
        (g["account_id"], g["address"], g["category"], g["choice"], len(g["ids"])) for g in result["groups"]
    ]
    assert got[0] == ("a", "bot@example.test", "updates", "archive", 2)
    assert sorted(got[1:]) == [
        ("a", "shop@example.test", "orders", "keep", 1),
        ("a", "shop@example.test", "promotional", "trash", 1),
        ("b", "shop@example.test", "promotional", "trash", 1),
    ]
    assert result["groups"][0]["unread"] == 1


@pytest.mark.parametrize("category", tidy.MAY_NEED_REPLY)
def test_mail_that_may_need_you_is_never_offered_for_clearing_out(category):
    result = plan(row("1", category=category), choice=lambda _row: "trash")
    assert result["groups"] == [] and result["replies"] == ["1"]


def test_starred_pending_done_and_unclassified_mail_is_left_alone():
    result = plan(
        row("star", starred=True),
        row("star2", starred=True, category="action_needed"),
        row("pending", source="pending", category="unknown"),
        row("done", category="action_needed", done=True),
        row("sent", category="unknown", source="none"),
        choice=lambda _row: "trash",
    )
    assert result == {"groups": [], "replies": [], "waiting": 1}


def test_a_remembered_choice_replaces_the_default_and_limits_hold():
    many = [row(str(i), date=i) for i in range(tidy.MAX_IDS + 3)]
    asks = [row(f"r{i}", category="action_needed", date=i) for i in range(tidy.MAX_REPLIES + 5)]
    result = plan(*many, *asks, choice=lambda _row: "archive")
    (group,) = result["groups"]
    assert (group["choice"], group["remembered"]) == ("archive", True)
    assert (len(group["ids"]), group["more"]) == (tidy.MAX_IDS, 3)
    assert result["replies"][0] == f"r{tidy.MAX_REPLIES + 4}" and len(result["replies"]) == tidy.MAX_REPLIES


# ─── Drafting ───


def answer(**value):
    return json.dumps({"is_error": False, "result": "```json\n" + json.dumps(value) + "\n```"})


def test_claude_runs_with_everything_switched_off_and_mail_only_on_stdin(monkeypatch):
    seen = {}

    def run(args, **kw):
        seen.update(args=args, **kw)
        return SimpleNamespace(
            returncode=0, stdout=answer(needs_reply=True, why="a  date", draft=" Hi ").encode()
        )

    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/bundle")
    result = drafting.write(
        {"sender": "D <d@example.test>", "subject": "S\ud800", "body_text": "secret-body" + "x" * 20_000},
        run=run,
        program="/x/claude",
    )
    assert result == {"needs_reply": True, "why": "a date", "draft": "Hi"}
    args = seen["args"]
    assert args[args.index("--tools") + 1] == "" and args[args.index("--setting-sources") + 1] == ""
    assert args[args.index("--permission-mode") + 1] == "default"
    assert {"--restricted", "--safe-mode", "--strict-mcp-config", "--disable-slash-commands"} <= set(args)
    assert "--no-session-persistence" in args and "secret-body" not in " ".join(args)
    assert b"secret-body" in seen["input"] and len(seen["input"]) < drafting.MAX_BODY + 500
    assert "email-town-draft-" in seen["cwd"] and seen["timeout"] == drafting.TIMEOUT
    assert "CLAUDECODE" not in seen["env"] and "DYLD_LIBRARY_PATH" not in seen["env"]


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "[]",
        "secret-body",
        '{"result": "secret-body"}',
        '{"result": "{\\"needs_reply\\": \\"yes\\"}"}',
        '{"is_error": true, "result": "secret-body"}',
        answer(needs_reply=True, why="", draft="  "),
    ],
)
def test_an_unusable_answer_is_an_error_without_mail_text(stdout):
    done = SimpleNamespace(returncode=0, stdout=stdout.encode())
    with pytest.raises(drafting.DraftingError) as error:
        drafting.write({"body_text": "secret-body"}, run=lambda *_a, **_k: done, program="/x/claude")
    assert "secret-body" not in str(error.value)


def test_a_failed_run_says_to_check_the_sign_in_even_if_its_text_looks_like_an_answer():
    failed = json.loads(answer(needs_reply=True, why="", draft="Hi")) | {"is_error": True}
    with pytest.raises(drafting.DraftingError, match="signed in"):
        drafting.parse(json.dumps(failed))


def test_no_reply_needed_carries_no_draft():
    assert drafting.parse(answer(needs_reply=False, why="", draft="ignored"))["draft"] == ""


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("claude", 1), FileNotFoundError("gone")])
def test_a_program_that_hangs_or_is_missing_is_a_plain_error(failure):
    def run(*_a, **_k):
        raise failure

    with pytest.raises(drafting.DraftingError):
        drafting.write({}, run=run, program="/x/claude")


# ─── The workbench ───


class Mailbox:
    def __init__(self, _account):
        self.identity = None

    def capabilities(self):
        return {"send": True, "write": True, "attachments": False, "max_attachment_bytes": 0, "reason": ""}

    def list(self, _limit, folder="inbox"):
        def record(key, sender, category):
            return {
                "provider_id": key, "headers": {"subject": key, "from": sender}, "internal_date": 1,
                "label_ids": [], "category": category,
            }  # fmt: skip

        return [
            record("ad", "Shop <shop@example.test>", "promotional"),
            record("receipt", "Shop <shop@example.test>", "orders"),
            record("ask", "Dana <dana@example.test>", "action_needed"),
        ], False

    def detail(self, _provider_id):
        return {"body_text": "secret-body", "headers": {}, "attachments": []}


@pytest.fixture
def bench(tmp_path, monkeypatch):
    monkeypatch.setattr(drafting, "find_claude", lambda: "/x/claude")
    paths = Paths.default(tmp_path / "home").ensure()
    made = Workbench(tmp_path / "w", paths, reader_factory=Mailbox, classifier=object(), undo_seconds=0)
    made.accounts.add("One", "imap", {"host": "one.example", "username": "u", "port": 993})
    made._refresh()
    yield made
    made.close()


def ids(bench):
    return {m["subject"]: m["id"] for m in bench.snapshot()["messages"]}


def choices(bench):
    return {g["category"]: (g["choice"], g["remembered"]) for g in bench.tidy()["groups"]}


def test_a_choice_is_remembered_for_that_sender_and_kind_of_mail_only(bench, tmp_path):
    assert choices(bench) == {"promotional": ("trash", False), "orders": ("keep", False)}
    key = ids(bench)
    result = bench.tidy_remember(
        [
            {"id": key["ad"], "choice": "archive"},
            {"id": key["ask"], "choice": "trash"},
            {"id": "x", "choice": "keep"},
        ]
    )
    assert result["remembered"] == 1
    assert choices(bench) == {"promotional": ("archive", True), "orders": ("keep", False)}
    path = tmp_path / "w" / "workflow.sqlite"
    assert list(LocalState(path).tidy_choices().values()) == ["archive"]  # survives a restart
    assert b"shop@example.test" not in path.read_bytes()
    with pytest.raises(ValueError):
        bench.tidy_remember([{"id": key["ad"], "choice": "delete"}])


def test_no_mail_text_leaves_until_drafting_is_turned_on(bench, monkeypatch, caplog):
    calls = []

    def write(message):
        calls.append(message["body_text"])
        return {"needs_reply": True, "why": "", "draft": "secret-draft"}

    monkeypatch.setattr(drafting, "write", write)
    ask = ids(bench)["ask"]
    assert bench.tidy()["drafting"] == {"on": False, "available": True}
    with pytest.raises(ValueError, match="Turn on"):
        bench.draft_reply(ask)
    assert calls == []
    caplog.set_level("INFO")
    bench.set_drafting(True)
    assert bench.draft_reply(ask)["draft"] == "secret-draft" == bench.draft_reply(ask)["draft"]
    assert calls == ["secret-body"]  # the second answer came from memory
    assert bench.tidy()["drafts"][ask]["draft"] == "secret-draft"
    bench.draft_reply(ask, again=True)
    assert len(calls) == 2
    bench.set_drafting(False)
    assert bench.tidy()["drafts"] == {}
    with pytest.raises(ValueError):
        bench.draft_reply(ask)
    assert "secret" not in caplog.text


def test_drafting_cannot_be_turned_on_without_claude(bench, monkeypatch):
    monkeypatch.setattr(drafting, "find_claude", lambda: None)
    with pytest.raises(ValueError, match="not found"):
        bench.set_drafting(True)
    assert bench.tidy()["drafting"] == {"on": False, "available": False}


def test_done_takes_a_message_off_the_reply_list_and_other_folders_have_no_plan(bench):
    ask = ids(bench)["ask"]
    assert bench.tidy()["replies"] == [ask]
    undo = bench.action({"ids": [ask], "action": "done"})["undo"]
    assert bench.tidy()["replies"] == []
    bench.undo(undo)
    assert bench.tidy()["replies"] == [ask]
    bench.folder = "trash"
    assert bench.tidy()["groups"] == [] and bench.tidy()["folder"] == "trash"
