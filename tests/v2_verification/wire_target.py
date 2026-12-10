import http.client
import json
import os
import pathlib
import re
import socket
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import verification_contract as vc
from browser_surface import BrowserSurface
from verification_contract import JSON, Op, Reply

HERE = pathlib.Path(__file__).resolve().parent
WIRE_MAP_PATH = HERE / "wire_map.json"
WIRE_MAP_FORMAT = "v2-wire-map/2"
WIRE_CONFIG_FORMAT = "v2-wire-config/1"
CONTROL_HEADER = "X-Verify-Token"
CSRF_HEADER = "X-Csrf-Token"
CHUNK = 65536
CSRF_KEPT = 4
PAGE_LIMIT = 512
WRITES = ("POST", "PUT")
PLACEHOLDER = re.compile(r"\{([a-z0-9_]+)\}")
Body = bytes | Iterator[bytes] | None


class ControlPlane(Protocol):
    def reset(self, seed: int) -> None: ...

    def apply(self, op: Op) -> Reply | None: ...

    def observe(self) -> dict[str, JSON]: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class WireConfig:
    base_url: str
    name: str = "wire"
    credentials: dict[str, dict[str, str]] = field(default_factory=dict)
    socket_path: str = ""
    unix_peer: str = ""
    qd_command: tuple[str, ...] = ()
    qd_env: dict[str, str] = field(default_factory=dict)
    control_token: str = ""
    browser_command: tuple[str, ...] = ()
    settle_seconds: float = 0.0
    timeout: float = 15.0


def unsupported(reason: str) -> Reply:
    return Reply(0, "unsupported", {"reason": reason})


def text_map(value: JSON) -> dict[str, str]:
    return {name: item for name, item in vc.as_dict(value).items() if isinstance(item, str)}


def config_from_json(document: JSON, folder: pathlib.Path) -> WireConfig:
    record = vc.as_dict(document)
    base_url = record.get("base_url")
    if record.get("format") != WIRE_CONFIG_FORMAT or not isinstance(base_url, str):
        raise ValueError(f"a wire config needs format {WIRE_CONFIG_FORMAT} and a base_url")
    credentials = vc.as_dict(record.get("credentials"))
    listed = record.get("credentials_file")
    if isinstance(listed, str):
        loaded: JSON = json.loads((folder / listed).read_text(encoding="utf-8"))
        credentials = vc.as_dict(loaded)
    settle = record.get("settle_seconds")
    return WireConfig(
        base_url.rstrip("/"),
        vc.as_str(record.get("name"), "wire"),
        {actor: text_map(secret) for actor, secret in credentials.items()},
        vc.as_str(record.get("socket")),
        vc.as_str(record.get("unix_peer")),
        tuple(vc.strings(record.get("qd"))),
        text_map(record.get("qd_env")),
        vc.as_str(record.get("control_token")),
        tuple(vc.strings(record.get("browser"))),
        float(settle) if isinstance(settle, (int, float)) and not isinstance(settle, bool) else 0.0,
    )


