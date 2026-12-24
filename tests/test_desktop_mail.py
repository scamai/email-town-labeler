"""Mail-client failure paths use synthetic providers; never send or modify real mail."""

import base64
import json
import logging
import re
import threading
import time
import uuid
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace

import pytest

from email_town_labeler.desktop import providers
from email_town_labeler.desktop.accounts import imap_settings
from email_town_labeler.desktop.mail import MailStore, compose_data, mime_details, mime_message
from email_town_labeler.desktop.server import LocalServer
from tests.test_desktop_manager import FakeReader, _record, _workbench
from tests.test_desktop_server import request


def composition(**kw):
    return {
        "account_id": "account",
        "to": "Recipient <recipient@example.test>",
        "cc": "",
        "bcc": "hidden@example.test",
        "subject": "Fixture",
        "body": "Hello",
        "attachments": [
            {
                "name": "note.txt",
                "type": "text/plain",
                "data": base64.b64encode(b"fixture attachment").decode(),
            }
        ],
        **kw,
    }


@pytest.mark.parametrize(
    "field,value",
    [
        ("to", "a@example.test\r\nBcc: stolen@example.test"),
        ("subject", "bad\nheader"),
        ("to", "broken"),
        ("body", 5),
        ("attachments", [{"name": "x", "data": "not-base64!"}]),
        ("reply_to_id", "not-a-message"),
        ("attachments", [{}] * 21),
    ],
)
def test_compose_rejects_invalid_input(field, value):
    with pytest.raises(ValueError):
        compose_data(composition(**{field: value}))


def test_mime_bcc_envelope_only_and_reply_headers_and_attachments():
    data = compose_data(composition())
    msg = mime_message(
        data,
        "owner@example.test",
        {"headers": {"message-id": "<parent@example.test>", "references": "<older@example.test>"}},
    )
    parsed = BytesParser(policy=policy.default).parsebytes(msg.as_bytes())
    assert "Bcc" not in parsed and parsed["In-Reply-To"] == "<parent@example.test>"
    assert "<older@example.test>" in parsed["References"]
    assert next(parsed.iter_attachments()).get_payload(decode=True) == b"fixture attachment"
    assert mime_details(parsed)["attachments"][0]["name"] == "note.txt"
    with pytest.raises(ValueError, match="limit"):
        compose_data(composition(), max_bytes=2)


def test_durable_drafts_and_send_receipts_survive_restart(tmp_path):
    store = MailStore(tmp_path)
    draft = store.save_draft(composition())
    assert store.draft(draft["id"])["attachments"][0]["name"] == "note.txt"
    key = uuid.uuid4().hex
    assert store.reserve(key, {"synthetic": 1})
    assert not store.reserve(key, {"synthetic": 1})
    with pytest.raises(ValueError, match="different"):
        store.reserve(key, {"synthetic": 2})
    restarted = MailStore(tmp_path)
    assert restarted.receipt(key)["status"] == "unknown"
    assert restarted.drafts()["drafts"][0]["id"] == draft["id"]
    restarted.delete_draft(draft["id"])
    assert not restarted.drafts()["drafts"]


class MailReader(FakeReader):
    address = "owner@example.test"

    def __init__(self, records, *, fail_write=False, fail_send=False):
        super().__init__(records)
        self.writes, self.sent = [], []
        self.fail_write, self.fail_send = fail_write, fail_send

    def capabilities(self):
        return {
            "write": True,
            "send": True,
            "attachments": True,
            "max_attachment_bytes": 1024 * 1024,
            "reason": "",
        }

    def mutate(self, mid, action):
        self.writes.append((mid, action))
        if self.fail_write:
            raise providers.ProviderError("Fixture failure")
        if action in ("trash", "archive", "restore"):
            self.records = [r for r in self.records if r["provider_id"] != mid]

    def send(self, data, original):
        self.sent.append((data, original))
        if self.fail_send:
            raise TimeoutError("private transport details")
        return {"message": "Fixture accepted"}

    def attachment(self, mid, aid):
        return {"name": "test\r\nbad.txt"}, b"fixture"


def finished(w, key):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        result = w.mail_store.receipt(key)
        if result["status"] != "pending":
            return result
        time.sleep(0.01)
    pytest.fail("mail operation did not finish")


def setup_mail(tmp_path):
    w, readers, first, second = _workbench(tmp_path)
    readers[first] = MailReader([_record("same")])
    readers[second] = MailReader([_record("same")])
    w._refresh()
    # Fixture operations do not need another classifier/poll thread.
    w.refresh = lambda **kwargs: None
    return w, readers, first, second


