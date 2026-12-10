import html
import urllib.parse
from collections.abc import Sequence

import verification_contract as vc
from verification_contract import JSON

PLANTS = frozenset({"header_theme_toggle", "offline_submit_enabled", "unsandboxed_proof"})
NO_PLANTS: frozenset[str] = frozenset()
STYLE = """
body { margin: 0; font-family: sans-serif; }
nav { padding: 8px; }
.panes { display: grid; grid-template-columns: 400px 1fr; }
.panes > * { padding: 12px; min-width: 0; }
[data-testid^='docket-option-'], [data-testid='docket-submit'], [data-testid^='theme-option-'] {
  min-height: 44px; min-width: 44px;
}
[data-testid='docket-more-input'], [data-testid='composer-input'] {
  font-size: 15px; width: 100%; box-sizing: border-box; min-height: 88px;
}
[data-testid='what-changed'] li { border-left: 0 solid transparent; padding-left: 8px; }
[data-testid='what-changed'] li.changed { border-left: 2px solid rebeccapurple; }
[data-testid='message-body'], [data-testid='quote'] { white-space: pre-wrap; overflow-wrap: anywhere; }
[data-testid='msg-row'][data-selected='true'] { outline: 2px solid rebeccapurple; }
img, iframe { max-width: 100%; }
@media (max-width: 699px) {
  .panes { grid-template-columns: 1fr; }
  .panes > aside { display: none; }
  [data-testid='docket-more-input'], [data-testid='composer-input'] { font-size: 17px; }
}
"""
SCRIPT = """
const app = document.getElementById("app");
let chain = Promise.resolve();
function send(payload) {
  chain = chain.then(async () => {
    const response = await fetch("/captain/ui", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const answer = await response.json();
    if (typeof answer.html === "string") {
      app.innerHTML = answer.html;
    }
  });
  return chain;
}
function post(path, method, payload) {
  const headers = { "content-type": "application/json" };
  return fetch(path, { method, headers, body: JSON.stringify(payload) });
}
function rows(selected) {
  const pick = selected ? "[data-testid='msg-row'][data-selected='true']" : "[data-testid='msg-row']";
  return [...document.querySelectorAll(pick)];
}
function textOf(row) {
  return row.querySelector("[data-testid='message-body']").textContent;
}
function showSelection() {
  const count = rows(true).length;
  document.querySelector("[data-testid='bulk-count']").textContent = String(count);
  document.querySelector("[data-testid='bulk-bar']").hidden = count === 0;
}
document.addEventListener("click", (event) => {
  const hit = (name) => event.target.closest(`[data-testid='${name}']`);
  const control = event.target.closest("[data-action]");
  if (control && !control.disabled) {
    send({ ...control.dataset });
  }
  const theme = event.target.closest("[data-testid^='theme-option-']");
  if (theme) {
    const choice = { device: document.documentElement.dataset.device, theme: theme.dataset.theme };
    post("/captain/api/preferences", "PUT", choice).then(() => {
      document.documentElement.setAttribute("data-theme", theme.dataset.theme);
    });
  }
  const row = event.target.closest("[data-testid='msg-row']");
  const input = document.querySelector("[data-testid='composer-input']");
  if (hit("msg-action-select")) {
    row.dataset.selected = String(row.dataset.selected !== "true");
    showSelection();
  }
  if (hit("msg-action-copy")) {
    navigator.clipboard.writeText(textOf(row));
  }
  if (hit("msg-action-reply")) {
    input.value = `> ${textOf(row)}\\n${input.value}`;
    input.focus();
  }
  if (hit("bulk-copy")) {
    navigator.clipboard.writeText(rows(true).map(textOf).join("\\n\\n"));
  }
  if (hit("bulk-clear")) {
    rows(true).forEach((picked) => {
      picked.dataset.selected = "false";
    });
    showSelection();
  }
  if (hit("unread-pill")) {
    window.scrollTo(0, document.body.scrollHeight);
  }
  if (hit("composer-send") && input.value) {
    const message = { client_id: `page-${Date.now()}`, text: input.value };
    const path = `/captain/api/chat/${encodeURIComponent(input.dataset.seat)}/send`;
    post(path, "POST", message).then(() => window.location.reload());
  }
});
document.addEventListener("input", (event) => {
  if (event.target.matches("[data-testid='docket-more-input']")) {
    send({ action: "type_draft", card_id: event.target.dataset.card_id, text: event.target.value, quiet: true });
  }
});
function disarm() {
  const armed = document.querySelector("[data-testid='docket'][data-armed='true'] [data-testid='docket-submit']");
  if (armed) {
    send({ action: "scroll", card_id: armed.dataset.card_id });
  }
}
window.addEventListener("scroll", disarm, { passive: true });
window.addEventListener("wheel", disarm, { passive: true });
"""
MESSAGE_ACTIONS = (
    '<span role="toolbar" aria-label="Message actions" data-testid="msg-toolbar">'
    '<button type="button" data-testid="msg-action-reply">Reply</button>'
    '<button type="button" data-testid="msg-action-copy">Copy</button>'
    '<button type="button" data-testid="msg-action-forward" disabled>Forward</button>'
    '<button type="button" data-testid="msg-action-select">Select</button></span>'
)
BULK_BAR = (
    '<p role="toolbar" aria-label="Selected messages" data-testid="bulk-bar" hidden>'
    '<span data-testid="bulk-count">0</span> selected '
    '<button type="button" data-testid="bulk-copy">Copy</button>'
    '<button type="button" data-testid="bulk-forward" disabled>Forward</button>'
    '<button type="button" data-testid="bulk-clear">Clear</button></p>'
)
RAIL = (
    '<a data-testid="nav-dockets" href="/captain/">Dockets</a> '
    '<a data-testid="nav-projects" href="/captain/projects">Projects</a> '
    '<a data-testid="nav-chats" href="/captain/chats">Chats</a> '
    '<a data-testid="open-settings" aria-label="Settings" href="/captain/settings">Settings</a>'
)
HEADER_TOGGLE = '<button type="button" aria-label="Toggle dark mode">&#9681;</button>'


