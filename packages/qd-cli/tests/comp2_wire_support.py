import hashlib
import http.server
import json
import pathlib
import re
import shutil
import socket
import tempfile
import threading
import unittest
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any, BinaryIO

from qd_cli.contracts import canonical_json
from qd_cli.envelope import chat_envelope, notice_envelope
from qd_cli.journal import OFFER, TURN_OPEN, Journal
from qd_cli.seat_dir import PUBLISH_SUFFIX, SeatDir

EPOCH = 1_796_847_000
SEAT = "bot-a"
DOMAIN = "example.test"
LEDGER = "00000000-0000-4000-8000-00000000000a"
BOT_TOKEN = "seat-token-for-tests"
SOCK_TOKEN = "5ea7" * 16
MAIL_KEY = "mail-pass-for-tests"
METADATA = b"tEXtComment\x00taken on host-a"
PNG = b"\x89PNG\r\n\x1a\n" + METADATA + bytes(range(64))
MAIL_CAPABILITY = "urn:ietf:params:jmap:mail"
WORDS_PROPERTY = "header:X-QD-Words:asText"
CAPTAIN_ADDRESS = f"captain@{DOMAIN}"
RECEIVED = "2026-12-10T08:30:00Z"
RECEIVED_UNIX = 1_796_891_400
OLDEST_FIRST = [{"isAscending": True, "property": "receivedAt"}]
RECEIPT_KEYS = frozenset({"at_unix", "format", "gen", "id", "kind", "msg_id", "seat_id", "state"})
REPLY_KEYS = frozenset({"answers", "at_unix", "body", "client_id", "format", "gen", "id", "kind", "op", "seat_id"})
CARD_KEYS = frozenset({"body", "card_id", "op", "options", "seat_id", "sent_at_unix", "title"})
PLAN_KEYS = frozenset({"mime", "sha256", "size"})
CLIENT_ID_RULE = re.compile(r"[A-Za-z0-9_-]{1,80}")
LOCAL_CARD_ID = re.compile(r"[A-Za-z0-9._-]{1,80}")
BODY_CHARS = 200_000
PEER_PATIENCE_S = 5.0
ACCEPT_POLL_S = 0.02
DIRECT_PLAN = b'{"expiresIn":0,"headers":{},"mode":"direct","url":null}'
PLANNED = {("POST", "/bot/media/plan"): (200, DIRECT_PLAN)}

Json = dict[str, Any]
Recorded = tuple[str, str, dict[str, str], bytes]
Route = Callable[[str, str, Mapping[str, str], bytes], tuple[int, bytes]]
Handle = Callable[[socket.socket, threading.Event], None]
Answer = Callable[[Json, BinaryIO], Json]


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


ORIGIN: Json = {
    "at": "2026-12-10T03:29:00+00:00",
    "from": "bot",
    "messageId": f"qd.{'0' * 32}.bot-b@{DOMAIN}",
    "seatId": "bot-b",
    "textSha256": sha256_hex(b"Check the door file."),
}


def cleaned(data: bytes) -> bytes:
    return data.replace(METADATA, b"")


def sniffed(data: bytes) -> str:
    return "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "application/octet-stream"


def whole(value: object) -> bool:
    return type(value) is int and value >= 0


def captain_mail(request_id: str, text: str, received: str = RECEIVED, **extra: object) -> Json:
    words = {"qd": "chat/1", "bot": SEAT, "text": text, "clientId": request_id, "fresh": True, **extra}
    digest = sha256_hex(f"captain\0chat:{SEAT}:{request_id}".encode())[:32]
    return {
        "bodyValues": {"b": {"value": json.dumps(words, separators=(",", ":"), ensure_ascii=False)}},
        "from": [{"email": CAPTAIN_ADDRESS}],
        "messageId": [f"qd.{digest}.{CAPTAIN_ADDRESS}"],
        "receivedAt": received,
        "subject": f"CHAT: {SEAT}",
        "textBody": [{"partId": "b", "type": "text/plain"}],
        "to": [{"email": f"{SEAT}@{DOMAIN}"}],
    }


class WireCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd2-wire-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.seat = SeatDir(self.tmp / "seats" / SEAT, SEAT)
        self.journal = Journal(self.seat.journal_path)
        self.seat.init()

    def chat(self, msg_id: str, text: str = "Can you check the door file?") -> None:
        self.seat.publish_spool(chat_envelope(msg_id, "captain", text, EPOCH))

    def notice(self, msg_id: str) -> None:
        self.seat.publish_spool(
            notice_envelope(msg_id, "Decision needed", True, EPOCH, "main", "a42", "hold_opened", LEDGER)
        )

    def offered(self, *msg_ids: str) -> None:
        gen = self.seat.read_gen()
        self.journal.append(TURN_OPEN, gen, "t1")
        for msg_id in msg_ids:
            self.chat(msg_id)
            self.journal.append(OFFER, gen, "t1", "i1", msg_id)

    def journaled(self, verb: str) -> list[list[str]]:
        try:
            lines = self.seat.journal_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return [line.split()[2:] for line in lines if line.split()[:1] == [verb]]

    def kept(self, directory: pathlib.Path) -> list[Json]:
        try:
            names = sorted(name for name in directory.iterdir() if name.name.endswith(PUBLISH_SUFFIX))
        except FileNotFoundError:
            return []
        return [json.loads(name.read_text(encoding="utf-8")) for name in names]

    def queued_ids(self) -> list[str]:
        return sorted(item["id"] for item in self.kept(self.seat.queue))

    def refused_ids(self) -> list[str]:
        return sorted(item["id"] for item in self.kept(self.seat.refused))

    def outbox_ids(self) -> list[str]:
        return sorted(item["id"] for item in self.kept(self.seat.outbox))

    def file(self, name: str, data: bytes, mode: int = 0o600) -> pathlib.Path:
        path = self.tmp / name
        path.write_bytes(data)
        path.chmod(mode)
        return path


