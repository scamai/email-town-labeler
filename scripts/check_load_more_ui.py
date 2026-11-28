"""Scroll an Inbox through the real loopback API in WebKit and Chromium with synthetic mail.

Run: uv run --no-project --with-editable '.[dev,desktop]' --with playwright python scripts/check_load_more_ui.py
"""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path

from check_shortcuts_ui import FixtureReader, flat_inbox
from playwright.sync_api import expect, sync_playwright

from email_town_labeler.config import Paths
from email_town_labeler.desktop.manager import Workbench
from email_town_labeler.desktop.server import LocalServer


class LongInbox(FixtureReader):
    def __init__(self, account):
        super().__init__(account)
        self.records = [
            dict(self.records[0], id=f"m{i}", subject=f"Fixture message {i}", at=self.records[0]["at"] - i)
            for i in range(1, 251)
        ]
        self.read_limits = []
        self.finish_second_page = threading.Event()

    def list(self, limit, folder="inbox"):
        self.read_limits.append(limit)
        if limit == 200:
            self.finish_second_page.wait(10)
        rows, _ = super().list(limit, folder)
        return rows, folder == "inbox" and limit < len(self.records)


def check(browser, root):
    paths = Paths.default(root / "home").ensure()
    paths.config_file.write_text('[model]\nref = "rules"\n')
    manager = Workbench(root / "workbench", paths, reader_factory=LongInbox)
    flat_inbox(manager)
    manager.accounts.add("Fixture", "imap", {"host": "fixture", "username": "fixture@example.test"})
    manager._refresh()
    mailbox = next(iter(manager.readers.values()))
    server = LocalServer(manager)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 812})
        page.goto(server.launch_url)
        rows = page.locator("#messageList .message-row")
        more = page.locator("#loadMoreButton")
        expect(rows).to_have_count(100)
        expect(more).to_be_enabled()
        assert mailbox.read_limits == [100]
        rows.first.locator(".row-check").check()
        checked = rows.first.locator(".row-check")
        page.locator("#messageList").hover()
        page.mouse.wheel(0, 500)
        page.wait_for_function("() => document.getElementById('messageList').scrollTop > 0")
        assert mailbox.read_limits == [100]

        page.mouse.wheel(0, 20000)
        expect(page.locator("#loadedSummary")).to_have_text("Loading more mail…")
        expect(more).to_be_disabled()
        for _ in range(3):
            page.mouse.wheel(0, 500)
        mailbox.finish_second_page.set()
        expect(rows).to_have_count(200)
        expect(more).to_be_enabled()
        assert mailbox.read_limits == [100, 200]
        assert page.locator("#messageList").evaluate("(list) => list.scrollTop") > 1000
        expect(checked).to_be_checked()
        expect(rows.last.locator(".row-open")).to_have_text("Fixture message 200")

        more.focus()
        page.keyboard.press("Enter")
        expect(rows).to_have_count(250)
        expect(more).to_be_hidden()
        expect(rows.last.locator(".row-open")).to_have_text("Fixture message 250")
        assert mailbox.read_limits == [100, 200, 300]
    finally:
        mailbox.finish_second_page.set()
        server.shutdown()
        server.server_close()
        manager.close()


def main():
    with tempfile.TemporaryDirectory(prefix="email-town-load-more-ui-") as folder, sync_playwright() as pw:
        for engine in ("webkit", "chromium"):
            browser = getattr(pw, engine).launch()
            try:
                check(browser, Path(folder) / engine)
                print(
                    f"{engine}: scrolling loaded one batch and the keyboard fallback loaded the last batch."
                )
            finally:
                browser.close()


if __name__ == "__main__":
    main()
