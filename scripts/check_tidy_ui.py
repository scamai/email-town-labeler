"""Tidy up in a real browser: sorted on this computer, then by Claude. Synthetic mail, and a stand-in for Claude.

Run: uv run --no-project --with-editable '.[dev]' --with playwright python scripts/check_tidy_ui.py [engine ...]

Engines: webkit (the macOS app's) and chromium, both by default; `chrome` uses the installed Google Chrome.
Checks what reaches the mailbox, not only what the page says. Prints the folder with captures to look at.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from email_town_labeler.config import Paths
from email_town_labeler.desktop import claude
from email_town_labeler.desktop.manager import Workbench
from email_town_labeler.desktop.server import LocalServer

NOW = int(time.time() * 1000)
ENGINES = ("webkit", "chromium", "chrome")
VIEWS = (("light", 1440), ("light", 1280), ("dark", 768), ("dark", 390))
FIXTURES = (
    [(f"b{i}", "Build Bot", "updates", f"Build {400 + i} passed") for i in range(12)]
    + [(f"p{i}", "Fixture Shop", "promotional", f"Offer {i}: 20% off lamps") for i in range(3)]
    + [
        ("o1", "Fixture Shop", "orders", "Your receipt"),
        ("n1", "Weekly Digest With A Rather Long Sender Name", "newsletters", "This week in fixtures"),
        ("r1", "Dana Example", "action_needed", "Thursday review"),
        ("r2", "Sam Sample", "action_needed", "Contract question"),
        ("r3", "Facilities", "unknown", "Lift maintenance on Friday"),
    ]
)
DRAFTS = {
    "Thursday review": "Hi Dana,\n\n3pm works. The deck is [final / not final].\n\nThanks,",
    "Contract question": "Hi Sam,\n\nYes, [by Friday].\n\nThanks,",
}
# What the stand-in for Claude answers, by sender.
SORTED = {
    "Dana Example": "reply",
    "Sam Sample": "reply",
    "Facilities": "do",
    "Sentry Fixture": "do",
    "Build Bot": "archive",
    "Weekly Digest With A Rather Long Sender Name": "know",
    "Fixture Shop": "trash",
}


class Mailbox:
    restores_by_id = True
    refuse = None  # an action the mailbox fails

    def __init__(self, account):
        self.address = "me@own.example"
        self.mail = [(*f, NOW - at * 60_000) for at, f in enumerate(FIXTURES)]
        self.folders = {f[0]: "inbox" for f in FIXTURES}
        self.sent = []

    def arrive(self, key, sender, category, subject):
        self.mail.append((key, sender, category, subject, int(time.time() * 1000) + 1000))
        self.folders[key] = "inbox"

    def capabilities(self):
        return {"send": True, "write": True, "attachments": False, "max_attachment_bytes": 1000, "reason": ""}

    def list(self, limit, folder="inbox"):
        return [
            {
                "provider_id": key,
                "headers": {
                    "subject": subject,
                    "from": f"{sender} <{sender.split()[0].lower()}@example.test>",
                },
                "internal_date": at,
                "category": category,
                "label_ids": ["UNREAD"],
            }
            for key, sender, category, subject, at in self.mail
            if self.folders[key] == folder
        ][:limit], False

    def detail(self, provider_id):
        sender = next(m[1] for m in self.mail if m[0] == provider_id)
        address = f"{sender.split()[0].lower()}@example.test"
        return {
            "body_text": "Synthetic body.",
            "headers": {"from": f"{sender} <{address}>"},
            "attachments": [],
        }

    def mutate(self, provider_id, action):
        if action == self.refuse:
            raise OSError("offline")
        self.folders[provider_id] = {"restore": "inbox"}.get(action, action)

    def send(self, data, original=None):
        self.sent.append(data)
        return {"message": "Sent"}


def fake_ask(_system, data, *, timeout):
    if isinstance(data, dict):
        fake_ask.drafted.append(data["subject"])
        return json.dumps({"needs_reply": True, "why": "", "draft": DRAFTS.get(data["subject"], "Yes.")})
    if fake_ask.broken:
        raise claude.ClaudeError(
            "Claude could not answer. Check that Claude Code is signed in and has usage left"
        )
    return json.dumps(
        [
            {
                "n": i["n"],
                "to": SORTED[i["from"].split(" <")[0]],
                "what": f"About {i['subject'][:60]}",
                "sure": 5,
            }
            for i in data
        ]
    )


def where(mailbox, prefix):
    return {folder for key, folder in mailbox.folders.items() if key.startswith(prefix)}


def wait_for(check, what):
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, what
        time.sleep(0.05)


def fits(page, sections=2):
    """Nothing in the pane sticks out of its own column (the page clips it, so the page's width cannot tell)."""
    outside = page.evaluate(
        """() => [...document.querySelectorAll(".tidy-section")].flatMap((section) => {
          const box = section.getBoundingClientRect();
          return [...section.querySelectorAll("*")]
            .filter((n) => n.getBoundingClientRect().right > Math.min(box.right, innerWidth) + 1)
            .map((n) => n.className || n.tagName);
        })"""
    )
    assert page.locator(".tidy-section").count() == sections and not outside, outside


def this_computer(page, manager, mailbox, shot):
    groups = page.locator(".tidy-group")
    expect(groups).to_have_count(4)
    clean = page.locator("#tidyClean")
    expect(clean).to_have_text("Clean up 16 messages")
    fits(page)
    shot("1-off")

    # Nothing happens to the hidden list from the keyboard.
    page.keyboard.press("e")
    assert not manager.outbox_jobs

    # Change one choice, clean up, take it back: nothing reached the mailbox.
    bot = groups.filter(has_text="Build Bot")
    bot.get_by_role("button", name="Trash").click()
    expect(page.locator(".tidy-section").first).to_contain_text("15 to Trash · 1 to Archive")
    clean.click()
    expect(page.locator("#toast")).to_contain_text("Cleaned up 16 messages")
    page.locator("#toast button").click()
    expect(page.locator("#toast")).to_contain_text("Undone")
    expect(groups).to_have_count(4)
    assert set(mailbox.folders.values()) == {"inbox"}, mailbox.folders
    expect(bot).to_contain_text("12 messages")

    # Turn on automatic archiving for one sender, before clearing it out.
    digest = groups.filter(has_text="Weekly Digest")
    digest.get_by_label("Archive new ones automatically").check()
    expect(page.locator(".tidy-section").first).to_contain_text("Newsletters · 0 so far")
    expect(digest.get_by_label("Archive new ones automatically")).to_be_checked()
    fits(page)
    shot("1b-auto")

    # Clean up for real: exactly the approved mail moved.
    clean.click()
    wait_for(lambda: where(mailbox, "b") == {"trash"} and where(mailbox, "n") == {"archive"}, "cleanup")
    assert where(mailbox, "p") == {"trash"} and where(mailbox, "o") == {"inbox"}
    assert where(mailbox, "r") == {"inbox"}
    expect(groups).to_have_count(1)
    assert "trash" in manager.state.tidy_choices().values()

    # New mail from that sender leaves by itself; the list says so, and Stop ends it.
    mailbox.arrive("n9", "Weekly Digest With A Rather Long Sender Name", "newsletters", "Next week")
    manager.refresh()
    wait_for(lambda: mailbox.folders["n9"] == "archive", "automatic archive")
    expect(page.locator(".tidy-section").first).to_contain_text("Newsletters · 1 so far")
    page.get_by_role("button", name="Stop archiving Newsletters").click()
    expect(page.locator(".tidy-section").first).not_to_contain_text("so far")
    assert not manager.state.auto_archive()

    # Answer one, set the other aside.
    page.locator(".tidy-reply").filter(has_text="Dana").get_by_role(
        "button", name="Reply", exact=True
    ).click()
    body = page.locator("#composeBody")
    expect(body).to_have_value(re.compile(r"> Synthetic body\."))
    body.fill("3pm works. " + body.input_value())
    page.locator("#sendButton").click()
    wait_for(lambda: mailbox.sent, "send")
    assert mailbox.sent[0]["to"] == "dana@example.test"
    expect(page.locator(".tidy-reply")).to_have_count(2)
    page.locator(".tidy-reply").filter(has_text="Sam").get_by_role("button", name="No reply needed").click()
    expect(page.locator(".tidy-reply")).to_have_count(1)
    assert mailbox.folders["r2"] == "inbox"


def by_claude(page, manager, mailbox, shot):
    # Choosing Claude first says what it gets; until then nothing is sent or moved.
    for n in range(3):
        mailbox.arrive(f"s{n}", "Sentry Fixture", "updates", f"Fixture error {n}")
    manager._refresh()
    page.locator("[data-tidy-mode=claude]").click()
    expect(page.locator(".tidy-offer")).to_contain_text("That goes to Anthropic")
    shot("1-ask")
    page.get_by_role("button", name="Not now").click()
    expect(page.locator("#tidyClean")).to_be_visible()
    assert manager.prefs["sorting"] == "local" and set(mailbox.folders.values()) == {"inbox"}

    # Claude fails: the page says so, nothing moved, and trying again works.
    fake_ask.broken = True
    page.locator("[data-tidy-mode=claude]").click()
    page.locator("#sortingOn").click()
    expect(page.locator(".sorted-status")).to_contain_text("signed in")
    assert set(mailbox.folders.values()) == {"inbox"}
    fake_ask.broken = False
    page.get_by_role("button", name="Try again").click()

    # What needs you: replies with drafts first, the three alike as one entry.
    needs, tabs = page.locator(".sorted-need"), page.locator(".sorted-tabs .segment")
    expect(needs).to_have_count(4)
    expect(page.locator(".tidy-draft")).to_have_count(2)
    expect(needs.nth(1)).to_contain_text("Contract question")
    alike = needs.filter(has_text="3 from Sentry Fixture")
    alike.get_by_role("button", name="Show").click()
    expect(alike.get_by_role("button", name="Open")).to_have_count(3)
    wait_for(lambda: where(mailbox, "b") == where(mailbox, "n") == {"archive"}, "archived by itself")
    assert where(mailbox, "p") == where(mailbox, "o") == where(mailbox, "r") == {"inbox"}
    expect(page.locator(".sorted-line")).to_have_count(1)
    expect(tabs.nth(0)).to_have_text("Needs you 6")
    fits(page)
    shot("2-needs")

    # Read what is worth knowing, once.
    page.get_by_role("button", name="Done reading").click()
    expect(page.locator(".sorted-line")).to_have_count(0)

    # Look over what was sorted away: one line per sender; open one, put one message back.
    tabs.nth(1).click()
    expect(tabs.nth(1)).to_have_text("Sorted away 16")
    lines = page.locator(".sorted-line")
    expect(lines).to_have_count(2)
    lines.nth(0).locator(".sorted-toggle").click()
    expect(lines.nth(0).locator(".sorted-items li")).to_have_count(12)
    fits(page)
    shot("3-sorted")
    lines.nth(0).get_by_role("button", name="Put back: Build 405 passed").click()
    expect(page.locator("#toast")).to_contain_text("New mail from Build Bot will stay in your Inbox")
    wait_for(lambda: mailbox.folders["b5"] == "inbox", "put back")
    assert where(mailbox, "b") == {"archive", "inbox"}
    expect(page.locator(".sorted-foot")).to_contain_text("Build Bot")
    page.locator("#toast button").click()
    expect(page.locator("#toast")).to_contain_text("still sorts new mail")
    expect(page.locator(".sorted-foot")).not_to_contain_text("Build Bot")

    # A put back the mailbox refuses says so and leaves the message listed.
    mailbox.refuse = "restore"
    page.get_by_role("button", name="Put back: Build 406 passed").click()
    expect(page.locator(".sorted-status")).to_contain_text("1 message could not be put back")
    expect(page.get_by_role("button", name="Put back: Build 406 passed")).to_be_enabled()
    assert mailbox.folders["b6"] == "archive"
    mailbox.refuse = None
    page.get_by_role("button", name="Put back: Build 406 passed").click()
    wait_for(lambda: mailbox.folders["b6"] == "inbox", "put back at the second try")
    expect(page.locator(".sorted-status")).to_have_count(0)

    # The keyboard goes from line to line.
    lines.nth(0).locator(".sorted-toggle").focus()
    page.keyboard.press("ArrowDown")
    expect(lines.nth(1).locator(".sorted-toggle")).to_be_focused()

    # Looked at: gone from the list, still there on request.
    page.get_by_role("button", name="All looks right").click()
    expect(lines).to_have_count(1)
    page.get_by_role("button", name="you already looked at").click()
    expect(lines).to_have_count(2)

    # Trash waits for the press, and Undo still works.
    assert where(mailbox, "p") == {"inbox"}
    page.locator("#sortedTrash").click()
    expect(page.locator("#toast")).to_contain_text("Moved to Trash 4 messages")
    page.locator("#toast button").click()
    expect(page.locator("#toast")).to_contain_text("Undone")
    assert where(mailbox, "p") == {"inbox"}
    page.locator("#sortedTrash").click()
    wait_for(lambda: where(mailbox, "p") == {"trash"}, "trash")

    # Edit a draft and send it; then archive what is done.
    tabs.nth(0).click()
    needs.filter(has_text="Dana").get_by_role("button", name="Edit and send").click()
    body = page.locator("#composeBody")
    expect(body).to_have_value(re.compile(r"^Hi Dana,[\s\S]*> Synthetic body\."))
    assert mailbox.sent == []
    body.fill(body.input_value().replace("[final / not final]", "final"))
    page.locator("#sendButton").click()
    wait_for(lambda: mailbox.sent, "send")
    assert "deck is final." in mailbox.sent[0]["body"]
    expect(needs).to_have_count(3)
    needs.filter(has_text="Lift maintenance").get_by_role("button", name="Archive").click()
    wait_for(lambda: mailbox.folders["r3"] == "archive", "archive what is done")
    assert len(mailbox.sent) == 1

    # Only the first 20 replies are drafted by themselves; the rest wait to be asked, and do not look busy.
    asked = len(fake_ask.drafted)
    for n in range(24):
        mailbox.arrive(f"q{n}", "Dana Example", "action_needed", f"Question {n}")
    manager._refresh()
    expect(needs).to_have_count(26)
    expect(page.get_by_role("button", name="Draft a reply")).to_have_count(4)
    expect(page.get_by_text("Claude is writing a draft")).to_have_count(0)
    assert len(fake_ask.drafted) - asked == 20
    page.get_by_role("button", name="Draft a reply").first.click()
    expect(page.get_by_role("button", name="Draft a reply")).to_have_count(3)
    records = len(manager.sorter.log.rows())

    # Back to this computer: the mail stays where it is, and so does the record of what Claude did.
    page.locator("[data-tidy-mode=local]").click()
    expect(page.locator("#tidyClean")).to_be_visible()
    page.locator("[data-tidy-mode=claude]").click()
    page.locator("#sortingOn").click()
    expect(tabs.nth(0)).to_be_visible()
    assert len(manager.sorter.log.rows()) == records and len(mailbox.sent) == 1


def flow(browser, out, engine, theme, width, steps):
    root = out / f"{engine}-{theme}-{width}-{steps.__name__}"
    paths = Paths.default(root / "home").ensure()
    paths.config_file.write_text('[model]\nref = "rules"\n')  # offline
    manager = Workbench(root / "workbench", paths, reader_factory=Mailbox, undo_seconds=1.5)
    manager.accounts.add("Fixture", "imap", {"host": "fixture", "username": "me@own.example", "port": 993})
    manager._refresh()
    mailbox = next(iter(manager.readers.values()))
    server = LocalServer(manager)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    page = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme).new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    shot = lambda name: page.screenshot(
        path=str(out / f"{engine}-{theme}-{width}-{steps.__name__}-{name}.png")
    )
    try:
        page.goto(server.launch_url)
        expect(page.locator(".message-row").first).to_be_visible()
        page.locator("#tidyButton").click()
        steps(page, manager, mailbox, shot)
        page.keyboard.press("Escape")
        expect(page.locator("#tidyPane")).to_be_hidden()
        assert not errors, errors
    finally:
        shot("last")
        page.context.close()
        server.shutdown()
        manager.close()
        server.server_close()


def main() -> int:
    engines = sys.argv[1:] or ["webkit", "chromium"]
    if unknown := set(engines) - set(ENGINES):
        print(f"unknown engine {sorted(unknown)}; choose from {', '.join(ENGINES)}")
        return 2
    fake_ask.broken, fake_ask.drafted = False, []
    claude.ask, claude.find_claude = fake_ask, lambda: "/fixture/claude"
    out, ran = Path(tempfile.mkdtemp(prefix="email-town-tidy-ui-")), 0
    with sync_playwright() as playwright:
        for engine in engines:
            browser = (
                playwright.chromium.launch(channel="chrome")
                if engine == "chrome"
                else getattr(playwright, engine).launch()
            )
            for theme, width in VIEWS:
                for steps in (this_computer, by_claude):
                    flow(browser, out, engine, theme, width, steps)
                    ran += 1
                    print(f"ok    {engine} {theme} {width} {steps.__name__}")
            browser.close()
    print(f"PASS  ran {ran}/{len(engines) * len(VIEWS) * 2} flows; captures in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
