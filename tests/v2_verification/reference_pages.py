import html
import urllib.parse

import verification_contract as vc
from verification_contract import JSON

STYLE = """
body { margin: 0; font-family: sans-serif; }
nav { padding: 8px; }
.panes { display: grid; grid-template-columns: 400px 1fr; }
.panes > * { padding: 12px; min-width: 0; }
[data-testid='option'], [data-testid='primary'], [data-testid='theme-option'] { min-height: 44px; min-width: 44px; }
[data-testid='more-input'] { font-size: 15px; width: 100%; box-sizing: border-box; min-height: 88px; }
[data-testid='what-changed'] li { border-left: 0 solid transparent; padding-left: 8px; }
[data-testid='what-changed'] li.changed { border-left: 2px solid rebeccapurple; }
[data-testid='message-body'], [data-testid='quote'] { white-space: pre-wrap; overflow-wrap: anywhere; }
img, iframe { max-width: 100%; }
@media (max-width: 699px) {
  .panes { grid-template-columns: 1fr; }
  .panes > aside { display: none; }
  [data-testid='more-input'] { font-size: 17px; }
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
document.addEventListener("click", (event) => {
  const control = event.target.closest("[data-action]");
  if (control && !control.disabled) {
    send({ ...control.dataset });
  }
  const theme = event.target.closest("[data-testid='theme-option']");
  if (theme) {
    const body = JSON.stringify({ device: document.documentElement.dataset.device, theme: theme.dataset.theme });
    const headers = { "content-type": "application/json" };
    fetch("/captain/api/settings", { method: "PUT", headers, body }).then(() => {
      document.documentElement.setAttribute("data-theme", theme.dataset.theme);
    });
  }
  if (event.target.closest("[data-testid='copy-selection']")) {
    const picked = [...document.querySelectorAll("[data-testid='select-message']:checked")];
    const bodyOf = (box) => box.closest("[data-testid='message']").querySelector("[data-testid='message-body']");
    const texts = picked.map((box) => bodyOf(box).textContent);
    navigator.clipboard.writeText(texts.join("\\n\\n"));
  }
});
document.addEventListener("input", (event) => {
  if (event.target.matches("[data-testid='more-input']")) {
    send({ action: "type_draft", card_id: event.target.dataset.card_id, text: event.target.value, quiet: true });
  }
});
function disarm() {
  const armed = document.querySelector("[data-testid='docket'][data-armed='true'] [data-testid='primary']");
  if (armed) {
    send({ action: "scroll", card_id: armed.dataset.card_id });
  }
}
window.addEventListener("scroll", disarm, { passive: true });
window.addEventListener("wheel", disarm, { passive: true });
document.addEventListener("change", (event) => {
  if (event.target.matches("[data-testid='select-message']")) {
    const count = document.querySelectorAll("[data-testid='select-message']:checked").length;
    document.querySelector("[data-testid='selection-count']").textContent = String(count);
  }
});
"""


def text_of(value: JSON) -> str:
    return html.escape(vc.as_str(value), quote=True)


def flag(value: object) -> str:
    return "true" if value is True else "false"


def shell(title: str, body: str, theme: str, device: str) -> str:
    return (
        f'<!doctype html><html lang="en" data-theme="{text_of(theme)}" data-device="{text_of(device)}"><head>'
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{text_of(title)}</title><style>{STYLE}</style></head><body>"
        '<nav data-testid="rail"><a href="/captain/">Dockets</a> <a href="/captain/settings">Settings</a></nav>'
        f'<div id="app">{body}</div><script>{SCRIPT}</script></body></html>'
    )