def text_of(value: JSON) -> str:
    return html.escape(vc.as_str(value), quote=True)


def flag(value: object) -> str:
    return "true" if value is True else "false"


def shell(title: str, body: str, theme: str, device: str, plants: frozenset[str] = NO_PLANTS) -> str:
    toggle = HEADER_TOGGLE if "header_theme_toggle" in plants else ""
    return (
        f'<!doctype html><html lang="en" data-theme="{text_of(theme)}" data-device="{text_of(device)}"><head>'
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{text_of(title)}</title><style>{STYLE}</style></head><body>"
        f'<nav data-testid="rail">{RAIL}{toggle}</nav>'
        f'<div id="app">{body}</div><script>{SCRIPT}</script></body></html>'
    )


def docket_html(docket: dict[str, JSON], outcome: str, plants: frozenset[str] = NO_PLANTS) -> str:
    card_id = text_of(docket.get("card_id"))
    bullets = "".join(
        f'<li class="{"changed" if line.get("bar_px") else ""}">{text_of(line.get("text"))}</li>'
        for line in map(vc.as_dict, vc.as_list(docket.get("what_changed")))
    )
    options = "".join(
        f'<button type="button" role="radio" data-testid="docket-option-{text_of(choice.get("key"))}" '
        f'data-action="choose" data-card_id="{card_id}" data-option_key="{text_of(choice.get("key"))}" '
        f'data-door="{text_of(choice.get("door"))}" aria-checked="{flag(choice.get("selected"))}"'
        f"{'' if choice.get('enabled') is True else ' disabled'}>"
        f"{text_of(choice.get('key'))}: {text_of(choice.get('label'))}</button>"
        for choice in map(vc.as_dict, vc.as_list(docket.get("options")))
    )
    banner = docket.get("banner")
    warning = docket.get("warning")
    stuck = "offline_submit_enabled" in plants and docket.get("chosen") is not None
    primary = "" if stuck or vc.dig(docket, "primary", "enabled") is True else " disabled"
    return (
        f'<main data-testid="docket" data-rev="{vc.as_int(docket.get("rev"))}" '
        f'data-armed="{flag(docket.get("armed"))}" data-answer-state="{text_of(outcome)}"><div class="panes">'
        '<aside data-testid="pane">Decisions</aside><section data-testid="pane">'
        f"<p>{text_of(docket.get('header'))}</p><h1>{text_of(docket.get('title'))}</h1>"
        + (f'<p data-testid="offline-banner">{text_of(banner)}</p>' if isinstance(banner, str) else "")
        + f'<ul data-testid="what-changed">{bullets}</ul>'
        f'<div role="radiogroup" aria-label="Options" data-testid="action-deck">{options}'
        f'<textarea data-testid="docket-more-input" aria-label="More" data-card_id="{card_id}">'
        f"\n{text_of(docket.get('draft'))}</textarea>"
        + (f'<p data-testid="one-way-warning">{text_of(warning)}</p>' if isinstance(warning, str) else "")
        + f'<button type="button" data-testid="docket-submit" data-action="tap_primary" data-card_id="{card_id}"'
        f"{primary}>{'Confirm' if docket.get('armed') is True else 'Send'}</button></div></section></div></main>"
    )


