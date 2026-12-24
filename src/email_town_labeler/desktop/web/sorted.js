// Tidy up while Claude sorts the Inbox: what needs you, what is worth knowing, and a quick look over what was
// sorted away. The server decides and records (desktop/sorter.py); this draws it and sends what you press.
(() => {
  "use strict";
  const tidy = window.EmailTownTidy;
  if (!tidy) return;
  const { host, mail, make, button, plural, writable, move } = tidy;
  const DRAFTS_AT_ONCE = 3;
  const MAX_DRAFTS = 20; // the replies at the top; the next ones follow as these are dealt with
  const KIND = { reply: "Reply", do: "To do", unsure: "Not sure" };
  const local = {
    view: null,
    tab: "needs",
    earlier: false,
    open: new Set(), // lines opened to show each message
    drafts: new Map(), // message id -> {state: "waiting" | "ready" | "error", ...}
    drafting: 0,
    busy: false,
  };
  const row = (id) => host.state.messages.find((m) => m.id === id);
  const post = (path, data) => host.api(path, { method: "POST", body: JSON.stringify(data) });
  const idsOf = (lines) => lines.flatMap((line) => line.items.map((item) => item.id));
  const day = (at) => new Date(at).toLocaleDateString("en-US", { month: "short", day: "numeric" });

  async function load() {
    local.view = await host.api(`/api/sorted${local.earlier ? "?earlier=1" : ""}`);
    for (const [id, draft] of Object.entries(local.view.drafts))
      if (local.drafts.get(id)?.state !== "ready") local.drafts.set(id, { state: "ready", ...draft });
  }
  function reset() {
    Object.assign(local, { view: null, tab: "needs", earlier: false });
    local.drafts.clear();
    local.open.clear();
  }

  // ─── Actions ───
  async function act(work) {
    if (local.busy) return;
    local.busy = true;
    tidy.render();
    try {
      await work();
    } catch (error) {
      host.showToast(error.message);
    } finally {
      local.busy = false;
      await tidy.load();
    }
  }
  function keep(line, ids, away) {
    act(async () => {
      const result = await post("/api/sorted-keep", { ids });
      host.uiLog?.("sorted-keep", { count: ids.length, away });
      const done = away ? `Put back ${plural(ids.length, "message")}` : `Kept ${plural(ids.length, "message")}`;
      if (!result.stays.length) {
        host.showToast(done);
        return;
      }
      host.showActionToast(
        `${done}. New mail from ${line.name} will stay in your Inbox`,
        async () => {
          await post("/api/sorted-let-go", { keys: result.stays });
          await tidy.load();
          return `Claude still sorts new mail from ${line.name}`;
        },
        8000,
        "Only this time",
      );
    });
  }
  const letGo = (sender) =>
    act(async () => {
      await post("/api/sorted-let-go", { keys: [sender.key] });
      host.showToast(`Claude sorts new mail from ${sender.name} again`);
    });
  const seen = (lines) => act(() => post("/api/sorted-seen", { ids: idsOf(lines) }));
  const away = (action, ids, word) =>
    act(() => {
      host.uiLog?.("sorted-move", { action, count: ids.length });
      return move([[action, ids]], word);
    });
  async function draftNext() {
    const replies = (local.view?.needs || []).filter((need) => need.to === "reply").slice(0, MAX_DRAFTS);
    for (const { items } of replies) {
      if (local.drafting >= DRAFTS_AT_ONCE) return;
      if (!local.drafts.has(items[0].id)) draft(items[0].id);
    }
  }
  async function draft(id, again = false) {
    local.drafts.set(id, { state: "waiting" });
    local.drafting += 1;
    tidy.render();
    try {
      local.drafts.set(id, { state: "ready", ...(await post("/api/draft-reply", { id, again })) });
    } catch (error) {
      local.drafts.set(id, { state: "error", message: error.message });
    } finally {
      local.drafting -= 1;
    }
    tidy.render();
    if (tidy.showing("claude")) draftNext();
  }

  // ─── One line per sender ───
  function lineRow(line, pile) {
    const ids = line.items.map((item) => item.id);
    const key = `${pile}:${line.name}:${ids[0]}`;
    const many = ids.length > 1;
    const item = make("li", "sorted-line");
    const main = make("div", "sorted-main");
    const opened = local.open.has(key);
    const toggle = button("", "sorted-toggle", key, () => {
      if (opened) local.open.delete(key);
      else local.open.add(key);
      tidy.render();
    });
    toggle.setAttribute("aria-expanded", String(opened));
    toggle.append(
      make("span", "sorted-who", line.name),
      make("span", "sorted-what", line.what.join(" · ") || line.items[0].subject),
      make("span", "sorted-count", many ? String(ids.length) : ""),
    );
    toggle.title = line.items[0].subject;
    main.append(toggle);
    const verb = pile === "trash" || pile === "ready" ? "Keep" : "Put back";
    const back = button(verb, "text-button sorted-back", `${key}:back`, () => keep(line, ids, verb === "Put back"));
    back.setAttribute("aria-label", `${verb} ${plural(ids.length, "message")} from ${line.name}`);
    back.disabled = local.busy;
    main.append(back);
    item.append(main);
    if (opened) {
      const list = make("ul", "sorted-items");
      line.items.forEach((message) => {
        const one = make("li");
        const words = make("p");
        words.append(make("span", "", message.subject), make("small", "", message.what));
        one.append(make("time", "", day(message.date)), words);
        if (many) {
          const single = button(verb, "text-button", `${key}:${message.id}`, () =>
            keep(line, [message.id], verb === "Put back"),
          );
          single.setAttribute("aria-label", `${verb}: ${message.subject}`);
          single.disabled = local.busy;
          one.append(single);
        }
        list.append(one);
      });
      item.append(list);
    }
    return item;
  }
  function lineList(lines, pile) {
    const box = make("div", "sorted-lines");
    const check = pile === "know" ? [] : lines.filter((line) => line.check);
    const rest = lines.filter((line) => !check.includes(line));
    for (const [title, some, name] of [
      ["Check these first", check, "sorted-check"],
      [check.length ? "The rest" : "", rest, ""],
    ]) {
      if (!some.length) continue;
      if (title) box.append(make("h4", "", title));
      const list = make("ul", name);
      list.append(...some.map((line) => lineRow(line, pile)));
      box.append(list);
    }
    return box;
  }
  function heading(id, title, count, help, ...actions) {
    const box = make("div", "tidy-heading");
    const words = make("div");
    const name = make("h3", "", title);
    name.id = id;
    if (count) name.append(" ", make("span", "sorted-total", count.toLocaleString("en-US")));
    words.append(name, make("p", "field-help", help));
    box.append(words, ...actions);
    return box;
  }
  function section(id, ...children) {
    const box = make("section", "tidy-section");
    box.setAttribute("aria-labelledby", id);
    box.append(...children);
    return box;
  }

  // ─── Needs you ───
  // The plan and the list arrive separately: leave out what has just left the Inbox.
  const present = (needs) =>
    needs
      .map((need) => ({ ...need, items: need.items.filter((item) => row(item.id)) }))
      .filter((need) => need.items.length);
  const kindLabel = (to) => {
    const kind = make("span", "sorted-kind", KIND[to]);
    kind.dataset.kind = to;
    return kind;
  };
  function openButton(need) {
    const open = button("Open", "text-button", `${need.id}:open`, () => {
      tidy.close();
      host.openMessage(need.id, { via: "tidy" });
    });
    open.setAttribute("aria-label", `Open: ${need.what}`);
    return open;
  }
  function archiveButton(label, ids, name, key) {
    const allowed = ids.filter((id) => writable(row(id)?.account_id));
    const go = button(label, "text-button", key, () => away("archive", allowed, "Archived"));
    go.setAttribute("aria-label", `Archive: ${name}`);
    go.disabled = local.busy || !allowed.length;
    return go;
  }
  // Many of a kind from one sender: one entry, opened to go through them.
  function needGroup(to, name, items) {
    const key = `needs:${name}`;
    const opened = local.open.has(key);
    const item = make("li", "sorted-need");
    const words = make("div", "sorted-words");
    const from = make("p", "sorted-from", items.map((one) => one.what).join(" · "));
    words.append(make("strong", "", `${items.length} from ${name}`), from);
    if (opened) {
      from.hidden = true;
      const list = make("ul", "sorted-items");
      items.forEach((need) => {
        const one = make("li");
        const text = make("p");
        text.append(make("span", "", need.what), make("small", "", need.subject));
        one.append(make("time", "", day(need.date)), text, openButton(need), archiveButton("Archive", [need.id], need.what, `${need.id}:done`));
        list.append(one);
      });
      item.append(list);
    }
    const actions = make("div", "tidy-actions");
    const toggle = button(opened ? "Hide" : "Show", "text-button", key, () => {
      if (opened) local.open.delete(key);
      else local.open.add(key);
      tidy.render();
    });
    toggle.setAttribute("aria-expanded", String(opened));
    toggle.setAttribute("aria-label", `${opened ? "Hide" : "Show"} ${items.length} from ${name}`);
    const ids = items.map((one) => one.id);
    actions.append(toggle, archiveButton(`Archive ${ids.length}`, ids, `${ids.length} from ${name}`, `${key}:done`));
    item.prepend(kindLabel(to), words, actions); // an opened list goes below them, full width
    return item;
  }
  function needRow({ to, name, items }) {
    if (items.length > 1) return needGroup(to, name, items);
    const need = { ...items[0], to };
    const message = row(need.id);
    const drafted = need.to === "reply" ? local.drafts.get(need.id) : null;
    const item = make("li", "sorted-need");
    item.dataset.messageId = need.id;
    const words = make("div", "sorted-words");
    const from = make("p", "sorted-from", `${host.senderName(message.sender)} · ${day(need.date)} · ${message.subject}`);
    from.title = message.subject;
    words.append(make("strong", "", need.what || message.subject), from);
    if (drafted?.state === "waiting")
      words.append(make("p", "field-help", "Claude is writing a draft…"));
    if (drafted?.state === "error") words.append(make("p", "form-error", drafted.message));
    if (drafted?.draft) words.append(make("p", "tidy-draft", drafted.draft));
    const actions = make("div", "tidy-actions");
    if (need.to === "reply") {
      actions.append(
        button(drafted?.draft ? "Edit and send" : "Reply", "button button-secondary button-small", `${need.id}:reply`, () =>
          tidy.reply(need.id, drafted?.draft || ""),
        ),
      );
      // Past the first MAX_DRAFTS nothing is written, or sent to Claude, until asked for.
      const ask = !drafted ? "Draft a reply" : drafted.draft ? "Write another" : "Try again";
      if (drafted?.state !== "waiting")
        actions.append(button(ask, "text-button", `${need.id}:again`, () => draft(need.id, true)));
    }
    actions.append(openButton(need), archiveButton("Archive", [need.id], need.what || message.subject, `${need.id}:done`));
    if (need.to === "reply") words.append(actions);
    item.append(kindLabel(to), words);
    if (need.to !== "reply") item.append(actions);
    return item;
  }
  function needsPanel() {
    const { needs, know, status, waiting } = local.view;
    const open = present(needs);
    const first = section(
      "sortedNeedsTitle",
      heading("sortedNeedsTitle", "Needs you", idsOf(open).length, "These stay in your Inbox. Nothing is sent until you press Send."),
    );
    if (open.length) {
      const list = make("ul", "tidy-list");
      list.append(...open.map(needRow));
      first.append(list);
    } else first.append(make("p", "tidy-empty", waiting && status.state === "sorting" ? "Nothing yet." : "Nothing needs you."));
    const read = button("Done reading", "button button-secondary button-small", "know:seen", () => seen(know));
    read.disabled = local.busy;
    const second = section(
      "sortedKnowTitle",
      heading("sortedKnowTitle", "Worth knowing", idsOf(know).length, "One look is enough. Already in Archive.", ...(know.length ? [read] : [])),
    );
    second.append(know.length ? lineList(know, "know") : make("p", "tidy-empty", "Nothing new."));
    return [first, second];
  }

  // ─── Sorted away ───
  function sortedPanel() {
    const { archived, to_archive: ready, to_trash: trash } = local.view;
    const right = button("All looks right", "button button-secondary button-small", "archived:seen", () => seen(archived));
    right.disabled = local.busy;
    const first = section(
      "sortedArchivedTitle",
      heading("sortedArchivedTitle", "Archived", idsOf(archived).length, "Out of your Inbox, kept in Archive.", ...(archived.length ? [right] : [])),
    );
    if (ready.length) {
      const ids = idsOf(ready).filter((id) => writable(row(id)?.account_id));
      const offer = make("div", "tidy-rest");
      const go = button(`Archive ${ids.length}`, "button button-secondary button-small", "ready:go", () => away("archive", ids, "Archived"));
      go.disabled = local.busy || !ids.length;
      offer.append(make("strong", "", `${plural(idsOf(ready).length, "message")} waiting for you to archive`), go, lineList(ready, "ready"));
      first.append(offer);
    }
    if (archived.length) first.append(lineList(archived, "archive"));
    else if (!ready.length) first.append(make("p", "tidy-empty", "Nothing new was archived."));
    const ids = idsOf(trash).filter((id) => writable(row(id)?.account_id));
    const go = button(`Move ${ids.length.toLocaleString("en-US")} to Trash`, "button button-primary button-small", "trash:go", () => away("trash", ids, "Moved to Trash"));
    go.id = "sortedTrash";
    go.disabled = local.busy || !ids.length;
    const second = section(
      "sortedTrashTitle",
      heading("sortedTrashTitle", "For Trash", idsOf(trash).length, "Still in your Inbox until you press.", ...(trash.length ? [go] : [])),
      trash.length ? lineList(trash, "trash") : make("p", "tidy-empty", "Nothing to throw away."),
    );
    return [first, second];
  }
  function foot() {
    const { stays, seen_before: before } = local.view;
    const box = make("div", "sorted-foot");
    if (before || local.earlier) {
      const show = button(
        local.earlier ? "Show only what is new" : `Show ${before.toLocaleString("en-US")} you already looked at`,
        "text-button",
        "earlier",
        () => {
          local.earlier = !local.earlier;
          tidy.load();
        },
      );
      box.append(show);
    }
    if (stays.length) {
      const list = make("ul", "tidy-rest-list");
      stays.forEach((sender) => {
        const item = make("li");
        const go = button("Let Claude sort", "text-button", `${sender.key}:go`, () => letGo(sender));
        go.setAttribute("aria-label", `Let Claude sort mail from ${sender.name}`);
        go.disabled = local.busy;
        item.append(make("span", "", sender.name), go);
        list.append(item);
      });
      const rest = make("div", "tidy-rest");
      rest.append(make("strong", "", "Always stays in your Inbox"), list);
      box.append(rest);
    }
    if (local.view.auto.length) box.append(tidy.autoList(local.view.auto));
    return box;
  }

  function statusLine() {
    const { status, waiting } = local.view;
    if (status.state === "error") {
      const box = make("p", "form-error sorted-status", `${status.message}. `);
      box.append(button("Try again", "text-button", "again", () => act(() => post("/api/sort-again", {}))));
      return box;
    }
    if (status.state !== "sorting") return null;
    const box = make("p", "field-help sorted-status", `Claude is sorting ${plural(Math.max(waiting, 1), "message")}…`);
    box.setAttribute("role", "status");
    return box;
  }
  function render() {
    const { view } = local;
    const box = make("div", "sorted");
    const counts = {
      needs: idsOf(present(view.needs)).length,
      sorted: idsOf([...view.archived, ...view.to_archive, ...view.to_trash]).length,
    };
    const tabs = make("div", "segmented-control sorted-tabs");
    tabs.setAttribute("role", "group");
    tabs.setAttribute("aria-label", "What to look at");
    for (const [id, label] of [
      ["needs", "Needs you"],
      ["sorted", "Sorted away"],
    ]) {
      const tab = button(`${label} ${counts[id].toLocaleString("en-US")}`, "segment", `tab:${id}`, () => {
        local.tab = id;
        host.uiLog?.("sorted-tab", { tab: id });
        tidy.render({ top: true });
      });
      tab.setAttribute("aria-pressed", String(local.tab === id));
      tab.classList.toggle("is-active", local.tab === id);
      tabs.append(tab);
    }
    const bar = make("div", "sorted-bar");
    bar.append(tabs);
    if (view.not_returned) {
      const trouble = make("p", "form-error sorted-status", `${plural(view.not_returned, "message")} could not be put back. Try again`);
      trouble.setAttribute("role", "alert");
      box.append(trouble);
    }
    const status = statusLine();
    if (status) bar.append(status);
    const columns = make("div", "tidy-columns");
    columns.append(...(local.tab === "needs" ? needsPanel() : sortedPanel()));
    box.append(bar, columns);
    if (local.tab === "sorted") box.append(foot());
    return box;
  }
  // Up and Down go from line to line, so a long list can be looked over without the mouse.
  function keydown(event) {
    if (!["ArrowDown", "ArrowUp"].includes(event.key) || event.metaKey || event.ctrlKey || event.altKey) return;
    const all = [...document.querySelectorAll("#tidyBody .sorted-toggle")];
    const at = all.indexOf(document.activeElement);
    if (at < 0) return;
    event.preventDefault();
    all[at + (event.key === "ArrowDown" ? 1 : -1)]?.focus();
  }
  window.EmailTownSorted = { load, render, reset, keydown, draftNext, ready: () => Boolean(local.view) };
})();
