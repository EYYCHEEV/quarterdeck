import ipaddress
import re
import secrets
from dataclasses import dataclass

from qd_cli.contracts import canonical_json
from qd_cli.fsutil import sha256_hex
from qd_cli.home import RichHome
from qd_cli.journal import Journal
from qd_cli.seat_dir import SeatDir
from qd_cli.sendq import find, flush, publish, refusal_of
from qd_cli.wire import CARD_FORMAT, CLIENT_ID, CLIENT_ID_RULE, KIND_CARD, unsafe_marks

DOOR_TWO_WAY = "two-way"
DOORS = (DOOR_TWO_WAY, "one-way")
CATEGORIES = ("strategy", "high-risk", "try-it", "your-hands")
LETTERS = "ABCD"
MIN_OPTIONS = 2
MAX_NUMBER = 999_999_999
MAX_ID_CHARS = 32
MAX_BODY_BYTES = 64 * 1024
TITLE_UNITS = 70
ABOUT_UNITS = 200
LABEL_UNITS = 120
PICK_WHY_UNITS = 300
CONTEXT_LINES = 3
NOTE_ART_COLUMNS = 60
BOT_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
IPV4 = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")
IPV6 = re.compile(r"(?<![\w:.])[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*(?![\w:])")
BASE64_RUN = re.compile(r"[A-Za-z0-9+/_=-]{40,}")
GUARDED = tuple(
    re.compile(pattern)
    for pattern in (
        r"-----BEGIN",
        r"\bsk-[A-Za-z0-9]",
        r"\b(?:gh[pousr]_[A-Za-z0-9]|github_pat_[A-Za-z0-9])",
        r"\bxox[abeprs]-[A-Za-z0-9]",
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
        r"\bAIza[0-9A-Za-z_-]{30,}",
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",
        r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{32,}(?![0-9A-Fa-f])",
    )
)
INTERNAL_NAMES = tuple(
    re.compile(pattern, re.ASCII)
    for pattern in (
        r"\b[A-Za-z][A-Za-z0-9]*-[A-Za-z0-9]*\d[A-Za-z0-9-]*\b",
        r"\b[A-Za-z]+\d+[A-Za-z0-9]*-[A-Za-z0-9-]+\b",
        r"\b[A-Z]{1,3}\d{1,3}\b",
        r"\b[A-Za-z]+-(?:lead|bot|worker|agent|reviewer|scout)\b",
        r"\b[\w-]+\.(?:json|py|js|mjs|md|sh|service|ya?ml|toml|txt|log|conf|html|css|sql)\b",
        r"\b[a-z]+(?:_[a-z0-9]+)+\b",
        r"(?<![\w/])~?/[\w.-]+(?:/[\w.-]+)+",
    )
)
LONG_DASH = re.compile("[\u2014\u2013]")
HEX_ON_FACE = re.compile(r"\b[0-9a-f]{12,}\b", re.IGNORECASE | re.ASCII)
CLOCK_TIME = re.compile(r"\b\d{1,2}:[0-5]\d(?!\d)(?:\s*(?:AM|PM|am|pm))?", re.ASCII)


class CardError(Exception):
    pass


@dataclass(frozen=True)
class CardRequest:
    title: str
    options: tuple[str, ...]
    pick: str
    pick_why: str
    project: str
    about: str
    context: str
    categories: tuple[str, ...]
    lane: str = ""
    door: str = DOOR_TWO_WAY
    note: str = ""
    client_id: str | None = None
    number: int | None = None


@dataclass(frozen=True)
class CardResult:
    card_id: str
    flushed: bool


def units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def guarded(text: str) -> bool:
    if IPV4.search(text) or any(pattern.search(text) for pattern in GUARDED):
        return True
    for found in IPV6.finditer(text):
        token = found.group(0).rstrip(".")
        if token == "::":
            continue
        try:
            ipaddress.IPv6Address(token)
        except ValueError:
            continue
        return True
    return any(
        any(mark.isupper() for mark in run)
        and any(mark.islower() for mark in run)
        and any(mark.isdigit() for mark in run)
        for run in BASE64_RUN.findall(text)
    )


def widest_note_picture(note: str) -> int:
    widest, inside = 0, False
    for line in note.replace("\r\n", "\n").split("\n"):
        if line.startswith("```"):
            inside = not inside
        elif inside:
            widest = max(widest, len(line))
    return widest


def card_id_for(seat_id: str, client_id: str, number: int | None) -> str:
    if BOT_NAME.fullmatch(seat_id) is None:
        raise CardError("a card needs a seat id that is a bot name: a lowercase letter, then letters, digits or -")
    chosen = (
        number if number is not None else 1 + int(sha256_hex(f"{seat_id}\0{client_id}".encode())[:12], 16) % MAX_NUMBER
    )
    if not 1 <= chosen <= MAX_NUMBER:
        raise CardError(f"the card number must be 1 to {MAX_NUMBER}")
    card_id = f"{seat_id}-{chosen}"
    if len(card_id) > MAX_ID_CHARS:
        raise CardError(f"the card id {card_id} is longer than {MAX_ID_CHARS} characters; pass a smaller --number")
    return card_id


