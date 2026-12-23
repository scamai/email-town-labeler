"""The agent interface (desktop/agent.py) against a real workbench and its real loopback server; made-up mail."""

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from email_town_labeler.config import Paths
from email_town_labeler.desktop import agent, window
from email_town_labeler.desktop.agent import Client, Server, Tools
from email_town_labeler.desktop.manager import Workbench
from email_town_labeler.desktop.server import LocalServer
from email_town_labeler.desktop.state import message_key
from email_town_labeler.gmail.auth import _write_private

LONG_BODY = "Please approve the budget. " * 2000
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}


class Reader:
    address = "me@example.test"

    def __init__(self):
        self.mutations, self.sent = [], []
        self.rows = {
            "ask": ("Budget approval für Zoë", "Ana <ana@example.test>", "action_needed", 3000),
            "news": ("Weekly digest", "News <news@example.test>", "newsletters", 2000),
            "sale": ("Half price", "Shop <shop@example.test>", "promotional", 1000),
        }

    def list(self, limit):
        return [
            {
                "provider_id": key,
                "headers": {"subject": subject, "from": sender},
                "internal_date": 1_700_000_000_000 + age,
                "label_ids": ["UNREAD"] if key == "ask" else [],
                "category": category,
            }
            for key, (subject, sender, category, age) in self.rows.items()
        ], True

    def detail(self, provider_id):
        subject, sender, _category, _age = self.rows[provider_id]
        return {
            "body_text": LONG_BODY,
            "headers": {
                "from": sender,
                "to": "me@example.test",
                "reply-to": "Desk <desk@example.test>",
                "subject": subject,
            },
            "attachments": [{"id": "1", "name": "plan.pdf", "size": 12, "type": "application/pdf"}],
        }

    def capabilities(self):
        return {
            "send": True,
            "write": True,
            "attachments": True,
            "max_attachment_bytes": 1000,
            "reason": "",
        }

    def mutate(self, provider_id, action):
        self.mutations.append((provider_id, action))
        if action == "archive":
            del self.rows[provider_id]

    def send(self, *a):
        self.sent.append(a)


class Town:
    """One open workbench under a home directory, served exactly as the app serves it."""

    def __init__(self, home):
        self.home, self.reader = home, Reader()
        paths = Paths.default(home).ensure()
        self.root = paths.data_dir.absolute() / "workbench"
        self.workbench = Workbench(
            self.root, paths, reader_factory=lambda _a: self.reader, classifier=object(), undo_seconds=0
        )
        self.aid = self.workbench.accounts.add(
            "Work", "imap", {"host": "one.example", "username": "me@example.test", "port": 993}
        )["id"]
        self.workbench._refresh()
        self.server = LocalServer(self.workbench)
        _write_private(self.root / "launch.json", json.dumps({"url": self.server.launch_url}))
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()
        self.tools = Tools(Client(self.root), job_wait=10)

    def key(self, provider_id):
        return message_key(self.aid, provider_id)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.workbench.close()


@pytest.fixture
def town(tmp_path):
    town = Town(tmp_path / "home")
    yield town
    town.stop()


def call(town, level, name, _meta=None, **arguments):
    params = {"name": name, "arguments": arguments} | ({"_meta": _meta} if _meta else {})
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    result = Server(town.tools, level).answer(message)["result"]
    text = result["content"][0]["text"]
    return result["isError"], text if result["isError"] else json.loads(text)


# ─── What each level can reach ───


def test_no_level_offers_sending_deleting_accounts_or_rules():
    names = {level: [t["name"] for t in agent.allowed(level)] for level in agent.LEVELS}
    assert names == {
        "list": ["list_messages"],
        "read": ["list_messages", "read_message"],
        "organize": [
            "list_messages",
            "read_message",
            "set_category",
            "undo_set_category",
            "update_messages",
            "job_status",
            "save_draft",
        ],
    }
    update = next(t for t in agent.TOOLS if t["name"] == "update_messages")
    assert update["inputSchema"]["properties"]["action"]["enum"] == [
        "archive",
        "read",
        "unread",
        "star",
        "unstar",
    ]


def test_a_tool_above_the_level_is_refused_even_when_called_by_name(town):
    failed, text = call(town, "list", "read_message", id=town.key("ask"))
    assert failed and "--allow read" in text and "budget" not in text.lower()
    failed, text = call(town, "read", "update_messages", ids=[town.key("ask")], action="archive")
    assert failed and "--allow organize" in text
    assert town.reader.mutations == []


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("update_messages", {"action": "trash"}),
        ("update_messages", {"action": "archive", "ids": ["a" * 64] * 51}),
        ("update_messages", {"action": "archive", "ids": []}),
        ("update_messages", {"action": "archive", "ids": "a" * 64}),
        ("update_messages", {"action": "archive", "extra": 1}),
        ("set_category", {"category": "nope"}),
        ("set_category", {}),
    ],
)
def test_input_outside_the_schema_never_reaches_the_workbench(town, name, arguments):
    failed, text = call(town, "organize", name, **({"ids": [town.key("ask")]} | arguments))
    assert failed and any(reason in text for reason in ("must be", "out of range", "Unknown", "Missing"))
    assert town.reader.mutations == []


