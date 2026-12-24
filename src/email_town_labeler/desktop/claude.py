"""The Claude Code already installed and signed in on this computer, used as a text function.

Mail text is untrusted, so Claude runs with every tool, MCP server, skill, hook and settings file switched
off, in an empty folder, and gets the mail on stdin: the most a hostile message can change is the words that
come back. Callers check those words before anything acts on them. Mail text and answers are never logged or
put in an error.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


class ClaudeError(ValueError):
    """Shown to the user as is; never contains mail text or the program's output."""


def find_claude() -> str | None:
    # An app opened from the Dock gets a bare PATH, so look where the installers put it as well.
    home = Path.home()
    places = [os.environ.get("PATH", ""), home / ".local/bin", "/opt/homebrew/bin", "/usr/local/bin"]
    return shutil.which("claude", path=os.pathsep.join(str(p) for p in places if p))


def command(program: str, system: str) -> list[str]:
    return [
        program, "-p",
        "--permission-mode", "default",
        "--restricted",
        "--safe-mode",
        "--strict-mcp-config",
        "--tools", "",
        "--disable-slash-commands",
        "--setting-sources", "",
        "--no-session-persistence",
        "--model", "sonnet",
        "--output-format", "json",
        "--system-prompt", system,
    ]  # fmt: skip


def _environment(program: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    # The packaged app points the loader at its own libraries; another program must not load them.
    for name in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        original = env.pop(name + "_ORIG", None)
        env.pop(name, None)
        if original:
            env[name] = original
    env["PATH"] = os.pathsep.join(p for p in (str(Path(program).parent), env.get("PATH", "")) if p)
    return env


def answer(output: str) -> str:
    """The text inside the program's JSON envelope."""
    try:
        envelope = json.loads(output)
        if isinstance(envelope, list):
            envelope = envelope[-1]
        failed, text = envelope.get("is_error"), envelope.get("result")
    except (ValueError, IndexError, AttributeError):
        raise ClaudeError("Claude's answer could not be read. Try again") from None
    if failed:
        raise ClaudeError("Claude could not answer. Check that Claude Code is signed in and has usage left")
    if not isinstance(text, str):
        raise ClaudeError("Claude's answer could not be read. Try again")
    return text


def ask(system: str, data, *, timeout: float, run=subprocess.run, program: str | None = None) -> str:
    program = program or find_claude()
    if program is None:
        raise ClaudeError("Claude Code was not found on this computer")
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    with tempfile.TemporaryDirectory(prefix="email-town-claude-", ignore_cleanup_errors=True) as empty:
        try:
            done = run(
                command(program, system),
                input=json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"),
                capture_output=True,
                cwd=empty,
                env=_environment(program),
                timeout=timeout,
                check=False,
                **flags,
            )
        except subprocess.TimeoutExpired:
            raise ClaudeError("Claude took too long. Try again") from None
        except OSError:
            raise ClaudeError("Claude Code could not be started") from None
    if done.returncode != 0 and not done.stdout.strip():
        raise ClaudeError("Claude could not answer. Check that Claude Code is signed in and has usage left")
    return answer(done.stdout.decode("utf-8", "replace"))
