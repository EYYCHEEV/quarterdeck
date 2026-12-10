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
from collections.abc import Iterable, Sequence

import reference_pages as pages
import verification_contract as vc
from reference_target import ReferenceTarget
from verification_contract import JSON, Op, Reply
from wire_target import CHUNK, CONTROL_HEADER, WIRE_CONFIG_FORMAT, WIRE_MAP_PATH, text_map

HERE = pathlib.Path(__file__).resolve().parent
JSON_LIMIT = 2 * 1024 * 1024
RANGE = re.compile(r"bytes=(\d{1,18})-(\d{1,18})")
VERBS = ("GET", "HEAD", "POST", "PUT")
COOKIE_NAME = "qd_session"
DEVICE_COOKIE = "qd_device"
UI_PATH = "/captain/ui"
PAGE_HEADERS = {
    "content-type": "text/html; charset=utf-8",
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "content-security-policy": vc.SHELL_CSP,
}
PAGES = (
    ("home", re.compile(r"/captain/?")),
    ("projects", re.compile(r"/captain/projects")),
    ("chats", re.compile(r"/captain/chats")),
    ("settings", re.compile(r"/captain/settings")),
    ("docket", re.compile(r"/captain/dockets/([^/]+)")),
    ("chat", re.compile(r"/captain/chats/([^/]+)")),
    ("proof", re.compile(r"/captain/proofs/([^/]+)/([^/]+)")),
)
MISSING = '<main data-testid="missing"><p>Nothing here.</p></main>'
SIGN_IN = '<main data-testid="sign-in"><p>Sign in to continue.</p></main>'


def route_pattern(template: str) -> re.Pattern[str]:
    parts = re.split(r"\{([a-z0-9_]+)\}", template)
    pieces = [re.escape(part) if index % 2 == 0 else f"(?P<{part}>[^/]+)" for index, part in enumerate(parts)]
    return re.compile("".join(pieces))


class VerifyHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, harness: "ReferenceServer") -> None:
        self.harness = harness
        super().__init__(("localhost", 0), Handler)


class VerifyUnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, harness: "ReferenceServer", path: str) -> None:
        self.harness = harness
        super().__init__(path, SockHandler)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    wbufsize = 65536
    server: VerifyHTTPServer

    def log_message(self, *_args: object) -> None:
        return

    def route(self) -> None:
        harness = self.server.harness
        parsed = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True, errors="surrogatepass"))
        declared = self.headers.get("Content-Length") or "0"
        length = int(declared) if declared.isdigit() else 0
        if parsed.path.startswith("/__verify/"):
            self._control(parsed.path, self._read(length, JSON_LIMIT))
            return
        jar = harness.cookies(self.headers.get("Cookie"))
        page = harness.page(parsed.path, jar) if self.command == "GET" else None
        if page is not None:
            self._send_bytes(page[0], page[1].encode("utf-8", "replace"), PAGE_HEADERS)
            return
        if self.command == "POST" and parsed.path == UI_PATH:
            self._send_json(200, harness.interact(jar, self._json(self._read(length, JSON_LIMIT)) or {}), {})
            return
        found = harness.match(self.command, parsed.path)
        if found is None:
            self._read(length, 0)
            self._send(Reply(404, "not_found"), False)
            return
        kind, route, params = found
        op: Op = {}
        if route.get("upload") is True:
            data = self._read(length, vc.MEDIA_LIMIT)
            if data is None:
                self._send(Reply(413, "too_large"), False)
                return
            op = {"declared_mime": self.headers.get("Content-Type"), "content_hex": data.hex()}
        elif self.command in ("POST", "PUT"):
            body = self._json(self._read(length, JSON_LIMIT))
            if body is None:
                self._send(Reply(400, "bad_request", {"field": "body"}), False)
                return
            op = body
        op.update(query)
        op.update(params)
        op["op"], op["actor"] = kind, harness.actor_for(self.headers.get("Cookie"), self.headers.get("Authorization"))
        span = self.headers.get("Range")
        if span is not None:
            edges = RANGE.fullmatch(span.strip())
            op["range"] = "invalid" if edges is None else [int(edges.group(1)), int(edges.group(2))]
        reply = harness.target.apply(op)
        if route.get("raw") is True and "unsandboxed_proof" in harness.plants:
            bare = {name: value for name, value in reply.headers.items() if name != "content-security-policy"}
            reply = Reply(reply.status, reply.code, reply.body, bare)
        if route.get("stream") is True and reply.accepted:
            self._send_event(reply)
        else:
            self._send(reply, route.get("raw") is True)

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
            self._send(Reply(403, "forbidden"), False)
            return
        body = self._json(data) or {}
        if path == "/__verify/reset":
            harness.target.reset(vc.as_int(body.get("seed"), vc.SEED))
            self._send(Reply(200, "reset"), False)
        elif path == "/__verify/observe":
            seen = harness.target.observe()
            self._send(Reply(200, "observed", {"clock": seen.get("clock"), "local": seen.get("local")}), False)
        elif path == "/__verify/op":
            self._send_json(200, harness.target.apply(body).to_json(), {})
        else:
            self._send(Reply(404, "not_found"), False)

    def _send(self, reply: Reply, raw: bool) -> None:
        encoded = reply.body.get("content_hex")
        if raw and reply.accepted and isinstance(encoded, str):
            self._send_bytes(reply.status, bytes.fromhex(encoded), reply.headers)
        else:
            self._send_json(reply.status, {**reply.body, "code": reply.code}, reply.headers)

    def _send_json(self, status: int, body: dict[str, JSON], headers: dict[str, str]) -> None:
        kept = {name: value for name, value in headers.items() if name not in ("content-type", "content-length")}
        self._send_bytes(status, json.dumps(body).encode("utf-8"), {**kept, "content-type": "application/json"})

    def _send_bytes(self, status: int, data: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        for name, value in {**headers, "content-length": str(len(data))}.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_event(self, reply: Reply) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(b"event: command\ndata: " + json.dumps(reply.body).encode("utf-8") + b"\n\n")
        self.close_connection = True


for verb in VERBS:
    setattr(Handler, f"do_{verb}", Handler.route)


class SockHandler(socketserver.StreamRequestHandler):
    server: VerifyUnixServer

    def handle(self) -> None:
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


class ReferenceServer:
    def __init__(self, target: ReferenceTarget, folder: pathlib.Path, plants: Iterable[str] = ()) -> None:
        self.target = target
        self.plants = frozenset(plants)
        if self.plants - pages.PLANTS:
            raise ValueError(f"unknown planted page fault: {sorted(self.plants - pages.PLANTS)}")
        self.control_token = secrets.token_hex(16)
        self._folder = folder
        self._tokens = {actor: secrets.token_hex(16) for actor in self._actors()}
        loaded: JSON = json.loads(WIRE_MAP_PATH.read_text(encoding="utf-8"))
        self._routes: list[tuple[str, dict[str, JSON], str, re.Pattern[str]]] = [
            (kind, vc.as_dict(route), vc.as_str(vc.as_dict(route).get("method")), route_pattern(vc.as_str(path)))
            for kind, route in vc.as_dict(vc.as_dict(loaded).get("http")).items()
            if isinstance(path := vc.as_dict(route).get("path"), str)
        ]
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
        return [vc.CAPTAIN, *vc.SEATS, *(f"machine:{uid}" for uid in vc.MACHINES)]

    def wire_config(self) -> dict[str, JSON]:
        credentials: dict[str, JSON] = {
            actor: {"cookie": f"{COOKIE_NAME}={token}"} if actor == vc.CAPTAIN else {"bearer": token}
            for actor, token in self._tokens.items()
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
        matches = [actor for actor, token in self._tokens.items() if secrets.compare_digest(token.encode(), offered)]
        if not matches or (matches[0] == vc.CAPTAIN) != by_cookie:
            return vc.ANONYMOUS
        return matches[0]

    def _captain_device(self, jar: dict[str, str]) -> str | None:
        shown = jar.get(COOKIE_NAME, "").encode("utf-8", "replace")
        if not secrets.compare_digest(shown, self._tokens[vc.CAPTAIN].encode()):
            return None
        return jar.get(DEVICE_COOKIE) or "browser"

    def _ui(self, device: str, fields: dict[str, JSON]) -> Reply:
        return self.target.apply({**fields, "op": "ui", "device": device})

    def page(self, path: str, jar: dict[str, str]) -> tuple[int, str] | None:
        found = next(((name, hit) for name, pattern in PAGES if (hit := pattern.fullmatch(path)) is not None), None)
        if found is None:
            return None
        name, hit = found
        device = self._captain_device(jar)
        if device is None:
            return 401, pages.shell("Sign in", SIGN_IN, "system", "", self.plants)
        values = [urllib.parse.unquote(value) for value in hit.groups()]
        saved = self.target.apply({"op": "settings_get", "actor": vc.CAPTAIN, "device": device})
        theme = vc.as_str(saved.body.get("theme"), "system")
        status, body = self._page_body(name, values, device, theme)
        return status, pages.shell(name, body, theme, device, self.plants)

    def _page_body(self, name: str, values: list[str], device: str, theme: str) -> tuple[int, str]:
        if name == "home":
            listed = self.target.apply({"op": "fleets", "actor": vc.CAPTAIN})
            return 200, pages.home_html(vc.as_list(listed.body.get("cards")))
        if name == "projects":
            listed = self.target.apply({"op": "fleets", "actor": vc.CAPTAIN})
            return 200, pages.projects_html(vc.as_list(listed.body.get("ledgers")))
        if name == "chats":
            return 200, pages.chats_html(vc.SEATS)
        if name == "settings":
            return 200, pages.settings_html(theme)
        if name == "docket":
            docket = self._ui(device, {"action": "open_docket", "card_id": values[0]}).body.get("docket")
            return (200, pages.docket_html(docket, "", self.plants)) if isinstance(docket, dict) else (404, MISSING)
        if name == "chat":
            thread = self.target.apply({"op": "chat_read", "actor": vc.CAPTAIN, "seat": values[0]})
            chat = self._ui(device, {"action": "open_chat", "seat": values[0]})
            if not (thread.accepted and chat.accepted):
                return 404, MISSING
            return 200, pages.chat_html(thread.body, chat.body)
        return 200, pages.proof_html(values[0], values[1], self.plants)

    def interact(self, jar: dict[str, str], body: dict[str, JSON]) -> dict[str, JSON]:
        device = self._captain_device(jar)
        if device is None:
            return {"status": 401, "code": "unauthorized", "html": None}
        reply = self._ui(device, {**body, "request_key": f"ui-{secrets.token_hex(8)}"})
        docket = reply.body.get("docket")
        if reply.code == "armed":
            docket = self._ui(device, {"action": "refresh", "card_id": body.get("card_id")}).body.get("docket")
        drawn: JSON = None
        if reply.code == "applied":
            drawn = pages.settled_html("applied")
        elif isinstance(docket, dict) and body.get("quiet") is not True:
            outcome = "superseded" if reply.code == "hold_superseded" else ""
            drawn = pages.docket_html(docket, outcome, self.plants)
        return {"status": reply.status, "code": reply.code, "html": drawn}

    def match(self, method: str, path: str) -> tuple[str, dict[str, JSON], dict[str, JSON]] | None:
        for kind, route, verb, pattern in self._routes:
            found = pattern.fullmatch(path) if verb == method else None
            if found is not None:
                aliases = text_map(route.get("params"))
                params: dict[str, JSON] = {
                    aliases.get(name, name): urllib.parse.unquote(value, errors="surrogatepass")
                    for name, value in found.groupdict().items()
                }
                return kind, route, params
        return None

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
