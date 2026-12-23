# Architecture

A short tour for contributors. The contracts between modules are specified in
[design-spec.md](design-spec.md); this page explains how the pieces fit.

## Overview

```mermaid
flowchart TB
  cli["cli.py<br/>setup, login, run, once, backfill, status, undo,<br/>labels, triage, model, learn, personalize,<br/>contacts, service, doctor, gcp-setup, desktop, mcp"]
  cli --> eng["engine.py<br/>Engine"]
  eng --> gc["gmail/client.py<br/>GmailClient (retries, batching)"]
  eng --> lm["gmail/labels.py<br/>LabelMap (class <-> label id)"]
  eng --> mdl["models/registry.py<br/>load_model(ref) -> Classifier"]
  eng --> st["state.py<br/>Store (SQLite, WAL)"]
  eng --> pol["policy.py<br/>probabilities -> final class"]
  eng --> con["contacts.py<br/>addresses from headers"]
  gc --> parse["gmail/parse.py<br/>raw message -> EmailRecord"]
  gc --> auth["gmail/auth.py<br/>OAuth: loopback / headless"]
  mdl --> be["models/backends/*<br/>rules, embedding_probe, onnx_classifier,<br/>hf_sequence_classifier, onnx_sequence_classifier, ollama_choice"]
  mdl --> hub["models/hub.py<br/>HF / URL download, sha256"]
  be --> feat["features.py<br/>email_text(record)"]
  eng --> lrn["learn.py<br/>personal head on stored scores,<br/>re-tuned thresholds"]
  lrn --> st
  cli --> lrn
  cli --> pers["personalize.py<br/>refit head from corrections"]
  cli --> svc["service.py<br/>launchd / systemd --user / Task Scheduler"]
  cli --> cfg["config.py<br/>TOML + paths"]
  cli --> upd["update_check.py<br/>newer release? (interactive only, daily)"]
  cli --> wf["workflow.py<br/>triage searches, label visibility"]
  wf --> gc
  cli --> desk["desktop/<br/>server.py (loopback HTTP), manager.py (Workbench),<br/>providers.py (Gmail, Graph, IMAP/SMTP), cache.py,<br/>learning.py, state.py, mail.py, web/ (UI)"]
  desk --> mdl
  desk --> pol
  desk --> lrn
  gc <--> G[("Gmail API")]
  desk <--> P[("Gmail API, Microsoft Graph,<br/>IMAP/SMTP")]
  upd -.-> R[("GitHub Releases<br/>latest.json")]
```

## The sync loop

`Engine.sync_once()` is one poll. `run` calls it every `poll_seconds`.

```mermaid
sequenceDiagram
  participant E as Engine
  participant S as Store (SQLite)
  participant G as Gmail API
  participant M as Model
  E->>S: last history id
  alt first run
    E->>G: getProfile -> historyId (start from now)
    E->>G: messages.list(SENT) + messages.get(format=metadata, To/Cc/Bcc) - contacts scan
  else
    E->>G: history.list(startHistoryId) [messageAdded, labelAdded, labelRemoved]
    alt 404: history expired
      E->>G: messages.list(INBOX, recent) - recovery scan
    end
  end
  E->>G: messages.get(format=metadata) for SENT messages in history
  E->>S: add_contacts(recipients)
  E->>E: label events on messages we decided -> corrections
  E->>S: record_feedback(id, predicted, corrected)
  E->>E: filter eligible new messages
  E->>G: messages.get(format=full), batched
  E->>M: predict(records)
  M-->>E: Prediction(cls, prob, probs)
  E->>S: known_contacts(senders)
  E->>E: policy.decide: thresholds, contact guard, confidence bar, new sender
  E->>G: messages.modify(add=[e/<class>])
  E->>S: record_decision(id, final cls, model cls, prob, probs, model_id, applied)
  E->>S: new history id
```

Properties that matter:

- **Incremental.** Gmail's history API returns only what changed since the last stored
  history id, so an idle poll is one cheap call.
- **Restartable.** The history id is saved after each successful poll. Crashing mid-poll
  repeats at most that poll; already-decided messages are skipped.
- **Self-healing.** If the history id is too old, Gmail returns 404; the engine scans recent
  inbox mail instead and resumes from a fresh history id.
- **Backs off.** Transient errors (429, 5xx, rate-limit 403s) are retried with exponential
  backoff and jitter in `GmailClient`; repeated poll failures back off in the loop, capped.
