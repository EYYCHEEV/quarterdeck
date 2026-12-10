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

import verification_contract as vc
from browser_surface import BrowserSurface
from verification_contract import JSON, Op, Reply

HERE = pathlib.Path(__file__).resolve().parent
WIRE_MAP_PATH = HERE / "wire_map.json"
WIRE_MAP_FORMAT = "v2-wire-map/1"
WIRE_CONFIG_FORMAT = "v2-wire-config/1"
CONTROL_HEADER = "X-Verify-Token"
CHUNK = 65536
PLACEHOLDER = re.compile(r"\{([a-z0-9_]+)\}")
UNSUPPORTED = Reply(0, "unsupported")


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


class WireTarget:
    def __init__(self, config: WireConfig, wire_map: pathlib.Path = WIRE_MAP_PATH) -> None:
        loaded: JSON = json.loads(wire_map.read_text(encoding="utf-8"))
        table = vc.as_dict(loaded)
        if table.get("format") != WIRE_MAP_FORMAT:
            raise ValueError(f"{wire_map.name} is not a {WIRE_MAP_FORMAT} wire map")
        self._config = config
        self._http_routes = {name: vc.as_dict(route) for name, route in vc.as_dict(table.get("http")).items()}
        self._code_fields = vc.strings(table.get("code_fields"))
        self._unix_ops = frozenset(vc.strings(table.get("unix")))
        self._cli_ops = frozenset(vc.strings(table.get("cli")))
        self._browser_ops = frozenset(vc.strings(table.get("browser")))
        self._control_ops = frozenset(vc.strings(table.get("control")))
        self._url = urllib.parse.urlsplit(config.base_url)
        self._pool: list[http.client.HTTPConnection] = []
        self._pool_lock = threading.Lock()
        cookie = config.credentials.get(vc.CAPTAIN, {}).get("cookie", "")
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
        self._drain_pool()
        if self._browser is not None:
            self._browser.close()

    def reset(self, seed: int) -> None:
        if self._config.control_token:
            self._control("/__verify/reset", {"seed": seed})
        if self._browser is not None:
            self._browser.close()

    def apply(self, op: Op) -> Reply:
        kind = op.get("op")
        if not isinstance(kind, str):
            return Reply(400, "unknown_op")
        route = self._http_routes.get(kind)
        if route is not None:
            return self._http(route, op)
        if kind in self._unix_ops:
            return self._unix(op)
        if kind in self._cli_ops:
            return self._cli(op)
        if kind in self._browser_ops and self._browser is not None:
            return self._browser.request(op)
        if kind not in self._control_ops:
            return Reply(400, "unknown_op")
        if not self._config.control_token:
            return UNSUPPORTED
        return vc.reply_from_json(self._control("/__verify/op", op))

    def observe(self) -> dict[str, JSON]:
        if self._config.settle_seconds > 0:
            time.sleep(self._config.settle_seconds)
        local = self._control("/__verify/observe", None) if self._config.control_token else {}
        threads: dict[str, JSON] = {
            seat: self.apply({"op": "chat_read", "actor": vc.CAPTAIN, "seat": seat}).body for seat in vc.SEATS
        }
        settings = self.apply({"op": "settings_get", "actor": vc.CAPTAIN, "device": "observer"})
        return {
            "clock": vc.as_int(local.get("clock"), int(time.time())),
            "meta": self.apply({"op": "meta", "actor": vc.CAPTAIN}).body,
            "fleets": self.apply({"op": "fleets", "actor": vc.CAPTAIN}).body,
            "threads": threads,
            "theme": settings.body.get("theme"),
            "local": local.get("local", {}),
        }

    def _borrow(self) -> http.client.HTTPConnection:
        with self._pool_lock:
            if self._pool:
                return self._pool.pop()
        host, port = self._url.hostname or "localhost", self._url.port
        secure = self._url.scheme == "https"
        opened = (http.client.HTTPSConnection if secure else http.client.HTTPConnection)(
            host, port, timeout=self._config.timeout
        )
        opened.connect()
        opened.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return opened

    def _drain_pool(self) -> None:
        with self._pool_lock:
            idle, self._pool = self._pool, []
        for connection in idle:
            connection.close()

    def _auth(self, actor: str) -> dict[str, str]:
        secret = self._config.credentials.get(actor, {})
        headers: dict[str, str] = {}
        if "cookie" in secret:
            headers["Cookie"] = secret["cookie"]
        if "bearer" in secret:
            headers["Authorization"] = f"Bearer {secret['bearer']}"
        return headers

    def _exchange(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes | Iterator[bytes] | None, stream: bool
    ) -> tuple[int, dict[str, str], bytes]:
        for attempt in range(2):
            connection = self._borrow()
            try:
                connection.request(method, self._url.path.rstrip("/") + path, body=body, headers=dict(headers))
                response = connection.getresponse()
                found = {name.lower(): value for name, value in response.getheaders()}
                reusable = not (stream and response.status == 200)
                data = response.read() if reusable else self._read_event(response)
            except (http.client.HTTPException, OSError) as error:
                connection.close()
                self._drain_pool()
                if attempt == 1 or not (body is None or isinstance(body, bytes)):
                    raise OSError(f"the target did not answer: {type(error).__name__}") from error
                continue
            if reusable and not response.will_close:
                with self._pool_lock:
                    self._pool.append(connection)
            else:
                connection.close()
            return response.status, found, data
        raise OSError("the target did not answer")

    def _read_event(self, response: http.client.HTTPResponse) -> bytes:
        deadline = time.monotonic() + self._config.timeout
        while time.monotonic() < deadline:
            line = response.fp.readline()
            if not line:
                break
            if line.startswith(b"data:"):
                return line[5:].strip()
        return b""

    def _http(self, route: Mapping[str, JSON], op: Op) -> Reply:
        actor = vc.actor_of(op)
        used = {"op", "actor"}
        template = route.get("path")
        if actor != vc.CAPTAIN and isinstance(route.get("bot_path"), str):
            template = route.get("bot_path")

        def fill(match: re.Match[str]) -> str:
            used.add(match.group(1))
            return urllib.parse.quote(as_text(op.get(match.group(1))), safe="")

        path = PLACEHOLDER.sub(fill, vc.as_str(template))
        query = {name: as_text(op[name]) for name in vc.strings(route.get("query")) if name in op}
        used.update(query)
        if query:
            path += "?" + urllib.parse.urlencode(query, errors="surrogatepass")
        headers = self._auth(actor)
        method = vc.as_str(route.get("method"), "GET")
        body: bytes | Iterator[bytes] | None = None
        if route.get("upload") is True:
            size = vc.content_size(op)
            if size is None:
                return Reply(400, "bad_request", {"field": "content"})
            headers["Content-Type"] = as_text(op.get("declared_mime", "application/octet-stream"))
            headers["Content-Length"] = str(size)
            body = upload_chunks(op, size)
        elif method in ("POST", "PUT"):
            payload: dict[str, JSON] = {name: value for name, value in op.items() if name not in used}
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif op.get("range") is not None:
            edges = vc.as_list(op.get("range"))
            numeric = len(edges) == 2 and all(vc.is_int(edge) for edge in edges)
            headers["Range"] = f"bytes={edges[0]}-{edges[1]}" if numeric else f"bytes={as_text(op.get('range'))}"
        try:
            status, found, data = self._exchange(method, path, headers, body, route.get("stream") is True)
        except (ValueError, UnicodeError) as error:
            return Reply(400, "bad_request", {"local": type(error).__name__})
        return self._reply(route, status, found, data)

    def _reply(self, route: Mapping[str, JSON], status: int, headers: dict[str, str], data: bytes) -> Reply:
        accepted = 200 <= status < 300
        if route.get("raw") is True and accepted:
            raw: dict[str, JSON] = {
                "sha256": vc.sha256_hex(data),
                "bytes": len(data),
                "content_hex": data.hex() if len(data) <= vc.INLINE_LIMIT else None,
            }
            return Reply(status, "partial" if status == 206 else "ok", raw, headers)
        if route.get("stream") is True and accepted and not data:
            return Reply(404, "no_command")
        body = vc.parse_object(data) or {}
        named = (body.get(name) for name in self._code_fields)
        code = next((value for value in named if isinstance(value, str)), f"http_{status}")
        return Reply(status, code, body, headers)

    def _unix(self, op: Op) -> Reply:
        config = self._config
        if not config.socket_path or (config.unix_peer and vc.actor_of(op) != config.unix_peer):
            return UNSUPPORTED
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
            return UNSUPPORTED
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

    def _control(self, path: str, payload: JSON) -> dict[str, JSON]:
        headers = {CONTROL_HEADER: self._config.control_token, "Content-Type": "application/json"}
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        _, _, data = self._exchange("GET" if payload is None else "POST", path, headers, body, False)
        return vc.parse_object(data) or {}
