import argparse
import http.cookies
import http.server
import json
import pathlib
import re
import secrets
import socketserver
import sys
import tempfile
import threading
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

import reference_pages as pages
import verification_contract as vc
from reference_target import ASK_KEY, CARD_ID, SEAT_ID, ReferenceTarget
from verification_contract import JSON, Op, Reply
from wire_target import CHUNK, CONTROL_HEADER, CSRF_HEADER, WIRE_CONFIG_FORMAT, WRITES

HERE = pathlib.Path(__file__).resolve().parent
JSON_LIMIT = 2 * 1024 * 1024
CSRF_POOL = 8
THREAD_PAGE = 15
VERBS = ("GET", "HEAD", "POST", "PUT")
COOKIE_NAME = "qd_session"
JSON_HEADERS = {"cache-control": "no-store", "x-content-type-options": "nosniff"}
PAGE_HEADERS = {
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "content-security-policy": vc.SHELL_CSP,
}
SEAT = SEAT_ID.pattern
SHA = vc.SHA_PATTERN.pattern
ROUTES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("GET", re.compile(r"/captain/api/meta"), "meta"),
    ("GET", re.compile(r"/captain/fleets"), "fleets"),
    ("GET", re.compile(r"/captain/api/chats"), "chats"),
    ("GET", re.compile(rf"/captain/api/chat/({SEAT})"), "chat_read"),
    ("POST", re.compile(rf"/captain/api/chat/({SEAT})/send"), "chat_send"),
    ("POST", re.compile(rf"/captain/api/chat/({SEAT})/forward"), "chat_forward"),
    ("POST", re.compile(rf"/captain/cards/({CARD_ID.pattern})/answer"), "web_answer"),
    ("POST", re.compile(rf"/captain/asks/({ASK_KEY.pattern})/rank"), "web_rank"),
    ("POST", re.compile(rf"/captain/asks/({ASK_KEY.pattern})/fetch-proof"), "web_fetch_proof"),
    ("GET", re.compile(r"/captain/api/preferences"), "settings_get"),
    ("PUT", re.compile(r"/captain/api/preferences"), "settings_put"),
    ("GET", re.compile(rf"/captain/media/({SHA})"), "media_get"),
    ("HEAD", re.compile(rf"/captain/media/({SHA})"), "media_get"),
    ("POST", re.compile(r"/captain/media"), "captain_upload"),
    ("POST", re.compile(r"/bot/media"), "media_put"),
    ("HEAD", re.compile(rf"/bot/media/({SHA})"), "media_probe"),
    ("POST", re.compile(r"/bot/fleet/snapshot"), "snapshot_push"),
)
BOT_KINDS = frozenset({"media_put", "media_probe", "snapshot_push"})
RAW_KINDS = frozenset({"media_get", "media_probe"})
UPLOAD_KINDS = frozenset({"captain_upload", "media_put"})
PATH_FIELD = {
    "chat_read": "seat",
    "chat_send": "seat",
    "chat_forward": "to_seat",
    "web_answer": "card_id",
    "web_rank": "ask_key",
    "web_fetch_proof": "ask_key",
    "media_get": "sha256",
    "media_probe": "sha256",
}
BODIES: dict[str, dict[str, str]] = {
    "chat_send": {
        "text": "text",
        "clientId": "client_id",
        "quote": "quote",
        "attachments": "attachments",
        "forwardedFrom": "forwardedFrom",
    },
    "chat_forward": {"fromSeatId": "from_seat", "messageId": "msg_id", "clientId": "client_id"},
    "web_answer": {
        "rev": "rev",
        "offerHash": "offer_hash",
        "pick": "option_key",
        "note": "note",
        "requestKey": "request_key",
    },
    "web_rank": {"captainRank": "captain_rank", "requestKey": "request_key"},
    "web_fetch_proof": {"proofSha256": "proof_sha256", "requestKey": "request_key"},
    "settings_put": {"theme": "theme"},
    "snapshot_push": {"session_nonce": "session_nonce", "snapshot": "snapshot"},
}
OPTIONAL = frozenset({"quote", "attachments", "forwardedFrom"})
QUOTE_NAMES = {"id": "msg_id", "cardId": "card_id"}
ANSWER_STATES = frozenset(
    {"applied", "pending", "unknown", "unverifiable", "superseded", "already_resolved", "expired", "voided", "rejected"}
)
ERROR_EXTRAS = {"current_rev": "currentRev", "ledgerState": "ledgerState"}


