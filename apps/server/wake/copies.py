import json
import re
from dataclasses import dataclass

MAX_MESSAGE_BYTES = 262144
HEADER_ALLOWANCE_BYTES = 2048
REMOVED = "[id removed]"
NOT_PLAIN = "[{count} parts not copied: not plain text]"

ACCOUNT = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")
DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
DOMAIN = DOMAIN_LABEL + r"(?:\." + DOMAIN_LABEL + r")*"
MESSAGE_ID = re.compile(
    r"qd\.[0-9a-f]{32}\.[a-z0-9][a-z0-9.-]{0,63}@" + DOMAIN + r"|[0-9a-f]{32}@" + DOMAIN + r"|(?<![^\W_])[0-9a-f]{32}(?![^\W_])",
    re.IGNORECASE,
)
SENT_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")
LINE_BREAKS = re.compile(r"[\r\n]+")


class Refused(Exception):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


def valid_name(name):
    return isinstance(name, str) and ACCOUNT.fullmatch(name) is not None


def valid_pairs(pairs):
    if not isinstance(pairs, (tuple, list)) or not pairs:
        return False
    return all(isinstance(pair, (tuple, list)) and len(pair) == 2 and all(valid_name(name) for name in pair) for pair in pairs)


@dataclass(frozen=True)
class CopyConfig:
    destination: str = ""
    copier: str = ""
    captain: str = ""
    pairs: tuple = ()
    captain_side: bool = True
    domain: str | None = None

    def __post_init__(self):
        if not all(valid_name(name) for name in (self.destination, self.copier, self.captain)):
            raise Refused("no-config")
        if not valid_pairs(self.pairs):
            raise Refused("no-config")
        object.__setattr__(self, "pairs", tuple(tuple(pair) for pair in self.pairs))

    @classmethod
    def from_mapping(cls, value):
        if not isinstance(value, dict) or not set(value) <= set(cls.__dataclass_fields__):
            raise Refused("no-config")
        return cls(**value)


def account_of(addresses, domain):
    if not isinstance(addresses, list) or len(addresses) != 1 or not isinstance(addresses[0], dict):
        return None
    address = addresses[0].get("email")
    if not isinstance(address, str):
        return None
    name, separator, host = address.lower().partition("@")
    if not separator or not ACCOUNT.fullmatch(name) or not host:
        return None
    if domain is not None and host != domain.lower():
        return None
    return name


def screen(text):
    return MESSAGE_ID.sub(REMOVED, text)


def plain_parts(message):
    attachments = message.get("attachments")
    skipped = len(attachments) if isinstance(attachments, list) else 0
    values = message.get("bodyValues")
    parts = message.get("textBody")
    texts = []
    if not isinstance(values, dict) or not isinstance(parts, list):
        return texts, skipped
    for part in parts:
        kind = part.get("type") if isinstance(part, dict) else None
        if not isinstance(kind, str) or kind.lower() != "text/plain":
            skipped += 1
            continue
        identifier = part.get("partId")
        value = values.get(identifier) if isinstance(identifier, str) else None
        if not isinstance(value, dict):
            continue
        if value.get("isTruncated") is True:
            raise Refused("too-large")
        text = value.get("value")
        texts.append(text.replace("\r\n", "\n") if isinstance(text, str) else "")
    return texts, skipped


def chat_document(raw):
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict) or document.get("qd") != "chat/1":
        return None
    text = document.get("text")
    if not isinstance(text, str):
        raise Refused("bad-chat")
    quote = document.get("quote")
    quoted = quote.get("text") if isinstance(quote, dict) else None
    return text, quoted if isinstance(quoted, str) else None


def chat_like(raw):
    return ('"qd"' in raw and "chat/1" in raw) or "clientId" in raw


def body_text(message):
    parts, skipped = plain_parts(message)
    raw = "\n".join(parts)
    chat = chat_document(raw)
    if chat is not None:
        text = screen(chat[0]) if chat[1] is None else f"{screen(chat[0])}\n\nQuoting: {screen(chat[1])}"
    elif chat_like(raw):
        raise Refused("chat-like")
    else:
        text = "\n".join(screen(part) for part in parts)
    if skipped:
        notice = NOT_PLAIN.format(count=skipped)
        text = f"{text}\n\n{notice}" if text else notice
    return text


def copy_of(message, config):
    if not isinstance(config, CopyConfig):
        raise Refused("no-config")
    if not isinstance(message, dict):
        return None
    sender = account_of(message.get("from"), config.domain)
    recipient = account_of(message.get("to"), config.domain)
    if sender is None or recipient is None:
        return None
    if {sender, recipient} & {config.destination, config.copier}:
        return None
    if (sender, recipient) not in config.pairs:
        return None
    if sender == config.captain and not config.captain_side:
        return None
    sent = message.get("receivedAt")
    if not isinstance(sent, str) or not SENT_TIME.fullmatch(sent):
        return None
    subject = message.get("subject")
    subject = screen(LINE_BREAKS.sub(" ", subject).strip()) if isinstance(subject, str) else ""
    subject = f"COPY: {sender} to {recipient}: {subject}".strip()
    body = f"From: {sender}\nTo: {recipient}\nSent: {sent}\n\n{body_text(message)}"
    if len(subject.encode()) + len(body.encode()) > MAX_MESSAGE_BYTES - HEADER_ALLOWANCE_BYTES:
        raise Refused("too-large")
    return {"to": config.destination, "subject": subject, "body": body}
