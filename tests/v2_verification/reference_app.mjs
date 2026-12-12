const root = document.getElementById("root");
const layer = document.getElementById("layer");
const plants = new Set((document.documentElement.dataset.plants || "").split(" ").filter(Boolean));
const ARM_MS = 5000;
const WORDS = {
  syncing: "is still syncing",
  stale: "is stale",
  offline: "is offline",
  down: "fleet is down",
  restarting: "fleet is restarting",
  mismatch: "source needs update",
  claimed_twice: "ledger is claimed by two machines",
};
const SENDER_LIKE = /^\s*(?:\[?(?:captain|system|operator|quarterdeck)\]?\s*[:>]|(?:from|sender|x-qd-sender|reply-to)\s*:)/im;
function stored(name) {
  try {
    return JSON.parse(localStorage.getItem(name) || "{}");
  } catch {
    return {};
  }
}
const state = {
  status: "loading",
  layout: "desk",
  meta: null,
  cards: [],
  kept: {},
  answered: {},
  seats: [],
  thread: null,
  missing: false,
  csrf: "",
  theme: localStorage.getItem("reference.theme.v1") || "system",
  deck: null,
  seen: null,
  busy: false,
  selection: new Set(),
  drafts: stored("reference.drafts.v1"),
  viewed: stored("reference.viewed.v1"),
  painted: "",
};
function el(tag, attributes, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes || {})) {
    if (name === "on") {
      for (const [event, handler] of Object.entries(value)) {
        node.addEventListener(event, handler);
      }
    } else if (value === true) {
      node.setAttribute(name, "");
    } else if (value !== false && value !== null && value !== undefined) {
      node.setAttribute(name, String(value));
    }
  }
  for (const child of children.flat()) {
    if (child !== null && child !== undefined && child !== false) {
      node.append(child);
    }
  }
  return node;
}
function link(testid, href, label, extra) {
  return el("a", { "data-testid": testid, "data-link": "", href, ...(extra || {}) }, label);
}
async function call(method, path, body) {
  const headers = { accept: "application/json" };
  const init = { method, headers, credentials: "same-origin" };
  if (body !== undefined) {
    headers["content-type"] = "application/json";
    init.body = JSON.stringify({ ...body, csrf: state.csrf });
  }
  const response = await fetch(path, init);
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (data && typeof data.csrf === "string") {
    state.csrf = data.csrf;
  }
  return { status: response.status, data };
}
function lookOf(theme) {
  if (theme === "light" || theme === "dark") {
    return theme;
  }
  return matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
}
function adopt(theme) {
  state.theme = theme;
  localStorage.setItem("reference.theme.v1", theme);
  document.documentElement.dataset.look = lookOf(theme);
}
function layoutNow() {
  if (matchMedia("(min-width: 1300px)").matches) {
    return "desk";
  }
  return matchMedia("(min-width: 700px)").matches ? "tablet" : "phone";
}
function where() {
  const parts = location.pathname.split("/").filter(Boolean).map((part) => decodeURIComponent(part));
  return { view: parts[0] || "queue", id: parts.length > 1 ? parts[1] : null };
}
function cardOf(id) {
  return state.cards.find((card) => card.id === id) || state.kept[id] || null;
}
function resting(card) {
  return { cardId: card.id, rev: card.rev, picked: null, armedAt: null, lapsed: false, notice: null };
}
function leave() {
  if (state.seen) {
    const card = cardOf(state.seen.cardId);
    if (card) {
      state.viewed[card.id] = card.rev;
      localStorage.setItem("reference.viewed.v1", JSON.stringify(state.viewed));
    }
  }
  state.seen = null;
  state.deck = null;
  state.selection = new Set();
}
async function enter() {
  const at = where();
  state.thread = null;
  state.missing = false;
  if (at.view === "queue" && at.id !== null) {
    state.seen = { cardId: at.id, rev: state.viewed[at.id] };
  }
  if (at.view === "chat" && at.id !== null && at.id !== "~") {
    await loadThread(at.id);
  }
  paint(true);
}
function go(path) {
  leave();
  history.pushState({}, "", path);
  enter();
}
function settleDeck() {
  const at = where();
  const card = at.view === "queue" && at.id !== null ? cardOf(at.id) : null;
  if (!card) {
    return;
  }
  if (!state.deck || state.deck.cardId !== card.id) {
    state.deck = resting(card);
  } else if (state.deck.rev !== card.rev) {
    state.deck = { ...resting(card), notice: state.deck.notice };
  }
}
async function loadFleets() {
  const reply = await call("GET", "/captain/fleets");
  if (reply.status !== 200 || !reply.data) {
    return;
  }
  state.cards = reply.data.cards || [];
  for (const card of state.cards) {
    state.kept[card.id] = card;
  }
  settleDeck();
}
async function loadSeats() {
  const reply = await call("GET", "/captain/api/chats");
  state.seats = reply.status === 200 && Array.isArray(reply.data) ? reply.data : [];
}
async function loadThread(seat) {
  const reply = await call("GET", `/captain/api/chat/${encodeURIComponent(seat)}`);
  state.thread = reply.status === 200 ? reply.data : null;
  state.missing = reply.status !== 200;
}
function refusalOf(card) {
  if (card.ledgerState === "current") {
    return null;
  }
  const words = WORDS[card.ledgerState] || "is not current";
  const now = new Date();
  const clock = `${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}`;
  return `${card.origin.machineLabel}/${card.origin.fleet} ${words}. Checked at ${clock}. No approval sent.`;
}
function armedNow(deck) {
  return deck.armedAt !== null && Date.now() - deck.armedAt < ARM_MS;
}
function requestKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(12));
  return `ref-${[...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("")}`;
}
async function send(card, deck) {
  state.busy = true;
  paint(true);
  const note = state.drafts[card.id] || "";
  const body = { rev: deck.rev, offerHash: card.offerHash, pick: deck.picked, note, requestKey: requestKey() };
  const reply = await call("POST", `/captain/cards/${card.id.split(":").map(encodeURIComponent).join(":")}/answer`, body);
  state.busy = false;
  const data = reply.data || {};
  if (reply.status === 200 && data.answerState === "applied") {
    state.answered[card.id] = "applied";
    delete state.drafts[card.id];
    localStorage.setItem("reference.drafts.v1", JSON.stringify(state.drafts));
  } else if (reply.status === 200 && typeof data.answerState === "string") {
    state.answered[card.id] = data.answerState;
  } else if (data.error === "hold_superseded") {
    const rev = typeof data.currentRev === "number" ? `REV ${data.currentRev}` : "a newer revision";
    state.deck = { ...resting(card), notice: `This docket moved to ${rev} while you were deciding. Nothing was sent. Your note is kept.` };
  }
  paint(true);
  await loadFleets();
  paint(true);
}
function submit(card) {
  const deck = state.deck;
  if (!deck || deck.picked === null) {
    return;
  }
  const option = card.options.find((item) => item.key === deck.picked);
  if (option && option.door === "one_way" && !armedNow(deck)) {
    deck.armedAt = Date.now();
    deck.lapsed = false;
    paint(true);
    return;
  }
  deck.armedAt = null;
  send(card, deck);
}
function lapse() {
  if (state.deck && state.deck.armedAt !== null) {
    state.deck.armedAt = null;
    state.deck.lapsed = true;
    paint(true);
  }
}
function deckOf(card) {
  const outcome = state.answered[card.id];
  if (outcome) {
    return el("section", { "data-testid": "action-deck", "aria-label": "Decision", class: "deck" }, el("p", { "data-testid": "docket-resolved", "data-state": outcome, role: "status" }, outcome));
  }
  const deck = state.deck || resting(card);
  const refusal = refusalOf(card);
  const blocked = refusal !== null || state.busy;
  const picked = card.options.find((option) => option.key === deck.picked) || null;
  const oneWay = picked !== null && picked.door === "one_way";
  const armed = oneWay && armedNow(deck);
  const stuck = plants.has("offline_submit_enabled") && picked !== null;
  const label = picked === null ? "Choose an option" : armed ? `Confirm ${picked.key}` : oneWay ? `Arm ${picked.key}` : `Send ${picked.key}`;
  return el(
    "section",
    { "data-testid": "action-deck", "aria-label": "Decision", class: "deck" },
    refusal === null ? null : el("p", { "data-testid": "docket-refusal", role: "status" }, `HOLDS DISABLED \u00b7 ${refusal}`),
    deck.notice === null ? null : el("p", { "data-testid": "docket-notice", role: "status" }, deck.notice),
    el(
      "div",
      { class: "options", role: "group", "aria-label": "Options" },
      card.options.map((option) =>
        el(
          "button",
          {
            type: "button",
            "data-testid": `docket-option-${option.key}`,
            "data-door": option.door,
            "aria-pressed": deck.picked === option.key ? "true" : "false",
            disabled: blocked,
            on: {
              click: () => {
                state.deck = { ...deck, picked: option.key, armedAt: null, lapsed: false, notice: null };
                paint(true);
              },
            },
          },
          `${option.key} ${option.label}`,
        ),
      ),
    ),
    armed ? el("p", { "data-testid": "docket-armed", role: "alert" }, `ONE-WAY \u00b7 ARMED \u00b7 Tap again within 5 seconds to send ${picked.key} \u00b7 ${picked.label}. Effect: ${card.effect}. This cannot be undone.`) : null,
    oneWay && deck.lapsed ? el("p", { "data-testid": "docket-lapsed", role: "status" }, "The confirmation lapsed. Nothing was sent. Arm it again to confirm.") : null,
    el("textarea", {
      "data-testid": "docket-more-input",
      "aria-label": "More input",
      rows: 2,
      on: {
        input: (event) => {
          state.drafts[card.id] = event.target.value;
          localStorage.setItem("reference.drafts.v1", JSON.stringify(state.drafts));
        },
      },
    }),
    el("button", { type: "button", "data-testid": "docket-submit", "data-armed": armed ? "true" : null, disabled: (blocked && !stuck) || picked === null, on: { click: () => submit(card) } }, label),
  );
}
function detailOf(card) {
  const seen = state.seen && state.seen.cardId === card.id ? state.seen.rev : undefined;
  const changed = seen === undefined || card.rev > seen ? "true" : "false";
  const door = card.door === "one_way" ? "ONE-WAY" : "TWO-WAY";
  return el(
    "div",
    { class: "col", "data-testid": "docket-detail", "data-card-id": card.id, "data-rev": card.rev },
    el(
      "header",
      {},
      state.layout === "desk" ? null : link("docket-back", "/queue", "Back", { "aria-label": "Back to Dockets" }),
      el("span", { "data-testid": "docket-header" }, `${door} \u00b7 ${card.origin.machineLabel}/${card.origin.fleet}/${card.origin.askId} \u00b7 REV ${card.rev}`),
    ),
    el(
      "div",
      { class: "scroll", "data-testid": "docket-scroll", on: { scroll: lapse, wheel: lapse } },
      el("h1", { "data-testid": "docket-title" }, card.title),
      el("p", { "data-testid": "docket-effect" }, `Effect ${card.effect}`),
      el(
        "ul",
        { "data-testid": "what-changed" },
        (card.whatChanged || []).map((line) => el("li", { "data-changed": changed }, line)),
      ),
    ),
    deckOf(card),
  );
}
function queueView(at) {
  const rows = state.cards.map((card) =>
    link("docket-row", `/queue/${encodeURIComponent(card.id)}`, card.title, {
      class: "row",
      "data-card-id": card.id,
      "data-door": card.door,
      "data-state": state.answered[card.id] || "open",
      "data-held": card.ledgerState === "current" ? null : "true",
    }),
  );
  const card = at.id === null ? null : cardOf(at.id);
  const list = state.layout === "desk" || at.id === null ? el("div", { class: "col-list", "data-testid": "docket-list" }, rows) : null;
  let detail = null;
  if (card) {
    detail = detailOf(card);
  } else if (at.id !== null) {
    detail = el("p", { "data-testid": "docket-missing" }, "This docket is not here.");
  } else if (state.layout === "desk") {
    detail = el("p", { "data-testid": "docket-pick" }, "Pick a docket.");
  }
  return el("div", { class: "main", "data-testid": "dockets" }, list, detail);
}
function authorOf(message) {
  return message.from === "captain" ? "Captain" : state.thread.bot.name || state.thread.bot.id;
}
function clockOf(at) {
  const when = new Date(typeof at === "number" ? at * 1000 : at);
  return Number.isNaN(when.getTime()) ? "" : `${String(when.getHours()).padStart(2, "0")}:${String(when.getMinutes()).padStart(2, "0")}`;
}
function attachmentOf(item) {
  const source = `/captain/media/${encodeURIComponent(item.sha256)}`;
  if (String(item.mime || "").startsWith("image/")) {
    return el("button", { type: "button", "data-testid": "attachment-image", "aria-label": `Zoom image: ${item.name}` }, el("img", { src: source, alt: item.name, width: 420, height: 236 }));
  }
  const inert = String(item.mime || "").startsWith("text/html");
  const open = () => {
    const frame = el("iframe", { referrerpolicy: "no-referrer", src: source, title: `${item.name}: inert preview` });
    if (!plants.has("unsandboxed_proof")) {
      frame.setAttribute("sandbox", "");
    }
    layer.replaceChildren(el("div", { class: "layer", "data-testid": "proof-preview", role: "dialog", "aria-modal": "true" }, frame, el("button", { type: "button", "data-testid": "layer-close", on: { click: () => layer.replaceChildren() } }, "Close")));
  };
  return el(
    "div",
    { "data-testid": "attachment-file" },
    inert ? el("button", { type: "button", on: { click: open } }, "Open inert preview") : el("a", { "data-testid": "attachment-download", href: `${source}?download=1` }, "Download"),
    el("span", {}, ` ${item.name}`),
  );
}
function copyText(messages) {
  if (messages.length === 1) {
    return messages[0].text;
  }
  return messages.map((message) => `${authorOf(message)} \u00b7 ${clockOf(message.at)}\n${message.text}`.trim()).join("\n\n");
}
function rowOf(message) {
  const mine = message.from === "captain";
  const selected = state.selection.has(message.id);
  const tools = state.layout === "phone" ? null : el(
    "div",
    { role: "toolbar", "aria-label": "Message actions" },
    el("button", { type: "button", "data-testid": "msg-action-reply", "aria-label": "Reply with quote (R)" }, "Reply"),
    el("button", { type: "button", "data-testid": "msg-action-copy", "aria-label": "Copy (C)", on: { click: () => navigator.clipboard.writeText(message.text) } }, "Copy"),
    el("button", { type: "button", "data-testid": "msg-action-forward", "aria-label": "Forward (F)" }, "Forward"),
    el(
      "button",
      {
        type: "button",
        "data-testid": "msg-action-select",
        "aria-label": "Select (X)",
        on: {
          click: () => {
            if (selected) {
              state.selection.delete(message.id);
            } else {
              state.selection.add(message.id);
            }
            paint(true);
          },
        },
      },
      "Select",
    ),
  );
  return el(
    "article",
    { "data-testid": "msg-row", "data-id": message.id, "data-sender": mine ? "captain" : "seat", "data-selected": selected ? "true" : null, "aria-label": `${authorOf(message)}, ${clockOf(message.at)}` },
    el("b", {}, authorOf(message)),
    mine && message.receipt ? el("span", { "data-testid": "receipt", "data-receipt": message.receipt.state }, ` ${message.receipt.state}`) : null,
    message.forwardedFrom ? el("div", { "data-testid": "forwarded-from" }, `Forwarded from ${message.forwardedFrom.seatId}`) : null,
    message.quote && typeof message.quote.text === "string" ? el("button", { type: "button", "data-testid": "quote-ref" }, el("mark", {}, message.quote.text)) : null,
    el("div", { "data-msg-body": "" }, message.text),
    (message.attachments || []).map(attachmentOf),
    !mine && SENDER_LIKE.test(message.text) ? el("span", { "data-testid": "sender-like" }, "Sender-like text, shown as data") : null,
    tools,
  );
}
function recoveryCopy(seat) {
  const button = el("button", { type: "button", "data-testid": "copy-recovery-command" }, "Copy recovery command");
  button.addEventListener("click", async () => {
    await navigator.clipboard.writeText(`qd seat arm --seat ${seat}`);
    button.textContent = "Copied";
  });
  return button;
}
function chatView(at) {
  if (at.id === null || at.id === "~") {
    const rows = state.seats.map((row) => link("chat-row", `/chat/${encodeURIComponent(row.bot.id)}`, row.bot.name || row.bot.id, { class: "seat", "data-seat-id": row.bot.id }));
    return el("div", { class: "main" }, el("div", { class: "col", "data-testid": "chat-list" }, rows));
  }
  if (state.missing || !state.thread) {
    return el("div", { class: "main" }, el("p", { "data-testid": "chat-missing" }, "This seat is not here."));
  }
  const thread = state.thread;
  const row = state.seats.find((item) => item.bot.id === thread.bot.id) || {};
  const health = row.waiterDown ? "waiter_down" : row.undelivered ? "not_delivered" : row.deliveredUnread ? "delivered_unread" : row.quiet ? "quiet" : null;
  const picked = thread.messages.filter((message) => state.selection.has(message.id));
  const input = el("textarea", { "data-testid": "composer-input", "aria-label": `Message ${thread.bot.id}`, rows: 2 });
  const post = async () => {
    if (input.value === "") {
      return;
    }
    await call("POST", `/captain/api/chat/${encodeURIComponent(thread.bot.id)}/send`, { text: input.value, clientId: requestKey() });
    await loadThread(thread.bot.id);
    paint(true);
  };
  return el(
    "div",
    { class: "main" },
    el(
      "div",
      { class: "col", "data-testid": "chat", "data-seat-id": thread.bot.id },
      el("header", {}, state.layout === "phone" ? link("chat-back", "/chat/~", "Back") : null, el("span", { "data-testid": "chat-title" }, thread.bot.name || thread.bot.id)),
      health === null ? null : el("p", { "data-testid": "seat-health", "data-tone": health }, health, row.waiterDown ? recoveryCopy(thread.bot.id) : null),
      picked.length === 0
        ? null
        : el(
            "p",
            { role: "toolbar", "aria-label": "Selected messages", "data-testid": "bulk-bar" },
            el("span", { "data-testid": "bulk-count", "aria-live": "polite" }, `${picked.length} selected`),
            el("button", { type: "button", "data-testid": "bulk-copy", on: { click: () => navigator.clipboard.writeText(copyText(picked)) } }, "Copy"),
            el("button", { type: "button", "data-testid": "bulk-forward" }, "Forward"),
            el(
              "button",
              {
                type: "button",
                "data-testid": "bulk-clear",
                on: {
                  click: () => {
                    state.selection = new Set();
                    paint(true);
                  },
                },
              },
              "Clear",
            ),
          ),
      el("div", { class: "scroll", "data-testid": "thread", role: "log" }, thread.messages.map(rowOf)),
      el("form", { on: { submit: (event) => { event.preventDefault(); post(); } } }, input, el("button", { type: "submit", "data-testid": "composer-send", "aria-label": "Send message" }, "Send")),
    ),
  );
}
function settingsView() {
  const options = ["system", "light", "dark"].map((theme) =>
    el(
      "button",
      {
        type: "button",
        role: "radio",
        "data-testid": `theme-option-${theme}`,
        "aria-checked": state.theme === theme ? "true" : "false",
        on: {
          click: async () => {
            adopt(theme);
            paint(true);
            await call("PUT", "/captain/api/preferences", { theme });
          },
        },
      },
      theme,
    ),
  );
  return el("div", { class: "main", "data-testid": "settings" }, el("section", { class: "col", "data-testid": "settings-appearance" }, el("h1", {}, "Appearance"), el("div", { role: "radiogroup", "aria-label": "Theme" }, options)));
}
function projectsView() {
  const machines = state.meta && Array.isArray(state.meta.machines) ? state.meta.machines : [];
  const rows = machines.flatMap((machine) => (machine.ledgers || []).map((ledger) => el("li", { "data-testid": "lane", "data-state": ledger.ledgerState }, `${ledger.fleet} on ${machine.label}: ${ledger.ledgerState}`)));
  return el("div", { class: "main", "data-testid": "projects" }, el("ul", { class: "col" }, rows));
}
function navOf() {
  const toggle = plants.has("header_theme_toggle") ? el("button", { type: "button", "aria-label": "Toggle dark mode" }, "\u25d1") : null;
  return [
    link("nav-dockets", "/queue", "Dockets"),
    link("nav-projects", "/projects", "Projects"),
    link("nav-chats", "/chat/~", "Chats"),
    link("open-settings", "/settings", "Settings", { "aria-label": "Settings" }),
    toggle,
  ];
}
function modelOf() {
  const at = where();
  const deck = state.deck ? { ...state.deck, armed: armedNow(state.deck) } : null;
  return JSON.stringify([state.status, state.layout, at, state.cards, state.answered, deck, state.busy, state.theme, state.thread, state.missing, state.seats, [...state.selection], state.seen]);
}
function paint(force) {
  const model = modelOf();
  if (!force && model === state.painted) {
    return;
  }
  state.painted = model;
  const at = where();
  const held = document.activeElement && document.activeElement.getAttribute ? document.activeElement.getAttribute("data-testid") : null;
  const drafted = at.view === "queue" && at.id !== null ? state.drafts[at.id] || "" : "";
  const typed = root.querySelector("[data-testid='composer-input']");
  const composed = typed ? typed.value : "";
  let main = null;
  if (state.status === "locked") {
    main = el("p", { "data-testid": "locked", role: "alert" }, "Sign in to continue.");
  } else if (state.status !== "ready") {
    main = el("p", {}, "Loading");
  } else if (at.view === "queue") {
    main = queueView(at);
  } else if (at.view === "chat") {
    main = chatView(at);
  } else if (at.view === "settings") {
    main = settingsView();
  } else {
    main = projectsView();
  }
  const railed = state.layout !== "phone";
  const shell = el(
    "div",
    { class: "shell", "data-testid": "shell", "data-layout": state.layout, "data-railed": railed ? "true" : "false", "data-status": state.status },
    railed ? el("aside", { class: "rail", "data-testid": "rail" }, navOf()) : null,
    main,
    railed ? null : el("nav", { class: "tabs", "data-testid": "tabs", "aria-label": "Sections" }, navOf()),
  );
  root.replaceChildren(shell);
  const draft = root.querySelector("[data-testid='docket-more-input']");
  if (draft) {
    draft.value = drafted;
  }
  const composer = root.querySelector("[data-testid='composer-input']");
  if (composer) {
    composer.value = composed;
  }
  if (held) {
    const again = root.querySelector(`[data-testid='${held}']`);
    if (again && typeof again.focus === "function") {
      again.focus();
    }
  }
}
document.addEventListener("click", (event) => {
  const anchor = event.target instanceof Element ? event.target.closest("a[data-link]") : null;
  if (anchor) {
    event.preventDefault();
    go(anchor.getAttribute("href"));
  }
});
window.addEventListener("popstate", () => {
  leave();
  enter();
});
window.addEventListener("resize", () => {
  state.layout = layoutNow();
  paint(false);
});
async function boot() {
  state.layout = layoutNow();
  adopt(state.theme);
  if (location.pathname === "/") {
    history.replaceState({}, "", "/queue");
  }
  const meta = await call("GET", "/captain/api/meta");
  if (meta.status !== 200 || !meta.data) {
    state.status = "locked";
    paint(true);
    return;
  }
  state.meta = meta.data;
  const saved = meta.data.preferences && meta.data.preferences.theme;
  if (typeof saved === "string") {
    adopt(saved);
  }
  await loadFleets();
  await loadSeats();
  state.status = "ready";
  await enter();
  setInterval(async () => {
    if (where().view === "queue" && !state.busy) {
      await loadFleets();
      paint(false);
    }
  }, 500);
  setInterval(() => {
    if (state.deck && state.deck.armedAt !== null && !armedNow(state.deck)) {
      lapse();
    }
  }, 200);
}
boot();