- **Reconnects.** A transport error (no HTTP response: broken pipe, reset, timeout, DNS, TLS)
  drops httplib2's connection pool and retries on a fresh connection, three times within about
  4 s. httplib2 re-raises such errors without closing the connection, so after a sleep or a
  network change the dead connection stayed in the pool and the next poll failed on it again.
  `status` reports a poll error only while no poll has succeeded since.
- **Never destructive.** The only label changes are adds/removes of labels under the
  configured prefix (see [privacy.md](privacy.md#what-gmailmodify-allows-and-what-email-town-labeler-does)).

## Feedback capture and learning

The same history call that delivers new mail also reports label changes. When a label under
our prefix is removed from, or added to, a message email-town-labeler decided on, the engine records
`(message id, predicted class, corrected class or none)`. When a Town label (the "teacher",
`[teacher_labels]`) appears on such a message, it records the class it means. No content is
stored, only ids and class names.

Each decision also keeps the model's scores (log-probabilities) and eight yes/no features, so
`learn.py` can train without the model or the mail: it turns corrections, removals, teacher
labels and long-kept labels into weighted examples, fits a small logistic-regression head on
`[scores, features]` anchored to the identity, weighting each signal by how recently it was given,
activates it only if it beats the model forward in time (each later block of signals predicted from
the earlier ones), and re-tunes the policy thresholds. The result is `personal.json`; the
engine applies it between `model.predict` and `policy.decide` and reloads it when it changes.
`run_forever` runs learning on schedule (`[learn] auto`). `personalize` (head-based models only)
instead re-fetches corrected messages from Gmail to refit the model's own head.

## Models

A model is a package (`model.json` + files) resolved by `registry.load_model(ref)` and run by
a backend. The engine only sees the `Classifier` protocol from `models/base.py`. Details:
[models.md](models.md).

## State

`state.sqlite` (WAL mode, versioned schema) has key/value settings (history id, bootstrap
info, your account address, poll counts and last error type, learning schedule), decisions (id,
class, probability, probabilities, scores, yes/no features, model id, personal head id, applied
flag, decision time, arrival time), feedback (id, predicted, corrected, time), teacher labels
(id, class, time) and contacts (lower-cased addresses you have sent mail to, first-sent time).
Nothing in it is mail content; the only addresses are your own and your contacts'
([privacy.md](privacy.md#what-is-stored-on-disk)).

## Agent access

`desktop/agent.py` is an MCP server over stdio, started by an agent's client (`email-town-labeler mcp`, or the app's
binary with `--mcp`). It is a client of the running workbench: it finds it as the launcher does (`launch.json`, checked
by HMAC) and calls the same loopback API as the page, so there is one owner of the mailbox connections, queue and
receipts. `TOOLS` holds each tool's access level and JSON Schema; `check` validates input against that same schema.
Category changes carry `by: "agent"`: the workbench then keeps your own choices and sender rules, and learning skips
those messages. It speaks both the 2026-07-28 per-request protocol and the older `initialize` handshake.
[User guide](agents.md).

## Background service

`service.py` installs `email-town-labeler run` to start at login:

| OS | Mechanism | File |
|---|---|---|
| macOS | launchd user agent | `~/Library/LaunchAgents/...plist` |
| Linux | systemd user unit | `~/.config/systemd/user/...service` (use `loginctl enable-linger` to run while logged out) |
| Windows | Task Scheduler, on logon | task `email-town-labeler` |

On servers, prefer Docker (`restart: unless-stopped`) or your own process manager running
`email-town-labeler run`.

**Memory.** Under `run`, a large model (the four ML backends) runs in a child process
(`models/worker.py`, `WorkerModel`): records go to it and predictions come back over its
stdin/stdout. After each poll `run_forever` calls `release_if_idle()`, which ends the child after
`[model] keep_loaded_minutes` (10) without mail; the next mail starts a new one. A child process
is used because dropping the onnxruntime session inside the service gave back only about half
of its memory (about 1.4 of 3 GB, measured on macOS). `rules`, `ollama_choice`, third-party
backends and `keep_loaded_minutes = -1` load in-process as before.

## Testing without Google

`tests/fakes/fake_service.py` is an in-memory, `googleapiclient`-shaped Gmail with history
semantics, so the real `GmailClient` and `Engine` run end to end against it with the `rules`
model: no network, no weights, no real mail. See
[CONTRIBUTING.md](../CONTRIBUTING.md#running-tests).

## Cross-platform rules

`pathlib` everywhere; paths from `platformdirs`; no shell-isms; OS-specific code only in
`service.py`. CI runs on Linux with Python 3.10 to 3.13, and on macOS and Windows with 3.10 and 3.12
(macOS on the project's own Mac, for `main` only: pull requests run Linux and Windows).
