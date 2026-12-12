from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Protocol
from zoneinfo import ZoneInfo

MAX_LIST_CARDS = 200
MAX_LIST_PLAIN_MAIL = 20
KEPT_SENT = 64
QUIET_SECONDS = 3600
ALERT_SECONDS = 60


class CardRefusedError(RuntimeError):
    pass


class ChatBotRefusedError(CardRefusedError):
    pass


class ChatTextRefusedError(CardRefusedError):
    pass


CHAT_PAGE = 15
CHAT_PAGE_BYTES = 786_432
CHAT_AFTER = 50
CHAT_FEATURES = ("quote", "read", "cursor")
QUOTE_LIMIT = 280
CHAT_TEXT_CHARS = 200_000
UNSTORABLE = re.compile(r"[\x00\ud800-\udfff]")
QUOTE_SHOWN = 4000
NAME_LIMIT = 40
UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zs", "Zl", "Zp"})
BOT_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
RECEIPT_FEATURES = ("delivered", "answers", "attachments", "forward")
SEAT_CARD_STATES = {"open": "pending", "done": "applied", "withdrawn": "voided"}
PRODUCT_NAMES = {
    "stronkbot": "StronkBot",
    "quarterdeck": "Quarterdeck",
    "messdeck": "Messdeck",
}
MAX_ANSWERS = 64
MAX_ATTACHMENTS = 8
ATTACHMENT_KEYS = frozenset({"sha256", "mime", "size", "name"})
ORIGIN_KEYS = frozenset({"seatId", "messageId", "from", "at", "textSha256"})
CAPTAIN_REALM = "captain"
DIGEST = re.compile(r"[0-9a-f]{64}")
FLEET_CARD = re.compile(
    r"fleet:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[0-9]{1,9}:[A-Za-z0-9._-]{1,80}"
)
MIME = re.compile(r"[a-z0-9][a-z0-9.+-]{0,40}/[a-z0-9][a-z0-9.+-]{0,40}(?:; charset=utf-8)?")
LIST_NUMBER = re.compile(r"^[ \t]*\d{1,9}[.)](?=\s|$)", re.MULTILINE)


class ChatQuoteRefusedError(CardRefusedError):
    pass


class ChatReadRefusedError(CardRefusedError):
    pass


class ChatCursorRefusedError(CardRefusedError):
    pass


class ChatForwardRefusedError(CardRefusedError):
    pass


class ChatAttachmentRefusedError(CardRefusedError):
    pass


class Caught:
    def __init__(self) -> None:
        self.error: Exception | None = None

    def __enter__(self) -> Caught:
        return self

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        error: BaseException | None,
        _trace: TracebackType | None,
    ) -> bool:
        if isinstance(error, Exception):
            self.error = error
            return True
        return False


def printable_name(name: Any) -> bool:
    return (
        isinstance(name, str)
        and 1 <= len(name) <= NAME_LIMIT
        and all(character == " " or unicodedata.category(character) not in UNSAFE_CATEGORIES for character in name)
    )


def check_bot_names(names: Any) -> dict[str, str]:
    if not isinstance(names, dict) or any(
        not isinstance(identifier, str) or BOT_ID.fullmatch(identifier) is None or not printable_name(name)
        for identifier, name in names.items()
    ):
        raise ValueError("bot names are invalid")
    return dict(names)


def check_commanders(ids: Any) -> tuple[str, ...]:
    if not isinstance(ids, (list, tuple)) or any(
        not isinstance(identifier, str) or BOT_ID.fullmatch(identifier) is None for identifier in ids
    ):
        raise ValueError("commanders are invalid")
    return tuple(ids)


def _waiting_since(events: list[dict[str, Any]]) -> str | None:
    waiting = None
    ordered = sorted(
        events,
        key=lambda event: datetime.fromisoformat(event["at"]).timestamp(),
    )
    for event in ordered:
        if event["from"] == "bot":
            waiting = None
        elif waiting is None:
            waiting = event["at"]
    return waiting


def _due_time(since: str) -> float:
    return datetime.fromisoformat(since).timestamp() + QUIET_SECONDS


def quiet_since(events: list[dict[str, Any]], now: float) -> str | None:
    waiting = _waiting_since(events)
    if waiting is None or _due_time(waiting) > now:
        return None
    return waiting


def next_quiet_due(
    threads: Iterable[list[dict[str, Any]]],
    now: float,
) -> float | None:
    dues = (_due_time(waiting) for events in threads if (waiting := _waiting_since(events)) is not None)
    return min((due for due in dues if due > now), default=None)


def stamp(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def receipt_alerts(
    events: list[dict[str, Any]],
    marks: Mapping[str, Any],
    tier: str,
    since: float,
    now: float,
    owed: bool,
) -> tuple[str | None, str | None, str | None, float | None]:
    quiet = undelivered = unread = None
    dues: list[float] = []
    for event in events:
        if event["from"] != "account":
            continue
        sent = datetime.fromisoformat(event["at"]).timestamp()
        if sent < since:
            continue
        mark = marks.get(event["id"])
        if owed and (mark is None or mark.answered_at is None):
            owed = False
            if sent + QUIET_SECONDS <= now:
                quiet = event["at"]
            else:
                dues.append(sent + QUIET_SECONDS)
        if mark is not None and mark.read_at is not None:
            continue
        delivered = None if mark is None else mark.delivered_at
        if delivered is None:
            if tier == "A" and undelivered is None:
                if sent + ALERT_SECONDS <= now:
                    undelivered = event["at"]
                else:
                    dues.append(sent + ALERT_SECONDS)
        elif unread is None:
            if delivered + ALERT_SECONDS <= now:
                unread = stamp(delivered)
            else:
                dues.append(delivered + ALERT_SECONDS)
    return quiet, undelivered, unread, min(dues, default=None)


def chat_answers(value: Any) -> list[str] | None:
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= MAX_ANSWERS
        or any(not isinstance(item, str) or not 1 <= len(item) <= 200 for item in value)
    ):
        return None
    return value


