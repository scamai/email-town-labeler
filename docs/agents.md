[Back to README](../README.md) · [简体中文：连接 AI agent](desktop-workbench.md#连接-ai-agent)

# Use Email Town from an AI agent

[Connect](#connect) · [Choose what it may do](#choose-what-it-may-do) · [Tools](#tools) · [What leaves your computer](#what-leaves-your-computer) · [Limits](#limits)

Claude Code, Codex and other clients of the [Model Context Protocol](https://modelcontextprotocol.io) can work
with the mail that is open in Email Town. The on-device model has already sorted it, so an agent can start from
"Action needed" instead of reading the whole inbox. For example: *"Go through what needs action today, archive
the promotions, and draft replies for me to check."*

It is off until you connect a client. **It never sends or deletes mail**: replies are saved as drafts, and you
send them. It is not in v0.1.7; until the next release, use a [source checkout](desktop-workbench.en.md#open-from-source).

## Connect

Keep Email Town open: the agent works through the running app and holds no mailbox credentials of its own.

With the CLI installed (`email-town-labeler desktop` or the app must be running):

```sh
claude mcp add email-town -- email-town-labeler mcp
codex mcp add email-town -- email-town-labeler mcp
```

With only the macOS app, no Python needed:

```sh
claude mcp add email-town -- "/Applications/Email Town.app/Contents/MacOS/Email Town" --mcp
```

Any other client: a stdio server with that command and those arguments. If you moved the data folder, put
`--home DIR` before `mcp`, or set `EMAIL_TOWN_LABELER_HOME` for the app's binary.

## Choose what it may do

Add `--allow LEVEL` at the end of the command. Each level includes the one before.

| Level | The agent can |
|---|---|
| `list` (default) | see sender, subject, time, category, read and star state, and the names of your accounts |
| `read` | also read message text, recipients and attachment names (never attachment contents) |
| `organize` | also change categories, archive, mark read or starred, and save drafts |

No level can send, move to Trash, delete, connect an account or add a sender rule.

## Tools

| Tool | Level | What it does |
|---|---|---|
| `list_messages` | `list` | Filter loaded mail by category, unread, text or time; says what it did not cover |
| `read_message` | `read` | One message as plain text; does not mark it read |
| `set_category` | `organize` | Change categories in Email Town; the mailbox is unchanged. Returns an undo token |
| `undo_set_category` | `organize` | Take one such change back |
| `update_messages` | `organize` | Archive, read, unread, star, unstar in the real mailbox, up to 50 messages a call |
| `job_status` | `organize` | The outcome of a change that was still running |
| `save_draft` | `organize` | A new plain-text draft or reply, under **Drafts** for you to review and send |

- **Your choices win.** An agent cannot change the category of a message you categorized, yourself or with a
  sender rule. What it chooses is shown as *Set by your AI agent*.
- **It does not train your model.** Learning uses only the categories you choose.
- **Archive is reversible:** open **Archive** in Email Town and choose **Restore**.

## What leaves your computer

Email Town itself still sends your mail to no one. But **whatever a tool returns goes to the agent, and an agent
that runs on a cloud model sends it to that provider**, under your agreement with them. With `list` that is
subject lines, senders and account names; with `read` and `organize` it is also the text of each message it opens.
With an agent that runs on a local model, it stays on your computer.

Mail is written by strangers, and some of it tries to instruct AI agents. Email Town tells the agent to treat it
as data, but no such instruction is reliable. What bounds the damage is what the tools cannot do. Within `organize`,
a misled agent could still archive or recategorize mail, or write a bad draft, so check the recipients and text of
a draft before you send it. Give the agent's other tools (shell, browser, a mail connector) the same thought: one of
those could send out what this one read.

The levels limit these tools. They are not a sandbox: a program that runs as you can already read your files.

## Limits

- Only mail loaded in Email Town is visible (100 messages per account at first, up to 1,000 with **Load more**),
  and only the folder that is open. The agent cannot switch the folder under you; it is told to ask.
- Attachments cannot be read or added.
- `desktop.log` records the changes an agent makes, without mail content. It does not record what an agent read.
