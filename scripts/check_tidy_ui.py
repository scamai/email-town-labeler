"""Tidy up in a real browser: approve a cleanup, undo it, draft and send a reply. Synthetic mail, no Claude.

Run: uv run --no-project --with-editable '.[dev]' --with playwright python scripts/check_tidy_ui.py [engine ...]

Engines: webkit (the macOS app's) and chromium, both by default; `chrome` uses the installed Google Chrome.
Checks what reaches the mailbox, not only what the page says. Prints the folder with captures to look at.
"""

from __future__ import annotations

import re
import sys
import tempfile
import threading
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from email_town_labeler.config import Paths
from email_town_labeler.desktop import drafting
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
    "Thursday review": (
        True,
        "Move the review to 3pm",
        "Hi Dana,\n\n3pm works. The deck is [final / not final].\n\nThanks,",
    ),
    "Contract question": (True, "Can you sign by Friday", "Hi Sam,\n\nYes, [by Friday].\n\nThanks,"),
    "Lift maintenance on Friday": (False, "", ""),
}


class Mailbox:
    def __init__(self, account):
        self.address = "me@example.test"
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
        self.folders[provider_id] = {"restore": "inbox"}.get(action, action)

    def send(self, data, original=None):
        self.sent.append(data)
        return {"message": "Sent"}


def fake_draft(message):
    needs, why, draft = DRAFTS[message["subject"]]
    return {"needs_reply": needs, "why": why, "draft": draft}


def where(mailbox, prefix):
    return {folder for key, folder in mailbox.folders.items() if key.startswith(prefix)}


def wait_for(check, what):
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, what
        time.sleep(0.05)


def fits(page):
    """Nothing in the pane sticks out of its own column (the page clips it, so the page's width cannot tell)."""
    outside = page.evaluate(
        """() => [...document.querySelectorAll(".tidy-section")].flatMap((section) => {
          const box = section.getBoundingClientRect();
          return [...section.querySelectorAll("*")]
            .filter((n) => n.getBoundingClientRect().right > Math.min(box.right, innerWidth) + 1)
            .map((n) => n.className || n.tagName);
        })"""
    )
    assert page.locator(".tidy-section").count() == 2 and not outside, outside


def flow(browser, out, engine, theme, width):
    root = out / f"{engine}-{theme}-{width}"
    paths = Paths.default(root / "home").ensure()
    paths.config_file.write_text('[model]\nref = "rules"\n')  # offline
    manager = Workbench(root / "workbench", paths, reader_factory=Mailbox, undo_seconds=1.5)
    manager.accounts.add("Fixture", "imap", {"host": "fixture", "username": "me@example.test", "port": 993})
    manager._refresh()
    mailbox = next(iter(manager.readers.values()))
    server = LocalServer(manager)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    page = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme).new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    shot = lambda name: page.screenshot(path=str(out / f"{engine}-{theme}-{width}-{name}.png"))
    try:
        page.goto(server.launch_url)
        expect(page.locator(".message-row").first).to_be_visible()
        page.locator("#tidyButton").click()
        groups = page.locator(".tidy-group")
        expect(groups).to_have_count(4)
        clean = page.locator("#tidyClean")
        expect(clean).to_have_text("Clean up 16 messages")
        expect(page.locator(".tidy-draft")).to_have_count(0)  # drafting is off until asked for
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

        # Drafts, only after turning them on.
        page.locator("#tidyDraftingOn").click()
        expect(page.locator(".tidy-draft")).to_have_count(2)
        expect(page.locator(".tidy-rest")).to_contain_text("1 message without a question for you")
        fits(page)
        shot("2-drafts")

        # Edit and send: the reply goes to the sender with the edited words, and leaves the list.
        page.locator(".tidy-reply").filter(has_text="Dana").get_by_role(
            "button", name="Edit and send"
        ).click()
        body = page.locator("#composeBody")
        expect(body).to_have_value(re.compile(r"^Hi Dana,[\s\S]*> Synthetic body\."))
        shot("3-edit")
        assert mailbox.sent == []
        body.fill(body.input_value().replace("[final / not final]", "final"))
        page.locator("#sendButton").click()
        wait_for(lambda: mailbox.sent, "send")
        assert mailbox.sent[0]["to"] == "dana@example.test" and "deck is final." in mailbox.sent[0]["body"]
        expect(page.locator(".tidy-reply")).to_have_count(1)

        page.locator(".tidy-reply").get_by_role("button", name="No reply needed").click()
        expect(page.locator(".tidy-reply")).to_have_count(0)
        page.locator(".tidy-rest").get_by_role("button", name="Archive it").click()
        wait_for(lambda: mailbox.folders["r3"] == "archive", "archive the rest")
        assert len(mailbox.sent) == 1 and mailbox.folders["r2"] == "inbox"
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
    drafting.write, drafting.find_claude = fake_draft, lambda: "/fixture/claude"
    out, ran = Path(tempfile.mkdtemp(prefix="email-town-tidy-ui-")), 0
    with sync_playwright() as playwright:
        for engine in engines:
            browser = (
                playwright.chromium.launch(channel="chrome")
                if engine == "chrome"
                else getattr(playwright, engine).launch()
            )
            for theme, width in VIEWS:
                flow(browser, out, engine, theme, width)
                ran += 1
                print(f"ok    {engine} {theme} {width}")
            browser.close()
    print(f"PASS  ran {ran}/{len(engines) * len(VIEWS)} views; captures in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