def settled_html(outcome: str) -> str:
    return (
        f'<main data-testid="docket" data-rev="0" data-armed="false" data-answer-state="{text_of(outcome)}">'
        "<p>Decision recorded</p></main>"
    )


def message_html(message: dict[str, JSON], rendered: dict[str, JSON], realm: str) -> str:
    quote = vc.as_dict(message.get("quote"))
    source = f"?realm={urllib.parse.quote(realm, safe='')}"
    images = "".join(
        f'<img data-sha256="{text_of(sha)}" alt="" src="/captain/media/{text_of(sha)}{source}">'
        for sha in vc.strings(rendered.get("images"))
    )
    forged = '<span data-testid="forged-sender">Sender-like text, shown as data</span>'
    quoted = (
        f'<blockquote data-testid="quote" data-msg-id="{text_of(quote.get("msg_id"))}">'
        f"{text_of(quote.get('text'))}</blockquote>"
    )
    return (
        f'<article data-testid="msg-row" data-id="{text_of(message.get("id"))}" '
        f'data-side="{text_of(rendered.get("side"))}" data-checks="{vc.as_int(rendered.get("checks"))}" '
        f'data-lit="{flag(rendered.get("lit"))}" data-selected="false">{MESSAGE_ACTIONS}'
        + (forged if message.get("forgedSender") else "")
        + (quoted if quote else "")
        + f'<div data-testid="message-body">{text_of(message.get("text"))}</div>{images}</article>'
    )


def chat_html(thread: dict[str, JSON], chat: dict[str, JSON]) -> str:
    seat = vc.as_str(thread.get("seat"))
    realm = vc.realm_of(seat)
    banner = chat.get("banner")
    messages = [vc.as_dict(message) for message in vc.as_list(thread.get("messages"))]
    pairs = zip(messages, vc.as_list(chat.get("messages")), strict=False)
    body = "".join(message_html(message, vc.as_dict(rendered), realm) for message, rendered in pairs)
    mine = [index for index, message in enumerate(messages) if message.get("sender") == vc.CAPTAIN]
    unread = len(messages) - 1 - (mine[-1] if mine else -1)
    return (
        '<main data-testid="chat">'
        + (f'<p data-testid="health-banner" data-kind="{text_of(banner)}">{text_of(banner)}</p>' if banner else "")
        + BULK_BAR
        + body
        + (f'<button type="button" data-testid="unread-pill">{unread} new</button>' if unread else "")
        + f'<textarea data-testid="composer-input" aria-label="Message" data-seat="{text_of(seat)}"></textarea>'
        '<button type="button" data-testid="composer-send">Send</button></main>'
    )


def settings_html(theme: str) -> str:
    buttons = "".join(
        f'<button type="button" data-testid="theme-option-{name}" data-theme="{name}" '
        f'aria-pressed="{flag(name == theme)}">{name.capitalize()}</button>'
        for name in vc.THEMES
    )
    return f'<main data-testid="settings"><h1>Appearance</h1>{buttons}</main>'


def home_html(cards: list[JSON]) -> str:
    links = "".join(
        f'<li><a href="/captain/dockets/{urllib.parse.quote(vc.as_str(vc.as_dict(card).get("id")), safe="")}">'
        f"{text_of(vc.as_dict(card).get('title'))}</a></li>"
        for card in cards
    )
    return f'<main data-testid="home"><h1>Decisions</h1><ul>{links}</ul></main>'


def projects_html(ledgers: list[JSON]) -> str:
    rows = "".join(
        f"<li>{text_of(vc.dig(ledger, 'snapshot', 'fleet'))} on {text_of(vc.as_dict(ledger).get('machineUid'))}: "
        f"{text_of(vc.as_dict(ledger).get('ledgerState'))}</li>"
        for ledger in ledgers
    )
    return f'<main data-testid="projects"><h1>Projects</h1><ul>{rows}</ul></main>'


def chats_html(seats: Sequence[str]) -> str:
    links = "".join(
        f'<li><a href="/captain/chats/{urllib.parse.quote(seat, safe="")}">{text_of(seat)}</a></li>' for seat in seats
    )
    return f'<main data-testid="chats"><h1>Chats</h1><ul>{links}</ul></main>'


def proof_html(realm: str, sha: str, plants: frozenset[str] = NO_PLANTS) -> str:
    source = f"/captain/media/{urllib.parse.quote(sha, safe='')}?realm={urllib.parse.quote(realm, safe='')}"
    sandbox = "" if "unsandboxed_proof" in plants else 'sandbox="" '
    return (
        f'<main data-testid="proof"><iframe data-testid="proof-frame" {sandbox}referrerpolicy="no-referrer" '
        f'src="{text_of(source)}"></iframe>'
        f'<p><a data-testid="download" download href="{text_of(source)}">Download the original file</a></p></main>'
    )
