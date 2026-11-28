// Keyboard shortcuts: Gmail's single keys and Apple Mail's ⌘ combinations.
// Every shortcut clicks the same button a pointer would, so disabled controls, account
// permissions and confirmation steps apply unchanged. Single keys never fire while typing,
// while an input method is composing (Chinese, Japanese…), or under an open dialog.
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const host = () => window.EmailTownMailHost;
  const MAC = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  const MOD = MAC ? "⌘" : "Ctrl";
  let pendingGo = 0; // time of a "g" press: the next key picks a folder
  let pendingSelect = 0; // time of a "*" press: the next key picks what to select
  let readerActive = false;
  const selector = () => window.EmailTownSelection;

  // [keys shown, description] per group; the help dialog is built from this table.
  const HELP = [
    [
      "Navigate",
      [
        ["j / ↓", "Next (older) message"],
        ["k / ↑", "Previous (newer) message"],
        ["Esc", "Back to the list, close a menu or dialog"],
        [`/ or ${MOD} F`, "Search"],
        [`${MOD} A`, "Select filtered messages in the list or text in the reader"],
        ["g then i / s / a / t", "Inbox, Sent, Archive, Trash"],
      ],
    ],
    [
      "Act on the open message, or on the selection",
      [
        ["x", "Select or deselect the open message"],
        ["Shift j / Shift k", "Extend the selection down / up"],
        ["* then a / n / r / u / s / t", "Select all, none, read, unread, starred, unstarred"],
        ["Shift-click", "Select a range (rows or checkboxes)"],
        [`${MOD}-click`, "Add or remove one message"],
        ["Esc", "Clear the selection"],
        ["e or d", "Archive (done with it)"],
        ["# / Delete / Backspace", "Move to Trash"],
        ["s", "Star or unstar"],
        ["Shift U / Shift I", "Mark unread / read"],
      ],
    ],
    [
      "Write",
      [
        [`c or ${MOD} N`, "New message"],
        [`r or ${MOD} R`, "Reply"],
        [`a or ${MOD} Shift R`, "Reply all"],
        [`f or ${MOD} Shift F`, "Forward"],
        [`${MOD} Enter`, "Send (in a message you are writing)"],
      ],
    ],
    ["Help", [["?", "Show these shortcuts"]]],
  ];

  // Text entry only: a focused checkbox (a row just selected with the mouse) or button must not
  // switch the shortcuts off.
  const NOT_TEXT = ["checkbox", "radio", "button", "submit", "reset", "range", "color", "file"];
  function typing(target) {
    const field = target?.closest?.(
      "input, textarea, select, [contenteditable=''], [contenteditable='true']",
    );
    if (!field) return false;
    return !(field.tagName === "INPUT" && NOT_TEXT.includes(field.type));
  }
  const visible = (el) =>
    el && !el.disabled && !el.hidden && el.getClientRects().length > 0;
  // Enabled and not in a hidden region. Layout is not consulted, so a button in a closed "More"
  // menu counts whatever an engine does with closed <details> content.
  const usable = (el) => el && !el.disabled && !el.closest("[hidden]");
  function press(selector) {
    const button = [...document.querySelectorAll(selector)].find(usable);
    if (!button) return false;
    button.click();
    return true;
  }
  const selection = () => host()?.state.selected?.size || 0;
  // Gmail's rule: with messages selected an action applies to them, else to the open message.
  // The targets are fixed when the key is pressed: "e j #" archives one message and trashes the next
  // even while the archive is still running. A key pressed during another mail action waits for it
  // (up to 10 s) instead of being dropped. It runs through the buttons' own path, so permissions and
  // Trash's confirmation apply. "toggle-star" stars unless every target is already starred.
  function act(action) {
    const state = host()?.state;
    if (!state || !host().mailAction) return false;
    const ids = state.selected?.size
      ? [...state.selected]
      : state.activeId
        ? [state.activeId]
        : [];
    if (!ids.length) return false;
    const resolve = () => {
      if (action !== "toggle-star") return action;
      const targets = ids
        .map((id) => state.messages.find((m) => m.id === id))
        .filter(Boolean);
      return targets.length && targets.every((m) => m.starred) ? "unstar" : "star";
    };
    queue.push({ resolve, ids, at: Date.now() });
    pump();
    return true;
  }
  // One queue, in key order: each action starts when the previous one has finished.
  const queue = [];
  let pumping = null;
  function pump() {
    if (pumping) return;
    const next = queue[0];
    if (!next) return;
    if (host().mailBusy?.() && Date.now() - next.at < 10000) {
      pumping = setTimeout(() => {
        pumping = null;
        pump();
      }, 100);
      return;
    }
    queue.shift();
    host().mailAction(next.resolve(), next.ids); // marks itself posting at once, so the next one waits
    if (queue.length)
      pumping = setTimeout(() => {
        pumping = null;
        pump();
      }, 100);
  }
  function rows() {
    return [...document.querySelectorAll(".message-row[data-message-id]")];
  }
  function move(step) {
    const list = rows();
    if (!list.length) return false;
    const active = host()?.state.activeId;
    const index = list.findIndex((row) => row.dataset.messageId === active);
    const next =
      list[
        index < 0 ? 0 : Math.min(list.length - 1, Math.max(0, index + step))
      ];
    const id = next.dataset.messageId;
    next.querySelector(".row-open")?.click();
    // Opening redraws the list: focus the replacement, not the detached button.
    document.querySelector(
      `.message-row[data-message-id="${CSS.escape(id)}"] .row-open`,
    )?.focus({ preventScroll: true });
    return true;
  }
  function toggleOpenSelected() {
    const active = host()?.state.activeId;
    const box = active
      ? document.querySelector(
          `.message-row[data-message-id="${CSS.escape(active)}"] .row-check`,
        )
      : null;
    if (!usable(box)) return false;
    box.click();
    return true;
  }
  function compose(mode) {
    if (!mode) return press("#composeButton");
    // Reply buttons exist once the open message's details have loaded.
    if (press(`[data-compose-mode="${mode}"]`)) return true;
    if (host()?.state.activeId) host().showToast("The message is still loading");
    return false;
  }
  function focusSearch() {
    const search = $("searchInput");
    if (!visible(search)) {
      $("sidebarToggle")?.click(); // narrow layouts keep search in the menu
    }
    search?.focus();
    search?.select();
    return true;
  }
  // In the reader, select only the open message's body.
  function selectMessage() {
    const body = $("previewBody");
    if (!body || $("previewContent")?.hidden || !visible(body)) return true;
    const frame = body.querySelector("iframe.email-frame");
    let doc = null;
    try {
      doc = frame?.contentDocument; // same origin: the server serves the sanitized message
    } catch {
      doc = null;
    }
    const selection = getSelection();
    selection.removeAllRanges();
    if (frame && doc?.body) {
      // Focus stays with the app (htmlview.js): the shortcuts keep working and ⌘C copies this selection.
      doc.getSelection().selectAllChildren(doc.body);
      return true;
    }
    if (frame) return true; // still loading: select nothing rather than the window
    const range = document.createRange();
    range.selectNodeContents(body);
    const bar = body.querySelector(":scope > .format-bar"); // "Show formatted" is not the message
    if (bar) range.setStartAfter(bar);
    selection.addRange(range);
    return true;
  }
  function selectAll(target = document.activeElement) {
    if (document.querySelector("dialog[open]") || typing(target)) return false;
    if (readerActive && host()?.state.activeId) return selectMessage();
    if (!selector()?.selectWhere("all")) return false;
    host().uiLog?.("select-all", {
      shown: host().filteredMessages().length,
      selected: host().state.selected.size,
    });
    return true;
  }
  function trackReader(event) {
    readerActive = Boolean(event.target.closest?.("#previewPane"));
  }
  function goFolder(key) {
    const folder = { i: "inbox", s: "sent", a: "archive", t: "trash" }[key];
    return folder ? press(`[data-mail-folder="${folder}"]`) : false;
  }

  function showHelp() {
    const dialog = $("shortcutsDialog");
    const body = $("shortcutsList");
    if (!dialog || !body) return false;
    if (!body.childElementCount) {
      for (const [group, items] of HELP) {
        const section = document.createElement("section");
        const title = document.createElement("h3");
        title.textContent = group;
        const list = document.createElement("dl");
        for (const [keys, description] of items) {
          const dt = document.createElement("dt");
          keys.split(" ").forEach((part, i) => {
            if (i) dt.append(" ");
            // "/" separates keys ("j / ↓"); as the first token it is the slash key itself.
            if (["or", "then"].includes(part) || (part === "/" && i > 0)) dt.append(part);
            else {
              const kbd = document.createElement("kbd");
              kbd.textContent = part;
              dt.append(kbd);
            }
          });
          const dd = document.createElement("dd");
          dd.textContent = description;
          list.append(dt, dd);
        }
        section.append(title, list);
        body.append(section);
      }
    }
    if (!dialog.open) dialog.showModal();
    return true;
  }

  function onKey(event) {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229)
      return;
    // What the key acted on: the handler below may trash the open message and move on before it is logged.
    const before = {
      active: host()?.k8?.(host().state.activeId),
      selected: host()?.state?.selected?.size || 0,
    };
    const mod = MAC ? event.metaKey : event.ctrlKey;
    const key = event.key;
    const lower = key.length === 1 ? key.toLowerCase() : key;
    const dialog = document.querySelector("dialog[open]");

    // ⌘/Ctrl combinations (Apple Mail): available everywhere except other dialogs.
    if (mod && !event.altKey) {
      if (key === "Enter" && dialog?.id === "composeDialog") {
        event.preventDefault();
        $("composeForm")?.requestSubmit($("sendButton"));
        return;
      }
      if (dialog) return;
      let handled = false;
      if (lower === "n" && !event.shiftKey) handled = compose();
      else if (lower === "r")
        handled = compose(event.shiftKey ? "reply-all" : "reply");
      else if (lower === "f" && event.shiftKey) handled = compose("forward");
      else if (lower === "f" && !event.shiftKey) handled = focusSearch();
      else if (lower === "a" && !event.shiftKey) handled = selectAll(event.target);
      if (handled) event.preventDefault();
      return; // ⌘C, ⌘V, ⌘Z and ⌘A in a field stay with the system
    }
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (dialog || typing(event.target)) return;

    if (pendingGo && Date.now() - pendingGo < 1500) {
      pendingGo = 0;
      if (goFolder(lower)) event.preventDefault();
      return;
    }
    pendingGo = 0;
    if (pendingSelect && Date.now() - pendingSelect < 1500) {
      pendingSelect = 0;
      const kind = { a: "all", n: "none", r: "read", u: "unread", s: "starred", t: "unstarred" }[lower];
      if (kind && selector()?.selectWhere(kind)) event.preventDefault();
      return;
    }
    pendingSelect = 0;
    let handled = false;
    if (key === "?") handled = showHelp();
    else if (key === "*") {
      pendingSelect = Date.now();
      handled = true;
    } else if (key === "Escape") handled = Boolean(selector()?.clear());
    else if (event.shiftKey && (lower === "j" || key === "ArrowDown"))
      handled = Boolean(selector()?.extend(1));
    else if (event.shiftKey && (lower === "k" || key === "ArrowUp"))
      handled = Boolean(selector()?.extend(-1));
    else if (lower === "j" || key === "ArrowDown") handled = move(1);
    else if (lower === "k" || key === "ArrowUp") handled = move(-1);
    else if (key === "/") handled = focusSearch();
    else if (lower === "g" && !event.shiftKey) {
      pendingGo = Date.now();
      handled = true;
    } else if (lower === "x") handled = toggleOpenSelected();
    else if (lower === "e" || (lower === "d" && !event.shiftKey)) handled = act("archive");
    else if (key === "#" || key === "Delete" || key === "Backspace")
      handled = act("trash");
    else if (lower === "s" && !event.shiftKey) handled = act("toggle-star");
    else if (key === "U") handled = act("unread");
    else if (key === "I") handled = act("read");
    else if (lower === "c" && !event.shiftKey) handled = compose();
    else if (lower === "r" && !event.shiftKey) handled = compose("reply");
    else if (lower === "a" && !event.shiftKey) handled = compose("reply-all");
    else if (lower === "f" && !event.shiftKey) handled = compose("forward");
    if (handled) {
      event.preventDefault();
      host()?.uiLog?.("key", {
        key: (event.shiftKey && key.length === 1 ? "shift+" : "") + key,
        active: before.active,
        selected: before.selected,
      });
    }
  }

  document.addEventListener("keydown", onKey);
  document.addEventListener("pointerdown", trackReader);
  document.addEventListener("focusin", trackReader);
  $("shortcutsButton")?.addEventListener("click", showHelp);
  window.EmailTownShortcuts = { HELP, showHelp, selectAll };
})();
