import hashlib
import http.client
import importlib
import io
import json
import os
import socket
import sys
import threading
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
chat: Any = importlib.import_module("test_chat_server")
r3: Any = importlib.import_module("r3_helpers")
gateway: Any = importlib.import_module("test_chat_r3_mail")
application: Any = importlib.import_module("application")
cards: Any = importlib.import_module("cards")
mail_gateway: Any = importlib.import_module("mail_gateway")
qd_jmap: Any = importlib.import_module("qd_jmap")
security: Any = importlib.import_module("security")
server: Any = importlib.import_module("server")
v2_http: Any = importlib.import_module("v2_http")
approval_security: Any = importlib.import_module("approval_security")
LEDGER = support.LEDGER
COOKIE = {"Cookie": "__Host-qd-approval=session-one"}
JSON = {"Content-Type": "application/json"}
ANSWER_PATH = f"/captain/cards/{support.CARD_ID}/answer"
UPLOAD = dict(COOKIE, **{"X-Csrf-Token": "t"})
OBJECT_STORE = "https://r2.example.test"
STORAGE = {
    "QD_MEDIA_BACKEND": "s3",
    "QD_R2_ENDPOINT": OBJECT_STORE,
    "QD_R2_BUCKET": "qd-media",
    "QD_R2_ACCESS_KEY_ID": "example-key-id",
    "QD_R2_SECRET_ACCESS_KEY": "example-secret-key",
}
ACCOUNT = "0123456789abcdef0123456789abcdef"
ACCOUNT_STORE = f"https://{ACCOUNT}.r2.cloudflarestorage.com"
PAGES = ("/", "/index.html", "/queue", "/chat/brix")
ASSETS = ("/app.js", "/assets/chunk-ABCD1234.js", "/favicon.svg")


def iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).isoformat(timespec="seconds")


