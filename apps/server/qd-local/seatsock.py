import contextlib
import json
import os
import socket
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path

import peercred
from fleetdesk import seat_card_id
from localchat import TEXT_CHARS, checked_attachments, checked_quote
from localmedia import BlobStore, MediaRefused, Reader
from localstore import Card, Draft, LocalStore, Message, Seat
from localwire import (
    CLIENT_ID,
    LEDGER_ID,
    MESSAGE_ID,
    RAW_CARD_ID,
    SEAT_ID,
    Json,
    Refused,
    label,
    whole,
)

PROTOCOL = "seat-sock/1"
SOCKET_NAME = "seat.sock"
LINE_BYTES = 1024 * 1024
SECONDS = 10.0
KINDS = ("plain", "commander")
TIERS = ("A", "B", "C")
STATES = ("delivered", "read")
OPTIONS = 8
ANSWERS = 100
BAD = "bad_request"


class SeatSocketRefused(RuntimeError):
    pass


def _refuse(code: str = BAD) -> Refused:
    return Refused(400, code)


def _seat_id(request: Json) -> str:
    seat_id = request.get("seat_id")
    if not isinstance(seat_id, str) or SEAT_ID.fullmatch(seat_id) is None:
        raise _refuse()
    return seat_id


def _stamp(request: Json, name: str) -> int:
    value = whole(request.get(name))
    if value is None or value < 0:
        raise _refuse()
    return value


def inbox_item(message: Message) -> Json:
    item: Json = {
        "format": "seat-chat/1",
        "id": message.id,
        "kind": "captain_chat",
        "sender": "captain",
        "sent_at_unix": message.sent_at,
        "text": message.text,
    }
    if message.quote is not None:
        item["quote"] = message.quote
    if message.attachments:
        item["attachments"] = message.attachments
    if message.forwarded_from is not None:
        item["forwardedFrom"] = message.forwarded_from
    return item


