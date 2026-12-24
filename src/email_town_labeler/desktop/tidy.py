"""Tidy up: turn the loaded Inbox into a short list of decisions, one per sender, for the user to approve.

Nothing here touches a mailbox. `plan` suggests; the page shows the suggestion and sends the approved
messages through the same mail actions, with the same Undo, as any other Archive or Trash.
"""

from __future__ import annotations

import re
from email.utils import parseaddr

from .sorting import own_domains, person

CHOICES = ("trash", "archive", "keep")
# Suggested until you choose for that sender. Orders and travel are records people look up later: kept.
DEFAULTS = {
    "promotional": "trash",
    "newsletters": "archive",
    "updates": "archive",
    "orders": "keep",
    "travel": "keep",
}
# Mail that may be waiting for an answer. Never offered for clearing out.
MAY_NEED_REPLY = ("action_needed", "new_sender", "unknown")
# Never offered either, whatever its category: a mistake here costs more than a message left in the Inbox.
SECURITY = re.compile(
    r"security alert|sign[- ]?in|log[- ]?in|new device|password|verif(y|ication)|suspicious|fraud|unauthori[sz]ed"
    r"|安全|登录|登入|验证|密码",
    re.IGNORECASE,
)
MIN_CONFIDENCE = 0.8  # of a category the model on this computer chose; below it the message is not offered
MAX_REPLIES = 20
MAX_IDS = 500  # one mail action takes at most this many


def _person(header: str) -> tuple[str, str]:
    name, address = parseaddr(header)
    return (name.strip() or address or "Unknown sender"), address.lower()


def plan(messages: list[dict], choice_for, is_auto=lambda _row: False, *, own=frozenset()) -> dict:
    """`messages`: snapshot rows of the open Inbox. `choice_for(row)`: what you chose before for mail of this
    category from this sender, or None. By category too: a shop's receipts are not its adverts.

    A starred message is never offered: a star says "I want this one". A message still waiting for its
    category is only counted. `is_auto(row)`: new mail like this is already archived automatically.
    `own`: your addresses. Mail from people and colleagues, about security, or with an uncertain category
    is not offered.
    """
    domains = own_domains(own)
    groups: dict[tuple, dict] = {}
    replies, waiting = [], 0
    for row in sorted(messages, key=lambda m: m["date"], reverse=True):
        if row.get("starred"):
            continue
        category = row["category"]
        if row.get("source") == "pending":
            waiting += 1
            continue
        name, address = _person(row["sender"])
        if category not in DEFAULTS:
            if address in own:
                continue  # you wrote it
            if category in MAY_NEED_REPLY and row.get("source") != "none" and not row.get("done"):
                replies.append(row["id"])
            continue
        unsure = row.get("source") == "model" and (row.get("confidence") or 0) < MIN_CONFIDENCE
        if unsure or person(row["sender"], domains) or SECURITY.search(row["subject"]):
            continue
        chosen = choice_for(row)
        key = (row["account_id"], address or name, category)
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "key": row["id"],
                "account_id": row["account_id"],
                "name": name,
                "address": address,
                "category": category,
                "choice": chosen or DEFAULTS[category],
                "remembered": chosen is not None,
                "auto": is_auto(row),
                "subjects": [],
                "unread": 0,
                "ids": [],
                "more": 0,
            }
        if len(group["ids"]) >= MAX_IDS:
            group["more"] += 1
            continue
        group["ids"].append(row["id"])
        group["unread"] += bool(row.get("unread"))
        if len(group["subjects"]) < 3 and row["subject"] not in group["subjects"]:
            group["subjects"].append(row["subject"])
    return {
        "groups": sorted(groups.values(), key=lambda g: -len(g["ids"])),
        "replies": replies[:MAX_REPLIES],
        "waiting": waiting,
    }