def zulu(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_home(**options: Any) -> Any:
    server_root = support.lane_paths.SERVER
    if server_root is None:
        raise unittest.SkipTest("qd-local is not in the lane tree")
    kept = list(sys.path)
    sys.path.insert(0, str(Path(server_root) / "qd-local" / "tests"))
    try:
        return importlib.import_module("support").Home(**options)
    finally:
        sys.path[:] = kept


def local_upload(home: Any, data: bytes) -> Any:
    local = sys.modules[type(home).__module__]
    headers = {
        "Host": local.HOST,
        "Origin": local.ORIGIN,
        "Sec-Fetch-Site": "same-origin",
        "Cookie": f"{local.localguard.SESSION_COOKIE}={home.cookie}",
        "Content-Length": str(len(data)),
        "X-Csrf-Token": home.csrf,
    }
    return home.raw("POST", "/captain/media", list(headers.items()), data)


class Gate:
    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.refuse: Exception | None = None
        self.fresh = True
        self.posts: list[tuple[str, str]] = []

    def authenticate(self, _request: Any) -> object:
        if self.refuse is not None:
            raise self.refuse
        return self

    def admit_post(self, _request: Any) -> None:
        if self.refuse is not None:
            raise self.refuse

    def authorize_post(self, request: Any, _csrf: str) -> object:
        if self.refuse is not None:
            raise self.refuse
        self.posts.append((request.method, request.path))
        return self

    def issue_csrf(self, _owner: object) -> str:
        return "csrf-next"

    def fresh_until(self, _owner: object) -> float:
        return float(self.clock()) + (600.0 if self.fresh else -1.0)


class CountingGate(Gate):
    def __init__(self, clock: Any) -> None:
        super().__init__(clock)
        self.asked: list[tuple[str, str]] = []

    def authenticate(self, request: Any) -> object:
        self.asked.append((request.method, request.path))
        return super().authenticate(request)


class HostedCase(unittest.TestCase):
    signing = True

    bots: tuple[str, ...] = ("bot-b", "bot-c")
    storage: tuple[tuple[str, str], ...] = ()

    def new_gate(self) -> Any:
        return Gate(self.clock)

    def new_mail(self) -> Any:
        return r3.R3Mail()

    def new_site(self) -> Path:
        site = self.root / "site"
        site.mkdir()
        for name, data in chat.FILES.items():
            (site / name).write_bytes(data)
        return site

    def setUp(self) -> None:
        self.root = support.folder(self)
        self.clock = support.Clock(float(int(time.time())))
        site = self.new_site()
        self.bots_path = self.root / "chat-bots.json"
        chat.write_bots(self.bots_path, self.bots, at=int(self.clock.now))
        self.mail = self.new_mail()
        self.gate = self.new_gate()
        self.environment: dict[str, str] = dict(self.storage)
        if self.signing:
            path = support.write_signing_key(self.root / "signing")
            self.environment[v2_http.SIGNING_KEY_FILE] = str(path)
        self.config = server.RuntimeConfig(
            8080,
            "https://jmap.invalid/session",
            "/k",
            "/r",
            "/g",
            "/a",
            str(site),
            str(self.bots_path),
            (),
            ("bot-b",),
            str(self.root / "state"),
        )
        self.app, self.updates = server.assemble(
            self.config,
            mailbox=self.mail,
            checker=chat.Checker(),
            gate=self.gate,
            state=None,
            clock=self.clock,
            environment=self.environment,
        )
        self.hosted = self.app.v2
        self.store = self.hosted.store
        self.hosted.captain._wait_seconds = 0.0
        self.addCleanup(self.hosted.stop)
        self.addCleanup(self.updates.stop)
        self.port = 0

    def serve(self) -> None:
        httpd = server.PrivateServer(("127.0.0.1", 0), server.handler_for(self.app))
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.port = httpd.server_address[1]

    def call(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def bot(self, bearer: str, method: str, path: str, document: Any = None) -> Any:
        body = None if document is None else json.dumps(document).encode()
        status, _, raw = self.call(method, path, body, support.bearer_headers(bearer))
        return status, json.loads(raw) if raw else None

    def captain(self, method: str, path: str, document: Any = None) -> Any:
        body = None if document is None else json.dumps(document).encode()
        headers = dict(COOKIE, **(JSON if document is not None else {}))
        status, _, raw = self.call(method, path, body, headers)
        return status, json.loads(raw) if raw else None

    def stream(self, path: str, headers: dict[str, str]) -> Any:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", path, headers=headers)
        return connection.getresponse()

    def frame(self, response: Any) -> str:
        lines: list[str] = []
        while True:
            line = response.fp.readline().decode("utf-8")
            if line in ("\n", ""):
                return "\n".join(lines)
            lines.append(line.rstrip("\n"))

    def say(
        self,
        sender: str,
        bot: str,
        text: str,
        identifier: str,
        *,
        seen: bool = True,
        **extra: Any,
    ) -> str:
        document = {"qd": "chat/1", "bot": bot, "text": text, **extra}
        self.mail.inbox.append(
            cards.MailMessage(
                identifier,
                sender,
                f"CHAT: {bot}",
                json.dumps(document),
                iso(self.clock.now),
                seen,
                (identifier,),
            )
        )
        self.updates.check_once()
        return identifier

    def handle(self, method: str, path: str, document: Any = None) -> Any:
        return chat.answer(self.app.handle(chat.request(method, path, document)))

    def thread(self, bot: str = "bot-b") -> Any:
        status, body = self.handle("GET", f"/captain/api/chat/{bot}")
        self.assertEqual(status, 200, body)
        return body

    def row(self, bot: str = "bot-b") -> Any:
        _, rows = self.handle("GET", "/captain/api/chats")
        return next(row for row in rows if row["bot"]["id"] == bot)

    def receipt(self, bot: str, identifier: str, state: str) -> Any:
        document = {
            "format": "chat-receipt/1",
            "kind": "receipt",
            "id": f"receipt-{state}-{identifier}",
            "seat_id": bot,
            "msg_id": identifier,
            "state": state,
            "gen": 1,
            "at_unix": int(self.clock.now),
        }
        return self.hosted.bots.handle(
            "POST",
            "/bot/chat/receipt",
            support.bearer_headers(self.seats[bot]),
            json.dumps(document).encode(),
        )

    def enrol_seats(self, tier: str = "A") -> None:
        self.seats = {bot: support.seat(self.store, bot, tier) for bot in ("bot-b", "bot-c")}

    @staticmethod
    def attachment(reply: Any) -> dict[str, Any]:
        return {
            "sha256": reply.payload["sha256"],
            "mime": reply.payload["mime"],
            "size": reply.payload["size"],
            "name": "notes.txt",
        }

    def upload(self, bot: str, data: bytes) -> dict[str, Any]:
        reply = self.hosted.bots.upload(support.bearer_headers(self.seats[bot]), "", io.BytesIO(data), len(data))
        self.assertEqual(reply.status, 200)
        return self.attachment(reply)

    def keep(self, data: bytes) -> dict[str, Any]:
        target = support.v2_media.Target(v2_http.CAPTAIN_REALM, True, None, None)
        return self.attachment(self.hosted.bots.keep(io.BytesIO(data), len(data), target))


class WiringTests(HostedCase):
    def document(self, **extra: Any) -> Path:
        document = {
            "format": 1,
            "bindPort": 8080,
            "jmapSessionUrl": "https://jmap.invalid/session",
            "keyPath": "/k",
            "keyReadbackPath": "/r",
            "registryPath": "/g",
            "authSocket": "/a",
        }
        document.update(extra)
        path = Path(support.folder(self)) / "runtime.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def test_the_state_folder_is_an_optional_absolute_path(self) -> None:
        self.assertIsNone(server.load_runtime_config(self.document()).state_dir)
        config = server.load_runtime_config(self.document(stateDir="/var/lib/x"))
        self.assertEqual(config.state_dir, "/var/lib/x")
        for bad in ("relative", "", 5, None):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                server.load_runtime_config(self.document(stateDir=bad))

    def test_without_a_state_folder_the_new_routes_do_not_exist(self) -> None:
        config = server.RuntimeConfig(
            *[
                getattr(self.config, name)
                for name in (
                    "port",
                    "session_url",
                    "key_path",
                    "readback_path",
                    "registry_path",
                    "auth_socket",
                    "bundle_dir",
                )
            ]
        )
        app, _ = server.assemble(
            config,
            mailbox=self.mail,
            checker=chat.Checker(),
            gate=self.gate,
            state=None,
        )
        self.assertIsNone(app.v2)
        self.assertEqual(app.handle(chat.request("GET", "/captain/api/meta")).status, 404)
        self.assertEqual(app.handle(chat.request("GET", "/captain/fleets")).status, 404)

    def test_the_two_files_and_the_blob_folder_are_private(self) -> None:
        state = self.root / "state"
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)
        for name in ("state.db", "projection.db"):
            self.assertEqual((state / name).stat().st_mode & 0o777, 0o600)

    def test_the_signing_file_decides_between_signed_and_read_only(self) -> None:
        _, meta = self.handle("GET", "/captain/api/meta")
        self.assertEqual(meta["oneWayPolicy"], "signed-hosted")
        self.assertIsNone(v2_http.load_signer({}))
        absent = {v2_http.SIGNING_KEY_FILE: str(self.root / "absent")}
        self.assertIsNone(v2_http.load_signer(absent))
        loose = support.write_signing_key(self.root / "loose", 0o644)
        with self.assertRaises(support.signer.SignerRefusedError):
            v2_http.load_signer({v2_http.SIGNING_KEY_FILE: str(loose)})


class BotHttpTests(HostedCase):
    def setUp(self) -> None:
        super().setUp()
        self.machine = support.enrol(self.store, "m-1")
        self.store.stream_closed("m-1")
        self.enrol_seats()
        self.serve()

    def sync(self, seq: int = 5) -> Any:
        document = {"session_nonce": "nonce-one", "snapshot": support.snapshot(seq)}
        return self.bot(self.machine, "POST", "/bot/fleet/snapshot", document)

    def raw(self, text: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as link:
            link.sendall(text)
            parts: list[bytes] = []
            while True:
                part = link.recv(65536)
                if not part:
                    return b"".join(parts)
                parts.append(part)

    def test_a_snapshot_arrives_and_shows_in_the_captain_fleets(self) -> None:
        status, body = self.sync()
        self.assertEqual(
            (status, body["outcome"], body["highestSeen"]),
            (200, "bind", {"epoch": 3, "seq": 5}),
        )
        status, fleets = self.captain("GET", "/captain/fleets")
        self.assertEqual((status, fleets["cards"][0]["id"]), (200, support.CARD_ID))
        self.assertEqual(fleets["machines"][0]["machineUid"], "m-1")

    def test_the_bot_routes_refuse_what_they_should(self) -> None:
        status, _, raw = self.call("POST", "/bot/fleet/snapshot", b"{}", JSON)
        self.assertEqual((status, json.loads(raw)), (401, {"error": "credential"}))
        status, body = self.bot(self.machine, "POST", "/bot/elsewhere", {})
        self.assertEqual((status, body), (404, {"error": "not_found"}))
        status, headers, _ = self.call("GET", "/bot/fleet/snapshot", None, support.bearer_headers(self.machine))
        self.assertEqual((status, headers["Allow"]), (405, "POST"))
        status, body = self.bot(self.machine, "POST", "/bot/fleet/snapshot?x=1", {})
        self.assertEqual(status, 400)

    def test_a_body_over_one_mebibyte_or_chunked_is_refused_unread(self) -> None:
        bearer = f"Authorization: Bearer {self.machine}\r\n".encode()
        large = b"POST /bot/fleet/snapshot HTTP/1.1\r\nHost: x\r\n" + bearer
        large += b"Content-Type: application/json\r\nContent-Length: 1048577\r\n\r\n"
        self.assertTrue(self.raw(large).startswith(b"HTTP/1.0 413 "))
        chunked = b"POST /bot/fleet/snapshot HTTP/1.1\r\nHost: x\r\n" + bearer
        chunked += b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
        self.assertTrue(self.raw(chunked).startswith(b"HTTP/1.0 400 "))
        media = b"POST /bot/media HTTP/1.1\r\nHost: x\r\n" + bearer
        media += b"Content-Length: 20971521\r\n\r\n"
        self.assertTrue(self.raw(media).startswith(b"HTTP/1.0 413 "))

    def test_a_seat_upload_is_served_to_the_captain_with_ranges(self) -> None:
        data = bytes(range(256)) * 4
        headers = support.bearer_headers(self.seats["bot-b"])
        status, _, raw = self.call("POST", "/bot/media", data, headers)
        uploaded = json.loads(raw)
        self.assertEqual((status, uploaded["size"], uploaded["realm"]), (200, 1024, "seat:bot-b"))
        sha256 = uploaded["sha256"]
        status, headers_back, body = self.call("HEAD", f"/bot/media/{sha256}", None, headers)
        self.assertEqual((status, headers_back["Content-Length"], body), (200, "1024", b""))
        other = support.bearer_headers(self.seats["bot-c"])
        self.assertEqual(self.call("HEAD", f"/bot/media/{sha256}", None, other)[0], 404)
        path = f"/captain/media/{sha256}?realm=seat%3Abot-b"
        for elsewhere in ("", "?realm=captain", "?realm=seat%3Abot-c", f"?realm=fleet%3A{LEDGER}"):
            for method in ("GET", "HEAD"):
                with self.subTest(elsewhere=elsewhere, method=method):
                    self.assertEqual(self.call(method, f"/captain/media/{sha256}{elsewhere}", None, COOKIE)[0], 404)
        self.assertEqual(self.call("GET", path + "&realm=seat%3Abot-b", None, COOKIE)[0], 400)
        self.assertEqual(self.call("GET", path + "&seat=bot-b", None, COOKIE)[0], 400)
        status, got, body = self.call("GET", path, None, COOKIE)
        self.assertEqual((status, body), (200, data))
        self.assertEqual(got["X-Content-Type-Options"], "nosniff")
        self.assertEqual(got["Content-Security-Policy"], support.media_rules.MEDIA_CSP)
        self.assertEqual(got["Accept-Ranges"], "bytes")
        status, got, body = self.call("GET", path, None, dict(COOKIE, Range="bytes=10-19"))
        self.assertEqual((status, body, got["Content-Range"]), (206, data[10:20], "bytes 10-19/1024"))
        status, got, body = self.call("GET", path, None, dict(COOKIE, Range="bytes=-4"))
        self.assertEqual((status, body), (206, data[-4:]))
        status, got, _ = self.call("GET", path, None, dict(COOKIE, Range="bytes=2000-"))
        self.assertEqual((status, got["Content-Range"]), (416, "bytes */1024"))
        status, got, body = self.call("HEAD", path, None, COOKIE)
        self.assertEqual((status, got["Content-Length"], body), (200, "1024", b""))

    def test_the_captain_media_route_needs_a_session_and_a_known_blob(self) -> None:
        self.assertEqual(self.call("GET", "/captain/media/" + "c" * 64, None, COOKIE)[0], 404)
        self.assertEqual(self.call("GET", "/captain/media/short", None, COOKIE)[0], 404)
        self.assertEqual(self.call("POST", "/captain/media/" + "c" * 64, b"", COOKIE)[0], 405)
        self.gate.refuse = application.AuthenticationRequiredError("sign in")
        status, _, raw = self.call("GET", "/captain/media/" + "c" * 64, None, COOKIE)
        self.assertEqual((status, json.loads(raw)), (401, {"error": "session"}))

    def test_an_html_proof_is_served_inert(self) -> None:
        self.sync()
        headers = support.bearer_headers(self.machine)
        status, _, raw = self.call("POST", f"/bot/media?ledger_id={LEDGER}", support.PAGE_BYTES, headers)
        self.assertEqual((status, json.loads(raw)["sha256"]), (200, support.PAGE))
        shown = f"/captain/media/{support.PAGE}?realm=fleet%3A{LEDGER}"
        status, got, body = self.call("GET", shown, None, COOKIE)
        self.assertEqual((status, body), (200, support.PAGE_BYTES))
        self.assertEqual(got["Content-Security-Policy"], support.media_rules.MEDIA_CSP)
        self.assertIn("sandbox", got["Content-Security-Policy"])
        self.assertIn("script-src 'none'", got["Content-Security-Policy"])
        self.assertEqual(got["X-Content-Type-Options"], "nosniff")
        self.assertTrue(got["Content-Disposition"].startswith("inline"))
        saved = self.call("GET", shown + "&download=1", None, COOKIE)
        self.assertTrue(saved[1]["Content-Disposition"].startswith("attachment"))
        self.assertEqual(got["Cross-Origin-Resource-Policy"], "same-origin")

    def test_an_html_page_shown_inline_cannot_open_a_connection_and_a_download_is_byte_exact(self) -> None:
        page = (
            b'<!doctype html><html><head><meta charset="utf-8">'
            b'<LINK rel="preconnect" href="https://example.test"><link/rel=dns-prefetch/href=//example.test>'
            b'<base href="https://example.test/"><meta content="0;url=https://example.test/" http-equiv="refresh">'
            b'<meta name="viewport" content="width=device-width"></head><body>proof</body></html>'
        )
        held = self.upload("bot-b", page)
        self.assertEqual((held["mime"], held["size"]), (support.media_rules.HTML, len(page)))
        path = f"/captain/media/{held['sha256']}?realm=seat%3Abot-b"
        status, got, shown = self.call("GET", path, None, COOKIE)
        self.assertEqual((status, got["Content-Length"], len(shown)), (200, str(len(page)), len(page)))
        self.assertEqual(shown, support.media_rules.inert_html(page))
        self.assertNotRegex(shown, rb"(?i)<(link|base)[\s/>]")
        self.assertNotRegex(shown, rb"(?i)<meta[^>]*http-equiv")
        self.assertIn(b'<meta name="viewport" content="width=device-width"></head><body>proof</body>', shown)
        status, got, part = self.call("GET", path, None, dict(COOKIE, Range="bytes=50-80"))
        self.assertEqual((status, part, got["Content-Range"]), (206, shown[50:81], f"bytes 50-80/{len(page)}"))
        status, got, saved = self.call("GET", path + "&download=1", None, COOKIE)
        self.assertEqual((status, saved), (200, page))
        self.assertEqual(hashlib.sha256(saved).hexdigest(), held["sha256"])
        status, got, body = self.call("HEAD", path, None, COOKIE)
        self.assertEqual((status, got["Content-Length"], body), (200, str(len(page)), b""))

    def test_an_answer_travels_signed_to_the_machine_and_its_receipt_comes_back(
        self,
    ) -> None:
        self.sync()
        commands = self.stream("/bot/fleet/commands", support.bearer_headers(self.machine))
        self.assertEqual(commands.status, 200)
        self.assertEqual(self.frame(commands), ": keepalive")
        request = {
            "rev": 3,
            "offerHash": support.OFFER,
            "pick": "A",
            "note": "Go",
            "requestKey": "req-0001",
            "csrf": "t",
        }
        status, body = self.captain("POST", ANSWER_PATH, request)
        self.assertEqual((status, body["answerState"]), (200, "unknown"))
        kind, data = self.frame(commands).split("\n", 1)
        sent = json.loads(data.removeprefix("data: "))
        self.assertEqual(kind, "event: command")
        self.assertTrue(support.signer.verify_command(support.public_key(), sent["command"]))
        self.assertEqual(sent["note"], "Go")
        receipt = support.answer_receipt("req-0001", "applied")
        self.assertEqual(
            self.bot(self.machine, "POST", "/bot/fleet/answer-receipt", receipt),
            (200, {"ok": True, "answerState": "applied"}),
        )
        status, body = self.captain("POST", ANSWER_PATH, request)
        self.assertEqual((status, body["answerState"]), (200, "applied"))
        _, fleets = self.captain("GET", "/captain/fleets")
        self.assertEqual(fleets["cards"][0]["answerState"], "applied")

    def test_the_sweeper_sends_the_fence_of_an_expired_command(self) -> None:
        self.sync()
        commands = self.stream("/bot/fleet/commands", support.bearer_headers(self.machine))
        self.frame(commands)
        support.record(
            self.store,
            "card_resolve",
            "req-0001",
            support.resolve_payload(),
            int(self.clock.now) + 30,
        )
        self.clock.now += 31
        with mock.patch.object(v2_http, "SWEEP_SECONDS", 0.01):
            self.hosted.start()
            kind, data = self.frame(commands).split("\n", 1)
        fence = json.loads(data.removeprefix("data: "))
        self.assertEqual(kind, "event: fence")
        self.assertEqual(fence["payload"], {"target_request_key": "req-0001", "void_if_absent": True})

    def test_a_stale_sign_in_is_sent_to_step_up_before_anything_is_signed(self) -> None:
        self.sync()
        self.gate.fresh = False
        request = {
            "rev": 3,
            "offerHash": support.OFFER,
            "pick": "A",
            "note": "",
            "requestKey": "req-0001",
            "csrf": "t",
        }
        status, headers, _ = self.call("POST", ANSWER_PATH, json.dumps(request).encode(), dict(COOKIE, **JSON))
        self.assertEqual(status, 303)
        self.assertIn("/captain/step-up", headers["Location"])
        self.assertEqual(self.store.pending_commands(), [])


class CaptainEventTests(HostedCase):
    def setUp(self) -> None:
        super().setUp()
        self.serve()

    def test_a_theme_change_reaches_another_open_session_as_an_event(self) -> None:
        events = self.stream("/captain/events", COOKIE)
        self.assertEqual(events.status, 200)
        status, body = self.captain("PUT", "/captain/api/preferences", {"theme": "dark", "csrf": "t"})
        self.assertEqual((status, body["preferences"]), (200, {"theme": "dark"}))
        self.assertEqual(self.gate.posts, [("POST", "/captain/api/preferences")])
        self.assertEqual(self.frame(events), 'id: 1\nevent: preferences\ndata: {"theme":"dark"}')
        self.assertTrue(self.frame(events).startswith("id: 1\nevent: refresh\n"))
        _, read = self.captain("GET", "/captain/api/preferences")
        self.assertEqual(read["preferences"], {"theme": "dark"})

    def test_a_cursor_from_before_a_restart_is_told_to_reset(self) -> None:
        events = self.stream("/captain/events", dict(COOKIE, **{"Last-Event-ID": "999"}))
        self.assertEqual(self.frame(events), "id: 0\nevent: reset_required\ndata: {}")

    def test_a_put_needs_a_json_body_and_a_known_theme(self) -> None:
        status, _, _ = self.call("PUT", "/captain/api/preferences", b'{"theme":"dark","csrf":"t"}', COOKIE)
        self.assertEqual(status, 400)
        status, body = self.captain("PUT", "/captain/api/preferences", {"theme": "sepia", "csrf": "t"})
        self.assertEqual((status, body), (400, {"error": "bad_request"}))
        status, headers, _ = self.call("DELETE", "/captain/api/preferences", None, COOKIE)
        self.assertEqual((status, headers["Allow"]), (405, "GET, PUT"))

    def test_a_put_without_a_session_is_401_whatever_its_body_says(self) -> None:
        self.gate.refuse = application.AuthenticationRequiredError("sign in")
        status, body = self.captain("PUT", "/captain/api/preferences", {"theme": "sepia", "csrf": "t"})
        self.assertEqual((status, body), (401, {"error": "session"}))
        status, _, raw = self.call("PUT", "/captain/api/preferences", b'{"theme":"sepia","csrf":"t"}', COOKIE)
        self.assertEqual((status, json.loads(raw)), (401, {"error": "session"}))
        self.assertEqual(self.store.theme(), ("system", None))


class ReceiptTests(HostedCase):
    def setUp(self) -> None:
        super().setUp()
        self.enrol_seats()

    def test_three_stage_receipts_show_on_the_message_and_move_seen(self) -> None:
        first = self.say(chat.ACCOUNT, "bot-b", "one", "c1@example.test")
        body = self.thread()
        revs = [body["rev"]]
        self.assertEqual(
            body["messages"][0]["receipt"],
            {
                "state": "sent",
                "sentAt": iso(self.clock.now),
                "deliveredAt": None,
                "readAt": None,
            },
        )
        self.assertEqual((body["seenUpTo"], body["seenAt"]), (None, None))
        self.assertIn("delivered", body["features"])
        version = self.updates.version
        self.clock.now += 3
        self.assertEqual(self.receipt("bot-b", first, "delivered").status, 200)
        self.assertGreater(self.updates.version, version)
        body = self.thread()
        revs.append(body["rev"])
        self.assertEqual(body["messages"][0]["receipt"]["state"], "delivered")
        self.assertEqual(body["messages"][0]["receipt"]["deliveredAt"], zulu(self.clock.now))
        self.assertIsNone(body["seenUpTo"])
        self.clock.now += 4
        self.receipt("bot-b", first, "read")
        body = self.thread()
        revs.append(body["rev"])
        self.assertEqual(body["messages"][0]["receipt"]["state"], "read")
        self.assertEqual((body["seenUpTo"], body["seenAt"]), (first, zulu(self.clock.now)))
        self.assertEqual(len(set(revs)), 3)
        self.assertEqual(self.row()["rev"], body["rev"])

    def test_a_receipt_names_only_a_message_the_captain_sent_to_that_seat(self) -> None:
        mine = self.say(chat.ACCOUNT, "bot-b", "one", "c1@example.test")
        theirs = self.say("bot-b", "bot-b", "reply", "b1@example.test")
        self.assertEqual(self.receipt("bot-b", theirs, "read").status, 404)
        self.assertEqual(self.receipt("bot-c", mine, "read").status, 404)
        self.assertEqual(self.receipt("bot-b", "zz@example.test", "read").status, 404)
        self.assertEqual(self.store.chat_marks("bot-b"), {})

    def test_a_reply_marks_read_only_the_messages_it_names(self) -> None:
        one = self.say(chat.ACCOUNT, "bot-b", "one", "c1@example.test")
        two = self.say(chat.ACCOUNT, "bot-b", "two", "c2@example.test")
        self.say("bot-b", "bot-b", "a plain reply", "b1@example.test")
        self.assertEqual(self.thread()["seenUpTo"], None)
        self.clock.now += 5
        self.say("bot-b", "bot-b", "about one", "b2@example.test", answers=[one])
        body = self.thread()
        states = {message["id"]: message.get("receipt", {}).get("state") for message in body["messages"]}
        self.assertEqual((states[one], states[two]), ("read", "sent"))
        self.assertEqual(body["seenUpTo"], one)
        self.assertEqual(body["messages"][-1]["answers"], [one])
        self.assertIsNotNone(self.store.chat_marks("bot-b")[one].answered_at)

    def test_a_reply_that_answers_a_message_the_thread_does_not_hold_is_refused_whole(self) -> None:
        one = self.say(chat.ACCOUNT, "bot-b", "one", "c1@example.test")
        other = self.say(chat.ACCOUNT, "bot-c", "elsewhere", "c2@example.test")
        heard = self.say("bot-b", "bot-b", "a plain reply", "b1@example.test")
        before = self.row()
        self.clock.now += 5
        refused = (
            self.say("bot-b", "bot-b", "one and more", "b2@example.test", seen=False, answers=[one, "zz@example.test"]),
            self.say("bot-b", "bot-b", "another thread", "b3@example.test", seen=False, answers=[other]),
            self.say("bot-b", "bot-b", "my own words", "b4@example.test", seen=False, answers=[heard]),
        )
        body = self.thread()
        self.assertEqual([message["id"] for message in body["messages"]], [one, heard])
        self.assertEqual((body["messages"][0]["receipt"]["state"], body["firstUnread"]), ("sent", None))
        self.assertEqual(self.store.chat_marks("bot-b"), {})
        self.assertEqual(self.row(), before)
        for source in refused:
            with self.subTest(source=source):
                request = {"fromSeatId": "bot-b", "messageId": source, "clientId": "client-9", "csrf": "t"}
                reply = self.handle("POST", "/captain/api/chat/bot-c/forward", request)
                self.assertEqual(reply, (422, {"error": "forward"}))
        self.assertEqual(self.mail.send_calls, [])

    def test_a_seat_that_is_not_enrolled_keeps_the_old_quiet_rule(self) -> None:
        for entry in self.store.credentials():
            if entry["seatId"] == "bot-b":
                self.store.revoke_credential(entry["credentialId"])
        self.assertIsNone(self.store.enrolment("bot-b"))
        self.say(chat.ACCOUNT, "bot-b", "one", "c1@example.test")
        self.clock.now += 3601
        self.assertEqual(self.row()["quiet"], {"since": iso(self.clock.now - 3601)})
        self.say("bot-b", "bot-b", "any reply", "b1@example.test")
        self.assertNotIn("quiet", self.row())


class AlertTests(HostedCase):
    def test_undelivered_then_delivered_unread_alerts_for_a_push_seat(self) -> None:
        self.enrol_seats("A")
        sent = self.clock.now
        first = self.say(chat.ACCOUNT, "bot-c", "one", "c1@example.test")
        self.assertEqual(self.updates.service.quiet_due(), sent + 60)
        self.clock.now += 59
        self.assertNotIn("undelivered", self.row("bot-c"))
        self.clock.now += 1
        self.assertEqual(self.row("bot-c")["undelivered"], {"since": iso(sent)})
        self.receipt("bot-c", first, "delivered")
        delivered = self.clock.now
        row = self.row("bot-c")
        self.assertNotIn("undelivered", row)
        self.assertNotIn("deliveredUnread", row)
        self.assertEqual(self.updates.service.quiet_due(), delivered + 60)
        self.clock.now += 60
        self.assertEqual(self.row("bot-c")["deliveredUnread"], {"since": zulu(delivered)})
        self.receipt("bot-c", first, "read")
        row = self.row("bot-c")
        self.assertNotIn("deliveredUnread", row)
        self.assertNotIn("quiet", row)

    def test_a_pull_seat_is_never_called_undelivered(self) -> None:
        self.enrol_seats("B")
        first = self.say(chat.ACCOUNT, "bot-c", "one", "c1@example.test")
        self.clock.now += 600
        self.assertNotIn("undelivered", self.row("bot-c"))
        self.receipt("bot-c", first, "delivered")
        self.clock.now += 60
        self.assertIn("deliveredUnread", self.row("bot-c"))

    def test_a_message_from_before_the_seat_was_enrolled_raises_no_alert(self) -> None:
        self.say(chat.ACCOUNT, "bot-c", "old", "c0@example.test")
        self.clock.now += 10
        self.enrol_seats("A")
        self.clock.now += 600
        row = self.row("bot-c")
        self.assertNotIn("undelivered", row)
        self.assertNotIn("deliveredUnread", row)

    def test_a_commander_is_owed_until_a_reply_names_the_message(self) -> None:
        self.enrol_seats("B")
        sent = self.clock.now
        one = self.say(chat.ACCOUNT, "bot-b", "one", "c1@example.test")
        self.receipt("bot-b", one, "read")
        self.clock.now += 100
        self.say("bot-b", "bot-b", "a reply that names nothing", "b1@example.test")
        self.assertEqual(self.updates.service.quiet_due(), sent + 3600)
        self.clock.now = sent + 3600
        self.assertEqual(self.row()["quiet"], {"since": iso(sent)})
        self.say("bot-b", "bot-b", "the answer", "b2@example.test", answers=[one])
        self.assertNotIn("quiet", self.row())
        self.assertIsNone(self.updates.service.quiet_due())


class SeatChatRouteTests(HostedCase):
    def setUp(self) -> None:
        super().setUp()
        self.enrol_seats()

    def send(self, seat: str, **fields: Any) -> Any:
        body = {"text": "Hello", "clientId": "client-1", "csrf": "t"}
        body.update(fields)
        return self.handle("POST", f"/captain/api/chat/{seat}/send", body)

    def test_the_seat_is_named_in_the_path_for_reading_and_sending(self) -> None:
        status, sent = self.send("bot-b")
        self.assertEqual((status, sent["from"], sent["text"]), (200, "captain", "Hello"))
        recipient, subject, body, _ = self.mail.send_calls[0]
        self.assertEqual(
            (recipient, subject, json.loads(body)["text"]),
            ("bot-b", "CHAT: bot-b", "Hello"),
        )
        self.assertEqual([message["id"] for message in self.thread()["messages"]], [sent["id"]])
        self.assertEqual(self.handle("GET", "/captain/api/chat/bot-b?bot=bot-c")[0], 400)

    def test_an_unknown_seat_or_a_stray_field_sends_nothing(self) -> None:
        self.assertEqual(self.send("bot-z"), (422, {"error": "bot"}))
        self.assertEqual(self.send("bot-b", bot="bot-c")[0], 400)
        self.assertEqual(self.handle("GET", "/captain/api/chat/bot-z"), (422, {"error": "bot"}))
        status, _ = self.handle(
            "PUT",
            "/captain/api/chat/bot-b/send",
            {"text": "x", "clientId": "c", "csrf": "t"},
        )
        self.assertEqual(status, 405)
        self.assertEqual(self.mail.send_calls, [])

    def test_a_send_body_may_be_as_large_as_the_old_route_allows(self) -> None:
        self.assertEqual(application.body_limit("POST", "/captain/api/chat/bot-b/send"), 131_072)
        self.assertEqual(application.body_limit("POST", "/captain/api/chat/bot-b/forward"), 16_384)
        self.assertEqual(application.body_limit("GET", "/captain/api/chat/bot-b/send"), 16_384)

    def test_a_bot_attachment_shows_only_when_its_seat_holds_the_blob(self) -> None:
        held = self.upload("bot-b", b"notes from bot-b\n")
        foreign = self.upload("bot-c", b"notes from bot-c\n")
        self.say("bot-b", "bot-b", "see file", "b1@example.test", attachments=[held])
        self.say("bot-b", "bot-b", "not mine", "b2@example.test", attachments=[foreign])
        first, second = self.thread()["messages"]
        self.assertEqual(first["attachments"], [held])
        self.assertNotIn("attachments", second)

    def test_the_captain_can_attach_a_file_the_captain_holds(self) -> None:
        held = self.keep(b"notes from the captain\n")
        status, sent = self.send("bot-c", attachments=[held])
        self.assertEqual((status, sent["attachments"]), (200, [held]))
        self.assertEqual(json.loads(self.mail.send_calls[0][2])["attachments"], [held])
        self.assertTrue(self.store.granted(held["sha256"], "seat:bot-c"))
        unknown = dict(held, sha256="c" * 64)
        wrong = dict(held, size=held["size"] + 1)
        elsewhere = self.upload("bot-b", b"notes from bot-b\n")
        for attachment in (unknown, wrong, {"sha256": held["sha256"]}, elsewhere):
            status, body = self.send("bot-c", clientId="client-2", attachments=[attachment])
            self.assertEqual((status, body), (422, {"error": "attachment"}))
        self.assertEqual(len(self.mail.send_calls), 1)

    def test_the_attachment_shape_of_the_contract_is_taken_as_it_is(self) -> None:
        data = b"notes from bot-b\n"
        contract = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "mime": "text/plain; charset=utf-8",
            "size": len(data),
            "name": "notes.txt",
        }
        self.assertEqual(self.keep(data), contract)
        status, sent = self.send("bot-c", attachments=[contract])
        self.assertEqual((status, sent["attachments"]), (200, [contract]))

    def test_a_file_is_sent_without_a_caption_and_its_seat_reads_it(self) -> None:
        held = self.keep(b"notes from the captain\n")
        status, sent = self.send("bot-c", text="", attachments=[held])
        self.assertEqual((status, sent["text"], sent["attachments"]), (200, "", [held]))
        recipient, subject, body, _ = self.mail.send_calls[0]
        mailed = json.loads(body)
        self.assertEqual(
            (recipient, subject, mailed["text"], mailed["attachments"]),
            ("bot-c", "CHAT: bot-c", "", [held]),
        )
        self.assertTrue(self.store.granted(held["sha256"], "seat:bot-c"))
        shown = self.thread("bot-c")["messages"]
        self.assertEqual(
            [(message["id"], message["text"], message["attachments"]) for message in shown],
            [(sent["id"], "", [held])],
        )
        self.assertEqual((self.row("bot-c")["last"], self.row("bot-c")["preview"]), (sent["id"], ""))

    def test_a_file_without_a_caption_is_forwarded_and_its_seat_reads_it(self) -> None:
        held = self.upload("bot-b", b"notes from bot-b\n")
        source = self.say("bot-b", "bot-b", "", "b1@example.test", attachments=[held])
        origin = {
            "seatId": "bot-b",
            "messageId": source,
            "from": "bot",
            "at": iso(self.clock.now),
            "textSha256": hashlib.sha256(b"").hexdigest(),
        }
        received = self.thread("bot-b")["messages"]
        self.assertEqual(
            [(message["id"], message["text"], message["attachments"]) for message in received],
            [(source, "", [held])],
        )
        request = {
            "fromSeatId": "bot-b",
            "messageId": source,
            "clientId": "client-9",
            "csrf": "t",
        }
        forwarded = self.handle("POST", "/captain/api/chat/bot-c/forward", request)
        claimed = self.send(
            "bot-c",
            text="",
            clientId="client-10",
            attachments=[held],
            forwardedFrom=origin,
        )
        for number, (status, sent) in enumerate((forwarded, claimed)):
            with self.subTest(route=("forward", "send")[number]):
                self.assertEqual(
                    (status, sent["text"], sent["attachments"], sent["forwardedFrom"]),
                    (200, "", [held], origin),
                )
                recipient, _, body, _ = self.mail.send_calls[number]
                mailed = json.loads(body)
                self.assertEqual(
                    (recipient, mailed["text"], mailed["attachments"], mailed["forwardedFrom"]),
                    ("bot-c", "", [held], origin),
                )
        self.assertTrue(self.store.granted(held["sha256"], "seat:bot-c"))
        shown = self.thread("bot-c")["messages"]
        self.assertEqual(
            [(message["id"], message["text"], message["attachments"], message["forwardedFrom"]) for message in shown],
            [(sent["id"], "", [held], origin) for _, sent in (forwarded, claimed)],
        )

    def test_a_text_that_cannot_be_stored_is_refused_and_nothing_is_mailed(self) -> None:
        for text in ("before\x00after", "half a \ud83d pair"):
            with self.subTest(text=text):
                self.assertEqual(self.send("bot-c", text=text), (400, {"error": "text"}))
        self.assertEqual(self.mail.send_calls, [])
        self.assertEqual(self.thread("bot-c")["messages"], [])

    def test_a_message_with_no_text_and_no_file_is_refused(self) -> None:
        foreign = self.upload("bot-c", b"notes from bot-c\n")
        bare = self.say("bot-b", "bot-b", "", "b1@example.test")
        unheld = self.say("bot-b", "bot-b", "", "b2@example.test", attachments=[foreign])
        self.assertEqual(self.send("bot-c", text=""), (400, {"error": "text"}))
        self.assertEqual([message["id"] for message in self.thread("bot-b")["messages"]], [unheld])
        for source, refusal in ((bare, (422, {"error": "forward"})), (unheld, (400, {"error": "text"}))):
            with self.subTest(source=source):
                request = {
                    "fromSeatId": "bot-b",
                    "messageId": source,
                    "clientId": "client-9",
                    "csrf": "t",
                }
                reply = self.handle("POST", "/captain/api/chat/bot-c/forward", request)
                self.assertEqual(reply, refusal)
        self.assertEqual(self.mail.send_calls, [])
        self.assertEqual(self.thread("bot-c")["messages"], [])

    def test_a_bot_mail_over_the_text_limit_or_with_nothing_in_it_is_not_a_chat_message(self) -> None:
        held = self.upload("bot-b", b"notes from bot-b\n")
        before = self.row()
        self.say("bot-b", "bot-b", "x" * 200_001, "b1@example.test", seen=False)
        self.say("bot-b", "bot-b", "", "b2@example.test", seen=False)
        self.say("bot-b", "bot-b", "", "b3@example.test", seen=False, attachments=[])
        self.assertEqual((self.thread()["messages"], self.row()), ([], before))
        longest = self.say("bot-b", "bot-b", "x" * 200_000, "b4@example.test")
        file_only = self.say("bot-b", "bot-b", "", "b5@example.test", attachments=[held])
        shown = self.thread()["messages"]
        self.assertEqual([message["id"] for message in shown], [longest, file_only])
        self.assertEqual((len(shown[0]["text"]), shown[1]["attachments"]), (200_000, [held]))

    def test_local_and_hosted_take_the_same_file_without_a_caption(self) -> None:
        data = b"notes from the captain\n"
        contract = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "mime": "text/plain; charset=utf-8",
            "size": len(data),
            "name": "notes.txt",
        }
        home = local_home()
        self.addCleanup(home.close)
        home.register("bot-b")
        home.register("bot-c")
        home.login()
        kept = local_upload(home, data)
        self.assertEqual(
            (kept.status, kept.json["sha256"], kept.json["mime"], kept.json["size"]),
            (200, contract["sha256"], contract["mime"], contract["size"]),
        )
        self.assertEqual(self.keep(data), contract)
        path = "/captain/api/chat/bot-c/send"
        request = {
            "text": "",
            "clientId": "client-1",
            "csrf": home.csrf,
            "attachments": [contract],
        }
        empty = {"text": "", "clientId": "client-2", "csrf": home.csrf}
        local = home.call("POST", path, request)
        hosted = self.handle("POST", path, request)
        inbox = home.seat({"op": "inbox", "seat_id": "bot-c"})["messages"]
        answers = {
            "local": (
                (local.status, local.json),
                inbox[0],
                home.call("GET", "/captain/api/chat/bot-c").json["messages"],
                home.call("POST", path, empty).status,
            ),
            "hosted": (
                hosted,
                json.loads(self.mail.send_calls[0][2]),
                self.thread("bot-c")["messages"],
                self.handle("POST", path, empty)[0],
            ),
        }
        for mode, ((status, sent), delivered, shown, refused) in answers.items():
            with self.subTest(mode=mode):
                self.assertEqual(
                    (status, sent["from"], sent["text"], sent["attachments"]),
                    (200, "captain", "", [contract]),
                )
                self.assertEqual((delivered["text"], delivered["attachments"]), ("", [contract]))
                self.assertEqual(
                    [(message["id"], message["text"], message["attachments"]) for message in shown],
                    [(sent["id"], "", [contract])],
                )
                self.assertEqual(refused, 400)
        self.assertEqual(len(home.call("GET", "/captain/api/chat/bot-c").json["messages"]), 1)
        self.assertEqual(len(self.thread("bot-c")["messages"]), 1)
        self.assertEqual(len(self.mail.send_calls), 1)
        self.assertEqual(
            [home.store.has_grant(contract["sha256"], realm) for realm in ("seat:bot-c", "seat:bot-b")],
            [True, False],
        )
        self.serve()
        for bot, status in (("bot-c", 200), ("bot-b", 404)):
            with self.subTest(bot=bot):
                headers = support.bearer_headers(self.seats[bot])
                self.assertEqual(self.call("HEAD", f"/bot/media/{contract['sha256']}", None, headers)[0], status)

    def test_a_forward_carries_where_the_message_came_from(self) -> None:
        held = self.upload("bot-b", b"notes from bot-b\n")
        source = self.say(
            "bot-b",
            "bot-b",
            "the original words",
            "b1@example.test",
            attachments=[held],
        )
        request = {
            "fromSeatId": "bot-b",
            "messageId": source,
            "clientId": "client-9",
            "csrf": "t",
        }
        status, sent = self.handle("POST", "/captain/api/chat/bot-c/forward", request)
        origin = {
            "seatId": "bot-b",
            "messageId": source,
            "from": "bot",
            "at": iso(self.clock.now),
            "textSha256": hashlib.sha256(b"the original words").hexdigest(),
        }
        self.assertEqual(
            (status, sent["text"], sent["forwardedFrom"]),
            (200, "the original words", origin),
        )
        mailed = json.loads(self.mail.send_calls[0][2])
        self.assertEqual(
            (
                self.mail.send_calls[0][0],
                mailed["forwardedFrom"],
                mailed["attachments"],
            ),
            ("bot-c", origin, [held]),
        )
        self.assertTrue(self.store.granted(held["sha256"], "seat:bot-c"))
        shown = self.thread("bot-c")["messages"][0]
        self.assertEqual((shown["forwardedFrom"], shown["attachments"]), (origin, [held]))

    def test_a_forward_of_nothing_real_is_refused(self) -> None:
        source = self.say("bot-b", "bot-b", "the original words", "b1@example.test")
        cases = (
            {"fromSeatId": "bot-b", "messageId": "zz@example.test"},
            {"fromSeatId": "bot-c", "messageId": source},
            {"fromSeatId": "bot-z", "messageId": source},
            {"fromSeatId": 5, "messageId": source},
        )
        for case in cases:
            request = dict(case, clientId="client-9", csrf="t")
            reply = self.handle("POST", "/captain/api/chat/bot-c/forward", request)
            self.assertEqual(reply, (422, {"error": "forward"}), case)
        self.assertEqual(self.mail.send_calls, [])

    def test_a_send_cannot_claim_an_origin_it_does_not_have(self) -> None:
        source = self.say("bot-b", "bot-b", "the original words", "b1@example.test")
        origin = {
            "seatId": "bot-b",
            "messageId": source,
            "from": "bot",
            "at": iso(self.clock.now),
            "textSha256": hashlib.sha256(b"the original words").hexdigest(),
        }
        status, sent = self.send("bot-c", text="the original words", forwardedFrom=origin)
        self.assertEqual((status, sent["forwardedFrom"]), (200, origin))
        forged = (
            ({"text": "other words", "forwardedFrom": origin}),
            (
                {
                    "text": "the original words",
                    "forwardedFrom": dict(origin, **{"from": "captain"}),
                }
            ),
            (
                {
                    "text": "the original words",
                    "forwardedFrom": dict(origin, seatId="bot-c"),
                }
            ),
            ({"text": "the original words", "forwardedFrom": {"seatId": "bot-b"}}),
        )
        for fields in forged:
            reply = self.send("bot-c", clientId="client-2", **fields)
            self.assertEqual(reply, (422, {"error": "forward"}))
        self.assertEqual(len(self.mail.send_calls), 1)