def test_multiaccount_partial_result_and_duplicate_request_do_not_repeat(tmp_path):
    w, readers, first, second = setup_mail(tmp_path)
    readers[second].fail_write = True
    ids = [m["id"] for m in w.snapshot()["messages"]]
    data = {"request_id": uuid.uuid4().hex, "ids": ids, "action": "trash"}
    job = w.mail_action(data)
    result = finished(w, job["job_id"])
    assert result["status"] == "partial" and len(result["succeeded"]) == len(result["failed"]) == 1
    assert w.mail_action(data) == job
    assert len(readers[first].writes) == len(readers[second].writes) == 1
    assert len(w.snapshot()["messages"]) == 1
    w.close()


def test_send_timeout_retains_draft_and_never_auto_resends(tmp_path):
    w, readers, first, second = setup_mail(tmp_path)
    readers[first].fail_send = True
    draft = w.mail_store.save_draft(composition(account_id=first))
    data = composition(account_id=first, request_id=uuid.uuid4().hex, draft_id=draft["id"])
    key = w.send_mail(data)["job_id"]
    assert finished(w, key)["status"] == "unknown"
    assert w.mail_store.draft(draft["id"])
    w.send_mail(data)
    assert len(readers[first].sent) == 1 and not readers[second].sent
    assert "private transport" not in json.dumps(w.mail_store.receipt(key))
    w.close()


def test_cross_account_reply_rejected_before_any_send(tmp_path):
    w, readers, first, second = setup_mail(tmp_path)
    parent = next(m["id"] for m in w.snapshot()["messages"] if m["account_id"] == first)
    with pytest.raises(ValueError, match="account"):
        w.send_mail(composition(account_id=second, reply_to_id=parent, request_id=uuid.uuid4().hex))
    assert not readers[first].sent and not readers[second].sent
    w.close()


def test_folder_switch_drops_stale_refresh_before_publishing(tmp_path):
    w, readers, first, _second = setup_mail(tmp_path)
    started, release = threading.Event(), threading.Event()

    def delayed(limit):
        started.set()
        assert release.wait(3)
        return [_record("stale")], False

    readers[first].list = delayed
    thread = threading.Thread(target=w._account, args=(w.accounts.get(first),))
    thread.start()
    assert started.wait(3)
    w.change_folder("trash")
    release.set()
    thread.join(3)
    assert not w.snapshot()["messages"] and w.refresh_again
    w.close()


def test_new_routes_enforce_auth_origin_download_safety_and_drafts(tmp_path):
    w, _readers, first, _second = setup_mail(tmp_path)
    server = LocalServer(w)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        data = composition(account_id=first)
        assert request(server, "/api/send", method="POST", data=data)[0] == 401
        assert (
            request(server, "/api/draft", method="POST", data=data, auth=True, headers={"Origin": "null"})[0]
            == 403
        )
        status, _, raw = request(server, "/api/draft", method="POST", data=data, auth=True)
        assert status == 200
        draft_id = json.loads(raw)["id"]
        assert request(server, "/api/draft?id=" + draft_id, auth=True)[0] == 200
        assert request(server, "/api/draft?id=" + draft_id)[0] == 401
        key = w.snapshot()["messages"][0]["id"]
        status, headers, raw = request(server, f"/api/attachment?id={key}&attachment_id=x", auth=True)
        assert status == 200 and raw == b"fixture"
        assert headers["Content-Type"] == "application/octet-stream"
        assert headers["Content-Disposition"] == "attachment; filename*=UTF-8''attachment"
        assert request(server, "/mail.js")[0] == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        w.close()


class API:
    def __init__(self):
        self.calls = []

    def users(self):
        return self

    def messages(self):
        return self

    def __getattr__(self, method):
        def call(**kw):
            self.calls.append((method, kw))
            return SimpleNamespace(execute=lambda **opts: {"id": "fixture"})

        return call


def test_gmail_send_and_safe_trash_use_expected_api_without_retries():
    api = API()
    r = providers.GmailReader.__new__(providers.GmailReader)
    r.scopes = {"https://www.googleapis.com/auth/gmail.modify"}
    r.client = SimpleNamespace(service=api)
    r.write = lambda path, payload: api.calls.append((path, {"body": payload})) or {}
    r.address, r.identity, r.cache = "owner@example.test", "account", {"m": {}}
    r.send(
        compose_data(composition()), {"thread_id": "thread", "headers": {"message-id": "<x@example.test>"}}
    )
    payload = api.calls[0][1]["body"]
    mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(payload["raw"]))
    assert mime["Bcc"] == "hidden@example.test" and payload["threadId"] == "thread"
    r.mutate("account:m", "trash")
    assert api.calls[-1] == ("messages/m/trash", {"body": {}})
    # Put back: a message in no loaded list any more, but only this mailbox's, and only for restore.
    r.mutate("account:gone", "restore")
    assert [c[0] for c in api.calls[-2:]] == ["messages/gone/untrash", "messages/gone/modify"]
    for stranger, action in (("account:gone", "trash"), ("other:m", "restore")):
        with pytest.raises(providers.ProviderError):
            r.mutate(stranger, action)
    assert not any(name == "delete" for name, _ in api.calls)
    r.scopes = {"https://www.googleapis.com/auth/gmail.readonly"}
    with pytest.raises(providers.ProviderError, match="Reconnect"):
        r.send(compose_data(composition()))


