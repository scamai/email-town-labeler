// Tidy up: approve what leaves the Inbox, one decision per sender, and go through the replies people are
// waiting for. The server suggests (desktop/tidy.py); nothing changes in a mailbox until a button here says so.
(() => {
  "use strict";
  const host = window.EmailTownMailHost;
  const mail = window.EmailTownMail;
  if (!host || !mail) return;
  const $ = (id) => document.getElementById(id);
  const pane = $("tidyPane");
  const VERBS = { trash: "Trash", archive: "Archive", keep: "Keep" };
  const DRAFTS_AT_ONCE = 3;
  const local = {
    open: false,
    plan: null,
    error: "",
    choices: new Map(), // group -> what was picked here, before it is approved
    drafts: new Map(), // message id -> {state: "waiting" | "ready" | "error", ...}
    drafting: 0,
    settingAuto: false,
    cleaning: false,
    turningOn: false,
    shown: "",
    timer: null,
    again: false,
    loading: false,
  };
  const plural = (n, word) => `${n.toLocaleString("en-US")} ${word}${n === 1 ? "" : "s"}`;
  const groupKey = (group) => [group.account_id, group.address || group.name, group.category].join("\n");
  const choiceOf = (group) => local.choices.get(groupKey(group)) || group.choice;
  const row = (id) => host.state.messages.find((m) => m.id === id);
  const writable = (accountId) => {
    const account = host.state.accounts.find((a) => a.id === accountId);
    return Boolean(account?.enabled && account.capabilities?.write === true);
  };
  function make(tag, className = "", content = "") {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content) node.textContent = content;
    return node;
  }
  function button(label, className, focusKey, onClick) {
    const node = make("button", className, label);
    node.type = "button";
    node.dataset.tidyFocus = focusKey;
    node.addEventListener("click", onClick);
    return node;
  }

  // ─── Data ───
  async function load() {
    if (!local.open) return;
    if (local.loading) {
      local.again = true;
      return;
    }
    local.loading = true;
    try {
      local.plan = await host.api("/api/tidy");
      local.error = "";
      for (const [id, draft] of Object.entries(local.plan.drafts))
        if (local.drafts.get(id)?.state !== "ready") local.drafts.set(id, { state: "ready", ...draft });
    } catch (error) {
      local.error = error.message;
    } finally {
      local.loading = false;
    }
    render();
    draftNext();
    if (local.again) {
      local.again = false;
      changed();
    }
  }
  // The list changes many times while mail loads: ask for a new plan at most every 400 ms.
  function changed() {
    if (!local.open || local.timer) return;
    local.timer = setTimeout(() => {
      local.timer = null;
      load();
    }, 400);
  }
  function draftNext() {
    if (!local.open || !local.plan?.drafting.on) return;
    for (const id of local.plan.replies) {
      if (local.drafting >= DRAFTS_AT_ONCE) return;
      if (!local.drafts.has(id)) draft(id);
    }
  }
  async function draft(id, again = false) {
    local.drafts.set(id, { state: "waiting" });
    local.drafting += 1;
    render();
    try {
      const result = await host.api("/api/draft-reply", {
        method: "POST",
        body: JSON.stringify({ id, again }),
      });
      local.drafts.set(id, { state: "ready", ...result });
    } catch (error) {
      local.drafts.set(id, { state: "error", message: error.message });
    } finally {
      local.drafting -= 1;
    }
    render();
    draftNext();
  }

  // ─── Actions ───
  const movable = () =>
    (local.plan?.groups || []).filter((g) => choiceOf(g) !== "keep" && writable(g.account_id));
  function idsFor(choice) {
    return movable()
      .filter((g) => choiceOf(g) === choice)
      .flatMap((g) => g.ids);
  }
  async function move(batches, doneWord) {
    const jobs = [];
    let total = 0;
    let problem = "";
    try {
      for (const [action, ids] of batches)
        for (let at = 0; at < ids.length; at += 500) {
          const chunk = ids.slice(at, at + 500);
          const job = await host.api("/api/mail-action", {
            method: "POST",
            body: JSON.stringify({ request_id: crypto.randomUUID(), action, ids: chunk }),
          });
          jobs.push(job.job_id);
          total += chunk.length;
        }
    } catch (error) {
      problem = error.message;
    }
    await host.loadState();
    if (!jobs.length) {
      host.showToast(`${problem} Nothing was changed.`);
      return;
    }
    host.showActionToast(
      `${doneWord} ${plural(total, "message")}${problem ? `. The rest was not changed: ${problem}` : ""}`,
      async () => {
        const undone = await Promise.allSettled(
          jobs.map((id) =>
            host.api("/api/mail-undo", { method: "POST", body: JSON.stringify({ job_id: id }) }),
          ),
        );
        await host.loadState();
        return undone.every((r) => r.status === "fulfilled")
          ? "Undone. Nothing was changed in your mailbox."
          : "Part of this had already reached your mailbox. Look in Trash or Archive for it.";
      },
      Math.max(1, host.state.undoSeconds ?? 5) * 1000,
    );
    jobs.forEach((id) =>
      mail.pollJob(id).then(
        (job) => {
          if (!["complete", "cancelled", "pending"].includes(job.status)) host.showToast(mail.jobMessage(job));
        },
        () => {},
      ),
    );
  }
  async function cleanUp() {
    const groups = local.plan?.groups || [];
    const batches = [
      ["trash", idsFor("trash")],
      ["archive", idsFor("archive")],
    ];
    if (local.cleaning || !batches.some(([, ids]) => ids.length)) return;
    const choices = groups
      .filter((g) => local.choices.has(groupKey(g)) || movable().includes(g))
      .map((g) => ({ id: g.key, choice: choiceOf(g) }));
    host.uiLog?.("tidy-clean", { trash: batches[0][1].length, archive: batches[1][1].length });
    local.cleaning = true;
    render();
    try {
      for (let at = 0; at < choices.length; at += 1000)
        await host.api("/api/tidy-remember", {
          method: "POST",
          body: JSON.stringify({ choices: choices.slice(at, at + 1000) }),
        });
      await move(batches, "Cleaned up");
    } catch (error) {
      host.showToast(`${error.message} Nothing was changed.`);
    } finally {
      local.cleaning = false;
      await load();
    }
  }
  async function setDone(id) {
    try {
      const result = await host.api("/api/action", {
        method: "POST",
        body: JSON.stringify({ ids: [id], action: "done" }),
      });
      await host.loadState();
      await load();
      return result.undo;
    } catch (error) {
      host.showToast(error.message);
      return null;
    }
  }
  async function dismiss(id) {
    const token = await setDone(id);
    if (!token) return;
    host.showActionToast("Taken off this list", async () => {
      await host.api("/api/undo", { method: "POST", body: JSON.stringify({ token }) });
      await host.loadState();
      await load();
      return "Back on the list";
    });
  }
  async function reply(id) {
    try {
      const detail = await host.messageDetail(id);
      mail.openReply(detail, local.drafts.get(id)?.draft || "");
    } catch (error) {
      host.showToast(error.message);
    }
  }
  async function setDrafting(on) {
    if (local.turningOn) return;
    local.turningOn = true;
    render();
    try {
      await host.api("/api/drafting", { method: "POST", body: JSON.stringify({ on }) });
      local.drafts.clear();
    } catch (error) {
      host.showToast(error.message);
    } finally {
      local.turningOn = false;
      await load();
    }
  }
  async function setAuto(change, name) {
    if (local.settingAuto) return;
    local.settingAuto = true;
    try {
      await host.api("/api/auto-archive", { method: "POST", body: JSON.stringify(change) });
      host.showToast(
        change.on
          ? `New mail like this from ${name} will be archived as it arrives`
          : `New mail from ${name} will stay in your Inbox`,
      );
    } catch (error) {
      host.showToast(error.message);
    } finally {
      local.settingAuto = false;
      local.shown = ""; // a refused change must put the checkbox back
      await load();
    }
  }
  async function lookBack() {
    try {
      await host.api("/api/load-more", { method: "POST", body: "{}" });
      await host.loadState();
      render();
    } catch (error) {
      host.showToast(error.message);
    }
  }

  // ─── Clear out ───
  function groupRow(group) {
    const key = groupKey(group);
    const item = make("li", "tidy-group");
    const about = make("div", "tidy-about");
    const line = make("p", "tidy-name");
    line.append(make("strong", "", group.name));
    const badge = make("span", "category-badge", host.categoryName(group.category));
    badge.dataset.category = group.category;
    line.append(badge);
    const count = [plural(group.ids.length, "message")];
    if (group.unread) count.push(`${group.unread} unread`);
    if (host.state.accounts.length > 1) count.push(host.accountById(group.account_id)?.name || "Account");
    if (group.more) count.push(`${group.more} more after these`);
    if (group.remembered && !local.choices.has(key)) count.push("your last choice");
    const subjects = make("p", "tidy-subjects", group.subjects.join(" · "));
    subjects.title = group.subjects.join("\n");
    about.append(line, make("p", "tidy-count", count.join(" · ")), subjects);
    if (choiceOf(group) === "archive" && group.address) {
      const always = make("label", "tidy-auto");
      const box = make("input");
      box.type = "checkbox";
      box.toggleAttribute("checked", group.auto);
      box.dataset.tidyFocus = `${key}:auto`;
      box.disabled = local.settingAuto || !writable(group.account_id);
      box.addEventListener("change", () => setAuto({ id: group.key, on: box.checked }, group.name));
      always.append(box, make("span", "", "Archive new ones automatically"));
      about.append(always);
    }
    const picks = make("div", "tidy-picks");
    picks.setAttribute("role", "group");
    picks.setAttribute("aria-label", `${group.name}, ${host.categoryName(group.category)}`);
    for (const [choice, label] of Object.entries(VERBS)) {
      const pick = button(label, `tidy-pick is-${choice}`, `${key}:${choice}`, () => {
        local.choices.set(key, choice);
        render();
        if (group.auto && choice !== "archive") setAuto({ id: group.key, on: false }, group.name);
      });
      pick.setAttribute("aria-pressed", String(choiceOf(group) === choice));
      pick.disabled = local.cleaning || !writable(group.account_id);
      picks.append(pick);
    }
    item.append(about, picks);
    return item;
  }
  function clearOut() {
    const plan = local.plan;
    const section = make("section", "tidy-section");
    section.setAttribute("aria-labelledby", "tidyClearTitle");
    const title = make("h3", "", "Clear out");
    title.id = "tidyClearTitle";
    const trash = idsFor("trash").length;
    const archive = idsFor("archive").length;
    const go = button(
      local.cleaning
        ? "Cleaning up…"
        : trash + archive
          ? `Clean up ${plural(trash + archive, "message")}`
          : "Nothing to clean up",
      "button button-primary",
      "clean",
      cleanUp,
    );
    go.id = "tidyClean";
    go.disabled = local.cleaning || !(trash + archive);
    const heading = make("div", "tidy-heading");
    const words = make("div");
    words.append(title, make("p", "field-help", `${trash} to Trash · ${archive} to Archive. Starred mail stays.`));
    heading.append(words, go);
    section.append(heading);
    if (plan.waiting) section.append(make("p", "field-help", `${plural(plan.waiting, "message")} still being sorted.`));
    const locked = new Set(plan.groups.filter((g) => !writable(g.account_id)).map((g) => g.account_id));
    if (locked.size) {
      const names = [...locked].map((id) => host.accountById(id)?.name || "Account").join(", ");
      section.append(make("p", "field-help", `Email Town cannot move mail in ${names}. Reconnect it from its ⋯ menu.`));
    }
    if (plan.groups.length) {
      const list = make("ul", "tidy-list");
      const kept = plan.groups.filter((g) => g.choice === "keep");
      list.append(...plan.groups.filter((g) => g.choice !== "keep").concat(kept).map(groupRow));
      section.append(list);
    } else section.append(make("p", "tidy-empty", "Nothing to clear out."));
    if (plan.auto.length) {
      const auto = make("div", "tidy-rest");
      auto.append(
        make("strong", "", "Archived automatically"),
        make("p", "field-help", "While Email Town is open, new mail of these kinds goes to Archive. Starred mail stays."),
      );
      const list = make("ul", "tidy-rest-list");
      plan.auto.forEach((rule) => {
        const item = make("li");
        const kind = host.categoryName(rule.category);
        const stop = button("Stop", "text-button", `${rule.key}:stop`, () => setAuto({ key: rule.key, on: false }, rule.name));
        stop.setAttribute("aria-label", `Stop archiving ${kind} from ${rule.name}`);
        item.append(make("span", "", `${rule.name} · ${kind} · ${rule.count} so far`), stop);
        list.append(item);
      });
      auto.append(list);
      section.append(auto);
    }
    const more = host.state.accounts.some((a) => a.enabled && a.truncated) && host.state.limit < 1000;
    const foot = make("div", "tidy-foot");
    foot.append(make("p", "field-help", `Looking at the newest ${host.state.limit} messages in each account.`));
    if (more) {
      const back = button(host.state.refreshing ? "Loading…" : "Look further back", "text-button", "back", lookBack);
      back.disabled = host.state.refreshing;
      foot.append(back);
    }
    section.append(foot);
    return section;
  }

  // ─── Replies ───
  function replyCard(message) {
    const item = make("li", "tidy-reply");
    item.dataset.messageId = message.id;
    const line = make("p", "tidy-name");
    line.append(make("strong", "", host.senderName(message.sender)));
    item.append(line, make("p", "tidy-subject", message.subject));
    const drafted = local.drafts.get(message.id);
    const on = local.plan.drafting.on;
    if (on && (!drafted || drafted.state === "waiting"))
      item.append(make("p", "field-help", drafted ? "Claude is reading this…" : "Waiting for its turn"));
    if (drafted?.state === "error") item.append(make("p", "form-error", drafted.message));
    if (drafted?.state === "ready") {
      if (drafted.why) item.append(make("p", "tidy-why", drafted.why));
      if (drafted.draft) item.append(make("p", "tidy-draft", drafted.draft));
    }
    const actions = make("div", "tidy-actions");
    const ready = Boolean(drafted?.draft);
    actions.append(
      button(ready ? "Edit and send" : "Reply", "button button-secondary button-small", `${message.id}:reply`, () =>
        reply(message.id),
      ),
    );
    if (on && ["ready", "error"].includes(drafted?.state))
      actions.append(
        button(ready ? "Write another" : "Try again", "text-button", `${message.id}:again`, () =>
          draft(message.id, true),
        ),
      );
    actions.append(button("No reply needed", "text-button", `${message.id}:done`, () => dismiss(message.id)));
    item.append(actions);
    return item;
  }
  function replies() {
    const { drafting } = local.plan;
    const section = make("section", "tidy-section");
    section.setAttribute("aria-labelledby", "tidyReplyTitle");
    const messages = local.plan.replies.map(row).filter(Boolean);
    const needless = messages.filter((m) => {
      const d = local.drafts.get(m.id);
      return drafting.on && d?.state === "ready" && !d.needs_reply;
    });
    const open = messages.filter((m) => !needless.includes(m));
    const title = make("h3", "", drafting.on ? "Needs a reply" : "May need a reply");
    title.id = "tidyReplyTitle";
    const words = make("div");
    words.append(title, make("p", "field-help", "Nothing is sent until you press Send."));
    const heading = make("div", "tidy-heading");
    heading.append(words);
    if (drafting.on) heading.append(button("Stop drafting", "text-button", "off", () => setDrafting(false)));
    section.append(heading);
    if (!drafting.on) {
      const offer = make("div", "info-callout tidy-offer");
      offer.append(
        make("strong", "", "Have Claude write the first draft"),
        make(
          "p",
          "",
          drafting.available
            ? "Uses the Claude Code on this computer and your account there. The text of up to 20 messages listed here goes to Anthropic each time new ones appear. Everything else stays on this device."
            : "Install Claude Code on this computer and sign in, then come back here.",
        ),
      );
      if (drafting.available) {
        const turnOn = button("Draft replies with Claude", "button button-secondary button-small", "on", () =>
          setDrafting(true),
        );
        turnOn.id = "tidyDraftingOn";
        turnOn.disabled = local.turningOn;
        offer.append(turnOn);
      }
      section.append(offer);
    }
    if (open.length) {
      const list = make("ul", "tidy-list");
      list.append(...open.map(replyCard));
      section.append(list);
    } else section.append(make("p", "tidy-empty", "Nobody is waiting for a reply."));
    if (needless.length) {
      const rest = make("div", "tidy-rest");
      rest.append(make("strong", "", `${plural(needless.length, "message")} without a question for you`));
      const list = make("ul", "tidy-rest-list");
      needless.forEach((m) => {
        const item = make("li");
        item.append(
          make("span", "", `${host.senderName(m.sender)}: ${m.subject}`),
          button("Reply anyway", "text-button", `${m.id}:reply`, () => reply(m.id)),
        );
        list.append(item);
      });
      const ids = needless.filter((m) => !m.starred && writable(m.account_id)).map((m) => m.id);
      const archive = button(`Archive ${ids.length === 1 ? "it" : `these ${ids.length}`}`, "button button-secondary button-small", "archive-rest", async () => {
        host.uiLog?.("tidy-archive-rest", { count: ids.length });
        await move([["archive", ids]], "Archived");
        await load();
      });
      archive.disabled = !ids.length;
      rest.append(list, archive);
      section.append(rest);
    }
    return section;
  }

  // ─── Pane ───
  function render() {
    if (!local.open) return;
    const body = $("tidyBody");
    if (!local.plan || local.plan.folder !== "inbox") {
      body.replaceChildren(make("p", local.error ? "form-error" : "tidy-empty", local.error || "Reading your Inbox…"));
      local.shown = "";
      return;
    }
    const focused = body.contains(document.activeElement) ? document.activeElement.dataset.tidyFocus : "";
    const next = make("div", "tidy-columns");
    if (local.error) next.append(make("p", "form-error", local.error));
    next.append(clearOut(), replies());
    if (next.outerHTML === local.shown) return; // nothing visible changed: keep the page as it is
    local.shown = next.outerHTML;
    const top = body.scrollTop;
    body.replaceChildren(next);
    body.scrollTop = top;
    if (focused) {
      const again = [...body.querySelectorAll("[data-tidy-focus]")].find((n) => n.dataset.tidyFocus === focused);
      if (again && !again.disabled) again.focus({ preventScroll: true });
      else $("tidyClose").focus({ preventScroll: true });
    }
  }
  function open() {
    if (local.open) return;
    local.open = true;
    local.shown = "";
    host.uiLog?.("tidy-open", {});
    pane.hidden = false;
    $("workspace").inert = true;
    $("tidyButton").setAttribute("aria-expanded", "true");
    $("tidyClose").focus();
    if (host.state.folder !== "inbox") document.querySelector('[data-mail-folder="inbox"]').click();
    render();
    load();
  }
  function close() {
    if (!local.open) return;
    local.open = false;
    pane.hidden = true;
    $("workspace").inert = false;
    $("tidyButton").setAttribute("aria-expanded", "false");
    $("tidyButton").focus();
  }
  $("tidyButton").addEventListener("click", () => (local.open ? close() : open()));
  $("tidyClose").addEventListener("click", close);
  // The mail list behind the pane must not react to its single-key shortcuts.
  window.addEventListener(
    "keydown",
    (event) => {
      if (!local.open || document.querySelector("dialog[open]")) return;
      event.stopImmediatePropagation();
      if (event.key === "Escape") close();
    },
    true,
  );
  window.addEventListener("email-town-sent", (event) => {
    if (event.detail?.replyTo && local.plan?.replies.includes(event.detail.replyTo)) setDone(event.detail.replyTo);
  });
  window.EmailTownTidy = { changed };
})();