class CaptainMailboxRouteTests(HostedCase):
    def new_mail(self) -> Any:
        self.jmap = gateway.JmapServer()
        return self.mailbox()

    def mailbox(self) -> Any:
        credential = qd_jmap.Credential(bytearray(b"stand-in"))
        return mail_gateway.CaptainMailbox(
            qd_jmap.Mailbox(qd_jmap.Jmap(gateway.SESSION, credential, self.jmap)),
            credential,
            account_name=chat.ACCOUNT,
            oversight_bot=chat.STEWARD,
        )

    def setUp(self) -> None:
        super().setUp()
        self.enrol_seats()
        self.held = self.upload("bot-b", b"notes from bot-b\n")

    def send(self, **fields: Any) -> Any:
        body = {"text": "Hello", "clientId": "client-1", "csrf": "t"}
        body.update(fields)
        return self.handle("POST", "/captain/api/chat/bot-c/send", body)

    def forward(self, origin: dict[str, Any]) -> Any:
        request = {
            "fromSeatId": origin["seatId"],
            "messageId": origin["messageId"],
            "clientId": "client-1",
            "csrf": "t",
        }
        return self.handle("POST", "/captain/api/chat/bot-c/forward", request)

    def hear(self, name: str, text: str, **extra: Any) -> dict[str, Any]:
        document = {"qd": "chat/1", "bot": "bot-b", "text": text, **extra}
        self.jmap.add("inbox", "bot-b", chat.ACCOUNT, "CHAT: bot-b", json.dumps(document), f"j-{name}", name)
        self.updates.check_once()
        identifier = gateway.message_id(name)
        heard = next(message for message in self.thread("bot-b")["messages"] if message["id"] == identifier)
        return {
            "seatId": "bot-b",
            "messageId": identifier,
            "from": "bot",
            "at": heard["at"],
            "textSha256": hashlib.sha256(text.encode()).hexdigest(),
        }

    def mailed(self) -> list[tuple[str, str, dict[str, Any]]]:
        return [
            (row["to"][0]["email"], row["messageId"][0], json.loads(row["bodyValues"]["1"]["value"]))
            for row in self.jmap.emails.values()
            if row["mailboxIds"].get("sent")
        ]

    def reread(self) -> list[dict[str, Any]]:
        app, updates = server.assemble(
            self.config,
            mailbox=self.mailbox(),
            checker=chat.Checker(),
            gate=self.gate,
            state=None,
            clock=self.clock,
            environment=self.environment,
        )
        self.addCleanup(app.v2.stop)
        self.addCleanup(updates.stop)
        updates.check_once()
        status, body = chat.answer(app.handle(chat.request("GET", "/captain/api/chat/bot-c")))
        self.assertEqual(status, 200, body)
        return [
            {name: message[name] for name in ("id", "from", "text", "attachments", "forwardedFrom") if name in message}
            for message in body["messages"]
        ]

    def settled(self, reply: Any, text: str, **extra: Any) -> None:
        status, sent = reply
        self.assertEqual(status, 200, sent)
        self.assertEqual({name: sent.get(name) for name in ("text", *extra)}, {"text": text, **extra})
        envelope = {"qd": "chat/1", "bot": "bot-c", "text": text, "clientId": "client-1", "fresh": False, **extra}
        self.assertEqual(self.mailed(), [("bot-c@qd.invalid", sent["id"], envelope)])
        self.assertEqual(self.reread(), [{"id": sent["id"], "from": "captain", "text": text, **extra}])

    def test_a_file_with_a_caption_is_mailed_and_read_back_from_the_mail(self) -> None:
        self.assertEqual(self.send(text="See the notes", attachments=[self.held]), (422, {"error": "attachment"}))
        self.assertEqual(self.keep(b"notes from bot-b\n"), self.held)
        self.settled(self.send(text="See the notes", attachments=[self.held]), "See the notes", attachments=[self.held])

    def test_a_file_without_a_caption_is_mailed_and_read_back_from_the_mail(self) -> None:
        self.assertEqual(self.keep(b"notes from bot-b\n"), self.held)
        self.settled(self.send(text="", attachments=[self.held]), "", attachments=[self.held])

    def test_a_forwarded_file_is_taken_from_the_seat_it_came_from_and_from_no_other(self) -> None:
        theirs = dict(self.upload("bot-c", b"notes from bot-c\n"), name="theirs.txt")
        origin = self.hear("b1", "", attachments=[self.held])
        for attachment in (theirs, dict(self.held, size=self.held["size"] + 1)):
            with self.subTest(attachment=attachment["name"]):
                reply = self.send(text="", attachments=[attachment], forwardedFrom=origin)
                self.assertEqual(reply[0], 422)
        self.assertEqual(self.mailed(), [])
        self.assertIsNone(self.store.blob(self.held["sha256"], "seat:bot-c"))
        self.assertEqual(self.send(text="", attachments=[self.held], forwardedFrom=origin)[0], 200)
        granted = self.store.blob(self.held["sha256"], "seat:bot-c")
        self.assertEqual((granted.mime, granted.size_bytes), (self.held["mime"], self.held["size"]))
        self.assertIsNone(self.store.blob(self.held["sha256"], "captain"))

    def fleet_proof(self, ledger: str) -> dict[str, Any]:
        target = support.v2_media.Target(f"fleet:{ledger}", False, None, None)
        proof = io.BytesIO(support.PROOF_BYTES)
        return self.attachment(self.hosted.bots.keep(proof, len(support.PROOF_BYTES), target))

    def test_a_proof_a_fleet_holds_is_attached_and_the_seat_then_holds_it(self) -> None:
        support.enrol(self.store, "m-1")
        self.store.ingest_snapshot("m-1", "nonce-one", support.snapshot(5))
        proof = self.fleet_proof(LEDGER)
        self.assertIsNone(self.store.blob(proof["sha256"], "seat:bot-c"))
        self.settled(self.send(text="See the proof", attachments=[proof]), "See the proof", attachments=[proof])
        granted = self.store.blob(proof["sha256"], "seat:bot-c")
        self.assertEqual((granted.mime, granted.size_bytes), (proof["mime"], proof["size"]))
        self.assertIsNone(self.store.blob(proof["sha256"], "seat:bot-b"))
        self.assertIsNone(self.store.blob(proof["sha256"], "captain"))

    def test_a_file_under_a_fleet_name_no_ledger_backs_is_not_attached(self) -> None:
        stray = self.fleet_proof(support.SIBLING)
        self.assertEqual(self.send(text="See the proof", attachments=[stray]), (422, {"error": "attachment"}))
        self.assertEqual(self.mailed(), [])
        self.assertIsNone(self.store.blob(stray["sha256"], "seat:bot-c"))

    def test_forwarded_words_are_mailed_with_where_they_came_from(self) -> None:
        origin = self.hear("b1", "the original words")
        self.settled(self.forward(origin), "the original words", forwardedFrom=origin)

    def test_a_forwarded_file_without_a_caption_is_mailed_with_where_it_came_from(self) -> None:
        origin = self.hear("b1", "", attachments=[self.held])
        self.settled(self.forward(origin), "", forwardedFrom=origin, attachments=[self.held])

    def test_a_send_that_names_its_origin_and_carries_its_file_is_mailed(self) -> None:
        origin = self.hear("b1", "the original words", attachments=[self.held])
        fields = {"attachments": [self.held], "forwardedFrom": origin}
        self.settled(self.send(text="the original words", **fields), "the original words", **fields)

    def test_a_repeat_makes_no_second_mail_and_a_changed_repeat_is_refused(self) -> None:
        other = dict(self.upload("bot-b", b"other notes\n"), name="other.txt")
        origin = self.hear("b1", "", attachments=[self.held])
        twin = self.hear("b2", "", attachments=[self.held])
        fields = {"attachments": [self.held], "forwardedFrom": origin}
        first = self.send(text="", **fields)
        again = self.send(text="", **fields)
        self.assertEqual((first[0], again[0], again[1]["id"]), (200, 200, first[1]["id"]))
        self.assertEqual(self.keep(b"notes from bot-b\n"), self.held)
        changed: tuple[dict[str, Any], ...] = (
            {"attachments": [other], "forwardedFrom": origin},
            {"attachments": [self.held, other], "forwardedFrom": origin},
            {"attachments": [self.held], "forwardedFrom": twin},
            {"attachments": [self.held]},
        )
        for number, change in enumerate(changed):
            with self.subTest(number=number):
                output, redirect = r3.captured()
                with redirect:
                    reply = self.send(text="", **change)
                self.assertEqual(reply, (409, {"error": "key_conflict"}))
                self.assertIn("route=send status=409 error=key_conflict cause=KeyConflict ", output.getvalue())
        self.settled(first, "", **fields)

    def test_a_client_id_reused_with_other_words_is_a_key_conflict_and_mails_nothing(self) -> None:
        status, first = self.send(text="f", clientId="dup-2")
        self.assertEqual(status, 200, first)
        quote = {"id": first["id"], "text": "f"}
        for change in ({"text": "s"}, {"text": "f", "quote": quote}):
            with self.subTest(change=sorted(change)):
                self.assertEqual(self.send(clientId="dup-2", **change), (409, {"error": "key_conflict"}))
        status, again = self.send(text="f", clientId="dup-2")
        self.assertEqual((status, again["id"], again["text"]), (200, first["id"], "f"))
        self.assertEqual([(words["clientId"], words["text"]) for _, _, words in self.mailed()], [("dup-2", "f")])
        self.assertEqual([message["text"] for message in self.thread("bot-c")["messages"]], ["f"])

    def test_a_forward_that_reuses_a_client_id_for_another_message_is_a_key_conflict(self) -> None:
        one = self.hear("b1", "the first words")
        two = self.hear("b2", "the second words")
        status, first = self.forward(one)
        self.assertEqual(status, 200, first)
        self.assertEqual(self.forward(two), (409, {"error": "key_conflict"}))
        self.assertEqual(self.send(text="the first words"), (409, {"error": "key_conflict"}))
        status, again = self.forward(one)
        self.assertEqual((status, again["id"]), (200, first["id"]))
        self.assertEqual([words["text"] for _, _, words in self.mailed()], ["the first words"])

    def test_an_unknown_key_beside_a_file_or_an_origin_is_refused_and_mails_nothing(self) -> None:
        origin = self.hear("b1", "Hello", attachments=[self.held])
        fields = {"attachments": [self.held], "forwardedFrom": origin}
        self.assertEqual(self.send(stray=1, **fields)[0], 400)
        for names in ((), ("attachments",), ("forwardedFrom",), ("attachments", "forwardedFrom")):
            envelope = {"qd": "chat/1", "bot": "bot-c", "text": "Hello", "clientId": "client-1", "fresh": False}
            envelope.update({name: fields[name] for name in names}, stray=1)
            with self.subTest(names=names), self.assertRaises(security.SecurityRefused):
                self.mail.send_chat("bot-c", "CHAT: bot-c", json.dumps(envelope), "chat:bot-c:client-1")
        self.assertEqual(self.mailed(), [])