def test_microsoft_permissions_and_native_reply_sequence(tmp_path):
    token = tmp_path / "token.json"
    token.write_text(json.dumps({"scope": "Mail.ReadWrite Mail.Send"}))
    r = providers.MicrosoftReader({"token_path": str(token)})
    r.cache, r.identity = {"original": {}}, "account"
    calls = []
    r.write = lambda path, payload, method="POST": calls.append((path, payload, method)) or {"id": "draft"}
    r.send(compose_data(composition()), {"provider_id": "account:original"})
    assert [c[0] for c in calls] == [
        "messages/original/createReply",
        "messages/draft",
        "messages/draft/attachments",
        "messages/draft/send",
    ]
    assert calls[1][1]["bccRecipients"] == [{"emailAddress": {"address": "hidden@example.test"}}]
    token.write_text(json.dumps({"scope": "Mail.Read"}))
    assert not r.capabilities()["send"] and not r.capabilities()["write"]


class IMAPWrite:
    def __init__(self, *, move=True):
        self.capabilities = (b"IMAP4rev1", b"MOVE") if move else (b"IMAP4rev1",)
        self.calls = []

    def list(self):
        return "OK", [b'(\\Trash) "/" "Deleted Messages"', b'(\\Sent) "/" "Sent Messages"']

    def uid(self, *args):
        self.calls.append(args)
        return "OK", []

    def logout(self):
        pass


def test_imap_safe_uid_move_never_expunges_other_mail(monkeypatch):
    r = providers.ImapReader({"id": "a", "settings": {}})
    r.validity, r.ids = "7", {"2"}
    conn = IMAPWrite()
    monkeypatch.setattr(r, "connect", lambda **kw: (conn, "7"))
    r.mutate("7:2", "trash")
    assert conn.calls == [("MOVE", "2", b'"Deleted Messages"')]
    conn.capabilities = (b"IMAP4rev1",)
    with pytest.raises(providers.ProviderError, match="safe UID MOVE"):
        r.mutate("7:2", "trash")
    assert len(conn.calls) == 1
    monkeypatch.setattr(r, "connect", lambda **kw: (conn, "8"))
    with pytest.raises(providers.ProviderError, match="rebuilt"):
        r.mutate("7:2", "read")
    assert len(conn.calls) == 1


def test_smtp_starttls_bcc_and_sent_copy_failure_does_not_resend(monkeypatch):
    calls = []

    class SMTP:
        def __init__(self, *args, **kwargs):
            calls.append("connect")

        def ehlo(self):
            calls.append("ehlo")

        def starttls(self, context):
            calls.append("tls")

        def login(self, user, password):
            calls.append("login")

        def sendmail(self, sender, recipients, raw):
            calls.append("send")
            assert "hidden@example.test" in recipients and b"Bcc:" not in raw
            return {}

        def quit(self):
            calls.append("quit")

    monkeypatch.setattr(providers.smtplib, "SMTP", SMTP)
    monkeypatch.setattr(providers, "password_store", lambda *_: "synthetic")
    settings = imap_settings(
        {"host": "imap.example.test", "username": "owner@example.test", "smtp_host": "smtp.example.test"}
    )
    r = providers.ImapReader({"id": "a", "settings": settings})
    monkeypatch.setattr(r, "connect", lambda: (_ for _ in ()).throw(OSError("fixture")))
    result = r.send(compose_data(composition()))
    assert calls == ["connect", "ehlo", "tls", "ehlo", "login", "send", "quit"]
    assert "Do not resend" in result["message"]
    with pytest.raises(ValueError, match="TLS"):
        imap_settings({**settings, "smtp_security": "none"})


def test_gmail_write_transport_does_not_retry_an_accepted_post_with_lost_response(monkeypatch):
    """Observe the write boundary, not Google's configurable outer retry count."""
    import http.client

    r = providers.GmailReader.__new__(providers.GmailReader)
    r.credentials = SimpleNamespace(valid=True, token="synthetic")
    calls = []

    class OneShot:
        def open(self, request, timeout):
            calls.append(request)
            raise http.client.RemoteDisconnected("response lost after acceptance")

    monkeypatch.setattr(providers, "build_opener", lambda *_: OneShot())
    with pytest.raises(http.client.RemoteDisconnected):
        r.write("messages/send", {"raw": "fixture"})
    assert len(calls) == 1
    assert calls[0].get_method() == "POST"
    assert calls[0].full_url == "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"


