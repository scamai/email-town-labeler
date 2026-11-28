"""Exercise the actual desktop server/UI using synthetic mail only.

Run: uv run --with playwright python scripts/check_desktop_ui.py
WebKit: EMAIL_TOWN_UI_ENGINE=webkit uv run --with playwright python scripts/check_desktop_ui.py
Install engines with: uv run --with playwright playwright install chromium webkit
Captures go to a temporary directory, never to a mailbox or the repository.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from email_town_labeler.config import Paths
from email_town_labeler.desktop.manager import Workbench
from email_town_labeler.desktop.server import LocalServer
from email_town_labeler.desktop.state import BUNDLEABLE


def flat_inbox(manager):
    """List every message as its own row, as before Inbox bundles: this check is about the rows themselves."""
    for category in BUNDLEABLE:
        manager.set_bundled(category, False)


class FixtureReader:
    def __init__(self, account):
        self.account = account

    def list(self, limit):
        return [
            {
                "provider_id": str(i),
                "headers": {"subject": title, "from": "Fixture <sender@example.test>"},
                "internal_date": int(time.time() * 1000) - i * 86400000,
                "category": category,
                "label_ids": ["UNREAD"],
            }
            for i, (title, category) in enumerate(
                [
                    ("Confirm tomorrow's plan (fixture)", "action_needed"),
                    ("Order delivered (fixture)", "orders"),
                    ("Weekly digest (fixture)", "newsletters"),
                ]
            )
        ], False

    def detail(self, provider_id):
        return {
            "body_text": "This is synthetic test mail, not a real message.\n<script>alert('fixture')</script>\nPlease confirm the plan.",
            "url": "https://mail.google.com/mail/#all/fixture",
        }


def contrast(foreground, background):
    def luminance(value):
        channels = [int(n) / 255 for n in re.findall(r"\d+", value)[:3]]
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

    first, second = sorted((luminance(foreground), luminance(background)))
    return (second + 0.05) / (first + 0.05)


def check_palette(page, categories):
    """Measure rendered selected filters, dots and matching real message badges."""
    measured = []
    for category in categories:
        button = page.locator(f'#categoryFilters [data-category="{category}"]')
        button.click()
        expect(button).to_have_attribute("aria-pressed", "true")
        colors = button.evaluate("""el => ({ink:getComputedStyle(el).color,
            surface:getComputedStyle(el).backgroundColor,
            dot:getComputedStyle(el,'::before').backgroundColor,
            ring:getComputedStyle(el,'::before').boxShadow,
            token:getComputedStyle(el).getPropertyValue('--category-dot').trim(),
            sidebar:getComputedStyle(document.querySelector('.sidebar')).backgroundColor})""")
        ratio = contrast(colors["ink"], colors["surface"])
        assert ratio >= 4.5, (category, ratio)
        # The dot has its own clear hue (not the dark text ink), readable as a mark on the sidebar.
        assert colors["token"], (category, "no --category-dot token")
        if category == "unknown":  # "Other mail" (unknown) is a ring: a transparent fill and a coloured inset
            assert colors["ring"] != "none" and colors["dot"] == "rgba(0, 0, 0, 0)", (category, colors)
            dot = colors["ring"]
        else:
            dot = colors["dot"]
        assert dot != colors["ink"], (category, "dot reuses the text ink")
        dot_ratio = contrast(dot, colors["sidebar"])
        assert dot_ratio >= 3, (category, "dot contrast", dot_ratio)
        badges = page.locator(f'.message-row [data-category="{category}"]')
        if badges.count():
            badge = badges.first.evaluate(
                "el => ({ink:getComputedStyle(el).color,surface:getComputedStyle(el).backgroundColor})"
            )
            assert badge == {k: colors[k] for k in ("ink", "surface")}
        measured.append({"category": category, "contrast": round(ratio, 2)})
        button.click()  # the selected category again: every category
        expect(button).to_have_attribute("aria-pressed", "false")
    page.locator("#sidebar").evaluate("el => el.scrollTop = 0")
    return measured


def main():
    out = Path(tempfile.mkdtemp(prefix="email-town-ui-"))
    paths = Paths.default(out / "home").ensure()
    # Offline and deterministic: keyword rules, never the desktop default model's 263 MB download.
    paths.config_file.write_text('[model]\nref = "rules"\n')
    manager = Workbench(out / "workbench", paths, reader_factory=FixtureReader)
    flat_inbox(manager)  # bundles have their own check (check_bundles_ui.py)
    manager.demo = True
    for name in ("Work · fixture", "Personal · fixture"):
        manager.accounts.add(name, "imap", {"host": name, "username": "fixture", "port": 993})
    manager._refresh()
    server = LocalServer(manager)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    results = []
    try:
        with sync_playwright() as p:
            engine = os.environ.get("EMAIL_TOWN_UI_ENGINE", "chromium")
            browser = getattr(p, engine).launch()
            for theme in ("light", "dark"):
                for width in (390, 768, 1280, 1440):
                    context = browser.new_context(
                        viewport={"width": width, "height": 900}, color_scheme=theme
                    )
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    errors = []
                    page.on("pageerror", lambda error, errors=errors: errors.append(str(error)))
                    page.goto(server.launch_url)
                    expect(page.locator(".message-row")).to_have_count(6)
                    expect(page.locator("#demoBanner")).to_be_visible()
                    assert page.locator("html").get_attribute("lang") == "en"
                    assert page.locator(".brand-mark").evaluate("img => img.complete && img.naturalWidth > 0")
                    assert not re.search(r"[\u3400-\u9fff]", page.locator("body").inner_text())
                    palette = (
                        check_palette(page, [c["id"] for c in manager.snapshot()["categories"]])
                        if width == 1440
                        else []
                    )
                    assert page.evaluate("location.hash") == ""
                    assert not context.cookies()
                    assert not page.evaluate("document.documentElement.scrollWidth > innerWidth"), (
                        theme,
                        width,
                    )
                    if width == 390:
                        assert page.locator(".topbar").bounding_box()["height"] == 52
                    page.screenshot(path=str(out / f"{theme}-{width}.png"))
                    page.locator(".row-open").first.focus()
                    page.keyboard.press("Enter")
                    expect(page.locator("#previewBody")).to_contain_text("synthetic test mail")
                    assert page.locator("#previewBody script").count() == 0
                    expect(page.locator("#previewCategory")).to_have_attribute(
                        "data-category", "action_needed"
                    )
                    if width in (390, 768, 1280, 1440):
                        page.screenshot(path=str(out / f"{theme}-{width}-preview.png"))
                    if width < 1200:
                        page.locator("#previewClose").click()
                    page.locator("#searchInput").fill("Order")
                    expect(page.locator(".message-row")).to_have_count(2)
                    page.locator("#searchInput").fill("no-match-fixture")
                    expect(page.locator(".empty-state")).to_be_visible()
                    page.locator("#clearFiltersButton").click()
                    expect(page.locator(".message-row")).to_have_count(6)
                    # Reflow at equivalent 200% browser zoom (half CSS viewport).
                    page.set_viewport_size({"width": max(320, width // 2), "height": 900})
                    assert not page.evaluate("document.documentElement.scrollWidth > innerWidth"), (
                        "zoom",
                        theme,
                        width,
                    )
                    results.append(
                        {
                            "theme": theme,
                            "width": width,
                            "overflow": False,
                            "errors": errors,
                            "palette": palette,
                        }
                    )
                    assert not errors
                    context.close()
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            page = context.new_page()

            def bootstrap_visibility(route):
                # Visibility can fire while OAuth/session exchange is still pending.
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                route.continue_()

            page.route("**/api/session", bootstrap_visibility)
            page.goto(server.launch_url)
            expect(page.locator(".message-row")).to_have_count(6)
            page.locator("[data-account-filter]").nth(1).click()
            expect(page.locator(".message-row")).to_have_count(3)
            expect(page.locator("#markDoneButton, #reopenButton, #previewDoneButton")).to_have_count(0)
            page.locator(".row-open").first.click()

            def recategorize(category):
                page.locator("#previewMore summary").click()
                page.locator("#previewCategoryButton").click()
                page.locator("#categorySelect").select_option(category)
                page.locator("#categoryForm button[type=submit]").click()

            recategorize("travel")
            expect(page.locator("#toast button")).to_have_text("Undo")
            assert sum(m["category"] == "travel" for m in manager.snapshot()["messages"]) == 1
            page.locator("#toast button").click()
            expect(page.locator("#toast")).to_have_text("Change undone")
            assert not any(m["category"] == "travel" for m in manager.snapshot()["messages"])
            recategorize("travel")
            expect(page.locator("#previewCategory")).to_have_text("Travel")
            expect(page.locator("#previewCategory")).to_have_attribute("data-category", "travel")
            page.reload()
            expect(page.locator(".message-row")).to_have_count(6)
            assert sum(m["category"] == "travel" for m in manager.snapshot()["messages"]) == 1
            # Poll rerender must preserve keyboard focus.
            page.locator(".row-open").first.focus()
            focus = page.evaluate("document.activeElement.dataset.focusKey")
            manager.last_refresh += 1
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            expect(page.locator(f'[data-focus-key="{focus}"]')).to_be_focused()
            # Account controls reach persisted backend state; reauthorization pre-fills only safe settings.
            account_id = manager.accounts.all()[0]["id"]
            page.locator(f'[data-focus-key="manage-{account_id}"]').click()
            expect(page.locator("#pauseAccountButton")).to_have_text("Pause sync")
            page.locator("#pauseAccountButton").click()
            expect(page.locator(f'[data-account-filter="{account_id}"]')).to_contain_text("Paused")
            assert manager.accounts.get(account_id)["enabled"] is False
            page.locator(f'[data-focus-key="manage-{account_id}"]').click()
            page.locator("#reconnectAccountButton").click()
            expect(page.locator("#providerSelect")).to_be_disabled()
            expect(page.locator("#imapUsername")).to_have_value("fixture")
            page.keyboard.press("Escape")
            # Add-account dialog has no hidden required fields blocking Gmail; the name is optional.
            page.locator("#addAccountButton").click()
            assert page.locator("#accountForm").evaluate("form => form.checkValidity()")
            page.locator("#accountForm input[name=name]").fill("Fixture")
            assert page.locator("#accountForm").evaluate("form => form.checkValidity()")
            page.keyboard.press("Escape")
            manager.jobs = {
                "fixture": {
                    "status": "pending",
                    "message": "Fixture authorization",
                    "user_code": "FIXTURE",
                    "verification_url": "https://microsoft.com/devicelogin",
                }
            }
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            expect(page.locator("#jobStatus a")).to_have_attribute(
                "href", "https://microsoft.com/devicelogin"
            )
            # Session expiry must stop reads and clear port-scoped storage.
            server.session = "rotated-fixture-session"
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            expect(page.locator("#syncText")).to_have_text("Restart required")
            assert page.evaluate("sessionStorage.getItem('email-town-session')") is None
            context.close()
            browser.close()
        (out / "results.json").write_text(json.dumps(results, indent=2))
        print(
            f"UI PASS ({engine}): 8 viewport/theme combinations; real HTTP actions, undo, local category, reload, keyboard, auth. Captures: {out}"
        )
    finally:
        server.shutdown()
        server.server_close()
        manager.close()
        thread.join(2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