class SeatDesk:
    def __init__(
        self,
        store: LocalStore,
        blobs: BlobStore,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._blobs = blobs
        self._clock = clock
        self._ops: dict[str, Callable[[Json, Reader], Json]] = {
            "register": self._register,
            "inbox": self._inbox,
            "receipt": self._receipt,
            "reply": self._reply,
            "card": self._card,
            "media": self._media,
        }

    def handle(self, line: bytes, read: Reader) -> Json:
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            return {"ok": False, "error": BAD}
        if not isinstance(request, dict):
            return {"ok": False, "error": BAD}
        op = self._ops.get(str(request.get("op", request.get("kind"))))
        if op is None:
            return {"ok": False, "error": "unknown_op"}
        try:
            return {"ok": True, **op(request, read)}
        except Refused as refusal:
            return {"ok": False, "error": refusal.code}

    def _known_seat(self, request: Json) -> str:
        seat_id = _seat_id(request)
        if self._store.seat(seat_id) is None:
            raise _refuse("unknown_seat")
        return seat_id

    def _register(self, request: Json, _read: Reader) -> Json:
        seat_id = _seat_id(request)
        name, cli_kind = (
            label(request.get("name"), 80),
            label(request.get("cli_kind"), 40),
        )
        ledger_id = request.get("fleet_ledger_id")
        if name is None or cli_kind is None or request.get("kind") not in KINDS:
            raise _refuse()
        if request.get("push_tier") not in TIERS:
            raise _refuse()
        if ledger_id is not None and (
            not isinstance(ledger_id, str) or LEDGER_ID.fullmatch(ledger_id) is None
        ):
            raise _refuse()
        self._store.upsert_seat(
            Seat(
                seat_id,
                name,
                request["kind"],
                cli_kind,
                request["push_tier"],
                ledger_id,
                0,
            )
        )
        return {"seat_id": seat_id, "protocol": PROTOCOL}

    def _inbox(self, request: Json, _read: Reader) -> Json:
        seat_id = self._known_seat(request)
        return {"messages": [inbox_item(item) for item in self._store.inbox(seat_id)]}

    def _receipt(self, request: Json, _read: Reader) -> Json:
        seat_id, at = _seat_id(request), _stamp(request, "at_unix")
        message_id, state = request.get("msg_id"), request.get("state")
        if (
            request.get("format") != "chat-receipt/1"
            or request.get("kind") != "receipt"
        ):
            raise _refuse()
        if not isinstance(message_id, str) or MESSAGE_ID.fullmatch(message_id) is None:
            raise _refuse()
        if state not in STATES or request.get("id") != f"receipt-{state}-{message_id}":
            raise _refuse()
        _stamp(request, "gen")
        if not self._store.mark(seat_id, message_id, str(state), at):
            raise _refuse("not_addressed")
        return {"msg_id": message_id, "state": state}

    def _reply(self, request: Json, _read: Reader) -> Json:
        seat_id, gen = self._known_seat(request), _stamp(request, "gen")
        client_id, body = request.get("client_id"), request.get("body")
        answers = request.get("answers")
        _stamp(request, "at_unix")
        if request.get("format") != "chat-reply/1" or request.get("kind") != "reply":
            raise _refuse()
        if not isinstance(client_id, str) or CLIENT_ID.fullmatch(client_id) is None:
            raise _refuse()
        if request.get("id") != "reply-" + client_id:
            raise _refuse()
        if not isinstance(body, str) or len(body) > TEXT_CHARS:
            raise _refuse()
        if not isinstance(answers, list) or len(answers) > ANSWERS:
            raise _refuse()
        if not all(isinstance(item, str) for item in answers):
            raise _refuse()
        held = self._store.find_message(seat_id, "bot", client_id)
        if held is not None:
            return {"id": held.id, "fresh": False}
        attachments = (
            checked_attachments(self._store, request["attachments"], "seat:" + seat_id)
            if "attachments" in request
            else []
        )
        if not body and not attachments:
            raise _refuse()
        draft = Draft(
            seat_id=seat_id,
            sender="bot",
            text=body,
            client_id=client_id,
            quote=checked_quote(self._store, seat_id, request["quote"])
            if "quote" in request
            else None,
            attachments=attachments,
            answers=answers,
            gen=gen,
        )
        message, fresh = self._store.add_message(draft)
        return {"id": message.id, "fresh": fresh}

    def _card(self, request: Json, _read: Reader) -> Json:
        seat_id, sent_at = self._known_seat(request), _stamp(request, "sent_at_unix")
        card_id, options = request.get("card_id"), request.get("options")
        title, body = label(request.get("title"), 200), request.get("body")
        if not isinstance(card_id, str) or RAW_CARD_ID.fullmatch(card_id) is None:
            raise _refuse()
        if title is None or not isinstance(body, str) or len(body) > TEXT_CHARS:
            raise _refuse()
        if not isinstance(options, list) or not 0 < len(options) <= OPTIONS:
            raise _refuse()
        kept = []
        for option in options:
            if not isinstance(option, dict) or set(option) != {"key", "label"}:
                raise _refuse()
            key, shown = label(option["key"], 40), label(option["label"], 200)
            if key is None or shown is None:
                raise _refuse()
            kept.append({"key": key, "label": shown})
        if len({option["key"] for option in kept}) != len(kept):
            raise _refuse()
        global_id = seat_card_id(seat_id, card_id)
        payload = {
            "seatId": seat_id,
            "title": title,
            "body": body,
            "options": kept,
            "sentAt": min(sent_at, int(self._clock())),
        }
        self._store.save_card(
            Card(
                global_id, "seat", None, None, card_id, None, 1, payload, "pending", 0
            ),
            fresh_only=True,
            events=(("refresh", f"card:{global_id}"),),
        )
        return {"card_id": global_id}

    def _media(self, request: Json, read: Reader) -> Json:
        seat_id, size = self._known_seat(request), whole(request.get("size"))
        if size is None or label(request.get("name"), 255) is None:
            raise _refuse()
        try:
            blob = self._blobs.ingest(read, size, "seat:" + seat_id, clean=True)
        except MediaRefused as refusal:
            raise _refuse(refusal.code) from None
        return {"sha256": blob.sha256, "mime": blob.mime, "size": blob.size_bytes}


def release_stale(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise SeatSocketRefused(f"{path} exists and is not this user's socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        try:
            probe.connect(str(path))
        except OSError:
            os.unlink(path)
            return
    raise SeatSocketRefused(f"{path} is in use by a running qd-local")


class SeatSocket:
    def __init__(
        self,
        home: Path,
        desk: SeatDesk,
        peer: peercred.PeerUid = peercred.peer_uid,
    ) -> None:
        self.path = home / SOCKET_NAME
        self._desk = desk
        self._peer = peer
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        release_stale(self.path)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        held = os.umask(0o177)
        try:
            listener.bind(str(self.path))
        finally:
            os.umask(held)
        os.chmod(self.path, 0o600)
        listener.listen(16)
        self._listener = listener
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def close(self) -> None:
        listener, thread = self._listener, self._thread
        if listener is None or thread is None:
            return
        self._stop.set()
        with (
            contextlib.suppress(OSError),
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake,
        ):
            wake.settimeout(0.2)
            wake.connect(str(self.path))
        thread.join(1.0)
        listener.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        self._listener = self._thread = None

    def _accept(self) -> None:
        listener = self._listener
        while listener is not None and not self._stop.is_set():
            try:
                connection, _ = listener.accept()
            except OSError:
                if self._stop.wait(0.05):
                    return
                continue
            if self._stop.is_set():
                connection.close()
                return
            worker = threading.Thread(
                target=self._serve, args=(connection,), daemon=True
            )
            worker.start()

    def _serve(self, connection: socket.socket) -> None:
        with connection, contextlib.suppress(OSError):
            if self._peer(connection) != os.geteuid():
                return
            connection.settimeout(SECONDS)
            with connection.makefile("rb") as reader:
                line = reader.readline(LINE_BYTES + 1)
                if line.endswith(b"\n") and len(line) <= LINE_BYTES:
                    reply = self._desk.handle(line, reader.read)
                else:
                    reply = {"ok": False, "error": BAD}
            packed = json.dumps(reply, ensure_ascii=False, separators=(",", ":"))
            connection.sendall(packed.encode("utf-8") + b"\n")
