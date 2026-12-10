import hashlib
import importlib
import importlib.util
import json
import os
import pathlib
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
SERVER = REPO_ROOT / "apps" / "server"
SEAT = "bot-a"
CAPTAIN = "captain"
DOMAIN = "example.test"
CHAT_SUBJECT = f"CHAT: {SEAT}"

Json = dict[str, Any]


def state_of(delivered_at: object, read_at: object) -> str:
    if read_at is not None:
        return "read"
    return "sent" if delivered_at is None else "delivered"


def no_body(_count: int) -> bytes:
    return b""


def private(path: pathlib.Path, secret: str) -> str:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as stream:
        stream.write(secret + "\n")
    return str(path)


class LocalHome:
    def __init__(self, root: pathlib.Path) -> None:
        sys.path.insert(0, str(SERVER / "qd-local"))
        self.seatsock = importlib.import_module("seatsock")
        self.home = root / "home"
        self.home.mkdir(mode=0o700)
        self.store = importlib.import_module("localstore").LocalStore(self.home)
        blobs = importlib.import_module("localmedia").BlobStore(self.home, self.store)
        self.desk = self.seatsock.SeatDesk(self.store, blobs)
        self.chat = importlib.import_module("localchat").ChatDesk(self.store, dict, tuple)
        enrolment = {
            "cli_kind": "stronk-omp",
            "kind": "commander",
            "name": "Bot A",
            "op": "register",
            "push_tier": "A",
            "seat_id": SEAT,
        }
        enrolled = self.desk.handle(json.dumps(enrolment).encode("utf-8"), no_body)
        if enrolled.get("ok") is not True:
            raise RuntimeError("the local home store did not register the seat")
        self.socket = self.listen()
        self.environment = {
            "QD_BOT_TOKEN_FILE": private(root / "seat-token", enrolled["token"]),
            "QD_HOME_SOCK": str(self.socket.path),
        }

    def listen(self) -> Any:
        listener = self.seatsock.SeatSocket(self.home, self.desk)
        listener.start()
        return listener

    def away(self) -> None:
        self.socket.close()

    def back(self) -> None:
        self.socket = self.listen()

    def say(self, text: str, client_id: str) -> str:
        return str(self.chat.send(SEAT, {"clientId": client_id, "text": text})["id"])

    def thread(self) -> list[Json]:
        messages = []
        for message in self.chat.thread(SEAT, None, None)["messages"]:
            shown = {"from": message["from"], "id": message["id"], "text": message["text"]}
            if message["from"] == CAPTAIN:
                shown["state"] = message["receipt"]["state"]
            else:
                shown["answers"] = message["answers"]
            messages.append(shown)
        return messages

    def close(self) -> None:
        self.socket.close()
        self.store.close()


class QuietUpdates:
    version = 0

    def bump(self) -> int:
        self.version += 1
        return self.version

    def republish(self) -> bool:
        return False