def test_partial_send_keeps_draft_and_identifies_rejected_recipient(tmp_path):
    w, readers, first, _second = setup_mail(tmp_path)
    readers[first].send = lambda data, original: {
        "status": "partial",
        "accepted": ["ok@example.test"],
        "refused": ["bad@example.test"],
        "message": "Only some recipients accepted",
    }
    data = composition(account_id=first)
    draft = w.mail_store.save_draft(data)
    key = w.send_mail({**data, "draft_id": draft["id"], "request_id": uuid.uuid4().hex})["job_id"]
    result = finished(w, key)
    assert result["status"] == "partial"
    assert result["failed"][0]["id"] == "bad@example.test"
    assert result["succeeded"] == ["ok@example.test"]
    assert w.mail_store.draft(draft["id"])
    w.close()


def test_atomic_draft_cleanup_preserves_newer_edits(tmp_path):
    store = MailStore(tmp_path)
    old = compose_data(composition())
    key = store.save_draft(old)["id"]
    store.save_draft({**old, "id": key, "body": "newer edits"})
    store.delete_matching_draft(key, old)
    assert store.draft(key)["body"] == "newer edits"
    store.delete_matching_draft(key, {**old, "body": "newer edits"})
    assert not store.drafts()["drafts"]


def test_provider_star_flags_survive_read_refresh():
    result = providers.MicrosoftReader.record(
        {
            "id": "fixture",
            "receivedDateTime": "2026-11-01T10:00:00Z",
            "isRead": True,
            "flag": {"flagStatus": "flagged"},
        }
    )
    assert result["label_ids"] == ["STARRED"]
    result = providers.ImapReader.parse(
        b"From: fixture@example.test\r\n\r\nfixture", "1", b"FLAGS (\\Seen \\Flagged)"
    )
    assert result["label_ids"] == ["STARRED"]


def test_reply_defaults_never_extract_addresses_from_display_names():
    from email_town_labeler.desktop.mail import recipient_headers

    result = recipient_headers(
        {
            "from": '"intruder@outside.test" <sender@inside.test>',
            "reply-to": "Reply (intruder@outside.test) <reply@inside.test>",
            "to": "Owner <owner@inside.test>",
        }
    )
    assert result["from"] == ["sender@inside.test"]
    assert result["reply-to"] == ["reply@inside.test"]
    assert result["to"] == ["owner@inside.test"]


def test_bulk_action_logs_where_its_time_went(tmp_path, caplog):
    w, _readers, _first, _second = setup_mail(tmp_path)
    ids = [m["id"] for m in w.snapshot()["messages"]]
    with caplog.at_level(logging.INFO, logger="email_town_labeler.desktop"):
        finished(
            w, w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "archive"})["job_id"]
        )
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("mail action")]
    assert len(lines) == 2, lines  # queued, then finished
    shorts = ",".join(i[:8] for i in ids)
    assert lines[0] == f"mail action archive queued: 2 message(s) {shorts}"
    assert re.fullmatch(
        rf"mail action archive: 2 messages, 2 ok \[{shorts}\], 0 failed \[\] in \d+ ms \(queued \d+ ms, "
        r"waiting for the account \d+ ms, provider calls \d+ ms, slowest call \d+ ms\)",
        lines[1],
    ), lines
    assert not any(i in line for i in ids for line in lines)  # key prefixes only, never whole keys
    w.close()


class GatedReader(MailReader):
    """Holds every provider write until the test opens the gate: an outbox still working."""

    def __init__(self, records, *, fail_actions=(), **kw):
        super().__init__(records, **kw)
        self.gate = threading.Event()
        self.fail_actions = set(fail_actions)
        self.started, self.release = {}, {}

    def sequence(self, *actions):
        self.started = {action: threading.Event() for action in actions}
        self.release = {action: threading.Event() for action in actions}

    def mutate(self, mid, action):
        if action in self.release:
            self.started[action].set()
            assert self.release[action].wait(3), f"{action} gate never opened"
        else:
            assert self.gate.wait(3), "gate never opened"
        if action in self.fail_actions:
            self.writes.append((mid, action))
            raise providers.ProviderError("Fixture failure")
        super().mutate(mid, action)


def setup_outbox(tmp_path, *, fail_write=False, fail_actions=()):
    w, readers, first, second = _workbench(tmp_path)
    records = [{**_record("a"), "label_ids": ["UNREAD"]}, _record("b")]
    readers[first] = GatedReader(records, fail_write=fail_write, fail_actions=fail_actions)
    readers[second] = MailReader([])
    w._refresh()
    w.refresh = lambda **kwargs: None
    ids = [m["id"] for m in w.snapshot()["messages"]]
    return w, readers[first], ids


def flag_request(w, key, action):
    return w.mail_action({"request_id": uuid.uuid4().hex, "ids": [key], "action": action})["job_id"]


def flag_state(w, key):
    row = next(m for m in w.snapshot()["messages"] if m["id"] == key)
    return row["unread"], row["starred"]


