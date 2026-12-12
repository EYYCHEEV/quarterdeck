import re
import unicodedata
from collections.abc import Mapping

KIND_CARD = "card"
KIND_MAIL_ACK = "mail_ack"
CARD_FORMAT = "card/1"
MAIL_ACK_FORMAT = "mail-ack/1"
CHAT_SCHEMA = "chat/1"
CLIENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,79}")
CLIENT_ID_RULE = "the client id must be 1 to 80 letters, digits or -, and start with a letter or digit"
MAX_ANSWERS = 64
MAX_ATTACHMENTS = 8
MAX_NAME_CHARS = 200
MAX_QUOTE_CHARS = 4000
MAX_BODY_CHARS = 200_000
UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
LINE_BREAKS = frozenset("\n\t")
CHAT_KEYS = frozenset(
    {"attachments", "format", "forwardedFrom", "id", "kind", "quote", "sender", "sent_at_unix", "text"}
)
STORED_KEYS = ("mime", "name", "sha256", "size")

Json = dict[str, object]


class WireConfigError(Exception):
    pass


def unsafe_marks(text: str, multiline: bool = False) -> bool:
    return any(
        unicodedata.category(mark) in UNSAFE_CATEGORIES and not (multiline and mark in LINE_BREAKS) for mark in text
    )


def listed(item: Mapping[str, object], key: str) -> list[object]:
    value = item.get(key)
    return value if isinstance(value, list) else []


def stored_attachments(item: Mapping[str, object]) -> list[Json]:
    return [
        {key: entry.get(key) for key in STORED_KEYS} for entry in listed(item, "attachments") if isinstance(entry, dict)
    ]


def seat_chat(raw: Mapping[str, object]) -> Json:
    return {key: value for key, value in raw.items() if key in CHAT_KEYS}


def local_reply(item: Mapping[str, object]) -> Json:
    request: Json = {
        "answers": item.get("answers"),
        "at_unix": item.get("at_unix"),
        "body": item.get("body"),
        "client_id": item.get("client_id"),
        "format": item.get("format"),
        "gen": item.get("gen"),
        "id": item.get("id"),
        "kind": item.get("kind"),
        "op": "reply",
    }
    attachments = stored_attachments(item)
    if attachments:
        request["attachments"] = [{"name": entry["name"], "sha256": entry["sha256"]} for entry in attachments]
    if "quote" in item:
        request["quote"] = item["quote"]
    return request


def card_of(item: Mapping[str, object]) -> Json:
    card = item.get("card")
    return dict(card) if isinstance(card, dict) else {}


def local_card(item: Mapping[str, object]) -> Json:
    card = card_of(item)
    options = [option for option in listed(card, "options") if isinstance(option, dict)]
    labels = [str(option.get("label", "")) for option in options]
    picked = next((str(option.get("label", "")) for option in options if option.get("pick") is True), "")
    words = [
        card.get("about"),
        card.get("context"),
        f"Suggested: {picked}\n{card.get('pick_why', '')}",
        card.get("note"),
    ]
    return {
        "body": "\n\n".join(part for part in words if isinstance(part, str) and part),
        "card_id": card.get("id"),
        "op": "card",
        "options": [{"key": label[:1], "label": label[3:]} for label in labels],
        "sent_at_unix": item.get("at_unix"),
        "title": card.get("title"),
    }


def hosted_chat(bot: str, item: Mapping[str, object]) -> Json:
    document: Json = {
        "bot": bot,
        "clientId": item.get("client_id"),
        "qd": CHAT_SCHEMA,
        "text": item.get("body"),
    }
    if listed(item, "answers"):
        document["answers"] = item["answers"]
    attachments = stored_attachments(item)
    if attachments:
        document["attachments"] = attachments
    if "quote" in item:
        document["quote"] = item["quote"]
    return document


def hosted_card(item: Mapping[str, object]) -> Json:
    card = card_of(item)
    return {**card, "card": card.get("id"), "qd": CARD_FORMAT}