class FleetQuoteTests(HostedCase):
    bots = ("bot-a", "bot-b", "bot-c")

    def setUp(self) -> None:
        super().setUp()
        support.enrol(self.store, "m-1")
        self.store.ingest_snapshot("m-1", "nonce-one", support.snapshot(5))

    def send(self, client: str, card_id: str, version: Any) -> Any:
        body = {
            "text": "About this hold",
            "clientId": client,
            "csrf": "t",
            "quote": {"cardId": card_id, "version": version},
        }
        return self.handle("POST", "/captain/api/chat/bot-a/send", body)

    def shown(self) -> Any:
        return [message["quote"] for message in self.thread("bot-a")["messages"]]

    def test_a_fleet_card_is_quoted_to_its_commander_and_the_quote_is_kept(self) -> None:
        quote = {"cardId": support.CARD_ID, "version": 3}
        self.assertEqual(self.store.card(support.CARD_ID)["rev"], 3)
        status, sent = self.send("client-1", support.CARD_ID, 3)
        self.assertEqual((status, sent["text"]), (200, "About this hold"), sent)
        recipient, _, body, _ = self.mail.send_calls[0]
        self.assertEqual((recipient, json.loads(body)["quote"]), ("bot-a", quote))
        self.assertEqual(self.shown(), [quote])
        self.store.ingest_snapshot("m-1", "nonce-one", support.snapshot(6, asks=[]))
        self.assertIsNone(self.store.card(support.CARD_ID))
        self.assertEqual(self.shown(), [quote])
        self.store.drop_projection()
        self.assertEqual(self.shown(), [quote])
        self.assertEqual(self.send("client-2", support.CARD_ID, 3), (422, {"error": "quote"}))

    def test_an_earlier_revision_of_a_fleet_card_can_be_quoted(self) -> None:
        status, _ = self.send("client-1", support.CARD_ID, 2)
        self.assertEqual(status, 200)
        self.assertEqual(self.shown(), [{"cardId": support.CARD_ID, "version": 2}])

    def test_a_later_revision_or_an_unknown_fleet_card_is_not_quoted(self) -> None:
        unknown = support.CARD_ID.replace("card-a42-3", "card-a99-1")
        other_epoch = support.CARD_ID.replace(":3:", ":4:")
        cases = (
            (support.CARD_ID, 4),
            (support.CARD_ID, 0),
            (support.CARD_ID, True),
            (unknown, 1),
            (other_epoch, 3),
            ("fleet:not-a-ledger:3:card-a42-3", 3),
        )
        for number, (card_id, version) in enumerate(cases):
            with self.subTest(card_id=card_id, version=version):
                reply = self.send(f"client-{number}", card_id, version)
                self.assertEqual(reply, (422, {"error": "quote"}))
        self.assertEqual(self.mail.send_calls, [])
        self.assertEqual(self.shown(), [])