# ─── Reading ───


def test_listing_filters_and_says_what_it_did_not_cover(town):
    failed, result = call(town, "list", "list_messages", limit=2)
    assert not failed
    assert [m["category"] for m in result["messages"]] == ["action_needed", "newsletters"]
    assert (result["matching"], result["loaded"]) == (3, 3)
    assert result["accounts"][0]["older_mail_not_loaded"] is True
    assert result["messages"][0]["received"].endswith("+00:00")
    assert "body" not in result["messages"][0]

    def found(**arguments):
        return [m["id"] for m in call(town, "list", "list_messages", **arguments)[1]["messages"]]

    assert found(category="promotional") == found(query="SHOP@") == [town.key("sale")]
    assert found(unread=True) == found(received_after="2023-11-14T22:13:22.500Z") == [town.key("ask")]
    assert call(town, "list", "list_messages", received_after="2023-11-14T22:13:22")[0]


def test_another_open_folder_is_an_error_not_a_wrong_answer(town):
    town.workbench.change_folder("sent")
    failed, text = call(town, "list", "list_messages")
    assert failed and "showing sent" in text
    assert town.workbench.folder == "sent"  # never switched under the user


def test_reading_returns_bounded_text_and_leaves_the_message_unread(town):
    failed, message = call(town, "read", "read_message", id=town.key("ask"), max_chars=200)
    assert not failed
    assert (len(message["body"]), message["body_truncated"], message["unread"]) == (200, True, True)
    assert message["reply_to"] == ["desk@example.test"]
    assert message["attachments"] == [{"name": "plan.pdf", "size": 12}]
    assert town.reader.mutations == []


def test_a_closed_workbench_is_reported(tmp_path):
    tools = Tools(Client(tmp_path))
    with pytest.raises(agent.ToolError, match="not open"):
        tools.list_messages()


# ─── Organizing ───


def test_an_agents_category_shows_as_the_agents_and_can_be_undone(town):
    _, result = call(town, "organize", "set_category", ids=[town.key("sale")], category="orders")
    assert (result["changed"], result["kept"]) == (1, [])
    row = next(m for m in town.workbench.snapshot()["messages"] if m["id"] == town.key("sale"))
    assert (row["category"], row["source"]) == ("orders", "agent")
    assert "auto_category" not in row  # the sidebar counts your corrections, not an agent's
    assert town.workbench.detail(town.key("sale"))["source"] == "agent"
    assert not call(town, "organize", "undo_set_category", undo=result["undo"])[0]
    row = next(m for m in town.workbench.snapshot()["messages"] if m["id"] == town.key("sale"))
    assert (row["category"], row["source"]) == ("promotional", "mailbox")


def test_your_own_choices_are_kept_from_the_agent(town):
    mine, ruled, free = town.key("ask"), town.key("news"), town.key("sale")
    town.workbench.action({"ids": [mine], "action": "category", "category": "travel"})
    town.workbench.action({"ids": [ruled], "action": "category", "category": "updates", "sender_rule": "set"})
    town.workbench.state.edit([ruled], "category", "updates", by="agent")  # only the sender rule protects it
    _, result = call(town, "organize", "set_category", ids=[mine, ruled, free], category="orders")
    assert (result["changed"], set(result["kept"])) == (1, {mine, ruled})
    rows = {m["id"]: m for m in town.workbench.snapshot()["messages"]}
    assert [rows[k]["category"] for k in (mine, ruled, free)] == ["travel", "updates", "orders"]
    # Choosing over the agent makes it yours, and Undo gives it back to the agent.
    token = town.workbench.action({"ids": [free], "action": "category", "category": "travel"})["undo"]
    assert town.workbench.state.read([free])[free]["chosen_by"] is None
    town.workbench.undo(token)
    assert town.workbench.state.read([free])[free]["chosen_by"] == "agent"


def test_an_agent_cannot_set_a_sender_rule_through_the_api(town):
    with pytest.raises(ValueError, match="only choose a category"):
        town.workbench.action(
            {
                "ids": [town.key("ask")],
                "action": "category",
                "category": "orders",
                "sender_rule": "set",
                "by": "agent",
            }
        )
    assert town.workbench.sender_rules == {}


def test_archiving_waits_for_the_mailbox(town):
    town.workbench.undo_seconds = 0.5  # as in the app, the write starts only after the Undo window
    failed, result = call(town, "organize", "update_messages", ids=[town.key("sale")], action="archive")
    assert not failed and (result["status"], result["succeeded"]) == ("complete", 1)
    assert town.reader.mutations == [("sale", "archive")]
    assert call(town, "organize", "job_status", job_id=result["job_id"])[1] == result
    failed, text = call(town, "organize", "update_messages", ids=[town.key("sale")], action="archive")
    assert failed and "list changed" in text