class HostedHome:
    def __init__(self, root: pathlib.Path) -> None:
        sys.path.insert(0, str(SERVER / "qd-web" / "tests"))
        importlib.import_module("v2_support")
        spec = importlib.util.spec_from_file_location("fake_stalwart", REPO_ROOT / "mail" / "fake_stalwart.py")
        if spec is None or spec.loader is None:
            raise RuntimeError("mail/fake_stalwart.py cannot be loaded")
        fake = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fake)
        self.mail = fake.FakeStalwart((SEAT, CAPTAIN))
        self.guard = threading.Lock()
        self.gone = False
        self.hosted = importlib.import_module("v2_http").Hosted(
            root / "state", None, QuietUpdates(), addressed=self.addressed, command_signer=None
        )
        _, token = self.hosted.store.mint_credential("commander", label=SEAT, seat_id=SEAT, push_tier="A")

        def dispatch(handler: BaseHTTPRequestHandler) -> None:
            self.serve(handler)

        handler = type(
            "Handler",
            (BaseHTTPRequestHandler,),
            {"do_GET": dispatch, "do_HEAD": dispatch, "do_POST": dispatch, "log_message": lambda *_args: None},
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.served = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01})
        self.served.start()
        origin = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.environment = {
            "QD_BOT_TOKEN_FILE": private(root / "seat-token", token),
            "QD_CAPTAIN": CAPTAIN,
            "QD_HOME_URL": origin,
            "QD_JMAP_KEY_FILE": private(root / "mail-key", self.mail.key_of(SEAT)),
            "QD_JMAP_SESSION_URL": f"{origin}/jmap/session",
        }

    def addressed(self, seat_id: str, msg_id: str) -> bool:
        with self.guard:
            return any(mail.get("messageId") == [msg_id] for mail in self.mail.mail.get(seat_id, {}).values())

    def jmap(self, method: str, path: str, authorization: str, body: bytes | None) -> tuple[int, bytes]:
        with self.guard:
            status, answer = self.mail(method, path, {"Authorization": authorization}, body)
        return int(status), bytes(answer)

    def serve(self, handler: BaseHTTPRequestHandler) -> None:
        if self.gone:
            handler.send_error(503)
            return
        if not handler.path.startswith("/jmap"):
            if not self.hosted.intercept(handler):
                handler.send_error(404)
            return
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else None
        status, answer = self.jmap(handler.command, handler.path, handler.headers.get("Authorization", ""), body)
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(answer)))
        handler.end_headers()
        handler.wfile.write(answer)

    def away(self) -> None:
        self.gone = True

    def back(self) -> None:
        self.gone = False

    def say(self, text: str, client_id: str) -> str:
        mail_id = f"qd.{hashlib.sha256(client_id.encode('utf-8')).hexdigest()[:32]}.{CAPTAIN}@{DOMAIN}"
        words = {"bot": SEAT, "clientId": client_id, "qd": "chat/1", "text": text}
        draft = {
            "bodyValues": {"b": {"value": json.dumps(words)}},
            "from": [{"email": f"{CAPTAIN}@{DOMAIN}"}],
            "mailboxIds": {f"sent-{CAPTAIN}": True},
            "messageId": [mail_id],
            "subject": CHAT_SUBJECT,
            "textBody": [{"partId": "b", "type": "text/plain"}],
            "to": [{"email": f"{SEAT}@{DOMAIN}"}],
        }
        calls = [
            ["Email/set", {"accountId": CAPTAIN, "create": {"m": draft}}, "c0"],
            ["EmailSubmission/set", {"accountId": CAPTAIN, "create": {"s": {"emailId": "#m"}}}, "c1"],
        ]
        sent = json.dumps({"methodCalls": calls}).encode("utf-8")
        status, _ = self.jmap("POST", "/jmap/", f"Bearer {self.mail.key_of(CAPTAIN)}", sent)
        if status != 200:
            raise RuntimeError("the mail server did not take the Captain's message")
        return mail_id

    def chats_in(self, account: str) -> list[Json]:
        with self.guard:
            held = sorted(self.mail.mail[account].values(), key=lambda mail: int(mail["n"]))
        inbox = f"inbox-{account}"
        return [mail for mail in held if mail.get("subject") == CHAT_SUBJECT and mail["mailboxIds"].get(inbox)]

    def thread(self) -> list[Json]:
        marks = self.hosted.store.chat_marks(SEAT)
        messages = []
        for mail in self.chats_in(SEAT):
            mail_id = mail["messageId"][0]
            mark = marks.get(mail_id)
            state = "sent" if mark is None else state_of(mark.delivered_at, mark.read_at)
            words = json.loads(mail["bodyValues"]["b"]["value"])
            messages.append({"from": CAPTAIN, "id": mail_id, "state": state, "text": words["text"]})
        for mail in self.chats_in(CAPTAIN):
            words = json.loads(mail["bodyValues"]["b"]["value"])
            messages.append(
                {"answers": words.get("answers", []), "from": "bot", "id": mail["messageId"][0], "text": words["text"]}
            )
        return messages

    def close(self) -> None:
        self.httpd.shutdown()
        self.served.join()
        self.httpd.server_close()
        self.hosted.stop()


HOMES = {"hosted": HostedHome, "local": LocalHome}


def answer(home: Any, request: Json) -> Json:
    action = request.get("do")
    if action == "say":
        return {"id": home.say(request["text"], request["client_id"])}
    if action == "thread":
        return {"messages": home.thread()}
    if action == "away":
        home.away()
        return {}
    if action == "back":
        home.back()
        return {}
    return {"error": "unknown"}


def emit(value: Json) -> None:
    sys.stdout.write(json.dumps(value, sort_keys=True) + "\n")
    sys.stdout.flush()


def main(argv: list[str]) -> int:
    kind, root = argv
    home = HOMES[kind](pathlib.Path(root))
    try:
        emit({"env": home.environment})
        for line in sys.stdin:
            emit(answer(home, json.loads(line)))
    finally:
        home.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