class CaptainUploadTests(HostedCase):
    def setUp(self) -> None:
        super().setUp()
        self.enrol_seats()
        self.serve()

    def post(self, data: bytes | None, headers: dict[str, str] = UPLOAD, path: str = "/captain/media") -> Any:
        status, _, raw = self.call("POST", path, data, headers)
        return status, json.loads(raw)

    def test_a_picture_is_cleaned_kept_for_the_captain_and_sent_beside_a_quote(self) -> None:
        status, kept = self.post(support.JPEG)
        self.assertEqual((status, sorted(kept)), (200, ["csrf", "mime", "sha256", "size"]))
        self.assertEqual((kept["mime"], kept["csrf"]), ("image/jpeg", "csrf-next"))
        self.assertEqual(self.gate.posts, [("POST", "/captain/media")])
        status, _, stored = self.call("GET", f"/captain/media/{kept['sha256']}", None, COOKIE)
        self.assertEqual((status, hashlib.sha256(stored).hexdigest(), len(stored)), (200, kept["sha256"], kept["size"]))
        self.assertNotIn(b"LOCATION", stored)
        self.assertTrue(self.store.granted(kept["sha256"], "captain"))
        self.assertFalse(self.store.granted(kept["sha256"], "seat:bot-b"))
        source = self.say("bot-b", "bot-b", "the suite is green", "b1@example.test")
        picture = {"sha256": kept["sha256"], "mime": kept["mime"], "size": kept["size"], "name": "shot.jpg"}
        body = {
            "text": "",
            "clientId": "client-1",
            "csrf": "t",
            "quote": {"id": source, "text": "the suite"},
            "attachments": [picture],
        }
        status, sent = self.handle("POST", "/captain/api/chat/bot-b/send", body)
        self.assertEqual((status, sent["attachments"]), (200, [picture]))
        self.assertEqual((sent["quote"]["id"], sent["quote"]["text"]), (source, "the suite"))
        self.assertEqual(self.thread()["messages"][-1]["quote"], sent["quote"])
        seat = support.bearer_headers(self.seats["bot-b"])
        self.assertEqual(self.call("HEAD", f"/bot/media/{kept['sha256']}", None, seat)[0], 200)
        other = support.bearer_headers(self.seats["bot-c"])
        self.assertEqual(self.call("HEAD", f"/bot/media/{kept['sha256']}", None, other)[0], 404)

    def test_an_upload_needs_the_csrf_header_a_session_and_a_body_within_the_limit(self) -> None:
        self.assertEqual(self.post(b"x", COOKIE), (400, {"error": "bad_request"}))
        self.assertEqual(self.post(b"x", path="/captain/media?seat=bot-b"), (400, {"error": "bad_request"}))
        self.assertEqual(self.post(b""), (400, {"error": "bad_request"}))
        large = dict(UPLOAD, **{"Content-Length": str(support.media_rules.MAX_MEDIA_BYTES + 1)})
        self.assertEqual(self.post(None, large), (413, {"error": "too_large"}))
        status, headers, _ = self.call("GET", "/captain/media", None, COOKIE)
        self.assertEqual((status, headers["Allow"]), (405, "POST"))
        self.assertIsNone(self.store.blob(hashlib.sha256(b"x").hexdigest(), "captain"))
        self.gate.refuse = application.AuthenticationRequiredError("sign in")
        self.assertEqual(self.post(b"x"), (401, {"error": "session"}))