@dataclass(frozen=True)
class Call:
    kind: str
    actor: str
    param: str
    query: dict[str, str]


def wire_quote(quote: JSON) -> JSON:
    if not isinstance(quote, dict):
        return None
    if "card_id" in quote:
        return {"cardId": quote.get("card_id"), "version": quote.get("version")}
    sender = vc.CAPTAIN if quote.get("sender") == vc.CAPTAIN else "bot"
    return {"id": quote.get("msg_id"), "from": sender, "text": quote.get("text"), "at": quote.get("at")}


def wire_message(message: Mapping[str, JSON]) -> dict[str, JSON]:
    captain = message.get("sender") == vc.CAPTAIN
    receipt: dict[str, JSON] = {
        "state": message.get("state"),
        "deliveredAt": message.get("deliveredAt"),
        "readAt": message.get("readAt"),
    }
    return {
        "id": message.get("id"),
        "from": vc.CAPTAIN if captain else "bot",
        "text": message.get("text"),
        "clientId": message.get("clientId"),
        "at": message.get("at"),
        "receipt": receipt if captain else None,
        "quote": wire_quote(message.get("quote")),
        "attachments": message.get("attached"),
        "answers": message.get("answers"),
        "forwardedFrom": message.get("forwardedFrom"),
    }


def thread_page(thread: Mapping[str, JSON], query: Mapping[str, str]) -> dict[str, JSON] | None:
    messages = [vc.as_dict(message) for message in vc.as_list(thread.get("messages"))]
    ids = [message.get("id") for message in messages]
    first, last = 0, len(messages)
    if "before" in query:
        if query["before"] not in ids:
            return None
        last = ids.index(query["before"])
    if "after" in query:
        if query["after"] not in ids:
            return None
        first = ids.index(query["after"]) + 1
    elif last - first > THREAD_PAGE:
        first = last - THREAD_PAGE
    seat = thread.get("seat")
    return {
        "bot": {"id": seat, "name": seat},
        "messages": [wire_message(message) for message in messages[first:last]],
        "older": first > 0,
    }


def model_fields(kind: str, body: Mapping[str, JSON]) -> Op | None:
    names = BODIES[kind]
    if not set(body) <= set(names) or not set(names) - OPTIONAL <= set(body):
        return None
    op: Op = {names[name]: value for name, value in body.items()}
    quote, attached = op.get("quote"), op.get("attachments")
    if isinstance(quote, dict):
        op["quote"] = {QUOTE_NAMES.get(name, name): value for name, value in quote.items()}
    if isinstance(attached, list):
        op["attachments"] = [
            item.get("sha256") if isinstance(item, dict) and set(item) == {"sha256", "mime", "size", "name"} else None
            for item in attached
        ]
    return op


def error_body(reply: Reply) -> dict[str, JSON]:
    extras = {wire: reply.body[name] for name, wire in ERROR_EXTRAS.items() if name in reply.body}
    return {"error": reply.code, **extras}


def wire_reply(call: Call, op: Mapping[str, JSON], reply: Reply) -> tuple[int, JSON]:
    kind, body = call.kind, reply.body
    if kind in ("web_answer", "web_rank", "web_fetch_proof") and reply.code in ANSWER_STATES:
        detail = vc.as_str(body.get("reason"))
        return 200, {"requestKey": op.get("request_key"), "answerState": reply.code, "detail": detail}
    if kind == "snapshot_push" and "outcome" in body:
        return 200, body
    if not reply.accepted:
        return reply.status, error_body(reply)
    if kind == "chats":
        return 200, body.get("rows")
    if kind == "chat_read":
        page = thread_page(body, call.query)
        return (400, {"error": "bad_request"}) if page is None else (200, page)
    if kind in ("chat_send", "chat_forward"):
        return 200, wire_message(body)
    if kind in ("settings_get", "settings_put"):
        return 200, {"preferences": {"theme": body.get("theme")}, "updatedAt": body.get("updatedAt")}
    if kind in UPLOAD_KINDS:
        stored: dict[str, JSON] = {"sha256": body.get("sha256"), "mime": body.get("mime"), "size": body.get("bytes")}
        return 200, stored if kind == "captain_upload" else {**stored, "realm": body.get("realm")}
    return 200, body


def install(kind: type, traits: Mapping[str, object]) -> None:
    for name, value in traits.items():
        setattr(kind, name, value)


def quiet(*_args: object) -> None:
    return


