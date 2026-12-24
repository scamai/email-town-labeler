"""Authenticated loopback-only HTTP surface for the on-device workbench."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import webbrowser
from collections import OrderedDict
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from socket import SHUT_WR
from socketserver import TCPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

from ..gmail.auth import _write_private
from ..lock import InstanceLock
from .htmlview import view_csp
from .mail import filename
from .manager import Workbench
from .providers import ProviderError
from .setup import save_google_client, setup_info

MAX_BODY = 65536
VIEW_TTL = 30 * 60  # a formatted-view address works this long, for reloads of the open message
MAX_VIEWS = 32
APP_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: https:; connect-src 'self'; "
    "frame-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
SLOW_GET_MS = 500  # a GET that worked is logged only when slower; /api/state is a long poll and never logged
# Use route names in diagnostics. An unrecognized path can contain arbitrary client data.
LOG_API_ROUTES = frozenset(
    [
        "account",
        "account-action",
        "account-cancel",
        "action",
        "attachment",
        "auto-archive",
        "bundle",
        "draft",
        "draft-delete",
        "draft-reply",
        "drafts",
        "folder",
        "google-client",
        "image",
        "load-more",
        "mail-action",
        "mail-job",
        "mail-undo",
        "mark-read",
        "message",
        "message-view",
        "panes",
        "prefetch",
        "proof",
        "refresh",
        "send",
        "session",
        "setup",
        "shutdown",
        "sort-again",
        "sorted",
        "sorted-keep",
        "sorted-let-go",
        "sorted-seen",
        "sorting",
        "undo",
        "tidy",
        "tidy-remember",
    ]
)
log = logging.getLogger("email_town_labeler.desktop.http")
ui_log = logging.getLogger("email_town_labeler.desktop.ui")
# What the page may write into desktop.log: event names, message-key prefixes, counts and command words.
UI_TOKEN = re.compile(r"[A-Za-z0-9_.:+/#*?=-]{1,40}")
UI_FIELDS = 12


def ui_line(event) -> str:
    """One page event as a log line, or "" when it carries anything but short tokens (never mail text)."""
    if not isinstance(event, dict) or not UI_TOKEN.fullmatch(str(event.get("type", ""))):
        return ""
    parts = [str(event["type"])]
    for name, value in list(event.items())[:UI_FIELDS]:
        if name == "type" or not UI_TOKEN.fullmatch(str(name)):
            continue
        values = value if isinstance(value, list) else [value]
        values = [v for v in values[:20] if isinstance(v, (str, int, float, bool)) or v is None]
        cleaned = [str(v) for v in values if UI_TOKEN.fullmatch(str(v))]
        if cleaned and len(cleaned) == len(values):
            parts.append(f"{name}={','.join(cleaned)}")
        else:
            parts.append(f"{name}=?")
    return " ".join(parts)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, manager: Workbench, port=0):
        self.manager = manager
        self.secret = secrets.token_urlsafe(32)
        self.session = secrets.token_urlsafe(32)
        # Formatted-view capabilities: an iframe cannot send the session header, so the authorized
        # /api/message-view hands out an unguessable address bound to one message and one image choice.
        self.views: OrderedDict[str, tuple[str, bool, float]] = OrderedDict()
        self.views_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.host = f"127.0.0.1:{self.server_port}"

    def server_bind(self):
        # HTTPServer resolves a hostname here. This numeric loopback listener needs no DNS,
        # and an unavailable system resolver must not delay the launch handshake.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def issue_view(self, key: str, remote: bool) -> str:
        token = secrets.token_urlsafe(32)
        with self.views_lock:
            self.views[token] = (key, remote, time.monotonic() + VIEW_TTL)
            while len(self.views) > MAX_VIEWS:
                self.views.popitem(last=False)
        return token

    def view(self, token: str):
        with self.views_lock:
            entry = self.views.get(token)
            if entry is None or entry[2] < time.monotonic():
                self.views.pop(token, None)
                return None
            return entry

    @property
    def launch_url(self):
        return self.origin + "/#token=" + self.secret


class Handler(BaseHTTPRequestHandler):
    server: LocalServer
    server_version = "EmailTownLocal"

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *_):
        pass  # Never put message IDs, credentials or request bodies in HTTP logs.

    def send_response(self, code, message=None):
        self._status = code
        super().send_response(code, message)

    def handle_one_request(self):
        """Time each API request into desktop.log: method, path (never the query), status and ms. Every POST,
        and a GET that failed or was slow; the formatted view as `/view` or `/view/image`, never its token."""
        self._status, started = None, time.perf_counter()
        super().handle_one_request()
        command, raw = getattr(self, "command", None), getattr(self, "path", "") or ""
        path = urlsplit(raw).path
        if path.startswith("/view/"):
            path = "/view/image" if "/image/" in path else "/view"
        elif not path.startswith("/api/") or path in ("/api/state", "/api/ui-log"):
            return
        elif path.removeprefix("/api/") not in LOG_API_ROUTES:
            path = "/api/unknown"
        method = command if command in ("GET", "POST", "HEAD", "OPTIONS") else "OTHER"
        ms = (time.perf_counter() - started) * 1000
        failed = self._status is None or self._status >= 400
        if method == "POST" or ms >= SLOW_GET_MS or failed:
            log.info("%s %s %s %.0f ms", method, path, self._status, ms)

    def _response(
        self, status, body, *, content_type="application/json; charset=utf-8", download=None, csp=APP_CSP
    ):
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if download:
            self.send_header(
                "Content-Disposition", "attachment; filename*=UTF-8''" + quote(download, safe="")
            )
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", csp)
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _boundary(self, *, write=False):
        # Host check blocks DNS rebinding; origin + custom header block cross-site writes.
        if self.headers.get("Host") != self.server.host:
            self._response(403, {"error": "Only the local workbench may access this server"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.server.origin:
            self._response(403, {"error": "Request origin is not trusted"})
            return False
        if write and (origin != self.server.origin or self.headers.get("X-Email-Town") != "local"):
            self._response(403, {"error": "Use the workbench to perform this action"})
            return False
        return True

    def _authorized(self):
        value = self.headers.get("Authorization", "")
        expected = "Bearer " + self.server.session
        if not hmac.compare_digest(value.encode(errors="replace"), expected.encode()):
            self._response(401, {"error": "Session expired. Reopen Email Town from the local launcher"})
            return False
        return True

    def do_GET(self):
        if not self._boundary():
            return
        parsed = urlsplit(self.path)
        assets = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            "/mail.js": ("mail.js", "text/javascript; charset=utf-8"),
            "/images.js": ("images.js", "text/javascript; charset=utf-8"),
            "/htmlview.js": ("htmlview.js", "text/javascript; charset=utf-8"),
            "/tidy.js": ("tidy.js", "text/javascript; charset=utf-8"),
            "/sorted.js": ("sorted.js", "text/javascript; charset=utf-8"),
            "/panes.js": ("panes.js", "text/javascript; charset=utf-8"),
            "/shortcuts.js": ("shortcuts.js", "text/javascript; charset=utf-8"),
            "/selection.js": ("selection.js", "text/javascript; charset=utf-8"),
            "/rowactions.js": ("rowactions.js", "text/javascript; charset=utf-8"),
            "/reader.js": ("reader.js", "text/javascript; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
            "/reader.css": ("reader.css", "text/css; charset=utf-8"),
            "/logo.svg": ("logo.svg", "image/svg+xml"),
        }
        if parsed.path in assets:
            name, kind = assets[parsed.path]
            self._response(
                200, files("email_town_labeler.desktop").joinpath("web", name).read_bytes(), content_type=kind
            )
            return
        if parsed.path == "/api/proof":
            challenge = parse_qs(parsed.query).get("challenge", [""])[0]
            if not re.fullmatch(r"[a-f0-9]{64}", challenge):
                self._response(400, {"error": "Invalid request"})
                return
            proof = hmac.digest(
                self.server.secret.encode(), ("EmailTown:" + challenge).encode(), "sha256"
            ).hex()
            self._response(200, {"proof": proof})
            return
        if parsed.path.startswith("/view/"):
            self._formatted_view(parsed.path)
            return
        if not self._authorized():
            return
        try:
            if parsed.path == "/api/state":
                # ?wait=<etag> is a long-poll: it answers when the state changes, so mail shows up
                # as soon as it is read instead of at the next fixed poll.
                wait = parse_qs(parsed.query).get("wait", [""])[0]
                manager = self.server.manager
                self._response(
                    200,
                    manager.wait_snapshot(wait)
                    if re.fullmatch(r"[a-f0-9]{32}", wait)
                    else manager.snapshot(),
                )
            elif parsed.path == "/api/mail-job":
                self._response(
                    200, self.server.manager.mail_store.receipt(parse_qs(parsed.query).get("id", [""])[0])
                )
            elif parsed.path == "/api/tidy":
                self._response(200, self.server.manager.tidy())
            elif parsed.path == "/api/sorted":
                earlier = parse_qs(parsed.query).get("earlier", [""])[0] == "1"
                self._response(200, self.server.manager.sorter.view(earlier=earlier))
            elif parsed.path == "/api/setup":
                self._response(200, setup_info(self.server.manager.paths))
            elif parsed.path == "/api/drafts":
                self._response(200, self.server.manager.mail_store.drafts())
            elif parsed.path == "/api/draft":
                self._response(
                    200, self.server.manager.mail_store.draft(parse_qs(parsed.query).get("id", [""])[0])
                )
            elif parsed.path == "/api/image":
                params = parse_qs(parsed.query)
                kind, raw = self.server.manager.image(
                    params.get("id", [""])[0], params.get("attachment_id", [""])[0]
                )
                self._response(200, raw, content_type=kind)
            elif parsed.path == "/api/attachment":
                params = parse_qs(parsed.query)
                meta, raw = self.server.manager.attachment(
                    params.get("id", [""])[0], params.get("attachment_id", [""])[0]
                )
                try:
                    name = filename(meta.get("name", "attachment"))
                except ValueError:
                    name = "attachment"
                self._response(200, raw, content_type="application/octet-stream", download=name)
            elif parsed.path == "/api/message-view":
                params = parse_qs(parsed.query)
                key = params.get("id", [""])[0]
                remote = params.get("remote", ["0"])[0] == "1"
                self.server.manager.html_view(key, remote, "/")  # 400 now rather than a blank frame
                self._response(200, {"url": "/view/" + self.server.issue_view(key, remote)})
            elif parsed.path == "/api/message":
                key = parse_qs(parsed.query).get("id", [""])[0]
                self._response(200, self.server.manager.detail(key))
            else:
                self._response(404, {"error": "Page not found"})
        except (ValueError, ProviderError) as e:
            self._response(400, {"error": str(e)[:240]})
        except Exception:  # noqa: BLE001 - prevent provider exception details from reaching HTTP clients
            self._response(503, {"error": "Mail is temporarily unavailable. Try again shortly"})

    def _formatted_view(self, path):
        """/view/<token> is the sanitized message; /view/<token>/image/<attachment id> its inline images."""
        parts = path.split("/")
        entry = self.server.view(parts[2]) if len(parts) >= 3 else None
        if entry is None or not (len(parts) == 3 or (len(parts) == 5 and parts[3] == "image")):
            self._response(404, {"error": "This view has expired. Reopen the message"})
            return
        key, remote, _expires = entry
        csp = view_csp(remote)
        try:
            if len(parts) == 3:
                document, _blocked = self.server.manager.html_view(key, remote, f"/view/{parts[2]}/image/")
                self._response(200, document.encode(), content_type="text/html; charset=utf-8", csp=csp)
            else:
                kind, raw = self.server.manager.image(key, unquote(parts[4]))
                self._response(200, raw, content_type=kind, csp=csp)
        except (ValueError, ProviderError) as e:
            self._response(400, {"error": str(e)[:240]}, csp=csp)
        except Exception:  # noqa: BLE001 - provider details never reach the page
            self._response(503, {"error": "Mail is temporarily unavailable. Try again shortly"}, csp=csp)

    def _drain_rejected_post(self, length):
        # Closing with unread request bytes can discard the 413 on Windows. Finish sending
        # the reply, then give the peer a bounded chance to finish an in-flight body.
        self.close_connection = True
        deadline = time.monotonic() + 0.25
        remaining = min(length, 2 * MAX_BODY)
        with suppress(OSError):
            self.wfile.flush()
            self.connection.shutdown(SHUT_WR)
            while remaining:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    break
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(min(remaining, 8192))
                if not chunk:
                    break
                remaining -= len(chunk)

    def do_POST(self):
        if not self._boundary(write=True):
            return
        path = urlsplit(self.path).path
        if path != "/api/session" and not self._authorized():
            return
        if self.headers.get("Content-Type", "").split(";")[
            0
        ].strip() != "application/json" or self.headers.get("Transfer-Encoding"):
            self._response(415, {"error": "Only JSON requests are accepted"})
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        max_body = 29 * 1024 * 1024 if path in ("/api/send", "/api/draft") else MAX_BODY
        if not 0 <= length <= max_body:
            self._response(413, {"error": "Request is too large or invalid"})
            if length > max_body:
                self._drain_rejected_post(length)
            return
        try:
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise TypeError
        except (ValueError, TypeError, UnicodeDecodeError):
            self._response(400, {"error": "Invalid request format"})
            return
        if path == "/api/session":
            token = data.get("token")
            if not isinstance(token, str) or not hmac.compare_digest(
                token.encode(errors="replace"), self.server.secret.encode()
            ):
                self._response(401, {"error": "Launch link expired. Restart the workbench"})
                return
            self._response(200, {"ok": True, "session": self.server.session})
            return
        manager = self.server.manager
        try:
            if path == "/api/shutdown":
                self._response(200, {"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if path == "/api/refresh":
                manager.refresh(retry_signed_out=True)  # the user asked
                result = {"ok": True}
            elif path == "/api/load-more":
                result = manager.load_more(
                    folder=data.get("folder"),
                    limit=data.get("limit"),
                    automatic=data.get("automatic") is True,
                )
            elif path == "/api/folder":
                result = manager.change_folder(data.get("folder"))
            elif path == "/api/mail-action":
                result = manager.mail_action(data)
            elif path == "/api/mail-undo":
                result = manager.mail_undo(data.get("job_id"))
            elif path == "/api/send":
                result = manager.send_mail(data)
            elif path == "/api/draft":
                manager.accounts.get(data.get("account_id", ""))
                result = manager.mail_store.save_draft(data)
            elif path == "/api/draft-delete":
                result = manager.mail_store.delete_draft(data.get("id", ""))
            elif path == "/api/prefetch":
                result = manager.prefetch(data.get("ids"))
            elif path == "/api/ui-log":
                events = data.get("events")
                for event in events[:50] if isinstance(events, list) else []:
                    line = ui_line(event)
                    if line:
                        ui_log.info("%s", line)
                result = {"ok": True}
            elif path == "/api/mark-read":
                result = manager.mark_read(data.get("id", ""), data.get("read", True))
            elif path == "/api/action":
                result = manager.action(data)
            elif path == "/api/panes":
                result = manager.set_panes(data.get("widths"))
            elif path == "/api/bundle":
                result = manager.set_bundled(data.get("category"), data.get("bundled"))
            elif path == "/api/tidy-remember":
                result = manager.tidy_remember(data.get("choices"))
            elif path == "/api/auto-archive":
                result = manager.set_auto_archive(data)
            elif path == "/api/sorting":
                result = manager.sorter.turn(data.get("mode"))
            elif path == "/api/sort-again":
                manager.sorter.start(again=True)
                result = {"ok": True}
            elif path == "/api/sorted-keep":
                result = manager.sorter.keep(data.get("ids"))
            elif path == "/api/sorted-let-go":
                result = manager.sorter.let_go(data.get("keys"))
            elif path == "/api/sorted-seen":
                result = manager.sorter.seen(data.get("ids"))
            elif path == "/api/draft-reply":
                result = manager.draft_reply(data.get("id"), again=data.get("again") is True)
            elif path == "/api/undo":
                result = manager.undo(data.get("token", ""))
            elif path == "/api/account":
                result = manager.connect(data)
            elif path == "/api/account-cancel":
                result = manager.cancel_connection(data.get("id"))
            elif path == "/api/google-client":
                result = save_google_client(manager.paths, data.get("client"))
            elif path == "/api/account-action":
                result = manager.enable(data.get("id", ""), data.get("enabled"))
            else:
                self._response(404, {"error": "Action not found"})
                return
            self._response(200, result)
        except (ValueError, ProviderError) as e:
            self._response(409 if path == "/api/undo" else 400, {"error": str(e)[:240]})
        except Exception:  # noqa: BLE001 - do not serialize remote/authentication exceptions
            self._response(503, {"error": "Action did not complete. Refresh and try again"})


def run(ctx):
    if getattr(ctx.args, "background", False) or getattr(ctx.args, "stop", False):
        from .launcher import launch

        return launch(ctx)
    port = ctx.args.port
    if not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")
    root = ctx.paths.data_dir.absolute() / "workbench"
    with InstanceLock(root):
        manager = Workbench(root, ctx.paths)
        server = LocalServer(manager, port)
        _write_private(root / "launch.json", json.dumps({"url": server.launch_url, "pid": os.getpid()}))
        ctx.out(f"Email Town local workbench: {server.origin}")
        ctx.out(f"Private launch link saved at {root / 'launch.json'}. Press Ctrl+C to stop.")
        if not ctx.args.no_browser:
            webbrowser.open(server.launch_url)
        manager.start()
        try:
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            manager.close()
            server.server_close()
    return 0