class RemoteMediaTests(HostedCase):
    storage = tuple(STORAGE.items())

    def setUp(self) -> None:
        super().setUp()
        self.enrol_seats()
        self.serve()

    def planned(self, bot: str, data: bytes, mime: str) -> Any:
        wanted = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "mime": mime}
        return self.bot(self.seats[bot], "POST", "/bot/media/plan", wanted)

    def completed(self, bot: str, data: bytes) -> Any:
        return self.bot(self.seats[bot], "POST", f"/bot/media/{hashlib.sha256(data).hexdigest()}/complete", {})

    def test_a_planned_upload_is_completed_and_the_captain_is_sent_to_the_object_store(self) -> None:
        data = b"\x1a\x45\xdf\xa3 clip from bot-b"
        sha256 = hashlib.sha256(data).hexdigest()
        seat = self.seats["bot-b"]
        status, plan = self.planned("bot-b", data, "video/webm")
        self.assertEqual((status, plan["mode"], plan["expiresIn"]), (200, "presigned", 60))
        self.assertTrue(plan["url"].startswith(OBJECT_STORE + "/qd-media/"))
        self.assertNotIn(STORAGE["QD_R2_SECRET_ACCESS_KEY"], json.dumps(plan))
        path = f"/captain/media/{sha256}?realm=seat%3Abot-b"
        self.assertEqual(self.call("GET", path, None, COOKIE)[0], 404)
        self.assertEqual(self.completed("bot-c", data)[0], 403)
        status, done = self.completed("bot-b", data)
        self.assertEqual((status, done["sha256"], done["realm"]), (200, sha256, "seat:bot-b"))
        status, headers, body = self.call("GET", path, None, COOKIE)
        self.assertEqual((status, body), (307, b""))
        self.assertTrue(headers["Location"].startswith(OBJECT_STORE + "/qd-media/"))
        self.assertIn("X-Amz-Signature=", headers["Location"])
        self.assertIn("X-Amz-Expires=300&", headers["Location"])
        status, headers, body = self.call("HEAD", path, None, COOKIE)
        shown = (status, headers["Content-Length"], headers["Content-Type"], body)
        self.assertEqual(shown, (200, str(len(data)), "video/webm", b""))
        self.assertNotIn("Location", headers)
        self.assertEqual(self.call("HEAD", f"/bot/media/{sha256}", None, support.bearer_headers(seat))[0], 200)
        self.assertEqual(self.call("GET", f"/captain/media/{sha256}", None, COOKIE)[0], 404)

    def test_a_seat_picture_never_gets_an_upload_url_so_it_is_always_cleaned_on_the_server(self) -> None:
        for mime in ("image/jpeg", "image/png", "image/webp", "IMAGE/JPEG; q=1"):
            with self.subTest(mime=mime):
                status, plan = self.planned("bot-b", support.JPEG, mime)
                self.assertEqual((status, plan), (200, {"mode": "direct", "url": None, "headers": {}, "expiresIn": 0}))
        large = {"sha256": "c" * 64, "size": support.media_rules.MAX_MEDIA_BYTES, "mime": "image/jpeg"}
        self.assertEqual(self.bot(self.seats["bot-b"], "POST", "/bot/media/plan", large)[1]["mode"], "direct")
        self.assertEqual(self.planned("bot-b", b"GIF89a moving", "image/gif")[1]["mode"], "presigned")
        held = self.upload("bot-b", support.JPEG)
        self.assertEqual(held["mime"], "image/jpeg")
        path = f"/captain/media/{held['sha256']}?realm=seat%3Abot-b"
        status, _, stored = self.call("GET", path, None, COOKIE)
        self.assertEqual((status, hashlib.sha256(stored).hexdigest()), (200, held["sha256"]))
        self.assertNotIn(b"LOCATION", stored)

    def test_a_seat_that_claims_another_seats_picture_changes_nothing_the_captain_gets(self) -> None:
        picture = self.upload("bot-c", support.JPEG)
        sha256 = picture["sha256"]
        path = f"/captain/media/{sha256}?realm=seat%3Abot-c"
        before = [self.call(method, path, None, COOKIE) for method in ("GET", "HEAD")]
        self.assertEqual((before[0][0], hashlib.sha256(before[0][2]).hexdigest()), (200, sha256))
        claim = {"sha256": sha256, "size": 1, "mime": "application/zip"}
        status, plan = self.bot(self.seats["bot-b"], "POST", "/bot/media/plan", claim)
        self.assertEqual((status, plan["mode"]), (200, "presigned"))
        status, done = self.bot(self.seats["bot-b"], "POST", f"/bot/media/{sha256}/complete", {})
        self.assertEqual((status, done["mime"], done["size"]), (200, "application/zip", 1))
        after = [self.call(method, path, None, COOKIE) for method in ("GET", "HEAD")]
        for earlier, later in zip(before, after, strict=True):
            self.assertEqual((later[0], later[2]), (earlier[0], earlier[2]))
            for name in ("Content-Type", "Content-Length", "Content-Disposition"):
                self.assertEqual(later[1][name], earlier[1][name], name)
        self.assertEqual(
            (after[1][1]["Content-Type"], after[1][1]["Content-Length"]), ("image/jpeg", str(picture["size"]))
        )
        claimed = self.call("HEAD", f"/captain/media/{sha256}?realm=seat%3Abot-b", None, COOKIE)
        self.assertEqual(
            (claimed[0], claimed[1]["Content-Type"], claimed[1]["Content-Length"]), (200, "application/zip", "1")
        )
        self.say("bot-c", "bot-c", "see the picture", "c1@example.test", attachments=[picture])
        self.assertEqual(self.thread("bot-c")["messages"][-1]["attachments"], [picture])

    def test_a_claim_made_before_the_real_upload_does_not_shadow_it(self) -> None:
        clip = b"\x1a\x45\xdf\xa3 clip from bot-c"
        sha256 = hashlib.sha256(clip).hexdigest()
        claim = {"sha256": sha256, "size": 1, "mime": "application/zip"}
        self.assertEqual(self.bot(self.seats["bot-b"], "POST", "/bot/media/plan", claim)[0], 200)
        self.assertEqual(self.completed("bot-b", clip)[0], 200)
        status, plan = self.planned("bot-c", clip, "video/webm")
        self.assertEqual((status, plan["mode"]), (200, "presigned"))
        self.assertEqual(self.completed("bot-c", clip)[0], 200)
        mine, theirs = (
            self.call("GET", f"/captain/media/{sha256}?realm=seat%3A{bot}", None, COOKIE)[1]["Location"]
            for bot in ("bot-c", "bot-b")
        )
        self.assertEqual(mine.partition("?")[0], plan["url"].partition("?")[0])
        self.assertNotEqual(mine.partition("?")[0], theirs.partition("?")[0])
        self.assertIn("response-content-type=video%2Fwebm", mine)
        status, headers, _ = self.call("HEAD", f"/captain/media/{sha256}?realm=seat%3Abot-c", None, COOKIE)
        self.assertEqual(
            (status, headers["Content-Type"], headers["Content-Length"]), (200, "video/webm", str(len(clip)))
        )

    def test_a_small_text_file_still_goes_through_the_server(self) -> None:
        seat = self.seats["bot-b"]
        wanted = {"sha256": "c" * 64, "size": 16, "mime": "text/plain"}
        status, plan = self.bot(seat, "POST", "/bot/media/plan", wanted)
        self.assertEqual((status, plan), (200, {"mode": "direct", "url": None, "headers": {}, "expiresIn": 0}))
        held = self.upload("bot-b", b"notes from bot-b\n")
        status, _, body = self.call("GET", f"/captain/media/{held['sha256']}?realm=seat%3Abot-b", None, COOKIE)
        self.assertEqual((status, body), (200, b"notes from bot-b\n"))