class VerifyHTTPServer(http.server.ThreadingHTTPServer):
    def __init__(self, harness: "ReferenceServer") -> None:
        self.harness = harness
        super().__init__(("localhost", 0), Handler)


class VerifyUnixServer(socketserver.ThreadingUnixStreamServer):
    def __init__(self, harness: "ReferenceServer", path: str) -> None:
        self.harness = harness
        super().__init__(path, SockHandler)


class Handler(http.server.BaseHTTPRequestHandler):
    server: VerifyHTTPServer

    def route(self) -> None:
        harness = self.server.harness
        parsed = urllib.parse.urlsplit(self.path)
        declared = self.headers.get("Content-Length") or "0"
        length = int(declared) if declared.isdigit() else 0
        if parsed.path.startswith("/__verify/"):
            self._control(parsed.path, self._read(length, JSON_LIMIT))
            return
        page = harness.page(parsed.path) if self.command == "GET" else None
        if page is not None:
            self._send_bytes(200, page[1].encode("utf-8"), {**PAGE_HEADERS, "content-type": page[0]})
            return
        found = next(
            (
                (kind, hit)
                for verb, pattern, kind in ROUTES
                if verb == self.command and (hit := pattern.fullmatch(parsed.path)) is not None
            ),
            None,
        )
        if found is None:
            self._read(length, 0)
            self._send_json(404, {"error": "not_found"}, {})
            return
        query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True, errors="surrogatepass"))
        actor = harness.actor_for(self.headers.get("Cookie"), self.headers.get("Authorization"))
        call = Call(found[0], actor, found[1].group(1) if found[1].groups() else "", query)
        op = self._bot_op(call, length) if call.kind in BOT_KINDS else self._captain_op(call, length)
        if op is not None:
            self._answer(call, op)

    def _owner(self) -> str:
        return self.server.harness.cookies(self.headers.get("Cookie")).get(COOKIE_NAME, "")

    def _refuse(self, status: int, code: str, issue: bool = False) -> None:
        body: dict[str, JSON] = {"error": code}
        if issue:
            body["csrf"] = self.server.harness.issue_csrf(self._owner())
        self._send_json(status, body, {})

    def _same_origin(self) -> bool:
        site = self.headers.get("Sec-Fetch-Site")
        return self.headers.get("Origin") == f"http://{self.headers.get('Host')}" and site in (None, "same-origin")

    def _captain_op(self, call: Call, length: int) -> Op | None:
        harness = self.server.harness
        op: Op = {"op": call.kind, "actor": call.actor}
        if call.kind in PATH_FIELD:
            op[PATH_FIELD[call.kind]] = call.param
        if call.actor != vc.CAPTAIN:
            self._read(length, 0)
            self._refuse(401, "session")
            return None
        if self.command not in WRITES:
            if self.headers.get("Range") is not None:
                op["range"] = self.headers.get("Range")
            return op
        if not self._same_origin():
            self._read(length, 0)
            self._refuse(403, "forbidden")
            return None
        if call.kind in UPLOAD_KINDS:
            spent = harness.spend_csrf(self._owner(), self.headers.get(CSRF_HEADER))
            data = self._read(length, vc.MEDIA_LIMIT)
            if not spent or data is None:
                self._refuse(413 if spent else 403, "too_large" if spent else "forbidden", spent)
                return None
            return {**op, "declared_mime": self.headers.get("Content-Type"), "content_hex": data.hex()}
        body = self._json(self._read(length, JSON_LIMIT))
        if body is None or not harness.spend_csrf(self._owner(), body.pop("csrf", None)):
            self._refuse(400 if body is None else 403, "bad_request" if body is None else "forbidden", body is None)
            return None
        fields = model_fields(call.kind, body)
        if fields is None:
            self._refuse(400, "bad_request", True)
            return None
        return {**fields, **op}

    def _bot_op(self, call: Call, length: int) -> Op | None:
        op: Op = {"op": call.kind, "actor": call.actor}
        seat = call.actor in vc.SEATS
        if not seat and vc.machine_of(call.actor) is None:
            self._read(length, 0)
            self._refuse(401, "credential")
            return None
        if seat and call.kind == "snapshot_push":
            self._read(length, 0)
            self._refuse(403, "forbidden")
            return None
        if call.kind == "media_probe":
            return {**op, "sha256": call.param}
        if call.kind == "media_put":
            data = self._read(length, vc.MEDIA_LIMIT)
            if data is None or not set(call.query) <= {"ledger_id"}:
                self._refuse(413 if data is None else 400, "too_large" if data is None else "bad_request")
                return None
            if "ledger_id" in call.query:
                op["ledger"] = call.query["ledger_id"]
            return {**op, "declared_mime": self.headers.get("Content-Type"), "content_hex": data.hex()}
        body = self._json(self._read(length, JSON_LIMIT))
        fields = None if body is None else model_fields(call.kind, body)
        if fields is None:
            self._refuse(400, "bad_request")
            return None
        return {**fields, **op}

    def _answer(self, call: Call, op: Op) -> None:
        harness = self.server.harness
        reply = harness.target.apply(op)
        headers = dict(reply.headers)
        if call.kind == "media_get" and "unsandboxed_proof" in harness.plants:
            headers.pop("content-security-policy", None)
        if call.kind == "media_get" and "download" in call.query:
            headers["content-disposition"] = "attachment"
        if call.kind in RAW_KINDS and reply.accepted:
            data = b"" if self.command == "HEAD" else harness.target.served_bytes(op) or b""
            self._send_bytes(reply.status, data, headers)
            return
        status, body = wire_reply(call, op, reply)
        if isinstance(body, dict) and call.kind not in BOT_KINDS:
            body = {**body, "csrf": harness.issue_csrf(self._owner())}
        kept = {name: value for name, value in headers.items() if name == "content-range"}
        self._send_json(status, body, kept)

    def _read(self, length: int, limit: int) -> bytes | None:
        kept = bytearray()
        left = length
        while left > 0:
            chunk = self.rfile.read(min(CHUNK, left))
            if not chunk:
                break
            left -= len(chunk)
            if len(kept) <= limit:
                kept.extend(chunk)
        return None if length > limit else bytes(kept)

    def _json(self, data: bytes | None) -> dict[str, JSON] | None:
        return None if data is None else vc.parse_object(data)

    def _control(self, path: str, data: bytes | None) -> None:
        harness = self.server.harness
        if not secrets.compare_digest(self.headers.get(CONTROL_HEADER) or "", harness.control_token):
            self._send_json(403, {"error": "forbidden"}, {})
            return
        body = self._json(data) or {}
        if path == "/__verify/reset":
            harness.reset(vc.as_int(body.get("seed"), vc.SEED))
            self._send_json(200, {"code": "reset"}, {})
        elif path == "/__verify/observe":
            self._send_json(200, harness.target.control_view(), {})
        elif path == "/__verify/op":
            self._send_json(200, harness.target.apply(body).to_json(), {})
        else:
            self._send_json(404, {"error": "not_found"}, {})

    def _send_json(self, status: int, body: JSON, headers: Mapping[str, str]) -> None:
        data = b"" if self.command == "HEAD" else json.dumps(body).encode("utf-8")
        self._send_bytes(status, data, {**JSON_HEADERS, **headers, "content-type": "application/json"})

    def _send_bytes(self, status: int, data: bytes, headers: Mapping[str, str]) -> None:
        self.send_response(status)
        sized = {"content-length": str(len(data))} if self.command != "HEAD" or "content-length" not in headers else {}
        for name, value in {**headers, **sized}.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


