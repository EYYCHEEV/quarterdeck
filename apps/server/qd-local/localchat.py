import hashlib
import json
import time
from collections.abc import Callable, Iterable, Mapping, Sequence

import media_rules
from localstore import Draft, KeyConflictError, LocalStore, Message, Seat, ThreadFacts, UnknownAnswerError
from localwire import (
    CARD_REF,
    CLIENT_ID,
    FEATURES,
    MESSAGE_ID,
    SEAT_ID,
    Json,
    RefusedError,
    iso,
    label,
    prose,
    whole,
)

PAGE = 50
PREVIEW_CHARS = 160
ALERT_SECONDS = 60
QUIET_SECONDS = 3600
TEXT_CHARS = 200_000
ATTACHMENTS = 10
NAME_CHARS = 255
ATTACHMENT_SHAPES = ({"sha256", "name"}, {"sha256", "mime", "size", "name"})
ENVELOPE_KEYS = {"seatId", "messageId", "from", "at", "textSha256"}
CAPTAIN_REALM = "captain"


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def envelope_of(source: Message) -> Json:
    return {
        "seatId": source.seat_id,
        "messageId": source.id,
        "from": source.sender,
        "at": iso(source.sent_at),
        "textSha256": text_sha256(source.text),
    }


def receipt_of(message: Message) -> Json:
    state = "sent"
    if message.read_at is not None:
        state = "read"
    elif message.delivered_at is not None:
        state = "delivered"
    delivered, read = message.delivered_at, message.read_at
    return {
        "state": state,
        "sentAt": iso(message.sent_at),
        "deliveredAt": None if delivered is None else iso(delivered),
        "readAt": None if read is None else iso(read),
    }


def message_view(message: Message) -> Json:
    view: Json = {
        "id": message.id,
        "from": message.sender,
        "text": message.text,
        "at": iso(message.sent_at),
        "refs": [],
        "quote": message.quote,
        "files": [],
        "clientId": message.client_id,
    }
    if message.attachments:
        view["attachments"] = message.attachments
    if message.forwarded_from is not None:
        view["forwardedFrom"] = message.forwarded_from
    if message.sender == "captain":
        view["receipt"] = receipt_of(message)
    else:
        view["answers"] = message.answers
    return view


def checked_quote(store: LocalStore, seat_id: str, raw: object) -> Json:
    refusal = RefusedError(422, "quote")
    if not isinstance(raw, dict):
        raise refusal
    if set(raw) == {"cardId", "version"}:
        card_id, version = raw["cardId"], whole(raw["version"])
        if not isinstance(card_id, str) or CARD_REF.fullmatch(card_id) is None:
            raise refusal
        if version is None or version < 1:
            raise refusal
        return {"cardId": card_id, "version": version}
    if set(raw) != {"id", "text"}:
        raise refusal
    quoted_id, text = raw["id"], raw["text"]
    if not isinstance(quoted_id, str) or not isinstance(text, str) or not text:
        raise refusal
    source = store.message(quoted_id)
    if source is None or source.seat_id != seat_id or text not in source.text:
        raise refusal
    return {
        "id": source.id,
        "from": source.sender,
        "at": iso(source.sent_at),
        "text": text,
    }


def checked_attachments(store: LocalStore, raw: object, realms: Sequence[str]) -> list[Json]:
    if not isinstance(raw, list) or len(raw) > ATTACHMENTS:
        raise RefusedError(400, "bad_request")
    kept: list[Json] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) not in ATTACHMENT_SHAPES:
            raise RefusedError(400, "bad_request")
        sha256, name = item["sha256"], label(item["name"], NAME_CHARS)
        if not isinstance(sha256, str) or media_rules.SHA256.fullmatch(sha256) is None:
            raise RefusedError(400, "bad_request")
        if name is None or "/" in name or "\\" in name:
            raise RefusedError(400, "bad_request")
        blob = store.blob(sha256)
        if blob is None or not any(store.has_grant(sha256, realm) for realm in realms):
            raise RefusedError(422, "attachment")
        held = (blob.mime, blob.size_bytes)
        claimed = (item["mime"], item["size"]) if "mime" in item else held
        if claimed != held or type(claimed[1]) is not int:
            raise RefusedError(422, "attachment")
        kept.append({"sha256": sha256, "mime": blob.mime, "size": blob.size_bytes, "name": name})
    return kept


def stored(store: LocalStore, draft: Draft) -> tuple[Message, bool]:
    try:
        return store.add_message(draft)
    except KeyConflictError:
        raise RefusedError(409, "key_conflict") from None
    except UnknownAnswerError:
        raise RefusedError(400, "bad_request") from None


def _alerts(seat: Seat, facts: ThreadFacts, now: float, waiter_down: str | None) -> Json:
    alerts: Json = {}
    undelivered, lagging = facts.undelivered_since, facts.delivered_unread_since
    unanswered = facts.unanswered_since
    if seat.push_tier == "A" and undelivered is not None and now - undelivered > ALERT_SECONDS:
        alerts["undelivered"] = {"since": iso(undelivered)}
    if lagging is not None and now - lagging > ALERT_SECONDS:
        alerts["deliveredUnread"] = {"since": iso(lagging)}
    if unanswered is not None and now - unanswered > QUIET_SECONDS:
        alerts["quiet"] = {"since": iso(unanswered)}
    if waiter_down is not None:
        alerts["waiterDown"] = {"since": waiter_down}
    return alerts