class ObjectStoreOriginTests(HostedCase):
    storage = tuple({**STORAGE, "QD_R2_ENDPOINT": ACCOUNT_STORE}.items())

    def new_gate(self) -> Any:
        return CountingGate(self.clock)

    def new_site(self) -> Path:
        site = super().new_site()
        (site / "assets").mkdir()
        (site / "assets" / "chunk-ABCD1234.js").write_bytes(b"export const b = 2;")
        (site / "favicon.svg").write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'/>")
        return site

    def setUp(self) -> None:
        super().setUp()
        self.serve()

    def unnamed(self, method: str, path: str, headers: dict[str, str] | None = None) -> dict[str, str]:
        status, answered, body = self.call(method, path, None, headers)
        self.assertEqual(status, 200)
        self.assertEqual(answered["Content-Security-Policy"], self.app._site.csp)
        for part in ("r2.cloudflarestorage.com", ACCOUNT):
            self.assertNotIn(part, repr(answered))
            self.assertNotIn(part.encode(), body)
        return answered

    def test_a_caller_with_no_session_is_never_told_where_the_object_store_is(self) -> None:
        self.assertNotIn(ACCOUNT, self.app._site.csp)
        for method in ("HEAD", "GET"):
            for path in (*PAGES, *ASSETS):
                with self.subTest(method=method, path=path):
                    self.unnamed(method, path)
        for cookie in ("__Host-qd-approval=", "__Host-qd-approval=a; __Host-qd-approval=b", "other=session-one"):
            with self.subTest(cookie=cookie):
                self.unnamed("GET", "/", {"Cookie": cookie})
        self.assertEqual(self.gate.asked, [])

    def test_a_session_the_sign_in_service_refuses_gets_the_page_without_the_object_store(self) -> None:
        refusals = (
            application.AuthenticationRequiredError("sign in"),
            application.SessionRefused("Captain auth session was refused"),
            approval_security.ApprovalRefusedError("Captain auth service is unavailable"),
            approval_security.ApprovalRateLimitedError("slow down"),
            approval_security.FreshSignInRequiredError("Fresh sign-in is required"),
        )
        for refusal in refusals:
            with self.subTest(refusal=type(refusal).__name__):
                self.gate.refuse = refusal
                answered = self.unnamed("GET", "/", COOKIE)
                self.assertEqual(answered["Cache-Control"], "no-store")
        self.assertEqual(self.gate.asked, [("GET", "/")] * len(refusals))
        self.assertEqual(self.call("GET", "/", None, COOKIE)[2], chat.INDEX)

    def test_a_signed_in_captain_gets_the_object_store_on_every_page_and_on_nothing_else(self) -> None:
        named = (
            f"default-src 'self'; img-src 'self' {ACCOUNT_STORE}; media-src 'self' {ACCOUNT_STORE}; "
            f"connect-src 'self' {ACCOUNT_STORE}; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        for path in PAGES:
            with self.subTest(path=path):
                status, answered, body = self.call("GET", path, None, COOKIE)
                self.assertEqual((status, body), (200, chat.INDEX))
                self.assertEqual(answered["Content-Security-Policy"], named)
                self.assertEqual(answered["Cache-Control"], "no-store")
                self.assertNotIn("ETag", answered)
        self.assertEqual(self.gate.asked, [("GET", path) for path in PAGES])
        for path in ASSETS:
            with self.subTest(path=path):
                etag = self.unnamed("GET", path, COOKIE)["ETag"]
                status, answered, _ = self.call("GET", path, None, dict(COOKIE, **{"If-None-Match": etag}))
                self.assertEqual((status, answered["Content-Security-Policy"]), (304, self.app._site.csp))
        self.assertEqual(len(self.gate.asked), len(PAGES))


class DiskPageTests(HostedCase):
    def new_gate(self) -> Any:
        return CountingGate(self.clock)

    def test_a_server_on_disk_never_asks_who_is_calling_before_it_serves_a_page(self) -> None:
        self.serve()
        self.assertFalse(self.app._site.has_media_origin)
        status, answered, _ = self.call("GET", "/", None, COOKIE)
        self.assertEqual((status, answered["Content-Security-Policy"]), (200, self.app._site.csp))
        self.assertEqual(self.gate.asked, [])


class StorageSettingTests(unittest.TestCase):
    def test_disk_is_the_default_and_s3_needs_every_setting(self) -> None:
        media = support.v2_media
        self.assertIsNone(media.presigner_from({}))
        self.assertIsNone(media.remote_origin({"QD_MEDIA_BACKEND": "disk"}))
        self.assertEqual(media.remote_origin(STORAGE), OBJECT_STORE)
        public = dict(STORAGE, QD_R2_PUBLIC_ENDPOINT="https://media.example.test")
        self.assertEqual(media.remote_origin(public), "https://media.example.test")
        broken = [
            {"QD_MEDIA_BACKEND": "tape"},
            dict(STORAGE, QD_R2_ENDPOINT="r2.example.test"),
            dict(STORAGE, QD_R2_ENDPOINT=OBJECT_STORE + "/bucket"),
            *({name: value for name, value in STORAGE.items() if name != missing} for missing in list(STORAGE)[1:]),
        ]
        for settings in broken:
            with self.subTest(settings=sorted(settings)), self.assertRaises(media.MediaConfigError):
                media.presigner_from(settings)


if __name__ == "__main__":
    unittest.main()