def release_writes(reader):
    reader.gate.set()
    for gate in reader.release.values():
        gate.set()


def test_outbox_keeps_different_field_overlays_across_a_stale_refresh(tmp_path):
    w, reader, ids = setup_outbox(tmp_path)
    key = ids[0]
    aid = w.messages[key]["account_id"]
    listed, release_list, published = threading.Event(), threading.Event(), threading.Event()

    def stale_list(limit):
        rows = [dict(r, label_ids=list(r["label_ids"])) for r in reader.records]
        listed.set()
        assert release_list.wait(3), "stale list gate never opened"
        return rows[:limit], len(rows) > limit

    touch = w._touch

    def touch_after_publish():
        touch()
        if listed.is_set() and w.account_status.get(aid, {}).get("status") == "classifying":
            published.set()

    reader.list = stale_list
    reader.sequence("read", "star")
    w._touch = touch_after_publish
    syncing = threading.Thread(target=w._refresh)
    try:
        syncing.start()
        assert listed.wait(3)
        first = flag_request(w, key, "read")
        second = flag_request(w, key, "star")
        assert flag_state(w, key) == (False, True)
        release_list.set()
        assert reader.started["read"].wait(3)
        assert published.wait(3)
        assert flag_state(w, key) == (False, True)

        reader.release["read"].set()
        assert reader.started["star"].wait(3)
        assert finished(w, first)["status"] == "complete"
        assert flag_state(w, key) == (False, True)
        assert [action for _mid, action in reader.writes] == ["read"]

        reader.release["star"].set()
        assert finished(w, second)["status"] == "complete"
        syncing.join(3)
        assert not syncing.is_alive()
        assert flag_state(w, key) == (False, True)
        assert [action for _mid, action in reader.writes] == ["read", "star"]
        assert w.pending_flags == {} and w.snapshot()["outbox"] == []
    finally:
        release_list.set()
        release_writes(reader)
        syncing.join(3)
        w.close()


@pytest.mark.parametrize("second_fails", [False, True])
@pytest.mark.parametrize(
    "first_action,second_action,field,first_value,second_value",
    [
        ("read", "unread", "unread", False, True),
        ("star", "unstar", "starred", True, False),
    ],
)
def test_outbox_same_field_keeps_latest_intent_until_it_finishes(
    tmp_path, first_action, second_action, field, first_value, second_value, second_fails
):
    w, reader, ids = setup_outbox(tmp_path, fail_actions={second_action} if second_fails else set())
    key = ids[0]
    reader.sequence(first_action, second_action)
    expected = {"unread": True, "starred": False, field: second_value}
    try:
        first = flag_request(w, key, first_action)
        assert reader.started[first_action].wait(3)
        second = flag_request(w, key, second_action)
        assert flag_state(w, key) == (expected["unread"], expected["starred"])

        reader.release[first_action].set()
        assert reader.started[second_action].wait(3)
        assert finished(w, first)["status"] == "complete"
        assert flag_state(w, key) == (expected["unread"], expected["starred"])

        reader.release[second_action].set()
        assert finished(w, second)["status"] == ("failed" if second_fails else "complete")
        expected[field] = first_value if second_fails else second_value
        assert flag_state(w, key) == (expected["unread"], expected["starred"])
        assert [action for _mid, action in reader.writes] == [first_action, second_action]
        assert w.pending_flags == {} and w.snapshot()["outbox"] == []
    finally:
        release_writes(reader)
        w.close()


@pytest.mark.parametrize("second_fails", [False, True])
def test_outbox_earlier_failure_preserves_later_overlay_and_final_truth(tmp_path, second_fails):
    failures = {"read"} | ({"star"} if second_fails else set())
    w, reader, ids = setup_outbox(tmp_path, fail_actions=failures)
    key = ids[0]
    reader.sequence("read", "star")
    try:
        first = flag_request(w, key, "read")
        assert reader.started["read"].wait(3)
        second = flag_request(w, key, "star")
        reader.release["read"].set()
        assert reader.started["star"].wait(3)
        assert finished(w, first)["status"] == "failed"
        assert flag_state(w, key) == (True, True)

        reader.release["star"].set()
        assert finished(w, second)["status"] == ("failed" if second_fails else "complete")
        assert flag_state(w, key) == (True, not second_fails)
        assert [action for _mid, action in reader.writes] == ["read", "star"]
        assert w.pending_flags == {} and w.snapshot()["outbox"] == []
    finally:
        release_writes(reader)
        w.close()


def test_bulk_action_hides_messages_at_once_and_reports_progress(tmp_path):
    w, reader, ids = setup_outbox(tmp_path)
    job = w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "archive"})
    snap = w.snapshot()  # the provider has written nothing yet
    assert reader.writes == []
    assert snap["messages"] == []
    assert [(j["action"], j["total"], j["done"]) for j in snap["outbox"]] == [("archive", 2, 0)]
    reader.gate.set()
    assert finished(w, job["job_id"])["status"] == "complete"
    snap = w.snapshot()
    assert snap["messages"] == [] and snap["outbox"] == []
    w.close()