class SockHandler(socketserver.StreamRequestHandler):
    server: VerifyUnixServer

    def answer(self) -> None:
        request = vc.parse_object(self.rfile.readline(JSON_LIMIT)) or {}
        op: Op = {
            "op": "sock_call",
            "ledger": request.pop("ledger", None),
            "verb": request.pop("op", None),
            "actor": request.pop("peer", "unknown"),
        }
        for name in ("envelope", "env"):
            if name in request:
                op[name] = request.pop(name)
        op["request"] = request
        reply = self.server.harness.target.apply(op)
        answer: dict[str, JSON] = {**reply.body, "result": reply.code, "status": reply.status}
        self.wfile.write(json.dumps(answer).encode("utf-8") + b"\n")


install(VerifyHTTPServer, {"daemon_threads": True})
install(VerifyUnixServer, {"daemon_threads": True})
install(SockHandler, {"handle": SockHandler.answer})
install(
    Handler,
    {
        "protocol_version": "HTTP/1.1",
        "disable_nagle_algorithm": True,
        "wbufsize": 65536,
        "log_message": quiet,
        **{f"do_{verb}": Handler.route for verb in VERBS},
    },
)


class ReferenceServer:
    def __init__(self, target: ReferenceTarget, folder: pathlib.Path, plants: Iterable[str] = ()) -> None:
        self.target = target
        self.plants = frozenset(plants)
        if self.plants - pages.PLANTS:
            raise ValueError(f"unknown planted page fault: {sorted(self.plants - pages.PLANTS)}")
        self.control_token = secrets.token_hex(16)
        self._folder = folder
        self._tokens = {actor: secrets.token_hex(16) for actor in self._actors()}
        self._browser_token = secrets.token_hex(16)
        self._csrf: dict[str, list[str]] = {}
        self._csrf_lock = threading.Lock()
        self._http = VerifyHTTPServer(self)
        self._unix = VerifyUnixServer(self, str(folder / "s.sock"))
        self._threads = [
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            for server in (self._http, self._unix)
        ]
        for thread in self._threads:
            thread.start()
        self.config_path = folder / "wire-config.json"
        self.config_path.touch(mode=0o600)
        self.config_path.write_text(json.dumps(self.wire_config(), indent=2) + "\n", encoding="utf-8")

    @property
    def base_url(self) -> str:
        return f"http://localhost:{self._http.server_address[1]}"

    def _actors(self) -> list[str]:
        return [vc.CAPTAIN, *vc.SEATS, *(vc.MACHINE_PREFIX + uid for uid in vc.MACHINES)]

    def wire_config(self) -> dict[str, JSON]:
        credentials: dict[str, JSON] = {actor: {"bearer": token} for actor, token in self._tokens.items()}
        credentials[vc.CAPTAIN] = {
            "cookie": f"{COOKIE_NAME}={self._tokens[vc.CAPTAIN]}",
            "browser_cookie": f"{COOKIE_NAME}={self._browser_token}",
        }
        return {
            "format": WIRE_CONFIG_FORMAT,
            "name": f"wire-{self.target.name}",
            "base_url": self.base_url,
            "credentials": credentials,
            "socket": str(self._folder / "s.sock"),
            "qd": [sys.executable, "-B", str(HERE / "reference_qd.py")],
            "qd_env": {"V2_REFERENCE_URL": self.base_url, "V2_REFERENCE_TOKEN": self.control_token},
            "control_token": self.control_token,
        }

    def reset(self, seed: int) -> None:
        self.target.reset(seed)
        with self._csrf_lock:
            self._csrf.clear()

    def issue_csrf(self, owner: str) -> str:
        word = secrets.token_urlsafe(24)
        with self._csrf_lock:
            pool = self._csrf.setdefault(owner, [])
            pool.append(word)
            del pool[:-CSRF_POOL]
        return word

    def spend_csrf(self, owner: str, word: JSON) -> bool:
        with self._csrf_lock:
            pool = self._csrf.get(owner, [])
            if not isinstance(word, str) or word not in pool:
                return False
            pool.remove(word)
            return True

    def cookies(self, header: str | None) -> dict[str, str]:
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(header or "")
        except http.cookies.CookieError:
            return {}
        return {name: morsel.value for name, morsel in jar.items()}

    def actor_for(self, cookie: str | None, authorization: str | None) -> str:
        shown = self.cookies(cookie).get(COOKIE_NAME, "")
        by_cookie = bool(shown)
        if not by_cookie and authorization is not None and authorization.startswith("Bearer "):
            shown = authorization.partition(" ")[2]
        offered = shown.encode("utf-8", "replace")
        if by_cookie and secrets.compare_digest(self._browser_token.encode(), offered):
            return vc.CAPTAIN
        matches = [actor for actor, token in self._tokens.items() if secrets.compare_digest(token.encode(), offered)]
        if not matches or (matches[0] == vc.CAPTAIN) != by_cookie:
            return vc.ANONYMOUS
        return matches[0]

    def page(self, path: str) -> tuple[str, str] | None:
        if path in pages.ASSETS:
            return pages.ASSETS[path]
        return ("text/html; charset=utf-8", pages.shell(self.plants)) if pages.is_app_path(path) else None

    def stop(self) -> None:
        for server in (self._http, self._unix):
            server.shutdown()
            server.server_close()
        for thread in self._threads:
            thread.join(timeout=5)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the reference contract over HTTP and a Unix socket.")
    parser.add_argument("--bugs", default="", help="comma separated planted bugs")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="v2-reference-") as folder:
        server = ReferenceServer(ReferenceTarget([name for name in args.bugs.split(",") if name]), pathlib.Path(folder))
        sys.stdout.write(f"{server.config_path}\n")
        sys.stdout.flush()
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