def chat_attachments(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ATTACHMENTS:
        return None
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != ATTACHMENT_KEYS
            or not isinstance(item["sha256"], str)
            or DIGEST.fullmatch(item["sha256"]) is None
            or not isinstance(item["mime"], str)
            or MIME.fullmatch(item["mime"]) is None
            or type(item["size"]) is not int
            or item["size"] < 0
            or not isinstance(item["name"], str)
            or not 1 <= len(item["name"]) <= 200
            or any(unicodedata.category(mark) == "Cc" for mark in item["name"])
        ):
            return None
    return value


def chat_origin(value: Any) -> dict[str, Any] | None:
    if (
        not isinstance(value, dict)
        or set(value) != ORIGIN_KEYS
        or not isinstance(value["seatId"], str)
        or BOT_ID.fullmatch(value["seatId"]) is None
        or not isinstance(value["messageId"], str)
        or not 1 <= len(value["messageId"]) <= 200
        or value["from"] not in ("captain", "bot")
        or not isinstance(value["at"], str)
        or not 1 <= len(value["at"]) <= 40
        or not isinstance(value["textSha256"], str)
        or DIGEST.fullmatch(value["textSha256"]) is None
    ):
        return None
    return value


def chat_shape(document: Any) -> bool:
    if not isinstance(document, dict):
        return False
    client_id = document.get("clientId")
    return (
        document.get("qd") == "chat/1"
        and isinstance(document.get("bot"), str)
        and isinstance(document.get("text"), str)
        and (client_id is None or (isinstance(client_id, str) and CLIENT_ID.fullmatch(client_id) is not None))
    )


def bot_chat_refusal(document: dict[str, Any], known_captain_ids: Collection[str]) -> str | None:
    if not chat_shape(document):
        return "bad_request"
    text = document["text"]
    if len(text) > CHAT_TEXT_CHARS:
        return "too_large"
    if UNSTORABLE.search(text) is not None:
        return "bad_request"
    if not text and chat_attachments(document.get("attachments")) is None:
        return "bad_request"
    answers = document.get("answers", [])
    if answers != [] and (chat_answers(answers) is None or any(item not in known_captain_ids for item in answers)):
        return "bad_request"
    return None


def display_name(bot: str, names: Mapping[str, str]) -> str | None:
    name = names.get(bot)
    if name is None:
        name = " ".join(PRODUCT_NAMES.get(word, word.capitalize()) for word in bot.split("-") if word)
    return name if printable_name(name) else None


def words_of(text: str) -> list[str]:
    words: list[str] = []
    start = None
    for position, character in enumerate(text):
        if unicodedata.category(character)[0] in "LN":
            if start is None:
                start = position
        elif start is not None:
            words.append(text[start:position])
            start = None
    if start is not None:
        words.append(text[start:])
    return words


def without_targets(text: str) -> str:
    parts: list[str] = []
    cursor = 0
    while True:
        found = text.find("](", cursor)
        if found < 0:
            parts.append(text[cursor:])
            return "".join(parts)
        position = found + 2
        depth = 1
        while position < len(text) and depth:
            depth += (text[position] == "(") - (text[position] == ")")
            position += 1
        parts.append(text[cursor : found + 2])
        parts.append(" ")
        cursor = position


def quote_inside(quote: str, text: str) -> bool:
    wanted = words_of(quote)
    if not wanted:
        return quote in text
    have = words_of(LIST_NUMBER.sub(" ", without_targets(text)))
    count = len(wanted)
    if count == 1:
        return any(wanted[0] in word for word in have)
    first, middle, last = wanted[0], wanted[1:-1], wanted[-1]
    return any(
        have[start].endswith(first)
        and have[start + count - 1].startswith(last)
        and have[start + 1 : start + count - 1] == middle
        for start in range(len(have) - count + 1)
    )


@dataclass(frozen=True, slots=True)
class MailMessage:
    id: str
    sender: str
    subject: str
    body: str
    sent: str
    seen: bool = True
    mail_ids: tuple[str, ...] = ()


class MailGateway(Protocol):
    def messages(self) -> list[MailMessage]: ...

    def send(
        self,
        recipient: str,
        subject: str,
        body: str,
        resend_key: str,
    ) -> str: ...

    def send_answer(self, recipient: str, subject: str, body: str, resend_key: str) -> str | None: ...

    def send_chat(self, recipient: str, subject: str, body: str, resend_key: str) -> tuple[str, bool]: ...

    def mark_seen(self, mail_ids: list[str]) -> None: ...


class CardChecker(Protocol):
    account_name: str
    oversight_bot: str
    active_bots: frozenset[str]

    def check(
        self,
        subject: str,
        body: str,
        *,
        sender: str,
        poster: str | None = None,
        base: dict[str, Any] | None = None,
        current_rev: int | None = None,
    ) -> Any: ...

    def build_answers(
        self,
        card: str,
        revision: int,
        pick: str,
        note: str,
        at: str,
        poster: str,
    ) -> tuple[
        list[tuple[str, str, str, str]],
        int,
        tuple[str, ...],
    ]: ...

    def build_comment(
        self,
        card: str,
        text: str,
    ) -> tuple[
        tuple[str, str, str] | None,
        tuple[str, ...],
    ]: ...