def docket_html(docket: dict[str, JSON], outcome: str) -> str:
    card_id = text_of(docket.get("card_id"))
    bullets = "".join(
        f'<li class="{"changed" if line.get("bar_px") else ""}">{text_of(line.get("text"))}</li>'
        for line in map(vc.as_dict, vc.as_list(docket.get("what_changed")))
    )
    options = "".join(
        f'<button type="button" data-testid="option" data-action="choose" data-card_id="{card_id}" '
        f'data-option_key="{text_of(choice.get("key"))}" data-key="{text_of(choice.get("key"))}" '
        f'data-door="{text_of(choice.get("door"))}" aria-pressed="{flag(choice.get("selected"))}"'
        f"{'' if choice.get('enabled') is True else ' disabled'}>"
        f"{text_of(choice.get('key'))}: {text_of(choice.get('label'))}</button>"
        for choice in map(vc.as_dict, vc.as_list(docket.get("options")))
    )
    banner = docket.get("banner")
    warning = docket.get("warning")
    primary = "" if vc.dig(docket, "primary", "enabled") is True else " disabled"
    return (
        f'<main data-testid="docket" data-rev="{vc.as_int(docket.get("rev"))}" '
        f'data-armed="{flag(docket.get("armed"))}" data-answer-state="{text_of(outcome)}"><div class="panes">'
        '<aside data-testid="pane">Decisions</aside><section data-testid="pane">'
        f"<p>{text_of(docket.get('header'))}</p><h1>{text_of(docket.get('title'))}</h1>"
        + (f'<p data-testid="offline-banner">{text_of(banner)}</p>' if isinstance(banner, str) else "")
        + f'<ul data-testid="what-changed">{bullets}</ul><div data-testid="action-deck">{options}'
        f'<textarea data-testid="more-input" data-card_id="{card_id}">\n{text_of(docket.get("draft"))}</textarea>'
        + (f'<p data-testid="one-way-warning">{text_of(warning)}</p>' if isinstance(warning, str) else "")
        + f'<button type="button" data-testid="primary" data-action="tap_primary" data-card_id="{card_id}"{primary}>'
        f"{'Confirm' if docket.get('armed') is True else 'Send'}</button></div></section></div></main>"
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
        f'<article data-testid="message" data-id="{text_of(message.get("id"))}" '
        f'data-side="{text_of(rendered.get("side"))}" data-checks="{vc.as_int(rendered.get("checks"))}" '
        f'data-lit="{flag(rendered.get("lit"))}"><input type="checkbox" data-testid="select-message">'
        + (forged if message.get("forgedSender") else "")
        + (quoted if quote else "")
        + f'<div data-testid="message-body">{text_of(message.get("text"))}</div>{images}</article>'
    )


def chat_html(thread: dict[str, JSON], chat: dict[str, JSON]) -> str:
    realm = vc.realm_of(vc.as_str(thread.get("seat")))
    banner = chat.get("banner")
    pairs = zip(vc.as_list(thread.get("messages")), vc.as_list(chat.get("messages")), strict=False)
    body = "".join(message_html(vc.as_dict(message), vc.as_dict(rendered), realm) for message, rendered in pairs)
    return (
        '<main data-testid="chat">'
        + (f'<p data-testid="health-banner" data-kind="{text_of(banner)}">{text_of(banner)}</p>' if banner else "")
        + '<p><span data-testid="selection-count">0</span> selected '
        '<button type="button" data-testid="copy-selection">Copy</button></p>' + body + "</main>"
    )


def settings_html(theme: str) -> str:
    buttons = "".join(
        f'<button type="button" data-testid="theme-option" data-theme="{name}" aria-pressed="{flag(name == theme)}">'
        f"{name.capitalize()}</button>"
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


def proof_html(realm: str, sha: str) -> str:
    source = f"/captain/media/{urllib.parse.quote(sha, safe='')}?realm={urllib.parse.quote(realm, safe='')}"
    return (
        '<main data-testid="proof"><iframe data-testid="proof-frame" sandbox="" referrerpolicy="no-referrer" '
        f'src="{text_of(source)}"></iframe>'
        f'<p><a data-testid="download" download href="{text_of(source)}">Download the original file</a></p></main>'
    )