def test_bulk_action_queues_behind_a_running_one_instead_of_refusing(tmp_path):
    w, reader, ids = setup_outbox(tmp_path)
    jobs = [
        w.mail_action({"request_id": uuid.uuid4().hex, "ids": [key], "action": "read"})["job_id"]
        for key in ids
    ] + [w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "star"})["job_id"]]
    rows = w.snapshot()["messages"]
    assert all(not r["unread"] and r["starred"] for r in rows)  # shown as the user asked, at once
    reader.gate.set()
    assert [finished(w, j)["status"] for j in jobs] == ["complete"] * 3
    assert [a for _m, a in reader.writes] == ["read", "read", "star", "star"]  # in the order asked
    w.close()


def test_failed_bulk_action_brings_the_message_back(tmp_path):
    w, reader, ids = setup_outbox(tmp_path, fail_write=True)
    job = w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "trash"})
    assert w.snapshot()["messages"] == []
    reader.gate.set()
    result = finished(w, job["job_id"])
    assert result["status"] == "failed" and len(result["failed"]) == 2
    snap = w.snapshot()
    assert sorted(m["id"] for m in snap["messages"]) == sorted(ids) and snap["outbox"] == []
    w.close()


def test_a_message_waiting_in_the_outbox_cannot_be_acted_on_again(tmp_path):
    w, reader, ids = setup_outbox(tmp_path)
    w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids[:1], "action": "archive"})
    with pytest.raises(ValueError, match="list changed"):
        w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids[:1], "action": "trash"})
    reader.gate.set()
    w.close()


# ─── Undo window for Archive and Trash ───


def test_archive_waits_out_the_undo_window_then_reaches_the_mailbox(tmp_path):
    w, reader, ids = setup_outbox(tmp_path)
    w.undo_seconds = 0.4
    reader.gate.set()
    job = w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "archive"})["job_id"]
    time.sleep(0.15)
    assert reader.writes == [] and w.snapshot()["messages"] == []  # hidden at once, not yet sent
    assert finished(w, job)["status"] == "complete"
    assert [a for _m, a in reader.writes] == ["archive", "archive"]
    w.close()


def test_undo_inside_the_window_sends_nothing_and_brings_the_rows_back(tmp_path):
    w, reader, ids = setup_outbox(tmp_path)
    w.undo_seconds = 5
    reader.gate.set()
    job = w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "trash"})["job_id"]
    assert w.snapshot()["messages"] == []
    assert w.mail_undo(job) == {"ok": True}
    assert sorted(m["id"] for m in w.snapshot()["messages"]) == sorted(ids)
    assert w.mail_store.receipt(job)["status"] == "cancelled"
    assert w.snapshot()["outbox"] == []
    time.sleep(0.2)
    assert reader.writes == []
    w.close()
    assert reader.writes == []  # quitting does not send what was undone


def test_undo_after_the_change_reached_the_mailbox_is_refused(tmp_path):
    w, reader, ids = setup_outbox(tmp_path)
    w.undo_seconds = 0
    reader.gate.set()
    job = w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "archive"})["job_id"]
    assert finished(w, job)["status"] == "complete"
    with pytest.raises(ValueError, match="Too late to undo"):
        w.mail_undo(job)
    w.close()


def test_quitting_inside_the_window_still_sends_the_change(tmp_path):
    w, reader, ids = setup_outbox(tmp_path)
    w.undo_seconds = 60
    reader.gate.set()
    job = w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "archive"})["job_id"]
    started = time.monotonic()
    w.close()
    assert time.monotonic() - started < 5
    assert [a for _m, a in reader.writes] == ["archive", "archive"]
    assert w.mail_store.receipt(job)["status"] == "complete"


def test_read_and_star_are_not_held_back(tmp_path):
    w, reader, ids = setup_outbox(tmp_path)
    w.undo_seconds = 60
    reader.gate.set()
    job = flag_request(w, ids[0], "read")
    assert finished(w, job)["status"] == "complete"
    with pytest.raises(ValueError, match="Too late to undo"):
        w.mail_undo(job)  # only Archive, Trash and Send have an undo window
    w.close()


# ─── Undo Send: a send waits out the same window before it reaches the provider ───


def held_send(tmp_path, seconds):
    w, readers, first, _second = setup_mail(tmp_path)
    w.undo_seconds = seconds
    data = composition(account_id=first)
    draft = w.mail_store.save_draft(data)
    key = w.send_mail({**data, "draft_id": draft["id"], "request_id": uuid.uuid4().hex})["job_id"]
    return w, readers[first], draft["id"], key