def as_text(value: JSON) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def upload_chunks(op: Mapping[str, JSON], size: int) -> Iterator[bytes]:
    repeat = op.get("content_repeat")
    if not isinstance(repeat, dict):
        yield vc.content_bytes(op) or b""
        return
    unit = vc.as_str(repeat.get("unit")).encode("utf-8", "surrogatepass")
    block = unit * max(1, CHUNK // max(1, len(unit)))
    sent = 0
    while sent < size:
        piece = block[: size - sent]
        sent += len(piece)
        yield piece


def normal_quote(quote: JSON, seat: str) -> JSON:
    if not isinstance(quote, dict):
        return None
    if "cardId" in quote:
        return {"card_id": quote.get("cardId"), "version": quote.get("version")}
    sender = vc.CAPTAIN if quote.get("from") == vc.CAPTAIN else seat
    return {"msg_id": quote.get("id"), "sender": sender, "text": quote.get("text"), "at": quote.get("at")}


def normal_message(wire: Mapping[str, JSON], seat: str) -> dict[str, JSON]:
    return {
        "id": wire.get("id"),
        "sender": vc.CAPTAIN if wire.get("from") == vc.CAPTAIN else seat,
        "text": wire.get("text"),
        "clientId": wire.get("clientId"),
        "state": vc.as_str(vc.dig(wire.get("receipt"), "state")),
        "at": wire.get("at"),
        "quote": normal_quote(wire.get("quote"), seat),
        "attachments": [vc.as_dict(item).get("sha256") for item in vc.as_list(wire.get("attachments"))],
        "forwardedFrom": wire.get("forwardedFrom"),
        "answers": vc.jlist(vc.strings(wire.get("answers"))),
    }


def normal_thread(seat: str, messages: list[dict[str, JSON]]) -> dict[str, JSON]:
    answered = {msg_id for message in messages for msg_id in vc.strings(message.get("answers"))}
    owed = [message.get("id") for message in messages if message.get("sender") == vc.CAPTAIN]
    return {
        "seat": seat,
        "messages": vc.jlist(messages),
        "owed": [msg_id for msg_id in owed if msg_id not in answered],
    }


class Transport:
    def __init__(self, base_url: str, timeout: float) -> None:
        self._url = urllib.parse.urlsplit(base_url)
        self._timeout = timeout
        self._pool: list[http.client.HTTPConnection] = []
        self._lock = threading.Lock()

    @property
    def origin(self) -> str:
        return f"{self._url.scheme}://{self._url.netloc}"

    def _borrow(self) -> http.client.HTTPConnection:
        with self._lock:
            if self._pool:
                return self._pool.pop()
        host, port = self._url.hostname or "localhost", self._url.port
        secure = self._url.scheme == "https"
        opened = (http.client.HTTPSConnection if secure else http.client.HTTPConnection)(
            host, port, timeout=self._timeout
        )
        opened.connect()
        opened.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return opened

    def close(self) -> None:
        with self._lock:
            idle, self._pool = self._pool, []
        for connection in idle:
            connection.close()

    def _send(self, connection: http.client.HTTPConnection, method: str, path: str, headers: Mapping[str, str]) -> None:
        connection.putrequest(method, self._url.path.rstrip("/") + path, skip_accept_encoding=True)
        for name, value in headers.items():
            connection.putheader(name, value)
        connection.endheaders()

    def _stream(self, connection: http.client.HTTPConnection, pieces: Iterator[bytes]) -> bool:
        try:
            for piece in pieces:
                connection.send(piece)
        except OSError:
            return False
        return True

    def exchange(
        self, method: str, path: str, headers: Mapping[str, str], body: Body
    ) -> tuple[int, dict[str, str], bytes]:
        whole = body is None or isinstance(body, bytes)
        for attempt in range(2):
            connection = self._borrow()
            try:
                if body is None or isinstance(body, bytes):
                    try:
                        connection.request(method, self._url.path.rstrip("/") + path, body=body, headers=dict(headers))
                        reusable = True
                    except (BrokenPipeError, ConnectionResetError):
                        reusable = False
                else:
                    self._send(connection, method, path, headers)
                    reusable = self._stream(connection, body)
                response = connection.getresponse()
                found = {name.lower(): value for name, value in response.getheaders()}
                data = response.read()
            except (http.client.HTTPException, OSError) as error:
                connection.close()
                self.close()
                if attempt == 1 or not whole:
                    raise OSError(f"the target did not answer: {type(error).__name__}") from error
                continue
            if reusable and not response.will_close:
                with self._lock:
                    self._pool.append(connection)
            else:
                connection.close()
            return response.status, found, data
        raise OSError("the target did not answer")


class HttpControl:
    def __init__(self, transport: Transport, token: str, owned: frozenset[str]) -> None:
        self._transport = transport
        self._headers = {CONTROL_HEADER: token, "Content-Type": "application/json"}
        self._owned = owned

    def _call(self, path: str, payload: JSON) -> dict[str, JSON]:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        _, _, data = self._transport.exchange("GET" if payload is None else "POST", path, self._headers, body)
        return vc.parse_object(data) or {}

    def reset(self, seed: int) -> None:
        self._call("/__verify/reset", {"seed": seed})

    def apply(self, op: Op) -> Reply | None:
        if op.get("op") not in self._owned:
            return None
        return vc.reply_from_json(self._call("/__verify/op", op))

    def observe(self) -> dict[str, JSON]:
        return self._call("/__verify/observe", None)

    def close(self) -> None:
        return


class WireTarget:
    def __init__(
        self, config: WireConfig, wire_map: pathlib.Path = WIRE_MAP_PATH, control: ControlPlane | None = None
    ) -> None:
        loaded: JSON = json.loads(wire_map.read_text(encoding="utf-8"))
        table = vc.as_dict(loaded)
        if table.get("format") != WIRE_MAP_FORMAT:
            raise ValueError(f"{wire_map.name} is not a {WIRE_MAP_FORMAT} wire map")
        self._config = config
        self._routes = {name: vc.as_dict(route) for name, route in vc.as_dict(table.get("http")).items()}
        self._reply_names = text_map(table.get("reply_names"))
        self._health_flags = text_map(table.get("health_flags"))
        self._word_status = {
            word: status for word, status in vc.as_dict(table.get("word_status")).items() if isinstance(status, int)
        }
        self._prime = vc.as_str(self._routes.get(vc.as_str(table.get("csrf_prime")), {}).get("path"))
        self._unix_ops = frozenset(vc.strings(table.get("unix")))
        self._cli_ops = frozenset(vc.strings(table.get("cli")))
        self._browser_ops = frozenset(vc.strings(table.get("browser")))
        owned = frozenset(vc.strings(table.get("control")))
        self._known = frozenset(self._routes) | self._unix_ops | self._cli_ops | self._browser_ops | owned
        self._transport = Transport(config.base_url, config.timeout)
        self._control = control
        if control is None and config.control_token:
            self._control = HttpControl(self._transport, config.control_token, owned)
        self._csrf: dict[str, list[str]] = {}
        self._blobs: dict[str, tuple[str, int]] = {}
        self._realms: dict[str, str] = {}
        self._lock = threading.Lock()
        shown = config.credentials.get(vc.CAPTAIN, {})
        cookie = shown.get("browser_cookie") or shown.get("cookie", "")
        command = config.browser_command
        self._browser = BrowserSurface(command, config.base_url, cookie) if command else None

    @classmethod
    def from_config(cls, path: pathlib.Path) -> "WireTarget":
        loaded: JSON = json.loads(path.read_text(encoding="utf-8"))
        return cls(config_from_json(loaded, path.resolve().parent))

    @property
    def name(self) -> str:
        return self._config.name

    @property
    def parallel(self) -> bool:
        return True

    def close(self) -> None:
        self._transport.close()
        if self._browser is not None:
            self._browser.close()
        if self._control is not None:
            self._control.close()

    def reset(self, seed: int) -> None:
        if self._control is not None:
            self._control.reset(seed)
        with self._lock:
            self._csrf.clear()
            self._blobs.clear()
            self._realms.clear()
        if self._browser is not None:
            self._browser.close()

    def apply(self, op: Op) -> Reply:
        reply = self._answer(op)
        self._learn(op, reply)
        return reply

    def _answer(self, op: Op) -> Reply:
        kind = op.get("op")
        if not isinstance(kind, str) or kind not in self._known:
            return Reply(400, "unknown_op")
        if kind in self._browser_ops and self._browser is not None:
            return self._browser.request({**self._stored_in(op.get("sha256")), **op})
        answered = None if self._control is None else self._control.apply(op)
        if answered is not None:
            return answered
        route = self._routes.get(kind)
        if route is not None:
            return self._http(route, op)
        if kind in self._unix_ops:
            return self._unix(op)
        if kind in self._cli_ops:
            return self._cli(op)
        return unsupported(f"{kind} has no HTTP route and no control plane answered it")

    def _learn(self, op: Op, reply: Reply) -> None:
        if not reply.accepted:
            return
        kind, actor = op.get("op"), vc.actor_of(op)
        sha: JSON = None
        realm = ""
        if kind == "media_put" and actor != vc.CAPTAIN:
            sha, ledger = reply.body.get("sha256"), op.get("ledger")
            stated = reply.body.get("realm")
            if isinstance(stated, str):
                realm = stated
            elif vc.machine_of(actor) is None:
                realm = vc.realm_of(actor)
            elif isinstance(ledger, str):
                realm = vc.fleet_realm(ledger)
        elif kind == "web_fetch_proof" and reply.code == "applied":
            sha = op.get("proof_sha256")
            realm = vc.fleet_realm(vc.as_str(op.get("ask_key")).split(":", 1)[0])
        if isinstance(sha, str) and realm:
            with self._lock:
                self._realms.setdefault(sha, realm)

    def _stored_in(self, sha: JSON) -> dict[str, str]:
        with self._lock:
            realm = self._realms.get(sha) if isinstance(sha, str) else None
        return {} if realm is None else {"realm": realm}

    def observe(self) -> dict[str, JSON]:
        if self._config.settle_seconds > 0:
            time.sleep(self._config.settle_seconds)
        seen = {} if self._control is None else self._control.observe()
        snapshots, local = vc.as_dict(seen.get("snapshots")), vc.as_dict(seen.get("local"))
        meta = self.apply({"op": "meta", "actor": vc.CAPTAIN}).body
        listed = self.apply({"op": "fleets", "actor": vc.CAPTAIN}).body
        rows = vc.as_list(self.apply({"op": "chats", "actor": vc.CAPTAIN}).body.get("rows"))
        flags = {vc.as_str(vc.dig(row, "bot", "id")): vc.as_dict(row) for row in rows}
        ledgers: list[JSON] = [
            {
                "ledgerId": vc.as_dict(ledger).get("ledgerId"),
                "machineUid": vc.as_dict(machine).get("machineUid"),
                "ledgerState": vc.as_dict(ledger).get("ledgerState"),
                "fleet": vc.as_dict(ledger).get("fleet"),
                "epoch": vc.as_dict(ledger).get("epoch"),
                "seq": vc.as_dict(ledger).get("seq"),
                "snapshot": snapshots.get(vc.as_str(vc.as_dict(ledger).get("ledgerId"))),
            }
            for machine in vc.as_list(meta.get("machines"))
            for ledger in vc.as_list(vc.as_dict(machine).get("ledgers"))
        ]
        threads: dict[str, JSON] = {}
        for seat in vc.SEATS:
            thread = self.apply({"op": "chat_read", "actor": vc.CAPTAIN, "seat": seat}).body
            raised: list[JSON] = [
                {"kind": kind, "since": vc.dig(flags.get(seat, {}).get(name), "since")}
                for name, kind in self._health_flags.items()
                if name in flags.get(seat, {})
            ]
            threads[seat] = {**thread, "health": [*vc.as_list(vc.dig(local, "seats", seat, "health")), *raised]}
        return {
            "clock": vc.as_int(seen.get("clock"), int(time.time())),
            "meta": meta,
            "fleets": {"ledgers": ledgers, "cards": listed.get("cards"), "queue": listed.get("queue")},
            "threads": threads,
            "theme": vc.dig(meta, "preferences", "theme"),
            "local": local,
        }

    def _auth(self, actor: str) -> dict[str, str]:
        secret = self._config.credentials.get(actor, {})
        headers: dict[str, str] = {}
        if "cookie" in secret:
            headers["Cookie"] = secret["cookie"]
        if "bearer" in secret:
            headers["Authorization"] = f"Bearer {secret['bearer']}"
        return headers

    def _take_csrf(self, actor: str) -> str:
        if "cookie" not in self._config.credentials.get(actor, {}) or not self._prime:
            return ""
        with self._lock:
            words = self._csrf.get(actor)
            if words:
                return words.pop()
        _, _, data = self._transport.exchange("GET", self._prime, self._auth(actor), None)
        return vc.as_str((vc.parse_object(data) or {}).get("csrf"))

    def _keep_csrf(self, actor: str, word: str) -> None:
        with self._lock:
            words = self._csrf.setdefault(actor, [])
            words.append(word)
            del words[:-CSRF_KEPT]

    def _attachment(self, actor: str, item: JSON) -> JSON:
        if not isinstance(item, str):
            return item
        with self._lock:
            known = self._blobs.get(item)
        if known is None:
            path = "/captain/media/" + urllib.parse.quote(item, safe="", errors="surrogatepass")
            named = self._stored_in(item)
            if named:
                path += "?" + urllib.parse.urlencode(named)
            status, headers, _ = self._transport.exchange("HEAD", path, self._auth(actor), None)
            length = headers.get("content-length", "")
            known = (headers.get("content-type", vc.OCTETS), int(length) if length.isdigit() else 0)
            if status != 200:
                known = (vc.OCTETS, 0)
        return {"sha256": item, "mime": known[0], "size": known[1], "name": f"file-{item[:12]}"}

    def _payload(self, route: Mapping[str, JSON], op: Op, used: set[str], actor: str) -> dict[str, JSON]:
        names = text_map(route.get("body"))
        nested = vc.as_dict(route.get("nested"))
        payload: dict[str, JSON] = dict(vc.as_dict(route.get("defaults")))
        for name, value in op.items():
            if name in used:
                continue
            renames = text_map(nested.get(name))
            if renames and isinstance(value, dict):
                payload[names.get(name, name)] = {renames.get(key, key): item for key, item in value.items()}
            else:
                payload[names.get(name, name)] = value
        attached = payload.get("attachments")
        if route.get("attachments") is True and isinstance(attached, list):
            payload["attachments"] = [self._attachment(actor, item) for item in attached]
        if route.get("csrf") == "body" and "csrf" not in payload:
            payload["csrf"] = self._take_csrf(actor)
        return payload

    def _http(self, route: Mapping[str, JSON], op: Op) -> Reply:
        actor = vc.actor_of(op)
        used = {"op", "actor"}
        params = text_map(route.get("params"))

        def fill(match: re.Match[str]) -> str:
            name = params.get(match.group(1), match.group(1))
            used.add(name)
            return urllib.parse.quote(as_text(op.get(name)), safe=":", errors="surrogatepass")

        path = PLACEHOLDER.sub(fill, vc.as_str(route.get("path")))
        query = {wire: as_text(op[name]) for wire, name in text_map(route.get("query")).items() if name in op}
        held = route.get("stored_realm")
        if isinstance(held, str):
            query.update(self._stored_in(op.get(held)))
        if query:
            path += "?" + urllib.parse.urlencode(query, errors="surrogatepass")
        headers = self._auth(actor)
        method = vc.as_str(route.get("method"), "GET")
        body: Body = None
        try:
            if method in WRITES:
                headers["Origin"] = self._transport.origin
                headers["Sec-Fetch-Site"] = "same-origin"
            if route.get("upload") is True:
                size = vc.content_size(op)
                if size is None:
                    return Reply(400, "bad_request", {"local": "content"})
                headers["Content-Type"] = as_text(op.get("declared_mime", vc.OCTETS))
                headers["Content-Length"] = str(size)
                if route.get("csrf") == "header":
                    headers[CSRF_HEADER] = self._take_csrf(actor)
                body = upload_chunks(op, size)
            elif method in WRITES:
                body = json.dumps(self._payload(route, op, used, actor)).encode("utf-8")
                headers["Content-Type"] = "application/json"
            elif op.get("range") is not None:
                headers["Range"] = vc.range_header(op.get("range")) or ""
            status, found, data = self._transport.exchange(method, path, headers, body)
            if route.get("reply") == "thread" and status == 200:
                return self._thread(route, op, path, headers, data)
        except (ValueError, UnicodeError) as error:
            return Reply(400, "bad_request", {"local": type(error).__name__})
        return self._reply(route, op, status, found, data)

    def _thread(self, route: Mapping[str, JSON], op: Op, path: str, headers: Mapping[str, str], data: bytes) -> Reply:
        seat = as_text(op.get(text_map(route.get("params")).get("seat_id", "seat")))
        messages: list[dict[str, JSON]] = []
        for _ in range(PAGE_LIMIT):
            page = vc.parse_object(data) or {}
            word = page.get("csrf")
            if isinstance(word, str):
                self._keep_csrf(vc.actor_of(op), word)
            listed = [normal_message(vc.as_dict(item), seat) for item in vc.as_list(page.get("messages"))]
            messages = [*listed, *messages]
            if page.get("older") is not True or not listed:
                break
            cursor = urllib.parse.quote(as_text(listed[0].get("id")), safe="", errors="surrogatepass")
            status, _, data = self._transport.exchange("GET", f"{path}?before={cursor}", headers, None)
            if status != 200:
                break
        return Reply(200, vc.as_str(route.get("ok")), normal_thread(seat, messages))

    def _shaped(self, route: Mapping[str, JSON], op: Op, body: dict[str, JSON]) -> dict[str, JSON]:
        kind = route.get("reply")
        if kind == "message":
            seat = as_text(op.get(text_map(route.get("params")).get("seat_id", "seat")))
            message = normal_message(body, seat)
            return {**message, "msg_id": message.get("id")}
        if kind == "preferences":
            return {"theme": vc.dig(body, "preferences", "theme"), "updatedAt": body.get("updatedAt")}
        return {self._reply_names.get(name, name): value for name, value in body.items()}

    def _reply(self, route: Mapping[str, JSON], op: Op, status: int, headers: dict[str, str], data: bytes) -> Reply:
        actor = vc.actor_of(op)
        accepted = 200 <= status < 300
        if status in (401, 403):
            with self._lock:
                self._csrf.pop(actor, None)
        if route.get("raw") is True and accepted:
            raw: dict[str, JSON] = {
                "sha256": vc.sha256_hex(data),
                "bytes": len(data),
                "content_hex": data.hex() if len(data) <= vc.INLINE_LIMIT else None,
            }
            return Reply(status, "partial" if status == 206 else "ok", raw, headers)
        try:
            parsed: JSON = json.loads(data) if data else None
        except (ValueError, RecursionError):
            parsed = None
        body: dict[str, JSON] = vc.as_dict(parsed)
        if isinstance(parsed, list):
            body = {vc.as_str(route.get("list"), "rows"): parsed}
        word = body.pop("csrf", None)
        if isinstance(word, str) and status not in (401, 403):
            self._keep_csrf(actor, word)
        if not accepted:
            code = vc.as_str(body.get("error"), vc.status_code(status))
            return Reply(status, code, self._shaped({}, op, body), headers)
        shaped = self._shaped(route, op, body)
        sha, mime, size = shaped.get("sha256"), shaped.get("mime"), shaped.get("bytes")
        if route.get("upload") is True and isinstance(sha, str) and isinstance(mime, str) and isinstance(size, int):
            with self._lock:
                self._blobs[sha] = (mime, size)
        named = body.get(vc.as_str(route.get("code")))
        code = named if isinstance(named, str) else vc.as_str(route.get("ok"), vc.status_code(status))
        return Reply(self._word_status.get(code, status) if isinstance(named, str) else status, code, shaped, headers)

    def _unix(self, op: Op) -> Reply:
        config = self._config
        if not config.socket_path or (config.unix_peer and vc.actor_of(op) != config.unix_peer):
            return unsupported("the fleet writer socket gives this process another peer class")
        request: dict[str, JSON] = {**vc.as_dict(op.get("request")), "op": op.get("verb"), "ledger": op.get("ledger")}
        for name in ("envelope", "env"):
            if name in op:
                request[name] = op.get(name)
        if not config.unix_peer:
            request["peer"] = vc.actor_of(op)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(config.timeout)
            channel.connect(config.socket_path)
            channel.sendall(json.dumps(request).encode("utf-8") + b"\n")
            with channel.makefile("rb") as reader:
                line = reader.readline()
        body = vc.parse_object(line) or {}
        result = vc.as_str(body.get("result"), "no_reply")
        return Reply(vc.as_int(body.get("status"), vc.RESULT_STATUS.get(result, 403)), result, body)

    def _cli(self, op: Op) -> Reply:
        config = self._config
        if not config.qd_command or vc.actor_of(op) != op.get("seat") or "headers" in op:
            return unsupported("qd reply cannot speak as another seat or add headers")
        argv = [
            *config.qd_command,
            "reply",
            "--seat",
            as_text(op.get("seat")),
            "--client-id",
            as_text(op.get("client_id")),
        ]
        if op.get("answers") is not None:
            answers = op.get("answers")
            argv += ["--to", ",".join(map(as_text, answers)) if isinstance(answers, list) else as_text(answers)]
        if op.get("quote") is not None:
            argv += ["--quote", as_text(vc.dig(op.get("quote"), "msg_id"))]
        if "attachments" in op:
            attached = op.get("attachments")
            argv += ["--attach", ",".join(map(as_text, attached)) if isinstance(attached, list) else as_text(attached)]
        argv.append("-")
        try:
            done = subprocess.run(
                argv,
                input=as_text(op.get("text")).encode("utf-8", "surrogatepass"),
                capture_output=True,
                check=False,
                timeout=config.timeout,
                env={**os.environ, **config.qd_env},
            )
        except ValueError as error:
            return Reply(400, "bad_request", {"local": type(error).__name__})
        lines = done.stdout.strip().splitlines()
        body = (vc.parse_object(lines[-1]) if lines else None) or {}
        fallback = ("sent", 200) if done.returncode == 0 else ("refused", 400)
        return Reply(vc.as_int(body.get("status"), fallback[1]), vc.as_str(body.get("code"), fallback[0]), body)
