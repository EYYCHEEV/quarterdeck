import contextlib
import dataclasses
import io
import json
import re
import sys
import unittest
from collections.abc import Iterable, Mapping
from pathlib import Path

import lane_paths

HERE = Path(__file__).resolve().parent
PKG = lane_paths.PKG
sys.path.insert(0, str(PKG))

from typing import Any, Unpack

import application
import approval_app
import bundle
import cards
import live
import webapp
from test_chat_server import ACCOUNT, Checker, Env, Mail, RequestOptions, answer, module, request, stamp

REPLY = re.compile(r"QD_CHAT_REPLY route=(list|thread|send|read) status=(\d{3}) error=(\S+) cause=(\S+) ms=(\d+)")
CARRIES = "mail_ids" in {field.name for field in dataclasses.fields(cards.MailMessage)}
READ_PATH = "/captain/api/chat/read"


def chat_body(
    bot: str, text: str, *, quote: object = None, client_id: str | None = None, fresh: bool | None = None
) -> str:
    document: dict[str, object] = {"qd": "chat/1", "bot": bot, "text": text}
    if client_id is not None:
        document["clientId"] = client_id
        if fresh is not None:
            document["fresh"] = fresh
    if quote is not None:
        document["quote"] = quote
    return json.dumps(document, separators=(",", ":"), ensure_ascii=False)


def note_body(bot: str, up_to: object) -> str:
    return json.dumps({"qd": "chat-seen/1", "bot": bot, "upTo": up_to}, separators=(",", ":"))


class CardChecker(Checker):
    def check(self, *mail: str, **_unused: object) -> tuple[Any, tuple[str, ...]]:
        _subject, body = mail
        return json.loads(body), ()


class R3Mail(Mail):
    def __init__(self) -> None:
        super().__init__()
        self.marked: list[list[str]] = []
        self.mark_error: Exception | None = None

    def put(self, sender: str, subject: str, body: str, minute: float, identifier: str, seen: bool = True) -> str:
        message = cards.MailMessage(identifier, sender, subject, body, stamp(minute), seen)
        self.inbox.append(dataclasses.replace(message, mail_ids=(identifier,)) if CARRIES else message)
        return identifier

    def bot_says(
        self,
        bot: str,
        text: str,
        minute: float,
        identifier: str | None = None,
        client_id: str | None = None,
        *,
        seen: bool = True,
        quote: object = None,
        sender: str | None = None,
    ) -> str:
        identifier = identifier or f"bot-{bot}-{minute}@qd.invalid"
        body = chat_body(bot, text, quote=quote, client_id=client_id)
        return self.put(sender or bot, f"CHAT: {bot}", body, minute, identifier, seen)

    def captain_says(
        self,
        bot: str,
        text: str,
        minute: float,
        identifier: str | None = None,
        client_id: str | None = None,
        *,
        quote: object = None,
    ) -> str:
        identifier = identifier or f"captain-{bot}-{minute}@qd.invalid"
        body = chat_body(bot, text, quote=quote, client_id=client_id, fresh=False)
        return self.put(ACCOUNT, f"CHAT: {bot}", body, minute, identifier, True)

    def note(
        self,
        bot: str,
        up_to: object,
        minute: float,
        identifier: str | None = None,
        *,
        sender: str | None = None,
        seen: bool = False,
        body: str | None = None,
    ) -> str:
        identifier = identifier or f"note-{bot}-{minute}@qd.invalid"
        return self.put(
            sender or bot, f"CHAT: {bot}", body if body is not None else note_body(bot, up_to), minute, identifier, seen
        )

    def card(self, card_id: str, minute: float, *, title: str = "A card", revisions: int = 1) -> None:
        document = {"id": card_id, "project": "project-one", "lane": "lane-one", "title": title}
        self.put("bot-b", f"CARD: {title}", json.dumps(document), minute, f"card-{card_id}-1@qd.invalid")
        for revision in range(2, revisions + 1):
            update = {"card": card_id, "rev": revision, "title": title}
            self.put(
                "bot-b",
                f"UPDATE: {card_id}",
                json.dumps(update),
                minute + revision,
                f"card-{card_id}-{revision}@qd.invalid",
            )

    def mark_seen(self, ids: Iterable[str]) -> None:
        if self.mark_error is not None:
            raise self.mark_error
        self.marked.append(list(ids))
        wanted = set(ids)
        self.inbox = [
            dataclasses.replace(message, seen=True) if message.id in wanted else message for message in self.inbox
        ]

    def set_seen(self, identifier: str, seen: bool) -> None:
        self.inbox = [
            dataclasses.replace(message, seen=seen) if message.id == identifier else message for message in self.inbox
        ]