def test_send_waits_out_the_undo_window_then_reaches_the_provider(tmp_path):
    w, reader, draft_id, key = held_send(tmp_path, 0.4)
    time.sleep(0.15)
    assert reader.sent == [] and w.mail_store.receipt(key)["status"] == "pending"
    assert finished(w, key)["status"] == "complete"
    assert len(reader.sent) == 1
    with pytest.raises(ValueError):
        w.mail_store.draft(draft_id)  # a delivered send removes its draft
    w.close()


def test_undo_send_inside_the_window_sends_nothing_and_keeps_the_draft(tmp_path):
    w, reader, draft_id, key = held_send(tmp_path, 5)
    assert w.mail_undo(key) == {"ok": True}
    assert w.mail_store.receipt(key)["status"] == "cancelled"
    assert w.mail_store.draft(draft_id)["subject"] == "Fixture"
    time.sleep(0.2)
    w.close()
    assert reader.sent == []  # neither the woken thread nor quitting sends what was undone
    assert w.mail_slots.acquire(blocking=False)  # the send slot was given back


def test_undo_send_after_it_was_sent_is_refused(tmp_path):
    w, reader, _draft_id, key = held_send(tmp_path, 0)
    assert finished(w, key)["status"] == "complete"
    with pytest.raises(ValueError, match="Too late to undo"):
        w.mail_undo(key)
    assert len(reader.sent) == 1
    w.close()


def test_quitting_inside_the_window_still_sends_the_message(tmp_path):
    w, reader, _draft_id, key = held_send(tmp_path, 60)
    started = time.monotonic()
    w.close()
    assert time.monotonic() - started < 5
    assert len(reader.sent) == 1
    assert w.mail_store.receipt(key)["status"] == "complete"


def test_snapshot_tells_the_page_how_long_undo_lasts(tmp_path):
    w, _readers, _first, _second = setup_mail(tmp_path)
    w.undo_seconds = 2.5
    assert w.snapshot()["undo_seconds"] == 2.5
    w.close()


class CountingReader(MailReader):
    """Counts lists; each list and each write takes a little time, as a real mailbox does."""

    def __init__(self, records, **kw):
        super().__init__(records, **kw)
        self.lists = 0

    def list(self, limit):
        self.lists += 1
        time.sleep(0.005)
        return super().list(limit)

    def mutate(self, mid, action):
        time.sleep(0.005)
        super().mutate(mid, action)


def settle(w, deadline=5.0):
    end = time.monotonic() + deadline
    while (w.snapshot()["refreshing"] or w.outbox_jobs) and time.monotonic() < end:
        time.sleep(0.01)


def counting_mail(tmp_path, n=20, **kw):
    w, readers, first, second = _workbench(tmp_path)  # real refreshes, no undo window
    readers[first] = CountingReader([_record(f"m{i}") for i in range(n)], **kw)
    readers[second] = CountingReader([_record("other")])
    w._refresh()
    return w, readers[first], readers[second], first


def test_a_bulk_action_reads_the_list_again_once_not_once_per_message(tmp_path, caplog):
    """Each write made the list in flight stale, the stale list was thrown away and read again at once, and
    that list held the account lock the next write needed: one 53-message trash logged 94 lists and 47
    discards and spent 27 of its 45 s waiting for the account."""
    w, mine, other, first = counting_mail(tmp_path)
    before = mine.lists, other.lists
    ids = [m["id"] for m in w.snapshot()["messages"] if m["account_id"] == first]
    with caplog.at_level(logging.INFO, logger="email_town_labeler.desktop"):
        job = w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "trash"})["job_id"]
        for _ in range(3):  # the minute's check, and other refreshes, arriving while the trash runs
            w.refresh()
            time.sleep(0.02)
        assert finished(w, job)["status"] == "complete"
        settle(w)
    assert mine.lists - before[0] <= 5, mine.lists - before[0]  # one per refresh asked for, plus the last
    assert other.lists - before[1] <= 5
    assert caplog.text.count("loading again") <= 1, caplog.text
    assert not [m for m in w.snapshot()["messages"] if m["account_id"] == first]  # the last list is in
    w.close()


def test_a_successful_read_needs_no_new_list_but_a_failed_one_does(tmp_path):
    w, mine, other, first = counting_mail(tmp_path, n=2)
    key = next(m["id"] for m in w.snapshot()["messages"] if m["account_id"] == first)
    before = mine.lists, other.lists
    assert finished(w, flag_request(w, key, "star"))["status"] == "complete"
    settle(w)
    assert (mine.lists, other.lists) == before  # the row already shows it; nothing to read again
    mine.fail_write = True
    assert finished(w, flag_request(w, key, "unstar"))["status"] == "failed"
    settle(w)
    assert mine.lists == before[0] + 1  # the mailbox is read again to show what it really holds
    w.close()