def _rev(facts: ThreadFacts, alerts: Json) -> int:
    marks = [
        None if facts.last is None else facts.last.id,
        facts.total,
        facts.delivered,
        facts.read,
        facts.first_unread,
        facts.seen_id,
        facts.seen_at,
        alerts,
    ]
    packed = json.dumps(marks, sort_keys=True, separators=(",", ":"))
    return int(hashlib.sha256(packed.encode("utf-8")).hexdigest()[:13], 16)


class ChatDesk:
    def __init__(
        self,
        store: LocalStore,
        waiters_down: Callable[[], Mapping[str, str]],
        ledger_ids: Callable[[], Iterable[str]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._waiters_down = waiters_down
        self._ledger_ids = ledger_ids
        self._clock = clock

    def _seat(self, seat_id: str) -> Seat:
        seat = self._store.seat(seat_id)
        if seat is None:
            raise RefusedError(404, "not_found")
        return seat

    def rows(self) -> list[Json]:
        now = self._clock()
        down = self._waiters_down()
        rows: list[tuple[int, Json]] = []
        for seat in self._store.seats():
            facts = self._store.thread_facts(seat.seat_id)
            alerts = _alerts(seat, facts, now, down.get(seat.seat_id))
            last = facts.last
            row: Json = {
                "bot": {"id": seat.seat_id, "name": seat.name},
                "preview": "" if last is None else last.text[:PREVIEW_CHARS],
                "at": "" if last is None else iso(last.sent_at),
                "last": "" if last is None else last.id,
                "unread": facts.first_unread is not None,
                "rev": _rev(facts, alerts),
                **alerts,
            }
            rows.append((seat.created_at if last is None else last.sent_at, row))
        rows.sort(key=lambda pair: pair[0], reverse=True)
        return [row for _, row in rows]

    def _cursor(self, seat_id: str, message_id: str | None) -> int | None:
        if message_id is None:
            return None
        if MESSAGE_ID.fullmatch(message_id) is None:
            raise RefusedError(400, "bad_request")
        named = self._store.message(message_id)
        if named is None or named.seat_id != seat_id:
            raise RefusedError(400, "bad_request")
        return named.rowid

    def thread(self, seat_id: str, before: str | None, after: str | None) -> Json:
        seat = self._seat(seat_id)
        if before is not None and after is not None:
            raise RefusedError(400, "bad_request")
        messages, older = self._store.page(
            seat_id,
            before=self._cursor(seat_id, before),
            after=self._cursor(seat_id, after),
            limit=PAGE,
        )
        facts = self._store.thread_facts(seat_id)
        alerts = _alerts(seat, facts, self._clock(), self._waiters_down().get(seat_id))
        seen_at = facts.seen_at
        return {
            "bot": {"id": seat.seat_id, "name": seat.name},
            "rev": _rev(facts, alerts),
            "features": list(FEATURES),
            "messages": [message_view(message) for message in messages],
            "seenUpTo": facts.seen_id,
            "seenAt": None if seen_at is None else iso(seen_at),
            "working": None,
            "firstUnread": facts.first_unread,
            "older": older,
        }

    def _client_id(self, body: Json) -> str:
        client_id = body["clientId"]
        if not isinstance(client_id, str) or CLIENT_ID.fullmatch(client_id) is None:
            raise RefusedError(400, "bad_request")
        return client_id

    def _source(self, raw: object, text: str) -> Message:
        refusal = RefusedError(422, "forward")
        if not isinstance(raw, dict) or set(raw) != ENVELOPE_KEYS:
            raise refusal
        message_id = raw["messageId"]
        source = self._store.message(message_id) if isinstance(message_id, str) else None
        if source is None or raw != envelope_of(source) or text != source.text:
            raise refusal
        return source

    def send(self, seat_id: str, body: Json) -> Json:
        self._seat(seat_id)
        client_id, text = self._client_id(body), prose(body["text"], TEXT_CHARS)
        if text is None:
            raise RefusedError(400, "bad_request")
        source = self._source(body["forwardedFrom"], text) if "forwardedFrom" in body else None
        origin = [] if source is None else ["seat:" + source.seat_id]
        realms = [CAPTAIN_REALM, *origin, *("fleet:" + ledger_id for ledger_id in self._ledger_ids())]
        attachments = checked_attachments(self._store, body["attachments"], realms) if "attachments" in body else []
        if not text and not attachments:
            raise RefusedError(400, "bad_request")
        draft = Draft(
            seat_id=seat_id,
            sender="captain",
            text=text,
            client_id=client_id,
            quote=checked_quote(self._store, seat_id, body["quote"]) if "quote" in body else None,
            attachments=attachments,
            forwarded_from=None if source is None else envelope_of(source),
        )
        return message_view(stored(self._store, draft)[0])

    def forward(self, seat_id: str, body: Json) -> Json:
        self._seat(seat_id)
        client_id = self._client_id(body)
        from_seat, message_id = body["fromSeatId"], body["messageId"]
        if not isinstance(from_seat, str) or SEAT_ID.fullmatch(from_seat) is None:
            raise RefusedError(400, "bad_request")
        if not isinstance(message_id, str) or MESSAGE_ID.fullmatch(message_id) is None:
            raise RefusedError(400, "bad_request")
        source = self._store.message(message_id)
        if source is None or source.seat_id != from_seat:
            raise RefusedError(404, "not_found")
        draft = Draft(
            seat_id=seat_id,
            sender="captain",
            text=source.text,
            client_id=client_id,
            attachments=source.attachments,
            forwarded_from=envelope_of(source),
        )
        return message_view(stored(self._store, draft)[0])