class CardService:
    def __init__(
        self,
        mail: MailGateway,
        checker: CardChecker,
        chat_bots: tuple[tuple[str, str | None], ...] = (),
        bot_source: Callable[[], Iterable[str]] | None = None,
        bot_names: Mapping[str, str] | None = None,
        commanders: Iterable[str] = (),
        clock: Callable[[], float] = time.time,
    ) -> None:
        account_name = getattr(checker, "account_name", None)
        oversight_bot = getattr(checker, "oversight_bot", None)
        active_bots = getattr(checker, "active_bots", None)
        if (
            not isinstance(account_name, str)
            or not account_name
            or not isinstance(oversight_bot, str)
            or not oversight_bot
            or not isinstance(active_bots, frozenset)
            or oversight_bot not in active_bots
            or any(not isinstance(bot, str) or not bot for bot in active_bots)
        ):
            raise CardRefusedError("card account registry is invalid")
        self.mail = mail
        self.checker = checker
        self.account_name = account_name
        self.oversight_bot = oversight_bot
        self.active_bots = active_bots
        notes = dict(chat_bots)
        if account_name in notes:
            raise CardRefusedError("card account registry is invalid")
        self._bot_source = bot_source
        self._bot_names = check_bot_names({} if bot_names is None else bot_names)
        self._commanders = frozenset(check_commanders(commanders))
        self._clock = clock
        self._chat_notes = {name: note for name, note in notes.items() if note}
        self._reported: set[str] = set()
        self._cards: dict[str, dict[str, Any]] = {}
        self._messages: list[MailMessage] = []
        self._base: list[MailMessage] = []
        self._kept: list[MailMessage] = []
        self._marks: dict[str, int] = {}
        self._mark_serial = 0
        self._copy_lock = threading.Lock()
        self.receipts: Any = None
        self.waiters_down: Callable[[], Mapping[str, str]] = dict
        self._answered: set[str] = set()

    @staticmethod
    def _plain(
        message: MailMessage,
        errors: tuple[str, ...],
    ) -> dict[str, Any]:
        return {
            "id": message.id,
            "sender": message.sender,
            "subject": message.subject,
            "sent": message.sent,
            "buttons": False,
            "errors": list(errors),
        }

    def _route_refusal(
        self,
        message: MailMessage,
        kind: str,
        card_id: object,
        errors: tuple[str, ...],
    ) -> None:
        if message.id in self._reported:
            return
        label = card_id if isinstance(card_id, str) and card_id else "unknown"
        self.mail.send(
            self.oversight_bot,
            f"REFUSED {kind.upper()}: {label}",
            "; ".join(errors),
            f"refused:{message.id}",
        )
        self._reported.add(message.id)

    def refresh(self) -> dict[str, Any]:
        summaries: list[dict[str, Any]] = []
        plain_mail: list[dict[str, Any]] = []
        card_index: dict[str, dict[str, Any]] = {}
        began = self._mark_serial
        messages = self.mail.messages()
        for position, message in enumerate(messages):
            if not message.subject.startswith("CARD: "):
                continue
            result = self.checker.check(
                message.subject,
                message.body,
                sender=message.sender,
            )
            document, errors = result
            if document is None or errors:
                if getattr(result, "ownership_refused", False):
                    card_id = document.get("id") or document.get("card") if document is not None else None
                    self._route_refusal(
                        message,
                        "card",
                        card_id,
                        errors or ("card ownership is invalid",),
                    )
                else:
                    plain_mail.append(
                        self._plain(
                            message,
                            errors or ("card body is invalid",),
                        )
                    )
                continue
            card_id = document.get("id")
            project = document.get("project")
            lane = document.get("lane")
            title = document.get("title")
            if not all(isinstance(value, str) and value for value in (card_id, project, lane, title)):
                plain_mail.append(self._plain(message, ("card identity is invalid",)))
                continue
            summary = {
                "id": card_id,
                "title": title,
                "project": project,
                "lane": lane,
                "due": document.get("due"),
                "state": "open",
                "changed-at": message.sent,
                "from": message.sender,
                "rev": 1,
                "answer": None,
            }
            summaries.append(summary)
            card_index[card_id] = {
                "message": message,
                "document": document,
                "poster": message.sender,
                "revisions": {1: document},
                "latest_rev": 1,
                "summary": summary,
                "thread": [
                    (
                        position,
                        {
                            "id": message.id,
                            "kind": "card",
                            "sender": message.sender,
                            "sent": message.sent,
                            "document": document,
                        },
                    )
                ],
            }
        for position, message in enumerate(messages):
            if not message.subject.startswith("UPDATE: "):
                continue
            card_hint = message.subject.removeprefix("UPDATE: ")
            entry = card_index.get(card_hint)
            result = self.checker.check(
                message.subject,
                message.body,
                sender=message.sender,
                poster=entry["poster"] if entry is not None else None,
                base=entry["document"] if entry is not None else None,
                current_rev=entry["latest_rev"] if entry is not None else None,
            )
            document, errors = result
            card_id = document.get("card") if document is not None else card_hint
            if document is None or errors or entry is None:
                if getattr(result, "ownership_refused", False):
                    self._route_refusal(
                        message,
                        "update",
                        card_id,
                        errors or ("card ownership is invalid",),
                    )
                else:
                    plain_mail.append(
                        self._plain(
                            message,
                            errors or ("card update has no card",),
                        )
                    )
                continue
            revision = document["rev"]
            revised = getattr(result, "merged", None)
            if revised is None:
                changed = {key: value for key, value in document.items() if key not in {"qd", "card", "rev"}}
                revised = {**entry["document"], **changed}
            entry["revisions"][revision] = revised
            entry["latest_rev"] = revision
            entry["document"] = revised
            entry["summary"]["title"] = revised["title"]
            entry["summary"]["due"] = revised.get("due")
            entry["summary"]["changed-at"] = message.sent
            entry["summary"]["rev"] = revision
            lane = revised.get("lane")
            if isinstance(lane, str) and lane:
                entry["summary"]["lane"] = lane
            entry["thread"].append(
                (
                    position,
                    {
                        "id": message.id,
                        "kind": "update",
                        "sender": message.sender,
                        "sent": message.sent,
                        "document": document,
                    },
                )
            )
        prefixes = {
            "COMMENT: ": "comment",
            "ANSWER: ": "answer",
            "WITHDRAW: ": "withdraw",
        }
        for position, message in enumerate(messages):
            kind = next(
                (value for prefix, value in prefixes.items() if message.subject.startswith(prefix)),
                None,
            )
            if kind is None:
                continue
            suffix = message.subject.split(": ", 1)[1]
            card_hint = suffix.split(" ", 1)[0]
            entry = card_index.get(card_hint)
            result = self.checker.check(
                message.subject,
                message.body,
                sender=message.sender,
                poster=entry["poster"] if entry is not None else None,
                base=entry["document"] if entry is not None else None,
                current_rev=entry["latest_rev"] if entry is not None else None,
            )
            document, errors = result
            card_id = document.get("card") if document is not None else card_hint
            if document is None or errors or entry is None:
                if getattr(result, "ownership_refused", False):
                    self._route_refusal(
                        message,
                        kind,
                        card_id,
                        errors or ("card ownership is invalid",),
                    )
                else:
                    plain_mail.append(
                        self._plain(
                            message,
                            errors or ("card thread item has no card",),
                        )
                    )
                continue
            entry["thread"].append(
                (
                    position,
                    {
                        "id": message.id,
                        "kind": kind,
                        "sender": message.sender,
                        "sent": message.sent,
                        "document": document,
                    },
                )
            )
            entry["summary"]["changed-at"] = message.sent
            if kind == "answer":
                entry["summary"]["answer"] = {
                    "pick": document["pick"],
                    "at": document["at"],
                }
                if entry["summary"]["state"] == "open":
                    entry["summary"]["state"] = "done"
            elif kind == "withdraw":
                entry["summary"]["state"] = "withdrawn"
        projects: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for summary in summaries:
            summary["waitsOn"] = summary["from"] if summary["state"] == "done" else None
            projects.setdefault(summary["project"], {}).setdefault(summary["lane"], []).append(summary)
        remaining = MAX_LIST_CARDS
        shown_projects = []
        truncated = len(plain_mail) > MAX_LIST_PLAIN_MAIL
        for project, lanes in sorted(projects.items()):
            shown_lanes = []
            for lane, summaries in sorted(lanes.items()):
                ordered = sorted(
                    summaries,
                    key=lambda item: item["id"],
                )
                count = min(remaining, len(ordered))
                if count:
                    shown_lanes.append(
                        {
                            "name": lane,
                            "cards": ordered[:count],
                        }
                    )
                    remaining -= count
                if count != len(ordered):
                    truncated = True
            if shown_lanes:
                shown_projects.append(
                    {
                        "name": project,
                        "lanes": shown_lanes,
                    }
                )
        self._cards = card_index
        with self._copy_lock:
            late = {identifier for identifier, serial in self._marks.items() if serial > began}
            self._marks = {identifier: serial for identifier, serial in self._marks.items() if serial > began}
            if late:
                messages = self._marked(messages, late)
            listed = {message.id for message in messages} if self._kept else ()
            self._kept = [kept for kept in self._kept if kept.id not in listed]
            self._base = messages
            self._messages = [*messages, *self._kept] if self._kept else messages
        self._settle_answers(self._messages)
        return {
            "projects": shown_projects,
            "plainMail": plain_mail[:MAX_LIST_PLAIN_MAIL],
            "truncated": truncated,
        }

    def card(self, card_id: str) -> dict[str, Any]:
        entry = self._cards.get(card_id)
        if entry is None:
            raise CardRefusedError("card does not exist")
        return {
            "card": entry["document"],
            "rev": entry["latest_rev"],
            "state": entry["summary"]["state"],
            "thread": [
                event
                for _, event in sorted(
                    entry["thread"],
                    key=lambda item: item[0],
                )
            ],
        }

    def seat_cards(self) -> list[dict[str, Any]]:
        shown: list[dict[str, Any]] = []
        for card_id, entry in sorted(self._cards.items()):
            summary = entry["summary"]
            document = entry["document"]
            state = SEAT_CARD_STATES.get(summary["state"])
            try:
                sent = int(datetime.fromisoformat(summary["changed-at"]).timestamp())
            except (TypeError, ValueError):
                continue
            if state is None:
                continue
            options = [
                {"key": label[0], "label": label[3:]}
                for label in (option.get("label") for option in document.get("options", []) if isinstance(option, dict))
                if isinstance(label, str) and len(label) >= 3 and label[1:3] == ". "
            ]
            parts = [document.get(name) for name in ("about", "context")]
            shown.append(
                {
                    "id": card_id,
                    "answerState": state,
                    "seatId": summary["from"],
                    "sentAt": sent,
                    "sort": [1, 1, 0, sent],
                    "title": summary["title"],
                    "body": "\n\n".join(part for part in parts if isinstance(part, str) and part),
                    "options": options,
                    "rev": entry["latest_rev"],
                }
            )
        return shown

    def _validate_action(
        self,
        entry: dict[str, Any],
        subject: str,
        body: str,
    ) -> None:
        result = self.checker.check(
            subject,
            body,
            sender=self.account_name,
            poster=entry["poster"],
            base=entry["document"],
            current_rev=entry["latest_rev"],
        )
        _, errors = result
        if errors:
            raise CardRefusedError(f"outbound card action refused: {'; '.join(errors)}")

    def answer(
        self,
        card_id: str,
        revision: int,
        pick: str,
        note: str,
        *,
        now: datetime,
    ) -> dict[str, Any]:
        entry = self._cards.get(card_id)
        if entry is None:
            raise CardRefusedError("card is not open")
        document = entry["revisions"].get(revision)
        if document is None:
            raise CardRefusedError("card revision does not exist")
        allowed = {"cant-decide", "none"}
        for option in document.get("options", []):
            label = option.get("label") if isinstance(option, dict) else None
            if isinstance(label, str) and len(label) >= 3 and label[1:3] == ". ":
                allowed.add(label[0])
        if pick not in allowed:
            raise CardRefusedError("answer pick is not on this revision")
        if not isinstance(note, str) or len(note) > 4000 or not isinstance(now, datetime) or now.tzinfo is None:
            raise CardRefusedError("answer input is invalid")
        eastern = now.astimezone(ZoneInfo("America/New_York"))
        mails, _, errors = self.checker.build_answers(
            card_id,
            revision,
            pick,
            note,
            eastern.isoformat(timespec="seconds"),
            entry["poster"],
        )
        if errors or not mails:
            raise CardRefusedError("outbound answer refused: " + "; ".join(errors or ("no answer mail",)))
        shown = eastern
        repeated = False
        checked: set[tuple[str, str]] = set()
        position = 0
        while position < len(mails):
            recipient, subject, body, resend_key = mails[position]
            position += 1
            message = (subject, body)
            if message not in checked:
                self._validate_action(entry, subject, body)
                checked.add(message)
            kept = self.mail.send_answer(
                recipient,
                subject,
                body,
                resend_key,
            )
            if kept is None:
                continue
            moment = self._kept_time(kept)
            if not repeated:
                repeated = True
                shown = moment
                mails[position:] = self._rebuilt(
                    entry,
                    (card_id, revision, pick, note),
                    kept,
                    mails[position:],
                )
            elif moment < shown:
                shown = moment
        display_pick = {
            "cant-decide": "Can't decide",
            "none": "None of these",
        }.get(pick, pick)
        return {
            "message": (
                f"Got it: {card_id} {display_pick} at {shown.astimezone(eastern.tzinfo).strftime('%-I:%M %p')} ET"
            ),
            "stale": revision < entry["latest_rev"],
            "rev": revision,
        }

    @staticmethod
    def _kept_time(text: str) -> datetime:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            raise CardRefusedError("answer time is invalid")
        return moment

    def _rebuilt(
        self,
        entry: dict[str, Any],
        answer: tuple[str, int, str, str],
        at: str,
        rest: list[tuple[str, str, str, str]],
    ) -> list[tuple[str, str, str, str]]:
        if not rest:
            return rest
        mails, _, errors = self.checker.build_answers(*answer, at, entry["poster"])
        wanted = [mail[0] for mail in rest]
        again = [mail for mail in mails if mail[0] in wanted]
        if errors or [mail[0] for mail in again] != wanted:
            raise CardRefusedError("outbound answer refused: " + "; ".join(errors or ("answer recipients changed",)))
        return again

    @staticmethod
    def _request(request_id: str) -> str:
        if not isinstance(request_id, str) or CLIENT_ID.fullmatch(request_id) is None:
            raise CardRefusedError("request id is invalid")
        return request_id

    def comment(
        self,
        card_id: str,
        text: str,
        request_id: str,
    ) -> None:
        entry = self._cards.get(card_id)
        if entry is None or not isinstance(text, str) or not 1 <= len(text) <= 4000:
            raise CardRefusedError("comment is invalid")
        self._request(request_id)
        built, errors = self.checker.build_comment(card_id, text)
        if errors or built is None:
            raise CardRefusedError("outbound comment refused: " + "; ".join(errors or ("no comment mail",)))
        subject, body, resend_key = built
        self._validate_action(entry, subject, body)
        recipients = [entry["poster"]]
        if entry["poster"] != self.oversight_bot:
            recipients.append(self.oversight_bot)
        for recipient in recipients:
            self.mail.send(
                recipient,
                subject,
                body,
                f"{resend_key}:to-{recipient}",
            )

    def _chat_set(self) -> frozenset[str]:
        joined = frozenset() if self._bot_source is None else frozenset(self._bot_source())
        return (joined | {self.oversight_bot}) - {self.account_name}

    @staticmethod
    def _chat_bot(bot: str, allowed: frozenset[str]) -> str:
        if not isinstance(bot, str) or bot not in allowed:
            raise ChatBotRefusedError("chat bot is not registered")
        return bot

    def _chat_parse(
        self,
        message: MailMessage,
        bot: str,
        known: Collection[str],
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if message.subject != f"CHAT: {bot}" or message.sender not in {bot, self.account_name}:
            return None
        try:
            document = json.loads(message.body)
        except (ValueError, RecursionError):
            return None
        mine = message.sender == self.account_name
        accepted = chat_shape(document) if mine else bot_chat_refusal(document, known) is None
        if not accepted or document["bot"] != bot:
            return None
        event = {
            "id": message.id,
            "from": "account" if mine else "bot",
            "text": document["text"],
            "at": message.sent,
        }
        client_id = document.get("clientId")
        if client_id is not None:
            event["clientId"] = client_id
        if mine:
            if isinstance(document.get("fresh"), bool):
                event["fresh"] = document["fresh"]
            origin = chat_origin(document.get("forwardedFrom"))
            if origin is not None:
                event["forwardedFrom"] = origin
        elif document.get("answers"):
            event["answers"] = document["answers"]
        attachments = chat_attachments(document.get("attachments"))
        if attachments is not None:
            event["attachments"] = attachments
        return event, document

    def _captain_ids(self, bot: str, messages: Iterable[MailMessage]) -> set[str]:
        return {
            message.id
            for message in messages
            if message.sender == self.account_name and self._chat_parse(message, bot, ()) is not None
        }

    def _chat_entries(
        self,
        bot: str,
        mails: Sequence[MailMessage],
    ) -> list[tuple[MailMessage, dict[str, Any], dict[str, Any]]]:
        own: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for message in mails:
            if message.sender == self.account_name:
                parsed = self._chat_parse(message, bot, ())
                if parsed is not None:
                    own[message.id] = parsed
        entries: list[tuple[MailMessage, dict[str, Any], dict[str, Any]]] = []
        for message in mails:
            mine = message.sender == self.account_name
            parsed = own.get(message.id) if mine else self._chat_parse(message, bot, own)
            if parsed is not None:
                entries.append((message, *parsed))
        return entries

    def _settle_answers(self, messages: list[MailMessage]) -> None:
        receipts = self.receipts
        if receipts is None:
            return
        allowed = self._chat_set()
        fresh: dict[str, list[MailMessage]] = {}
        heard: set[str] = set()
        for message in messages:
            if not message.subject.startswith("CHAT: "):
                continue
            bot = message.subject.removeprefix("CHAT: ")
            if bot not in allowed or message.sender != bot:
                continue
            if message.id in self._answered:
                heard.add(message.id)
            else:
                fresh.setdefault(bot, []).append(message)
        for bot, replies in fresh.items():
            known = self._captain_ids(bot, messages)
            for message in replies:
                parsed = self._chat_parse(message, bot, known)
                if parsed is None:
                    continue
                heard.add(message.id)
                answers = parsed[0].get("answers")
                if answers:
                    receipts.advance_answers(
                        bot,
                        answers,
                        int(datetime.fromisoformat(message.sent).timestamp()),
                    )
        self._answered = heard

    def chat_addressed(self, bot: str, message_id: str) -> bool:
        return bot in self._chat_set() and any(
            message.id == message_id
            and message.sender == self.account_name
            and self._chat_parse(message, bot, ()) is not None
            for message in self._messages
        )

    def chat_source(self, bot: str, message_id: Any) -> dict[str, Any] | None:
        if bot not in self._chat_set() or not isinstance(message_id, str):
            return None
        return self.chat_sent(bot, message_id)

    def _held_attachment(self, item: Mapping[str, Any], origin: str | None) -> Any:
        own = (CAPTAIN_REALM,) if origin is None else (CAPTAIN_REALM, f"seat:{origin}")
        for realm in (*own, *self.receipts.fleet_realms(item["sha256"])):
            blob = self.receipts.blob(item["sha256"], realm)
            if blob is not None and (blob.mime, blob.size_bytes) == (item["mime"], item["size"]):
                return blob
        return None

    def check_chat_attachments(self, value: Any, origin: str | None = None) -> list[dict[str, Any]]:
        shown = chat_attachments(value)
        if self.receipts is None or shown is None or any(self._held_attachment(item, origin) is None for item in shown):
            raise ChatAttachmentRefusedError("chat attachment is invalid")
        return shown

    def grant_chat_attachments(
        self,
        bot: str,
        attachments: Iterable[Mapping[str, Any]],
        origin: str | None = None,
    ) -> None:
        for item in attachments:
            held = self._held_attachment(item, origin)
            if held is not None:
                self.receipts.grant(held.realm, f"seat:{bot}", item["sha256"])

    def _chat_info(self, bot: str) -> dict[str, str]:
        info = {"id": bot}
        note = self._chat_notes.get(bot)
        if note:
            info["note"] = note
        return info

    def chat(self, bot: str) -> dict[str, Any]:
        bot = self._chat_bot(bot, self._chat_set())
        messages = [event for _, event, _ in self._chat_entries(bot, self._chat_mails(self._messages, bot))]
        return {
            "bot": self._chat_info(bot),
            "messages": messages,
            "seenUpTo": None,
            "writing": False,
        }

    @staticmethod
    def _chat_mails(messages: list[MailMessage], bot: str) -> list[MailMessage]:
        subject = f"CHAT: {bot}"
        return [message for message in messages if message.subject == subject]

    def _chat_view(self, bot: str, mails: list[MailMessage], waiter: str | None) -> dict[str, Any]:
        entries = self._chat_entries(bot, mails)
        events = [event for _, event, _ in entries]
        index = {event["id"]: number for number, event in enumerate(events)}
        mine = [number for number, event in enumerate(events) if event["from"] == "account"]
        receipts = self.receipts
        enrolment = None if receipts is None else receipts.enrolment(bot)
        marks = {} if receipts is None else receipts.chat_marks(bot)
        seen_up_to = None
        seen_at = None
        for number in reversed(mine):
            mark = marks.get(events[number]["id"])
            if mark is not None and mark.read_at is not None:
                seen_up_to = events[number]["id"]
                seen_at = stamp(mark.read_at)
                break
        counted = entries[mine[-1] + 1 if mine else 0 :]
        first_unread = next(
            (event["id"] for message, event, _ in counted if not message.seen),
            None,
        )
        now = self._clock()
        undelivered = None
        delivered_unread = None
        if enrolment is None:
            quiet = quiet_since(events, now) if bot in self._commanders else None
        else:
            quiet, undelivered, delivered_unread, _ = receipt_alerts(
                events,
                marks,
                enrolment[0],
                enrolment[1],
                now,
                bot in self._commanders,
            )
        fields = [
            events[-1]["id"] if events else "",
            seen_up_to,
            seen_at,
            first_unread,
            first_unread is not None,
            None,
        ]
        if quiet is not None:
            fields.append(quiet)
        if marks or undelivered is not None or delivered_unread is not None:
            fields.append(
                [
                    [identifier, mark.delivered_at, mark.read_at, mark.answered_at]
                    for identifier, mark in sorted(marks.items())
                ]
            )
            fields.append([undelivered, delivered_unread])
        if waiter is not None:
            fields.append({"waiterDown": waiter})
        digest = hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode("ascii")).hexdigest()
        return {
            "entries": entries,
            "events": events,
            "index": index,
            "marks": marks,
            "seenUpTo": seen_up_to,
            "seenAt": seen_at,
            "firstUnread": first_unread,
            "unread": first_unread is not None,
            "quiet": quiet,
            "undelivered": undelivered,
            "deliveredUnread": delivered_unread,
            "waiterDown": waiter,
            "rev": int(digest[:13], 16),
        }

    def _bot_object(self, bot: str) -> dict[str, str]:
        info = {"id": bot}
        name = display_name(bot, self._bot_names)
        if name is not None:
            info["name"] = name
        note = self._chat_notes.get(bot)
        if note:
            info["note"] = note
        return info

    def _chat_groups(
        self,
        allowed: frozenset[str],
    ) -> dict[str, list[MailMessage]]:
        groups: dict[str, list[MailMessage]] = {}
        for message in self._messages:
            if message.subject.startswith("CHAT: "):
                bot = message.subject.removeprefix("CHAT: ")
                if bot in allowed:
                    groups.setdefault(bot, []).append(message)
        return groups

    def chat_list(self) -> list[dict[str, Any]]:
        allowed = self._chat_set()
        groups = self._chat_groups(allowed)
        waiters = self.waiters_down()
        rows = []
        for bot in sorted(allowed):
            view = self._chat_view(bot, groups.get(bot, []), waiters.get(bot))
            latest = view["events"][-1] if view["events"] else None
            row = {
                "id": bot,
                "preview": latest["text"][:160] if latest is not None else "",
                "at": latest["at"] if latest is not None else "",
                "last": latest["id"] if latest is not None else "",
                "unread": view["unread"],
                "rev": view["rev"],
            }
            if view["quiet"] is not None:
                row["quiet"] = {"since": view["quiet"]}
            if view["undelivered"] is not None:
                row["undelivered"] = {"since": view["undelivered"]}
            if view["deliveredUnread"] is not None:
                row["deliveredUnread"] = {"since": view["deliveredUnread"]}
            if view["waiterDown"] is not None:
                row["waiterDown"] = {"since": view["waiterDown"]}
            rows.append(row)
        rows.sort(key=lambda row: row["at"], reverse=True)
        return rows

    def chat_rows(self) -> list[dict[str, Any]]:
        rows = []
        for row in self.chat_list():
            shown = {
                "bot": self._bot_object(row["id"]),
                "preview": row["preview"],
                "at": row["at"],
                "last": row["last"],
                "unread": row["unread"],
                "rev": row["rev"],
            }
            for alert in ("quiet", "undelivered", "deliveredUnread", "waiterDown"):
                if alert in row:
                    shown[alert] = row[alert]
            rows.append(shown)
        return rows

    def quiet_due(self) -> float | None:
        receipts = self.receipts
        if not self._commanders and receipts is None:
            return None
        now = self._clock()
        dues: list[float] = []
        for bot, mails in self._chat_groups(self._chat_set()).items():
            enrolment = None if receipts is None else receipts.enrolment(bot)
            if enrolment is None and bot not in self._commanders:
                continue
            events = [event for _, event, _ in self._chat_entries(bot, mails)]
            if enrolment is None:
                due = next_quiet_due((events,), now)
            else:
                due = receipt_alerts(
                    events,
                    receipts.chat_marks(bot),
                    enrolment[0],
                    enrolment[1],
                    now,
                    bot in self._commanders,
                )[3]
            if due is not None:
                dues.append(due)
        return min(dues, default=None)

    def _chat_extras(
        self,
        bot: str,
        event: dict[str, Any],
        message: dict[str, Any],
        marks: Mapping[str, Any],
    ) -> None:
        receipts = self.receipts
        if receipts is None:
            return
        realm = f"seat:{bot}"
        attachments = [item for item in event.get("attachments", ()) if receipts.granted(item["sha256"], realm)]
        if attachments:
            message["attachments"] = attachments
        if event["from"] != "account":
            if "answers" in event:
                message["answers"] = event["answers"]
            return
        mark = marks.get(event["id"])
        delivered = None if mark is None else mark.delivered_at
        read = None if mark is None else mark.read_at
        message["receipt"] = {
            "state": "sent" if mark is None else mark.state,
            "sentAt": event["at"],
            "deliveredAt": None if delivered is None else stamp(delivered),
            "readAt": None if read is None else stamp(read),
        }
        if "forwardedFrom" in event:
            message["forwardedFrom"] = event["forwardedFrom"]

    @staticmethod
    def _chat_message(event: dict[str, Any]) -> dict[str, Any]:
        message = {
            "id": event["id"],
            "from": "captain" if event["from"] == "account" else "bot",
            "text": event["text"],
            "at": event["at"],
            "refs": [],
        }
        if "clientId" in event:
            message["clientId"] = event["clientId"]
        return message

    def _quote_resolve(
        self,
        quote: Any,
        events: list[dict[str, Any]],
        index: dict[str, int],
        limit: int,
        *,
        stored: bool = False,
    ) -> tuple[str, dict[str, Any] | None] | None:
        if not isinstance(quote, dict):
            return None
        keys = set(quote)
        if keys == {"id", "text"}:
            target, text = quote["id"], quote["text"]
            if (
                not isinstance(target, str)
                or target not in index
                or not isinstance(text, str)
                or not 1 <= len(text) <= limit
                or not text.strip()
                or not quote_inside(text, events[index[target]]["text"])
            ):
                return None
            return "message", events[index[target]]
        if keys == {"cardId", "version"}:
            card, version = quote["cardId"], quote["version"]
            if not isinstance(card, str) or type(version) is not int or version < 1:
                return None
            entry = self._cards.get(card)
            if entry is not None:
                return ("card", None) if version <= entry["latest_rev"] else None
            if FLEET_CARD.fullmatch(card) is None:
                return None
            if stored:
                return "card", None
            held = None if self.receipts is None else self.receipts.card(card)
            return ("card", None) if held is not None and version <= held["rev"] else None
        return None

    def _quote_shown(
        self,
        quote: Any,
        events: list[dict[str, Any]],
        index: dict[str, int],
    ) -> dict[str, Any] | None:
        resolved = self._quote_resolve(quote, events, index, QUOTE_SHOWN, stored=True)
        if resolved is None:
            return None
        kind, target = resolved
        if kind == "card" or target is None:
            return {"cardId": quote["cardId"], "version": quote["version"]}
        return {
            "id": target["id"],
            "from": "captain" if target["from"] == "account" else "bot",
            "at": target["at"],
            "text": quote["text"],
        }

    def chat_thread(
        self,
        bot: str,
        before: str | None = None,
        after: str | None = None,
    ) -> dict[str, Any]:
        bot = self._chat_bot(bot, self._chat_set())
        if before is not None and after is not None:
            raise CardRefusedError("chat cursor is invalid")
        view = self._chat_view(bot, self._chat_mails(self._messages, bot), self.waiters_down().get(bot))
        events, index = view["events"], view["index"]
        end = len(events)
        start = max(0, end - CHAT_PAGE)
        if before is not None:
            if before not in index:
                raise CardRefusedError("chat cursor is invalid")
            end = index[before]
            start = max(0, end - CHAT_PAGE)
        elif after is not None:
            if after not in index or end - index[after] - 1 > CHAT_AFTER:
                raise ChatCursorRefusedError("chat cursor is stale")
            start = index[after] + 1
        entries = view["entries"]
        shown: list[dict[str, Any]] = []
        used = 0
        first = end
        while first > start:
            _, event, document = entries[first - 1]
            message = self._chat_message(event)
            message["quote"] = self._quote_shown(document.get("quote"), events, index)
            message["files"] = []
            self._chat_extras(bot, event, message, view["marks"])
            used += len(json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) + 1
            if shown and used > CHAT_PAGE_BYTES:
                if after is not None:
                    raise ChatCursorRefusedError("chat cursor is stale")
                break
            shown.append(message)
            first -= 1
        shown.reverse()
        return {
            "bot": self._bot_object(bot),
            "rev": view["rev"],
            "features": [
                *CHAT_FEATURES,
                *(RECEIPT_FEATURES if self.receipts is not None else ()),
            ],
            "messages": shown,
            "seenUpTo": view["seenUpTo"],
            "seenAt": view["seenAt"],
            "working": None,
            "firstUnread": view["firstUnread"],
            "older": first > 0,
        }

    def chat_sent(self, bot: str, message_id: str) -> dict[str, Any] | None:
        messages = self._messages
        for message in messages:
            if message.id == message_id:
                known = () if message.sender == self.account_name else self._captain_ids(bot, messages)
                parsed = self._chat_parse(message, bot, known)
                if parsed is None:
                    return None
                shown = self._chat_message(parsed[0])
                self._chat_extras(bot, parsed[0], shown, {})
                return shown
        return None

    def check_chat_send(
        self,
        bot: str,
        text: str,
        request_id: str,
        attachments: Sequence[Mapping[str, Any]] = (),
    ) -> tuple[str, str]:
        bot = self._chat_bot(bot, self._chat_set())
        if not isinstance(text, str) or not (text or attachments) or UNSTORABLE.search(text) is not None:
            raise ChatTextRefusedError("chat text is invalid")
        return bot, self._request(request_id)

    def check_chat_quote(self, bot: str, quote: Any) -> dict[str, Any] | None:
        view = self._chat_view(bot, self._chat_mails(self._messages, bot), None)
        if self._quote_resolve(quote, view["events"], view["index"], QUOTE_LIMIT) is None:
            raise ChatQuoteRefusedError("chat quote is invalid")
        return self._quote_shown(quote, view["events"], view["index"])

    def _read_targets(self, bot: str, up_to: Any) -> tuple[str, list[MailMessage]]:
        bot = self._chat_bot(bot, self._chat_set())
        view = self._chat_view(bot, self._chat_mails(self._messages, bot), None)
        target = view["index"].get(up_to) if isinstance(up_to, str) else None
        if target is None or view["events"][target]["from"] != "bot":
            raise ChatReadRefusedError("chat read target is invalid")
        return bot, [
            message
            for message, event, _ in view["entries"][: target + 1]
            if event["from"] == "bot" and not message.seen
        ]

    def check_chat_read(self, bot: str, up_to: Any) -> tuple[str, str]:
        bot, _ = self._read_targets(bot, up_to)
        return bot, up_to

    @staticmethod
    def _marked(messages: list[MailMessage], wanted: set[str]) -> list[MailMessage]:
        return [replace(message, seen=True) if message.id in wanted else message for message in messages]

    def mark_chat_read(self, bot: str, up_to: Any) -> None:
        _, rows = self._read_targets(bot, up_to)
        if not rows:
            return
        if not all(row.mail_ids for row in rows):
            raise RuntimeError("a row to mark has no mail id")
        self.mail.mark_seen([identifier for row in rows for identifier in row.mail_ids])
        ids = [row.id for row in rows]
        wanted = set(ids)
        with self._copy_lock:
            self._mark_serial += 1
            for identifier in ids:
                self._marks[identifier] = self._mark_serial
            self._base = self._marked(self._base, wanted)
            self._kept = self._marked(self._kept, wanted)
            self._messages = [*self._base, *self._kept]

    @staticmethod
    def _chat_body(
        bot: str,
        text: str,
        request_id: str,
        fresh: bool,
        quote: Any = None,
        extra: Mapping[str, Any] | None = None,
    ) -> str:
        document = {
            "qd": "chat/1",
            "bot": bot,
            "text": text,
            "clientId": request_id,
            "fresh": fresh,
        }
        if quote is not None:
            document["quote"] = quote
        if extra:
            document.update(extra)
        return json.dumps(document, separators=(",", ":"), ensure_ascii=False)

    def keep_sent(
        self,
        message_id: str,
        bot: str,
        text: str,
        request_id: str,
        fresh: bool,
        at: str,
        quote: Any = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        message = MailMessage(
            message_id,
            self.account_name,
            f"CHAT: {bot}",
            self._chat_body(bot, text, request_id, fresh, quote, extra),
            at,
        )
        with self._copy_lock:
            if any(known.id == message_id for known in self._messages):
                return
            self._kept = [*self._kept, message][-KEPT_SENT:]
            self._messages = [*self._base, *self._kept]

    def send_chat(
        self,
        bot: str,
        text: str,
        request_id: str,
        *,
        fresh: bool = False,
        quote: Any = None,
        extra: Mapping[str, Any] | None = None,
    ) -> tuple[str, bool]:
        bot, request_id = self.check_chat_send(bot, text, request_id, (extra or {}).get("attachments", ()))
        if not isinstance(fresh, bool):
            raise CardRefusedError("chat freshness is invalid")
        return self.mail.send_chat(
            bot,
            f"CHAT: {bot}",
            self._chat_body(bot, text, request_id, fresh, quote, extra),
            f"chat:{bot}:{request_id}",
        )