class LoopbackHttp:
    def __init__(self, route: Route | None = None) -> None:
        self.requests: list[Recorded] = []
        self.replies: dict[tuple[str, str], tuple[int, bytes]] = {}
        self.route = route
        self.guard = threading.Lock()

        def dispatch(handler: http.server.BaseHTTPRequestHandler) -> None:
            self.serve(handler)

        handler = type(
            "Handler",
            (http.server.BaseHTTPRequestHandler,),
            {
                "do_GET": dispatch,
                "do_HEAD": dispatch,
                "do_POST": dispatch,
                "do_PUT": dispatch,
                "log_message": lambda *_args: None,
                "protocol_version": "HTTP/1.1",
                "timeout": PEER_PATIENCE_S,
            },
        )
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = False
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def serve(self, handler: http.server.BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        headers = {name.lower(): value for name, value in handler.headers.items()}
        with self.guard:
            self.requests.append((handler.command, handler.path, headers, body))
            if self.route is not None:
                status, payload = self.route(handler.command, handler.path, headers, body)
            else:
                path = urllib.parse.urlsplit(handler.path).path
                route = (handler.command, path)
                status, payload = self.replies.get(route, PLANNED.get(route, (200, b"{}")))
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        if handler.command != "HEAD":
            handler.wfile.write(payload)
        handler.close_connection = True

    def targets(self, method: str = "POST") -> list[str]:
        return [target for verb, target, _, _ in self.requests if verb == method]

    def close(self) -> None:
        self.httpd.shutdown()
        self.thread.join()
        self.httpd.server_close()


class SocketPeer:
    def __init__(self, path: pathlib.Path, handle: Handle) -> None:
        self.path = path
        self.handle = handle
        self.stopped = threading.Event()
        self.connections = 0
        path.parent.mkdir(parents=True, exist_ok=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(8)
        self.listener.settimeout(ACCEPT_POLL_S)
        self.thread = threading.Thread(target=self.accept)
        self.thread.start()

    def accept(self) -> None:
        while not self.stopped.is_set():
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.connections += 1
            with connection:
                connection.settimeout(PEER_PATIENCE_S)
                try:
                    self.handle(connection, self.stopped)
                except (OSError, ValueError):
                    continue

    def close(self) -> None:
        self.stopped.set()
        self.thread.join()
        self.listener.close()
        self.path.unlink(missing_ok=True)


def read_request_line(connection: socket.socket) -> bytes:
    held = bytearray()
    while not held.endswith(b"\n"):
        chunk = connection.recv(1)
        if not chunk:
            break
        held += chunk
    return bytes(held)


class LineSocketServer(SocketPeer):
    def __init__(self, path: pathlib.Path, answer: Answer) -> None:
        self.answer = answer
        super().__init__(path, self.serve)

    def serve(self, connection: socket.socket, _stopped: threading.Event) -> None:
        with connection.makefile("rwb") as stream:
            request = json.loads(stream.readline().decode("utf-8"))
            stream.write((canonical_json(self.answer(request, stream)) + "\n").encode("utf-8"))
            stream.flush()


class FakeDesk:
    def __init__(self, seat_id: str = SEAT) -> None:
        self.seats = {seat_id}
        self.requests: list[Json] = []
        self.tokens: list[object] = []
        self.uploads: list[bytes] = []
        self.blobs: dict[str, bytes] = {}
        self.messages: list[Json] = []
        self.chats: dict[str, Json] = {}
        self.cards: dict[str, Json] = {}
        self.marks: list[tuple[str, str]] = []
        self.errors: dict[str, str] = {}
        self.client_errors: dict[str, str] = {}

    def captain_says(self, msg_id: str, text: str, forwarded: bool = False) -> None:
        message: Json = {
            "format": "seat-chat/1",
            "id": msg_id,
            "kind": "captain_chat",
            "sender": "captain",
            "sent_at_unix": EPOCH,
            "text": text,
        }
        if forwarded:
            message["forwardedFrom"] = dict(ORIGIN)
        self.messages.append(message)

    def of(self, op: str) -> list[Json]:
        return [request for request in self.requests if request.get("op") == op]

    def __call__(self, request: Json, stream: BinaryIO) -> Json:
        self.tokens.append(request.pop("token", None))
        self.requests.append(request)
        op = str(request.get("op", request.get("kind")))
        run = {
            "card": self.card,
            "inbox": self.inbox,
            "media": self.media,
            "receipt": self.receipt,
            "reply": self.reply,
        }.get(op)
        if run is None:
            return {"error": "unknown_op", "ok": False}
        if request.get("seat_id") not in self.seats:
            return {"error": "unknown_seat", "ok": False}
        if self.tokens[-1] != SOCK_TOKEN:
            return {"error": "forbidden", "ok": False}
        if op in self.errors:
            return {"error": self.errors[op], "ok": False}
        if request.get("client_id") in self.client_errors:
            return {"error": self.client_errors[request["client_id"]], "ok": False}
        answer = run(request, stream)
        return answer if "error" in answer else {"ok": True, **answer}

    def inbox(self, _request: Json, _stream: BinaryIO) -> Json:
        return {"messages": list(self.messages)}

    def receipt(self, request: Json, _stream: BinaryIO) -> Json:
        msg_id, state = request.get("msg_id"), request.get("state")
        shaped = (
            set(request) == RECEIPT_KEYS | {"op"}
            and request["format"] == "chat-receipt/1"
            and request["kind"] == "receipt"
            and state in ("delivered", "read")
            and request["id"] == f"receipt-{state}-{msg_id}"
            and whole(request["gen"])
            and whole(request["at_unix"])
        )
        if not shaped:
            return {"error": "bad_request", "ok": False}
        if msg_id not in {message["id"] for message in self.messages}:
            return {"error": "not_addressed", "ok": False}
        self.marks.append((str(msg_id), str(state)))
        return {"msg_id": msg_id, "state": state}

    def reply(self, request: Json, _stream: BinaryIO) -> Json:
        client_id, body, answers = request.get("client_id"), request.get("body"), request.get("answers")
        shaped = (
            REPLY_KEYS <= set(request) <= REPLY_KEYS | {"attachments", "quote"}
            and request["format"] == "chat-reply/1"
            and request["kind"] == "reply"
            and isinstance(client_id, str)
            and CLIENT_ID_RULE.fullmatch(client_id) is not None
            and request["id"] == f"reply-{client_id}"
            and isinstance(body, str)
            and len(body) <= BODY_CHARS
            and isinstance(answers, list)
            and all(isinstance(answer, str) for answer in answers)
            and whole(request["gen"])
            and whole(request["at_unix"])
        )
        if not shaped:
            return {"error": "bad_request", "ok": False}
        if client_id in self.chats:
            return {"fresh": False, "id": f"bot-{client_id}"}
        attachments = request.get("attachments", [])
        named = isinstance(attachments, list) and all(
            isinstance(entry, dict) and set(entry) == {"name", "sha256"} and entry["sha256"] in self.blobs
            for entry in attachments
        )
        if not named:
            return {"error": "attachment", "ok": False}
        quote = request.get("quote")
        if "quote" in request:
            quoted = isinstance(quote, dict) and set(quote) == {"id", "text"}
            source = next((message for message in self.messages if quoted and message["id"] == quote["id"]), None)
            if source is None or not isinstance(quote["text"], str) or quote["text"] not in source["text"]:
                return {"error": "quote", "ok": False}
        if not body and not attachments:
            return {"error": "bad_request", "ok": False}
        self.chats[client_id] = request
        return {"fresh": True, "id": f"bot-{client_id}"}

    def card(self, request: Json, _stream: BinaryIO) -> Json:
        card_id, title, body, options = (request.get(key) for key in ("card_id", "title", "body", "options"))
        shaped = (
            set(request) == CARD_KEYS
            and isinstance(card_id, str)
            and LOCAL_CARD_ID.fullmatch(card_id) is not None
            and isinstance(title, str)
            and 0 < len(title) <= 200
            and "\n" not in title
            and isinstance(body, str)
            and len(body) <= BODY_CHARS
            and whole(request["sent_at_unix"])
            and isinstance(options, list)
            and 0 < len(options) <= 8
            and all(
                isinstance(option, dict)
                and set(option) == {"key", "label"}
                and isinstance(option["key"], str)
                and 0 < len(option["key"]) <= 40
                and isinstance(option["label"], str)
                and 0 < len(option["label"]) <= 200
                for option in options
            )
        )
        if not shaped or len({option["key"] for option in options}) != len(options):
            return {"error": "bad_request", "ok": False}
        self.cards.setdefault(card_id, request)
        return {"card_id": f"seat:{request['seat_id']}:{card_id}"}

    def media(self, request: Json, stream: BinaryIO) -> Json:
        size, name = request.get("size"), request.get("name")
        if (
            set(request) != {"name", "op", "seat_id", "size"}
            or not whole(size)
            or not isinstance(name, str)
            or not name
        ):
            return {"error": "bad_request", "ok": False}
        data = stream.read(size)
        self.uploads.append(data)
        if len(data) != size or not data:
            return {"error": "bad_request", "ok": False}
        stored = cleaned(data)
        self.blobs[sha256_hex(stored)] = stored
        return {"mime": sniffed(stored), "sha256": sha256_hex(stored), "size": len(stored)}


class FakeJmap:
    def __init__(self, bot: str = SEAT, mailboxes: tuple[str, ...] = ("captain",)) -> None:
        self.address = f"{bot}@{DOMAIN}"
        self.mailboxes = set(mailboxes)
        self.emails: dict[str, Json] = {}
        self.delivered: list[Json] = []
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.calls: list[tuple[str, Json]] = []
        self.session: Json = {"apiUrl": "/jmap/", "primaryAccounts": {MAIL_CAPABILITY: "acct-1"}}
        self.status = 200
        self.method_errors: dict[str, str] = {}
        self.draft_refusal: str | None = None
        self.submission_refusal: str | None = None
        self.undo_status: object = None
        self.frozen = False
        self.take_back_faults: list[str] = []
        self.lost: set[str] = set()
        self.swapped: dict[str, object] = {}
        self.raw: bytes | None = None
        self.made = 0

    def add(self, email_id: str, role: str, mail_id: str, words: str = "") -> None:
        self.emails[email_id] = {
            "keywords": {},
            "mailboxIds": {f"box-{role}": True},
            "messageId": mail_id,
            "words": words,
        }

    def deliver(self, email_id: str, mail: Json) -> str:
        ids = mail.get("messageId")
        mail_id = str(ids[0]) if isinstance(ids, list) and ids else ""
        self.emails[email_id] = {
            "keywords": {},
            "mail": mail,
            "mailboxIds": {"box-inbox": True},
            "messageId": mail_id,
            "words": "",
        }
        return mail_id

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: object) -> tuple[int, bytes]:
        self.requests.append((method, url, {name.lower(): value for name, value in headers.items()}))
        if self.status != 200:
            return self.status, b""
        if method == "GET":
            return 200, json.dumps(self.session).encode("utf-8")
        if self.raw is not None:
            return 200, self.raw
        assert isinstance(body, bytes)
        calls = json.loads(body)["methodCalls"]
        fault = self.take_back_faults.pop(0) if self.take_back_faults and self.takes_back(calls) else ""
        if fault == "HTTP 503":
            return 503, b""
        if fault == "dropped":
            raise ConnectionResetError("the link dropped before the copy was taken back")
        if fault == "notUpdated":
            [[name, args, tag]] = calls
            refused = {email_id: {"type": "serverFail"} for email_id in args["update"]}
            return 200, json.dumps({"methodResponses": [[name, {"notUpdated": refused}, tag]]}).encode("utf-8")
        answers = [self.respond(name, args, tag) for name, args, tag in calls]
        if self.lost.intersection(name for name, _, _ in calls):
            self.lost.clear()
            raise ConnectionResetError("the answer was lost on the way back")
        return 200, json.dumps({"methodResponses": answers}).encode("utf-8")

    @staticmethod
    def takes_back(calls: list[list[Any]]) -> bool:
        return any(
            name == "Email/set" and any("keywords/$draft" in patch for patch in args.get("update", {}).values())
            for name, args, _ in calls
        )

    def respond(self, name: str, args: Json, tag: str) -> list[object]:
        self.calls.append((name, args))
        if name in self.method_errors:
            return ["error", {"type": self.method_errors[name]}, tag]
        if name in self.swapped:
            return [name, self.swapped[name], tag]
        return [name, self.run(name, args), tag]

    def held_in(self, role: str) -> list[str]:
        return [email_id for email_id, email in self.emails.items() if f"box-{role}" in email["mailboxIds"]]

    def run(self, name: str, args: Json) -> Json:
        if name == "Identity/get":
            return {"list": [{"email": self.address, "id": "ident-1"}]}
        if name == "Mailbox/get":
            return {"list": [{"id": f"box-{role}", "role": role} for role in ("inbox", "drafts", "sent")]}
        if name == "Email/query":
            return {"ids": self.found(args)}
        if name == "Email/get":
            wanted = [email_id for email_id in args["ids"] if email_id in self.emails]
            return {"list": [self.shown(email_id, args) for email_id in wanted]}
        if name == "EmailSubmission/set":
            return self.submit(args)
        if "create" in args:
            return self.draft(args["create"]["m"])
        return self.update(args["update"])

    def found(self, args: Json) -> list[str]:
        chosen = args["filter"]
        if "conditions" in chosen:
            box, header = chosen["conditions"][0]["inMailbox"], chosen["conditions"][1]["header"]
            assert header[0] == "Message-ID"
            return [
                email_id
                for email_id, email in self.emails.items()
                if box in email["mailboxIds"] and email["messageId"] == header[1]
            ]
        assert args["sort"] == OLDEST_FIRST
        held = [email_id for email_id, email in self.emails.items() if chosen["inMailbox"] in email["mailboxIds"]]
        held.sort(key=lambda email_id: str(self.emails[email_id].get("mail", {}).get("receivedAt")))
        return held[args["position"] : args["position"] + args["limit"]]

    def shown(self, email_id: str, args: Json) -> Json:
        email = self.emails[email_id]
        if args["properties"] == [WORDS_PROPERTY]:
            return {"id": email_id, WORDS_PROPERTY: email["words"]}
        assert args["fetchTextBodyValues"] is True
        mail = email.get("mail", {})
        return {"id": email_id, **{name: mail.get(name) for name in args["properties"] if name != "id"}}

    def draft(self, mail: Json) -> Json:
        if self.draft_refusal is not None:
            return {"notCreated": {"m": {"type": self.draft_refusal}}}
        self.made += 1
        self.emails[f"made-{self.made}"] = {
            "keywords": dict(mail["keywords"]),
            "mail": mail,
            "mailboxIds": dict(mail["mailboxIds"]),
            "messageId": mail["messageId"][0],
            "words": mail[WORDS_PROPERTY],
        }
        return {"created": {"m": {"id": f"made-{self.made}"}}}

    def submit(self, args: Json) -> Json:
        email = self.emails.get(f"made-{self.made}")
        if self.draft_refusal is not None or email is None:
            return {"notCreated": {"s": {"type": "notFound"}}}
        if self.submission_refusal is not None:
            return {"notCreated": {"s": {"type": self.submission_refusal}}}
        if args["create"]["s"] != {"emailId": "#m", "identityId": "ident-1"}:
            return {"notCreated": {"s": {"type": "invalidProperties"}}}
        mail = email["mail"]
        account, _, domain = mail["to"][0]["email"].partition("@")
        reached = account in self.mailboxes and domain == DOMAIN and mail["from"] == [{"email": self.address}]
        self.patch(email, args["onSuccessUpdateEmail"]["#s"])
        undo = self.undo_status if self.undo_status is not None else ("pending" if reached else "final")
        if undo == "pending":
            self.delivered.append(mail)
        return {"created": {"s": {"id": f"sub-{self.made}", "undoStatus": undo}}}

    def update(self, updates: Json) -> Json:
        if self.frozen:
            return {"notUpdated": {email_id: {"type": "notFound"} for email_id in updates}}
        for email_id, patch in updates.items():
            self.patch(self.emails[email_id], patch)
        return {"updated": dict.fromkeys(updates)}

    @staticmethod
    def patch(email: Json, patch: Json) -> None:
        for path, value in patch.items():
            field, _, key = path.partition("/")
            if value is None:
                email[field].pop(key, None)
            else:
                email[field][key] = value

    def subjects(self) -> list[str]:
        return [mail["subject"] for mail in self.delivered]

    def words(self, number: int = -1) -> Json:
        return dict(json.loads(self.delivered[number]["bodyValues"]["b"]["value"]))


class FakeHosted:
    def __init__(self) -> None:
        self.jmap = FakeJmap()
        self.statuses: dict[str, int] = {}
        self.receipts: list[Json] = []
        self.uploads: list[bytes] = []
        self.plans: list[Json] = []
        self.http = LoopbackHttp(self.route)
        self.session_url = f"{self.http.url}/jmap/session"

    def route(self, method: str, target: str, headers: Mapping[str, str], body: bytes) -> tuple[int, bytes]:
        parts = urllib.parse.urlsplit(target)
        if parts.path.startswith("/jmap"):
            if headers.get("authorization") != f"Bearer {MAIL_KEY}":
                return 401, b""
            return self.jmap(method, target, headers, body)
        if headers.get("authorization") != f"Bearer {BOT_TOKEN}":
            return 401, b"{}"
        if parts.path in self.statuses:
            return self.statuses[parts.path], b"{}"
        if (method, parts.path) == ("POST", "/bot/chat/receipt"):
            return self.receipt(parts.query, headers, body)
        if (method, parts.path) == ("POST", "/bot/media/plan"):
            return self.plan(parts.query, headers, body)
        if (method, parts.path) == ("POST", "/bot/media"):
            return self.media(parts.query, headers, body)
        return 404, b"{}"

    def receipt(self, query: str, headers: Mapping[str, str], body: bytes) -> tuple[int, bytes]:
        if query or headers.get("content-type") != "application/json":
            return 400, b"{}"
        document = json.loads(body)
        if not isinstance(document, dict) or set(document) != RECEIPT_KEYS:
            return 400, b"{}"
        self.receipts.append(document)
        return 200, json.dumps({"ok": True, "state": document["state"]}).encode("utf-8")

    def plan(self, query: str, headers: Mapping[str, str], body: bytes) -> tuple[int, bytes]:
        if query or headers.get("content-type") != "application/json":
            return 400, b"{}"
        document = json.loads(body)
        if not isinstance(document, dict) or set(document) != PLAN_KEYS:
            return 400, b"{}"
        self.plans.append(document)
        return 200, DIRECT_PLAN

    def media(self, query: str, headers: Mapping[str, str], body: bytes) -> tuple[int, bytes]:
        if query or "transfer-encoding" in headers or headers.get("content-length") != str(len(body)) or not body:
            return 400, b"{}"
        self.uploads.append(body)
        stored = cleaned(body)
        answer = {"mime": sniffed(stored), "realm": f"seat:{SEAT}", "sha256": sha256_hex(stored), "size": len(stored)}
        return 200, json.dumps(answer).encode("utf-8")

    def close(self) -> None:
        self.http.close()