def test_action_log_names_why_a_message_failed_and_how_long_it_queued(tmp_path, caplog):
    w, _mine, _other, first = counting_mail(tmp_path, n=2, fail_write=True)
    ids = [m["id"] for m in w.snapshot()["messages"] if m["account_id"] == first]
    with caplog.at_level(logging.INFO, logger="email_town_labeler.desktop"):
        finished(w, w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "read"})["job_id"])
        settle(w)

        def broken(*args, **kwargs):
            raise RuntimeError("private provider text")

        w._mutate_messages = broken
        job = w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids[:1], "action": "star"})["job_id"]
        assert finished(w, job)["status"] == "unknown"
    failed = ",".join(f"{k[:8]}:ProviderError" for k in ids)
    assert f"0 ok [], 2 failed [{failed}]" in caplog.text and "(queued " in caplog.text
    assert "mail action star: result unknown (RuntimeError)" in caplog.text
    assert "private provider text" not in caplog.text and "Fixture failure" not in caplog.text
    w.close()


def test_a_read_or_star_keeps_the_cached_body_and_trash_drops_it(tmp_path):
    w, _mine, _other, first = counting_mail(tmp_path, n=2)
    key = next(m["id"] for m in w.snapshot()["messages"] if m["account_id"] == first)
    w.detail(key)
    for action in ("read", "star", "unstar"):
        finished(w, flag_request(w, key, action))
        assert key in w.bodies, action  # opening it again needs no provider read
    finished(w, flag_request(w, key, "trash"))
    assert key not in w.bodies
    w.close()


def test_an_action_waiting_behind_another_logs_its_queue_time(tmp_path, caplog):
    """A mark-read behind a running bulk trash waited 42 s and its line said 'in 281 ms'."""
    w, reader, ids = setup_outbox(tmp_path)
    with caplog.at_level(logging.INFO, logger="email_town_labeler.desktop"):
        first = flag_request(w, ids[0], "star")  # held at the provider until the gate opens
        second = flag_request(w, ids[1], "star")
        time.sleep(0.3)
        release_writes(reader)
        finished(w, first), finished(w, second)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("mail action star: 1")]
    queued = [float(line.split("(queued ")[1].split(" ms")[0]) for line in lines]
    assert len(queued) == 2 and queued[0] < 100 and queued[1] >= 250, lines
    w.close()


def test_quitting_finishes_a_long_bulk_action_instead_of_cutting_it_off(tmp_path, monkeypatch, caplog):
    """A fixed 15 s wait on quit stopped a 102-message Trash after 46 (the owner's mailbox, 2026-11-21):
    the rest stayed in the inbox. Quitting now waits as long as messages keep finishing."""
    from email_town_labeler.desktop import manager as manager_module

    # Half the whole job below, so a wait counted from the start stops it; five writes long, so a busy CI
    # runner (a 300 ms window cut this off at 4 and 6 of 10 on 2026-12-08, run 48180534307) keeps going.
    monkeypatch.setattr(manager_module, "MAIL_STALL", 1.0)
    w, mine, _other, first = counting_mail(tmp_path, n=10)
    slow = mine.mutate
    # 10 x 200 ms = 2 s: each write outlasts a 50 ms check
    mine.mutate = lambda mid, action: (time.sleep(0.2), slow(mid, action))[1]
    ids = [m["id"] for m in w.snapshot()["messages"] if m["account_id"] == first]
    request = uuid.uuid4().hex
    w.mail_action({"request_id": request, "ids": ids, "action": "trash"})
    assert w.pending_mail() == 10
    with caplog.at_level(logging.INFO, logger="email_town_labeler.desktop"):
        w.close()
    assert [a for _m, a in mine.writes].count("trash") == 10
    assert w.mail_store.receipt(request)["status"] == "complete" and w.pending_mail() == 0
    assert "finishing 10 queued mail message(s) before stopping" in caplog.text
    assert "queued mail finished in" in caplog.text


def test_quitting_gives_up_only_when_nothing_finishes_for_the_stall_time(tmp_path, caplog):
    w, mine, _other, first = counting_mail(tmp_path, n=5)
    stuck = threading.Event()
    slow = mine.mutate

    def mutate(mid, action):
        if len(mine.writes) >= 2:
            assert stuck.wait(10)  # offline: this write never returns while the test watches
        slow(mid, action)

    mine.mutate = mutate
    ids = [m["id"] for m in w.snapshot()["messages"] if m["account_id"] == first]
    w.mail_action({"request_id": uuid.uuid4().hex, "ids": ids, "action": "trash"})
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="email_town_labeler.desktop"):
        left = w.finish_mail(stall=0.4)
    assert left == 3 and time.monotonic() - started < 5
    assert "stopping with 3 mail message(s) unfinished: none finished in 0 s" in caplog.text
    stuck.set()
    w.close()