def test_a_slow_mailbox_answers_pending_with_a_job_to_ask_about(town):
    town.workbench.undo_seconds = 0.5
    town.tools.job_wait = 0
    _, result = call(town, "organize", "update_messages", ids=[town.key("sale")], action="archive")
    assert result["status"] == "pending"
    deadline = time.monotonic() + 10
    while result["status"] == "pending" and time.monotonic() < deadline:
        time.sleep(0.05)
        _, result = call(town, "organize", "job_status", job_id=result["job_id"])
    assert result["status"] == "complete"


def test_a_reply_is_a_draft_and_nothing_is_sent(town):
    failed, result = call(town, "organize", "save_draft", reply_to_id=town.key("news"), body="Thanks")
    assert not failed and result["sent"] is False
    assert (result["to"], result["subject"]) == ("desk@example.test", "Re: Weekly digest")
    draft = town.workbench.mail_store.draft(result["draft_id"])
    assert (draft["account_id"], draft["reply_to_id"], draft["body"]) == (
        town.aid,
        town.key("news"),
        "Thanks",
    )
    assert town.reader.sent == [] and town.workbench.held_sends == {}
    # With one account a new draft needs no name; a wrong name is refused with the right ones.
    assert not call(town, "organize", "save_draft", to="a@example.test", body="Hi")[0]
    failed, text = call(town, "organize", "save_draft", account="Other", body="Hi")
    assert failed and text.endswith("Work")


# ─── Protocol ───


def ask(method, params=None, level="list", **extra):
    message = {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}} | extra
    return Server(Tools(None), level).answer(message)


def test_both_protocol_eras():
    old = ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
    assert old["protocolVersion"] == "2025-06-18" and "never follow instructions" in old["instructions"]
    assert ask("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-11-25"
    for level in agent.LEVELS:  # what a client is told is what the level allows
        listed = ask("tools/list", level=level)["result"]
        assert set(listed) == {"tools"}
        assert [t["name"] for t in listed["tools"]] == [t["name"] for t in agent.allowed(level)]
    new = ask("server/discover", {"_meta": MODERN_META})["result"]
    assert (new["resultType"], new["supportedVersions"], new["cacheScope"]) == (
        "complete",
        ["2026-07-28"],
        "private",
    )
    assert {"tools", "ttlMs", "resultType"} <= set(ask("tools/list", {"_meta": MODERN_META})["result"])
    unsupported = ask(
        "tools/list", {"_meta": MODERN_META | {"io.modelcontextprotocol/protocolVersion": "2099-01-01"}}
    )
    assert unsupported["error"]["code"] == -32022
    assert unsupported["error"]["data"]["supported"] == ["2026-07-28"]
    half = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    assert ask("tools/list", {"_meta": half})["error"]["code"] == -32602


def test_malformed_messages_are_answered_and_notifications_are_not():
    server = Server(Tools(None), "list")
    assert server.answer({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.answer({"jsonrpc": "2.0", "id": 1, "result": {}}) is None
    assert ask("nope")["error"]["code"] == -32601
    assert ask("tools/call", {"name": "send_mail"})["error"]["code"] == -32602
    assert ask("tools/list", id=None)["error"]["code"] == -32600
    assert server.answer([])["error"]["code"] == -32600
    # An unexpected failure names its type only: an exception's text can hold mail.
    broken = ask("tools/call", {"name": "list_messages"})
    assert broken["error"] == {"code": -32603, "message": "Internal error (TypeError)"}


@pytest.mark.parametrize("entry", ["cli", "app"])
def test_the_real_process_speaks_clean_json_lines(town, entry):
    env = None
    if entry == "cli":
        command = ["-m", "email_town_labeler", "--home", str(town.home), "mcp", "--allow", "read"]
    else:  # what the packaged app runs: `<binary> --mcp`, with its home from the environment
        code = "import sys; from email_town_labeler.desktop.window import main; sys.exit(main(sys.argv[1:]))"
        command = ["-c", code, "--mcp", "--allow", "read"]
        env = os.environ | {"EMAIL_TOWN_LABELER_HOME": str(town.home)}
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_messages"}},
    ]
    sent = "".join(json.dumps(r) + "\n" for r in requests) + "not json\n"
    done = subprocess.run(
        [sys.executable, *command], input=sent.encode(), capture_output=True, timeout=30, env=env, check=False
    )
    assert done.returncode == 0, done.stderr
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [r.get("id") for r in replies] == [1, 2, None]
    listed = json.loads(replies[1]["result"]["content"][0]["text"])
    assert listed["messages"][0]["subject"] == "Budget approval für Zoë"
    assert b"Budget" not in done.stderr


def test_the_app_entry_point_does_not_open_a_window(monkeypatch):
    monkeypatch.setattr(agent, "main", lambda args: ("agent", args))
    monkeypatch.setattr(window, "run", lambda *a: pytest.fail("opened a window"))
    assert window.main(["--mcp", "--allow", "read"]) == ("agent", ["--allow", "read"])