def build_card(card_id: str, request: CardRequest, lane: str) -> dict[str, object]:
    options = [
        {"label": f"{letter}. {' '.join(text.split())}", "pick": letter == request.pick}
        for letter, text in zip(LETTERS, request.options, strict=False)
    ]
    card: dict[str, object] = {
        "about": request.about.strip(),
        "category": list(request.categories),
        "context": request.context.strip(),
        "door": request.door,
        "id": card_id,
        "lane": lane,
        "options": options,
        "pick_why": request.pick_why.strip(),
        "project": request.project.strip(),
        "title": request.title.strip(),
    }
    if request.note.strip():
        card["note"] = request.note.rstrip()
    return card


def text_problems(request: CardRequest, card: dict[str, object]) -> list[str]:
    title, about, context = str(card["title"]), str(card["about"]), str(card["context"])
    project, pick_why, note = str(card["project"]), str(card["pick_why"]), str(card.get("note", ""))
    lane = str(card["lane"])
    labels = [f"{letter}. {' '.join(text.split())}" for letter, text in zip(LETTERS, request.options, strict=False)]
    problems = []
    for name, text in (("title", title), ("project", project), ("lane", lane), ("about", about)):
        if not text or "\n" in text or "\r" in text:
            problems.append(f"the {name} must be one non-empty line")
    if units(title) > TITLE_UNITS:
        problems.append(f"the title is longer than {TITLE_UNITS} characters")
    if units(about) > ABOUT_UNITS:
        problems.append(f"the about line is longer than {ABOUT_UNITS} characters")
    if not 1 <= len([line for line in context.split("\n") if line.strip()]) <= CONTEXT_LINES:
        problems.append(f"the context must be 1 to {CONTEXT_LINES} lines")
    if not pick_why or units(pick_why) > PICK_WHY_UNITS:
        problems.append(f"the pick needs a reason of at most {PICK_WHY_UNITS} characters")
    if any(not label[3:] or units(label) > LABEL_UNITS for label in labels):
        problems.append(f"each option needs one line of at most {LABEL_UNITS} characters")
    if widest_note_picture(note) > NOTE_ART_COLUMNS:
        problems.append(f"a picture in the note is wider than {NOTE_ART_COLUMNS} columns")
    face = [title, about, context, pick_why, *labels]
    if any(unsafe_marks(text) for text in (title, project, lane, about, *labels)) or any(
        unsafe_marks(text, multiline=True) for text in (context, pick_why, note)
    ):
        problems.append("the card holds hidden, control or direction-changing characters")
    if any(guarded(text) for text in (*face, project, lane, note)):
        problems.append("the card holds text that looks like an address or a key")
    if any(LONG_DASH.search(text) for text in face):
        problems.append("the card face holds a long dash; use a comma or a full stop")
    if any(HEX_ON_FACE.search(text) for text in face):
        problems.append("the card face holds a hash or key-like string of 12 or more hex characters")
    if any(CLOCK_TIME.search(text) for text in (title, about)):
        problems.append('the title or about line holds a typed clock time; say "today" instead')
    if any(pattern.search(text) for pattern in INTERNAL_NAMES for text in (title, *labels)):
        problems.append("the title or an option reads like an internal name; say it in plain words")
    return problems


def card_problems(request: CardRequest, card: dict[str, object]) -> list[str]:
    problems = []
    if not MIN_OPTIONS <= len(request.options) <= len(LETTERS):
        problems.append(f"a card needs {MIN_OPTIONS} to {len(LETTERS)} options")
    elif request.pick not in tuple(LETTERS[: len(request.options)]):
        problems.append("the pick must be the letter of one of the options")
    categories = request.categories
    listed = 1 <= len(categories) <= 2 and len(set(categories)) == len(categories)
    if not listed or any(category not in CATEGORIES for category in categories):
        problems.append(f"the category must be one or two different values from {', '.join(CATEGORIES)}")
    if request.door not in DOORS:
        problems.append(f"the door must be one of {', '.join(DOORS)}")
    problems += text_problems(request, card)
    if len(canonical_json({**card, "card": card["id"], "qd": CARD_FORMAT}).encode("utf-8")) > MAX_BODY_BYTES:
        problems.append(f"the card is larger than {MAX_BODY_BYTES} bytes; move detail out of the note")
    return problems


def create_card(seat: SeatDir, journal: Journal, home: RichHome, request: CardRequest, at_unix: int) -> CardResult:
    client_id = request.client_id or f"c-{secrets.token_hex(8)}"
    if CLIENT_ID.fullmatch(client_id) is None:
        raise CardError(CLIENT_ID_RULE)
    card_id = card_id_for(seat.seat_id, client_id, request.number)
    card = build_card(card_id, request, request.lane.strip() or seat.seat_id)
    problems = card_problems(request, card)
    if problems:
        raise CardError("; ".join(problems))
    item_id = f"{KIND_CARD}-{card_id}"
    with seat.mutex():
        queued = find(seat, item_id)
        if queued is None:
            published = publish(
                seat,
                {
                    "at_unix": at_unix,
                    "card": card,
                    "format": CARD_FORMAT,
                    "gen": seat.read_gen(),
                    "id": item_id,
                    "kind": KIND_CARD,
                    "seat_id": seat.seat_id,
                },
            )
        elif queued.raw.get("card") != card:
            raise CardError(f"card {card_id} already names a different unsent card")
        else:
            published = queued.path
    refusal = refusal_of(seat, flush(seat, journal, home), item_id, published)
    if refusal is not None:
        raise CardError(f"the home store refused this card ({refusal}); it is kept under refused/")
    return CardResult(card_id=card_id, flushed=find(seat, item_id) is None)
