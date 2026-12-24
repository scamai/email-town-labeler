// Tidy up: the pane, who sorts the Inbox, and the view for sorting on this computer: approve what leaves the
// Inbox, one decision per sender. The server suggests (desktop/tidy.py); in this view nothing changes in a
// mailbox until a button here says so. sorted.js draws the other view, where Claude sorts.
(() => {
  "use strict";
  const host = window.EmailTownMailHost;
  const mail = window.EmailTownMail;
  if (!host || !mail) return;
  const $ = (id) => document.getElementById(id);
  const pane = $("tidyPane");
  const VERBS = { trash: "Trash", archive: "Archive", keep: "Keep" };
  const local = {
    open: false,
    plan: null,
    error: "",
    choices: new Map(), // group -> what was picked here, before it is approved
    asking: false, // showing what Claude would get, before it gets anything
    switching: false,
    settingAuto: false,
    cleaning: false,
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
      if (mode() === "claude") await window.EmailTownSorted.load();
      else local.plan = await host.api("/api/tidy");
      local.error = "";
    } catch (error) {
      local.error = error.message;
    } finally {
      local.loading = false;
    }
    render();
    if (mode() === "claude") window.EmailTownSorted.draftNext();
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
  async function reply(id, draft = "") {
    try {
      const detail = await host.messageDetail(id);
      mail.openReply(detail, draft);
    } catch (error) {
      host.showToast(error.message);
    }
  }
  // ─── Who sorts ───
  const mode = () => (host.state.sorting?.mode === "claude" ? "claude" : "local");
  async function choose(next) {
    if (local.switching) return;
    if (next === "claude" && mode() === "local" && !local.asking) {
      local.asking = true;
      render({ top: true });
      return;
    }
    if (next === mode()) {
      local.asking = false;
      render({ top: true });
      return;
    }
    local.switching = true;
    render();
    try {
      await host.api("/api/sorting", { method: "POST", body: JSON.stringify({ mode: next }) });
      window.EmailTownSorted.reset();
      local.plan = null;
      local.asking = false;
      await host.loadState();
    } catch (error) {
      host.showToast(error.message);
    } finally {
      local.switching = false;
      await load();
    }
  }
  function consent() {
    const box = make("div", "info-callout tidy-offer");
    const can = local.plan?.claude !== false;
    box.append(make("strong", "", "Let Claude sort your Inbox"));
    const points = make("ul");
    (can
      ? [
          "Claude gets the sender, subject and date of the mail in your Inbox. It gets the text too unless a program plainly sent it, when the subject is not enough, and when it drafts a reply.",
          "That goes to Anthropic through the Claude Code on this computer, under your own account and its limits.",
          "Mail you do not need to see is archived without asking. You can look it over and put it back.",
          "Nothing goes to Trash and nothing is sent until you press.",
        ]
      : ["Install Claude Code on this computer and sign in, then come back here."]
    ).forEach((point) => points.append(make("li", "", point)));
    box.append(points);
    const actions = make("div", "tidy-actions");
    if (can) {
      const go = button(local.switching ? "Starting…" : "Let Claude sort", "button button-primary", "claude:on", () => choose("claude"));
      go.id = "sortingOn";
      go.disabled = local.switching;
      actions.append(go);
    }
    actions.append(button("Not now", "button button-quiet", "claude:off", () => choose("local")));
    box.append(actions);
    return box;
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
  // Senders you archive automatically: shown however the rest is sorted, since the rule runs either way.
  function autoList(rules) {
    const auto = make("div", "tidy-rest");
    auto.append(
      make("strong", "", "Archived automatically"),
      make("p", "field-help", "While Email Town is open, new mail of these kinds goes to Archive. Starred mail stays."),
    );
    const list = make("ul", "tidy-rest-list");
    rules.forEach((rule) => {
      const item = make("li");
      const kind = host.categoryName(rule.category);
      const stop = button("Stop", "text-button", `${rule.key}:stop`, () => setAuto({ key: rule.key, on: false }, rule.name));
      stop.setAttribute("aria-label", `Stop archiving ${kind} from ${rule.name}`);
      item.append(make("span", "", `${rule.name} · ${kind} · ${rule.count} so far`), stop);
      list.append(item);
    });
    auto.append(list);
    return auto;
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
    if (plan.auto.length) section.append(autoList(plan.auto));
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
    const actions = make("div", "tidy-actions");
    actions.append(
      button("Reply", "button button-secondary button-small", `${message.id}:reply`, () => reply(message.id)),
      button("No reply needed", "text-button", `${message.id}:done`, () => dismiss(message.id)),
    );
    item.append(line, make("p", "tidy-subject", message.subject), actions);
    return item;
  }
  function replies() {
    const section = make("section", "tidy-section");
    section.setAttribute("aria-labelledby", "tidyReplyTitle");
    const title = make("h3", "", "May need a reply");
    title.id = "tidyReplyTitle";
    const words = make("div");
    words.append(title, make("p", "field-help", "Nothing is sent until you press Send."));
    const heading = make("div", "tidy-heading");
    heading.append(words);
    section.append(heading);
    const messages = local.plan.replies.map(row).filter(Boolean);
    if (messages.length) {
      const list = make("ul", "tidy-list");
      list.append(...messages.map(replyCard));
      section.append(list);
    } else section.append(make("p", "tidy-empty", "Nobody is waiting for a reply."));
    return section;
  }

  // ─── Pane ───
  function contents() {
    if (local.asking) return consent();
    if (mode() === "claude") return window.EmailTownSorted.ready() ? window.EmailTownSorted.render() : null;
    if (!local.plan || local.plan.folder !== "inbox") return null;
    const columns = make("div", "tidy-columns");
    columns.append(clearOut(), replies());
    return columns;
  }
  function render({ top = false } = {}) {
    if (!local.open) return;
    const body = $("tidyBody");
    for (const pick of document.querySelectorAll("[data-tidy-mode]")) {
      const on = pick.dataset.tidyMode === (local.asking ? "claude" : mode());
      pick.classList.toggle("is-active", on);
      pick.setAttribute("aria-pressed", String(on));
      pick.disabled = local.switching;
    }
    const content = contents();
    if (!content) {
      body.replaceChildren(make("p", local.error ? "form-error" : "tidy-empty", local.error || "Reading your Inbox…"));
      local.shown = "";
      return;
    }
    const focused = body.contains(document.activeElement) ? document.activeElement.dataset.tidyFocus : "";
    const next = make("div", "tidy-content");
    if (local.error) next.append(make("p", "form-error", local.error));
    next.append(content);
    if (next.outerHTML === local.shown) return; // nothing visible changed: keep the page as it is
    local.shown = next.outerHTML;
    const at = top ? 0 : body.scrollTop;
    body.replaceChildren(next);
    body.scrollTop = at;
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
    local.asking = false;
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
      else if (mode() === "claude") window.EmailTownSorted.keydown(event);
    },
    true,
  );
  window.addEventListener("email-town-sent", (event) => {
    if (local.open && event.detail?.replyTo) setDone(event.detail.replyTo);
  });
  document.querySelectorAll("[data-tidy-mode]").forEach((pick) =>
    pick.addEventListener("click", () => choose(pick.dataset.tidyMode)),
  );
  window.EmailTownTidy = {
    autoList, changed, load, render, close, reply, move, host, mail, make, button, plural, writable,
    showing: (which) => local.open && mode() === which,
  };
})();
