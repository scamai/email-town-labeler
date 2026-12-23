# Unified on-device mail workbench queue

Product objective: explicitly authorized inboxes from many providers appear in one local place,
with shared categories and fast daily handling. Finishing a message is provider Archive, independent of its category.
The user requested implementation through a usable local app, not a sequence of proposal phases.

## Implemented and exercised locally

- [x] Existing-client Gmail label visibility audit/repair and daily inbox queries.
- [x] Independent named per-account labeling services; default service preserved.
- [x] Authenticated loopback workbench, multi-account registry, Gmail/Graph/TLS IMAP readers.
- [x] One local classifier shared across workbench accounts; no cross-account contact inference.
- [x] Unified inbox, account/category/date/Unread filters, subject/sender search over loaded mail, sanitized HTML
  and plain-text preview, folders and explicit mail actions; finishing is Archive (`e`/`d`) with a 5-second Undo.
- [x] Account-scoped manual categories, per-sender category rules, Inbox bundles, batch actions, atomic stale-safe undo.
- [x] Explicit enrollment, per-account health, pause/resume and identity-checked reauthorization.
- [x] System-vault IMAP passwords, private OAuth files; explicitly saved drafts in a private local store.
- [x] Start/reopen/stop background process and a reproducible macOS double-click launcher.
- [x] English-first UI and recovery messages; semantic category colors in light/dark themes.
- [x] Shared vector logo, favicon and packaged macOS icon, with a reproducible asset build.
- [x] Synthetic two-account browser checks in four widths and both themes; real HTTP and persisted-state checks.
- [x] Existing authorized Gmail read-only runtime: 100 inbox messages loaded, ready, no model error.

## Real-account acceptance still requires those accounts' authorization

- [ ] Connect the user's remaining Gmail / Microsoft / IMAP accounts through the workbench.
  No client credential extraction; each grant must be completed by the mailbox owner.
- [ ] Verify two real accounts simultaneously, new-mail arrival, token expiry and reauthorization;
  synthetic adapter tests do not prove real provider/tenant behavior.
- [ ] Verify IMAP OS vault enrollment on the user's chosen provider and Microsoft tenant device flow.
- [ ] Dedicated authorized send/reply/attachment/trash/restore round trips on each provider; fixture tests do not establish live provider acceptance.
- [ ] Dedicated test-mailbox round trip: classify → correction in Gmail / Outlook / Apple Mail →
  server label state → existing CLI learning. Read-only native visibility was checked; mutation was not.

## Remaining product work

- [x] AI agents can use the open workbench through MCP, at a level the user chooses ([guide](docs/agents.md)).
- [ ] Agent access to a folder other than the open one, and a record in the UI of what an agent changed.
- [x] Desktop category corrections feed on-device learning (personal head in the workbench's `personal.json`, #79).
- [x] Clarify loaded-mail search and filtered selection, rename the catch-all to Other mail,
  and report Google sign-in phases with cancellation and retry in the desktop UI.
- [ ] Search mail history across folders. Keep the search scope and the scope of any subsequent
  bulk action visible.
- [ ] Show the final outcome of bulk actions, with retry limited to confirmed failures.
  Make quitting during the send undo window an explicit choice.
- [ ] Optional write-back of desktop corrections to provider labels/categories; desktop corrections do not yet
  reach the Gmail labeler's own learning.
- [ ] Incremental Graph/IMAP sync, custom-folder scope, and broader history beyond the bounded per-folder window.
- [ ] Account disconnect/revocation/removal policy, without erasing other accounts or silently discarding workflow state.
- [ ] Measure multi-account resource use and review classification on consented Chinese and bilingual
  mail. Count messages requiring a reply or deadline follow-up that land outside Action needed.
- [ ] Public distribution: OAuth verification/public client strategy, Windows code signing (macOS releases are
  signed and notarized: docs/releasing.md), update/rollback/uninstall.
  Neither the local launcher nor the app is a complete replacement for an email client yet.
- [x] Desktop app: macOS, Windows and Linux package builds plus window/TLS/start/quit smokes passed in
  [Desktop app run 43191205293](https://github.com/scamai/email-town-labeler/actions/runs/43191205293).
- [ ] Intel Mac build; GUI checks of attachment save, file picker and external links in the native window.
  The owner's updated signed installation still needs unlocked signing credentials and native acceptance;
  see [the daily-mail review](docs/daily-mail-review.md).

Usage: [本机工作台](docs/desktop-workbench.md) · [English guide](docs/desktop-workbench.en.md).
Existing-client acceptance protocol: [client workflow](docs/client-workflow.md).