class R3Env(Env):
    mail: R3Mail

    def __init__(
        self,
        case: unittest.TestCase,
        bots: Iterable[str] | None = ("bot-b", "bot-c"),
        notes: tuple[tuple[str, str | None], ...] = (),
        names: Mapping[str, str] | None = None,
        checker: cards.CardChecker | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(case, bots=bots, notes=notes)
        self.mail = R3Mail()
        self.checker: cards.CardChecker = checker if checker is not None else Checker()
        self.notes = notes
        self.options: dict[str, Any] = {} if options is None else dict(options)
        self.rewire(names)

    def gateway(self) -> cards.MailGateway:
        return self.mail

    def rewire(self, names: Mapping[str, str] | None = None) -> None:
        source = module("bot_list").BotList(str(self.bots_path), clock=lambda: self.now)
        options: dict[str, Any] = {} if names is None else {"bot_names": names}
        options.update(self.options)
        self.service = cards.CardService(
            self.gateway(), self.checker, chat_bots=self.notes, bot_source=source, **options
        )
        self.updates = live.LiveUpdates(self.service)
        self.cards_app = application.CardApplication(self.gate, self.service, self.updates, clock=lambda: self.now)
        self.chat = module("chat_api").ChatApi(self.gate, self.service, clock=lambda: self.now)
        self.web = webapp.QdWeb(self.cards_app, bundle.Bundle.load(str(self.root / "site")), chat=self.chat)

    def rows(self) -> Any:
        status, rows = answer(self.get("/captain/api/chats"))
        assert status == 200, rows
        return rows

    def thread(self, bot: str = "bot-b", query: str | None = None) -> Any:
        status, body = answer(self.get("/captain/api/chat?" + (query if query is not None else f"bot={bot}")))
        assert status == 200, (status, body)
        return body

    def thread_status(self, query: str) -> tuple[int, Any]:
        return answer(self.get("/captain/api/chat?" + query))

    def read(
        self,
        bot: object = "bot-b",
        up_to: object = None,
        *,
        payload: Mapping[str, object] | None = None,
        **options: Unpack[RequestOptions],
    ) -> approval_app.Response:
        document: dict[str, object] = {"bot": bot, "upTo": up_to, "csrf": "csrf-now"}
        document.update({} if payload is None else payload)
        return self.web.handle(request("POST", READ_PATH, document, **options))

    def read_status(
        self,
        bot: object = "bot-b",
        up_to: object = None,
        *,
        payload: Mapping[str, object] | None = None,
        **options: Unpack[RequestOptions],
    ) -> tuple[int, Any]:
        return answer(self.read(bot, up_to, payload=payload, **options))

    def send_with(
        self, bot: object, text: object, *, token: str | None = None, **fields: object
    ) -> approval_app.Response:
        self.counter += 1
        payload = {
            "bot": bot,
            "text": text,
            "clientId": fields.pop("client_id", f"client-{self.counter}"),
            "csrf": "csrf-now",
        }
        payload.update(fields)
        return self.post(payload, token=token if token is not None else f"session-{self.counter}")


def captured() -> tuple[io.StringIO, contextlib.redirect_stderr[io.StringIO]]:
    buffer = io.StringIO()
    return buffer, contextlib.redirect_stderr(buffer)


def lines_of(buffer: io.StringIO) -> list[str]:
    return [line for line in buffer.getvalue().splitlines() if line.startswith("QD_CHAT_REPLY")]
