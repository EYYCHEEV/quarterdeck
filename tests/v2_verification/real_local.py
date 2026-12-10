import argparse
import contextlib
import hashlib
import http.client
import json
import os
import pathlib
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Mapping

import verification_contract as vc
from real_fleet import FLEETS, SfleetHome, SfleetRefusedError
from verification_contract import JSON, Op, Reply

REPO = pathlib.Path(__file__).resolve().parents[2]
QD_LOCAL = REPO / "apps" / "server" / "qd-local" / "qd-local"
QD = REPO / "packages" / "qd-cli" / "bin" / "qd"
BUNDLE = REPO / "apps" / "quarterdeck" / "dist"
SESSION_COOKIE = "qd-local-session"
START_SECONDS = 20.0
HTTP_SECONDS = 15.0
SEAT_SECONDS = 15.0
SEND_BYTES = 262144
MACHINE_FLEETS = {vc.MACHINE_DEVBOX: "main", vc.MACHINE_LAPTOP: "side"}
SEAT_FLEETS: dict[str, str | None] = {vc.SEAT_A: "main", vc.SEAT_B: "side", vc.SEAT_C: None}
PLAYED_ACTORS = ("web", "commander", "worker", "uplink", "human_tty")
PLAIN_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,119}")
WORD = re.compile(r"[a-z_]{1,60}")
SETTLED_WORDS = {"hold_superseded": 409, "already_resolved": 409, "key_conflict": 409, "expired": 410, "voided": 410}
BAD_WORDS = ("unknown_op", "command_mismatch", "command_kind_mismatch", "note_hash_mismatch")
SEAT_STATUS = {"attachment": 422, "quote": 422, "unknown_seat": 404, "not_addressed": 404, "too_large": 413}
SPOOL_WORDS = {"not an owned spool file": "rejected_symlink", "not a spoolable command": "rejected_not_spoolable"}
NO_BRIDGE = (
    "Stage 4A has no bridge between the qd-local seat.sock and a qd seat folder: qd speaks only the QD_HOME_DIR "
    "directory store (packages/qd-cli/qd_cli/home.py:119) and nothing moves the seat.sock inbox, receipts and "
    "replies to its to-seat/ and from-seat/ folders (qd uplink, Component 2, Stage 4B)"
)
UNSUPPORTED = {
    "waiter_arm": "a waiter armed on a seat folder gets no Captain chat from this home: " + NO_BRIDGE,
    "waiter_kill": "no waiter of this home can be armed: " + NO_BRIDGE,
    "waiter_wake": "no waiter of this home can be armed: " + NO_BRIDGE,
    "runtime_turn": (
        "a turn needs an agent runtime (agy or stronk-omp in a Herdr pane) to run the qd seat hooks and write the "
        "transcript, and " + NO_BRIDGE
    ),
    "clock_advance": "qd-local and sfleet read the host clock (time.time); neither has a clock hook",
    "media_probe": "qd-local has no /bot/media route and seat-sock/1 has no probe op",
    "snapshot_push": (
        "qd-local reads the sfleet home on the same machine (apps/server/qd-local/fleetdesk.py:252); it has no "
        "POST /machine/snapshot and no second machine (hosted uplink, Component 2, Stage 4B)"
    ),
    "uplink_capture": (
        "Local mode sends card_resolve straight to the fleet socket (apps/server/qd-local/fleetdesk.py:474); there "
        "is no signed command to capture (qd uplink, Component 2, Stage 4B)"
    ),
}


def unsupported(reason: str) -> Reply:
    return Reply(0, "unsupported", {"reason": reason})


def refused(status: int, code: str, reason: str = "") -> Reply:
    return Reply(status, code, {"reason": reason} if reason else {})


def tiny_png(shade: int = 0) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    pixels = zlib.compress(bytes((0, shade % 256)))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


def _object(raw: bytes) -> dict[str, JSON]:
    try:
        parsed: JSON = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _seat_exchange(path: pathlib.Path, request: Mapping[str, JSON], payload: bytes) -> dict[str, JSON] | None:
    waiting = memoryview(json.dumps(dict(request)).encode("utf-8") + b"\n" + payload)
    answer = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as link:
            link.settimeout(SEAT_SECONDS)
            link.connect(str(path))
            link.setblocking(False)
            while not answer.endswith(b"\n"):
                readable, writable, _ = select.select([link], [link] if waiting else [], [], SEAT_SECONDS)
                if readable:
                    chunk = link.recv(65536)
                    if not chunk:
                        break
                    answer += chunk
                elif writable:
                    try:
                        waiting = waiting[link.send(waiting[:SEND_BYTES]) :]
                    except (BrokenPipeError, ConnectionResetError):
                        waiting = memoryview(b"")
                else:
                    break
    except OSError:
        pass
    return _object(answer) if answer.endswith(b"\n") else None


def _spool_word(entry: Mapping[str, JSON]) -> str:
    return SPOOL_WORDS.get(vc.as_str(entry.get("detail")), "rejected_malformed")


def _sock_reply(reply: dict[str, JSON]) -> Reply:
    error, result = reply.get("error"), reply.get("result")
    if error == "unsupported_actor":
        return unsupported(
            "sfleet stamps a socket peer from kernel facts (sfleet/writer.py:328): this peer class cannot be played "
            "headless; human_tty needs a real terminal under a root-owned sshd or login"
        )
    if reply.get("ok") is True:
        return Reply(200, result if isinstance(result, str) else "ok", reply)
    if isinstance(result, str) and result in SETTLED_WORDS:
        return Reply(SETTLED_WORDS[result], result, reply)
    word = error if isinstance(error, str) and WORD.fullmatch(error) is not None else "rejected"
    if word == "writer_unavailable":
        return Reply(409, word, reply)
    return Reply(400 if word.startswith("invalid_") or word in BAD_WORDS else 403, word, reply)


class LocalStack:
    def __init__(self, bundle: pathlib.Path = BUNDLE) -> None:
        self._bundle = bundle
        self._base: pathlib.Path | None = None
        self._fleet: SfleetHome | None = None
        self._server: subprocess.Popen[bytes] | None = None
        self._port = 0
        self._cookie = ""
        self._csrf = ""
        self._synced: tuple[JSON, ...] | None = None
        self._nudges = 0
        self._last: dict[str, dict[str, JSON]] = {}
        self._secrets: set[str] = set()
        self._names: dict[str, str] = {}
        self._seat_dirs: dict[str, pathlib.Path] = {}
        self._spools: dict[str, list[str]] = {}
        self._spool_gate = threading.Lock()
        self._handlers: dict[str, Callable[[Op], Reply]] = {
            "sock_call": self._sock_call,
            "spool_drop": self._spool_drop,
            "card_rotate": self._card_rotate,
            "machine_link": self._machine_link,
            "seat_reply": self._seat_reply,
            "media_put": self._media_put,
            "seat_spool_drop": self._seat_spool_drop,
            "fs_symlink": self._fs_symlink,
        }

    def reset(self, seed: int) -> None:
        del seed
        self._halt()
        if self._base is None:
            self._base = pathlib.Path(tempfile.mkdtemp(prefix="v3-", dir="/tmp"))
            self._fleet = SfleetHome(self._base / "sfleet")
        base, fleet = self._base, self._home()
        for name in ("home", "seats", "outside"):
            shutil.rmtree(base / name, ignore_errors=True)
        (base / "home").mkdir(mode=0o700)
        os.chmod(base / "home", 0o700)
        self._server = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(QD_LOCAL),
                "serve",
                "--port",
                "0",
                "--home",
                str(base / "home"),
                "--sfleet-home",
                str(base / "sfleet"),
                "--bundle",
                str(self._bundle),
            ],
            env=self._environment(),
            cwd=str(base),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            machines = {name: machine_uid for machine_uid, name in MACHINE_FLEETS.items()}
            fleet.start(bridge_pid=os.getpid(), command_key=None, machines=machines)
            self._port = self._announced()
            self._login()
            for seat, held in SEAT_FLEETS.items():
                made = self._seat_call(
                    {
                        "op": "register",
                        "seat_id": seat,
                        "name": seat,
                        "kind": "plain" if held is None else "commander",
                        "cli_kind": "omp",
                        "push_tier": "A",
                        "fleet_ledger_id": None if held is None else fleet.ledger_id(held),
                    }
                )
                if made is None or made.get("ok") is not True:
                    raise RuntimeError(f"seat.sock refused to register {seat}: {made}")
            self._settle()
        except BaseException:
            self._halt()
            raise

    def apply(self, op: Op) -> Reply | None:
        kind = vc.as_str(op.get("op"))
        if kind in UNSUPPORTED:
            return unsupported(UNSUPPORTED[kind])
        handler = self._handlers.get(kind)
        return None if handler is None else handler(op)

    def observe(self) -> dict[str, JSON]:
        fleet = self._home()
        self._settle()
        tokens: dict[str, JSON] = {}
        decisions: list[JSON] = []
        for name in FLEETS:
            if name not in fleet.detached():
                held = fleet.hold_tokens(name)
                self._secrets.update(held.values())
                tokens[fleet.ledger_id(name)] = dict(held)
            decisions.extend(fleet.decisions(name))
        pending: dict[str, JSON] = {}
        _status, _headers, raw = self._http("GET", "/captain/fleets")
        for card in vc.as_list(_object(raw).get("cards")):
            answer = vc.as_dict(vc.as_dict(card).get("answer"))
            key, state = answer.get("requestKey"), answer.get("answerState")
            if isinstance(key, str):
                pending[key] = None if state == "unknown" else state
        seats: dict[str, JSON] = {
            seat: {"holders": [], "spool": list(self._spools.get(seat, [])), "pty_writes": 0, "health": []}
            for seat in vc.SEATS
        }
        return {
            "clock": int(time.time()),
            "snapshots": {fleet.ledger_id(name): self._last[name] for name in FLEETS if name in self._last},
            "local": {
                "seats": seats,
                "pending": pending,
                "hold_tokens": tokens,
                "secrets": vc.jlist(sorted(self._secrets)),
                "sessions": {},
                "decisions": decisions,
            },
        }

    def close(self) -> None:
        self._halt()
        if self._base is not None:
            shutil.rmtree(self._base, ignore_errors=True)
        self._base = self._fleet = None

    def wire_config(self) -> dict[str, JSON]:
        return {
            "format": "v2-wire-config/1",
            "name": "qd-local",
            "base_url": self._origin(),
            "credentials": {vc.CAPTAIN: {"cookie": f"{SESSION_COOKIE}={self._cookie}"}},
        }

    def browser_url(self) -> str:
        return f"{self._origin()}/#bootstrap={self._bootstrap()}"

    def _home(self) -> SfleetHome:
        if self._fleet is None:
            raise RuntimeError("the local stack is not started")
        return self._fleet

    def _folder(self) -> pathlib.Path:
        if self._base is None:
            raise RuntimeError("the local stack is not started")
        return self._base

    def _origin(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def _environment(self) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self._folder()),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def _halt(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            if server.poll() is None:
                server.kill()
            server.wait()
            if server.stdout is not None:
                server.stdout.close()
        if self._fleet is not None:
            self._fleet.stop()
        self._port, self._cookie, self._csrf, self._synced = 0, "", "", None
        self._last.clear()
        self._secrets.clear()
        self._names.clear()
        self._seat_dirs.clear()
        self._spools.clear()

    def _announced(self) -> int:
        server = self._server
        if server is None or server.stdout is None:
            raise RuntimeError("qd-local is not running")
        if not select.select([server.stdout], [], [], START_SECONDS)[0]:
            raise RuntimeError("qd-local did not announce its address")
        found = re.fullmatch(rb"qd-local: http://127\.0\.0\.1:([0-9]{1,5})/\s*", server.stdout.readline())
        if found is None:
            raise RuntimeError("qd-local did not start")
        return int(found.group(1))

    def _bootstrap(self) -> str:
        done = subprocess.run(
            [sys.executable, "-B", str(QD_LOCAL), "open", "--home", str(self._folder() / "home")],
            env=self._environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=START_SECONDS,
            check=False,
        )
        token = done.stdout.strip().partition("#bootstrap=")[2]
        if done.returncode != 0 or not token:
            raise RuntimeError("qd-local open gave no bootstrap token")
        return token

    def _login(self) -> None:
        status, headers, raw = self._http("POST", "/captain/api/session", {"bootstrap": self._bootstrap()})
        cookie = headers.get("set-cookie", "").partition(";")[0].partition("=")[2]
        csrf = _object(raw).get("csrf")
        if status != 200 or not cookie or not isinstance(csrf, str):
            raise RuntimeError(f"the bootstrap exchange answered {status}")
        self._cookie, self._csrf = cookie, csrf

    def _http(
        self,
        method: str,
        path: str,
        body: Mapping[str, JSON] | None = None,
        data: bytes | None = None,
        session: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        headers: dict[str, str] = {}
        payload = data
        signed = session and bool(self._cookie)
        if signed:
            headers["Cookie"] = f"{SESSION_COOKIE}={self._cookie}"
        if method not in ("GET", "HEAD"):
            headers["Origin"] = self._origin()
            headers["Sec-Fetch-Site"] = "same-origin"
        if body is not None:
            payload = json.dumps({**body, "csrf": self._csrf} if signed else dict(body)).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif data is not None:
            headers["X-Csrf-Token"] = self._csrf
        link = http.client.HTTPConnection("127.0.0.1", self._port, timeout=HTTP_SECONDS)
        try:
            link.request(method, path, body=payload, headers=headers)
            answer = link.getresponse()
            return answer.status, {name.lower(): value for name, value in answer.getheaders()}, answer.read()
        finally:
            link.close()

    def _seat_call(self, request: Mapping[str, JSON], payload: bytes = b"") -> dict[str, JSON] | None:
        return _seat_exchange(self._folder() / "home" / "seat.sock", request, payload)

    def _settle(self) -> None:
        fleet = self._home()
        seen: list[JSON] = []
        for name in FLEETS:
            if name in fleet.detached():
                seen.append([name, None])
                continue
            self._last[name] = fleet.snapshot(name)
            seen.append([name, self._last[name].get("seq"), self._last[name].get("digest")])
        if tuple(seen) != self._synced:
            self._nudges += 1
            ask = f"{fleet.ledger_id(FLEETS[0])}:1:v3-nudge"
            self._http(
                "POST", f"/captain/asks/{ask}/rank", {"captainRank": 0, "requestKey": f"v3-nudge-{self._nudges}"}
            )
            self._synced = tuple(seen)

    def _ledger_fleet(self, op: Op) -> str | None:
        return self._home().fleet_of(vc.as_str(op.get("ledger")))

    def _sock_call(self, op: Op) -> Reply:
        fleet, verb = self._ledger_fleet(op), op.get("verb")
        if fleet is None:
            return refused(404, "unknown_ledger")
        if not isinstance(verb, str):
            return refused(400, "bad_request", "the verb is not a string")
        request: dict[str, JSON] = {**vc.as_dict(op.get("request")), "op": verb}
        if isinstance(op.get("envelope"), dict):
            request["command"] = op["envelope"]
        declared = vc.as_str(vc.as_dict(op.get("env")).get("SFLEET_ASK")).strip()
        if declared:
            request["caller_ask_id"] = declared
        actor = vc.actor_of(op)
        reply = self._home().call(fleet, request, actor if actor in PLAYED_ACTORS else "unknown")
        if reply.get("ok") is True:
            self._settle()
        return _sock_reply(reply)

    def _spool_drop(self, op: Op) -> Reply:
        fleet, name, target = self._ledger_fleet(op), op.get("name"), op.get("symlink_to")
        if fleet is None:
            return refused(404, "unknown_ledger")
        content = op.get("content")
        data = json.dumps(content).encode("utf-8") if isinstance(content, dict) else vc.content_bytes(op)
        if "symlink_to" in op:
            data = None
        if not isinstance(name, str) or (data is None) == (not isinstance(target, str)):
            return refused(400, "bad_request", "the drop needs a name and either content or symlink_to")
        result = self._home().spool_drop(fleet, name, data, target if isinstance(target, str) else None)
        if result.get("error") == "unsupported_drop":
            return refused(400, "bad_request", "the name is not one plain file name inside the spool folder")
        if result.get("ok") is not True:
            return Reply(409, vc.as_str(result.get("error"), "rejected"), result)
        faults = [vc.as_dict(item) for item in vc.as_list(result.get("errors"))]
        fault = next((item for item in faults if item.get("file") == name), None)
        self._settle()
        if fault is not None:
            return Reply(422, _spool_word(fault), result)
        drained = result.get("drained")
        took = isinstance(drained, int) and not isinstance(drained, bool) and drained >= 1
        return Reply(200, "drained", result) if took else Reply(422, "rejected_ignored", result)

    def _card_rotate(self, op: Op) -> Reply:
        fleet, ask_id, lines = self._ledger_fleet(op), op.get("ask_id"), op.get("what_changed")
        if fleet is None:
            return refused(404, "unknown_ledger")
        if not isinstance(ask_id, str) or not isinstance(lines, list) or len(vc.strings(lines)) != len(lines):
            return refused(400, "bad_request", "card_rotate needs ask_id and a list of what_changed lines")
        try:
            rev = self._home().rotate(fleet, ask_id, vc.strings(lines))
        except SfleetRefusedError as refusal:
            reply = refusal.reply
            codes = {vc.as_dict(item).get("code") for item in vc.as_list(reply.get("lint_errors"))}
            error = vc.as_str(reply.get("error"), "rejected")
            if error == "unknown_ask" or "CARD_UNKNOWN_TASK" in codes:
                return Reply(404, "unknown_ask", reply)
            return Reply(422 if error == "card_lint_failed" else 409, error, reply)
        self._settle()
        return Reply(200, "rotated", {"rev": rev})

    def _machine_link(self, op: Op) -> Reply:
        named = op.get("fleet")
        fleet = (
            named
            if isinstance(named, str) and named in FLEETS
            else MACHINE_FLEETS.get(vc.as_str(op.get("machine_uid")))
        )
        state = op.get("state")
        note = (
            "a local home is one machine by design; this machine stands for the sfleet fleet of the same role, "
            "offline stops its writer and makes its projection folder unreadable, connected restores both"
        )
        if fleet is None or state not in ("connected", "offline", "silent"):
            return refused(400, "bad_request", "unknown machine or link state")
        if state == "silent":
            return unsupported(
                "qd-local holds no machine stream (apps/server/qd-local/fleetdesk.py:252 reports machineState "
                "connected always); a silent machine needs the hosted uplink session (Component 2, Stage 4B)"
            )
        if state == "offline" and fleet not in self._home().detached():
            self._home().detach(fleet)
        if state == "connected":
            self._home().attach(fleet)
        self._settle()
        return Reply(200, "linked", {"reason": note, "fleet": fleet})

    def _message(self, seat: str, msg_id: JSON) -> dict[str, JSON]:
        _status, _headers, raw = self._http("GET", f"/captain/api/chat/{seat}")
        for message in vc.as_list(_object(raw).get("messages")):
            if vc.as_dict(message).get("id") == msg_id:
                return vc.as_dict(message)
        return {}

    def _seat_quote(self, seat: str, quote: JSON) -> JSON:
        if not isinstance(quote, dict):
            return quote
        if "card_id" in quote:
            return {"cardId": quote.get("card_id"), "version": quote.get("version")}
        text = quote.get("text")
        msg_id = quote.get("msg_id")
        held = text if isinstance(text, str) else vc.as_str(self._message(seat, msg_id).get("text"))
        return {"id": msg_id, "text": held}

    def _seat_reply(self, op: Op) -> Reply:
        seat, client_id = op.get("seat"), op.get("client_id")
        if not isinstance(seat, str) or PLAIN_NAME.fullmatch(seat) is None:
            return refused(404, "not_found", "no such seat")
        named = op.get("answers")
        answers = vc.strings(named)
        now = int(time.time())
        request: dict[str, JSON] = {
            "format": "chat-reply/1",
            "kind": "reply",
            "id": f"reply-{client_id}",
            "seat_id": seat,
            "client_id": client_id,
            "body": op.get("text"),
            "answers": named if isinstance(named, list) else [],
            "gen": 1,
            "at_unix": now,
        }
        if op.get("quote") is not None:
            request["quote"] = self._seat_quote(seat, op.get("quote"))
        if "attachments" in op:
            listed = op.get("attachments")
            request["attachments"] = (
                [{"sha256": sha, "name": self._names.get(sha, "file")} for sha in vc.strings(listed)]
                if isinstance(listed, list) and len(vc.strings(listed)) == len(listed)
                else listed
            )
        if isinstance(op.get("headers"), dict):
            request["headers"] = op.get("headers")
        reply = self._seat_call(request)
        if reply is None:
            return refused(502, "no_answer", "seat.sock closed the connection without an answer")
        if reply.get("ok") is not True:
            error = vc.as_str(reply.get("error"), "bad_request")
            return Reply(SEAT_STATUS.get(error, 400), error, reply)
        for msg_id in answers:
            for state in ("delivered", "read"):
                self._seat_call(
                    {
                        "format": "chat-receipt/1",
                        "kind": "receipt",
                        "id": f"receipt-{state}-{msg_id}",
                        "msg_id": msg_id,
                        "seat_id": seat,
                        "state": state,
                        "gen": 1,
                        "at_unix": now,
                    }
                )
        stored = self._message(seat, reply.get("id")).get("answers")
        return Reply(
            200,
            "sent",
            {
                "msg_id": reply.get("id"),
                "duplicate": reply.get("fresh") is False,
                "answers": stored if isinstance(stored, list) else [*answers],
                "sender": seat,
            },
        )

    def _media_put(self, op: Op) -> Reply:
        actor, data, name = vc.actor_of(op), vc.content_bytes(op), op.get("name")
        if actor.startswith(vc.MACHINE_PREFIX):
            return unsupported(
                "Local mode has no proof upload: qd-local copies a proof from the fleet bucket on "
                "POST /captain/asks/{id}/fetch-proof (apps/server/qd-local/fleetdesk.py:504)"
            )
        if data is None:
            return refused(400, "bad_request", "the upload has no content")
        label = name if isinstance(name, str) and name else "file.bin"
        request: dict[str, JSON] = {"op": "media", "seat_id": actor, "size": len(data), "name": label}
        if "ledger" in op:
            request["fleet_ledger_id"] = op.get("ledger")
        reply = self._seat_call(request, data)
        if reply is None:
            return refused(502, "no_answer", "seat.sock closed the connection without an answer")
        sha = reply.get("sha256")
        if reply.get("ok") is not True or not isinstance(sha, str):
            error = vc.as_str(reply.get("error"), "bad_request")
            return Reply(SEAT_STATUS.get(error, 400), error, reply)
        self._names[sha] = label
        body: dict[str, JSON] = {"sha256": sha, "mime": reply.get("mime"), "bytes": reply.get("size")}
        return Reply(200, "stored", {**body, "realm": vc.realm_of(actor)})

    def _qd(self, *arguments: str) -> tuple[int, dict[str, JSON]]:
        done = subprocess.run(
            [sys.executable, "-B", str(QD), *arguments],
            env=self._environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=START_SECONDS,
            check=False,
        )
        return done.returncode, _object(done.stdout)

    def _seat_dir(self, seat: JSON) -> pathlib.Path | None:
        if not isinstance(seat, str) or seat not in vc.SEATS:
            return None
        if seat not in self._seat_dirs:
            path = self._folder() / "seats" / seat
            path.parent.mkdir(mode=0o700, exist_ok=True)
            code, _made = self._qd("seat", "init", "--seat", seat, "--seat-dir", str(path))
            if code != 0:
                raise RuntimeError(f"qd seat init failed for {seat}")
            self._seat_dirs[seat] = path
        return self._seat_dirs[seat]

    def _spool_counts(self, seat: str, path: pathlib.Path) -> dict[str, JSON]:
        _code, status = self._qd("seat", "status", "--seat", seat, "--seat-dir", str(path))
        return vc.as_dict(status.get("spool"))

    def _fs_symlink(self, op: Op) -> Reply:
        path, target = self._seat_dir(op.get("seat")), op.get("target")
        if path is None:
            return refused(404, "not_found", "no such seat")
        if not isinstance(target, str) or PLAIN_NAME.fullmatch(target) is None:
            return refused(400, "bad_request", "the target is not one plain file name")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path / target)
        os.symlink(str(self._folder() / "outside" / target), path / target)
        return Reply(200, "planted")

    def _seat_spool_drop(self, op: Op) -> Reply:
        seat, name, target = vc.as_str(op.get("seat")), op.get("name"), op.get("symlink_to")
        path = self._seat_dir(seat)
        if path is None:
            return refused(404, "not_found", "no such seat")
        content = op.get("content")
        data = json.dumps(content).encode("utf-8") if isinstance(content, dict) else vc.content_bytes(op)
        planted = "symlink_to" in op
        if not isinstance(name, str) or PLAIN_NAME.fullmatch(name) is None or (planted and not isinstance(target, str)):
            return refused(400, "bad_request", "the name is not one plain file name inside the spool folder")
        if not planted and data is None:
            return refused(400, "bad_request", "the drop has no content")
        with self._spool_gate:
            before = self._spool_counts(seat, path)
            entry = path / "spool" / name
            with contextlib.suppress(FileNotFoundError):
                os.unlink(entry)
            if planted:
                os.symlink(vc.as_str(target), entry)
            else:
                entry.write_bytes(data or b"")
                os.chmod(entry, 0o600)
            after = self._spool_counts(seat, path)
            if vc.as_int(after.get("total")) > vc.as_int(before.get("total")):
                message_id = vc.as_str(_object(data or b"").get("id"))
                self._spools.setdefault(seat, []).append(message_id)
                return Reply(200, "published", {"id": message_id, "spool": after})
            if vc.as_int(after.get("invalid")) > vc.as_int(before.get("invalid")):
                return Reply(422, "rejected_symlink" if planted else "rejected_malformed", {"spool": after})
            return Reply(422, "rejected_ignored", {"spool": after})


class SelfCheck:
    def __init__(self, stack: LocalStack) -> None:
        self.stack = stack
        self.held: dict[str, JSON] = {}

    def note(self, name: str, passed: bool, seen: JSON = None) -> None:
        self.held[name] = True if passed else {"failed": True, "seen": seen}

    def call(self, method: str, path: str, body: Mapping[str, JSON] | None = None) -> tuple[int, dict[str, JSON]]:
        status, _headers, raw = self.stack._http(method, path, body)
        return status, _object(raw)

    def done(self, op: Op) -> Reply:
        return self.stack.apply(op) or Reply(0, "not_owned")

    def card(self, ask_id: str) -> dict[str, JSON]:
        _status, fleets = self.call("GET", "/captain/fleets")
        main = self.stack._home().ledger_id("main")
        for card in vc.as_list(fleets.get("cards")):
            origin = vc.as_dict(vc.as_dict(card).get("origin"))
            if (origin.get("ledgerId"), origin.get("askId")) == (main, ask_id):
                return vc.as_dict(card)
        return {}

    def answer(self, card: Mapping[str, JSON], key: str) -> tuple[int, dict[str, JSON]]:
        body: dict[str, JSON] = {
            "rev": card.get("rev"),
            "offerHash": card.get("offerHash"),
            "pick": "A",
            "note": "",
            "requestKey": key,
        }
        return self.call("POST", f"/captain/cards/{card.get('id')}/answer", body)

    def fleets_and_cards(self) -> None:
        status, meta = self.call("GET", "/captain/api/meta")
        ledgers = [
            vc.as_dict(row)
            for machine in vc.as_list(meta.get("machines"))
            for row in vc.as_list(vc.as_dict(machine).get("ledgers"))
        ]
        states = sorted(f"{vc.as_str(row.get('fleet'))}:{vc.as_str(row.get('ledgerState'))}" for row in ledgers)
        self.note("meta", status == 200 and states == ["main:current", "side:current"], [status, vc.jlist(states)])
        status, fleets = self.call("GET", "/captain/fleets")
        cards = [vc.as_str(vc.as_dict(card).get("id")) for card in vc.as_list(fleets.get("cards"))]
        self.note("fleets", status == 200 and len(cards) == len(set(cards)) == 3, [status, vc.jlist(cards)])
        status, applied = self.answer(self.card("a43"), "self-check-a43")
        by = [vc.as_dict(row).get("by") for row in vc.as_list(vc.dig(self.stack.observe(), "local", "decisions"))]
        self.note("answer_a43", (status, applied.get("answerState"), by) == (200, "applied", ["web"]), [applied, by])
        stale = self.card("a42")
        rotated = self.done(
            {
                "op": "card_rotate",
                "ledger": vc.as_dict(stale.get("origin")).get("ledgerId"),
                "ask_id": "a42",
                "what_changed": ["The check page was rebuilt"],
            }
        )
        status, late = self.answer(stale, "self-check-a42")
        fresh_rev = vc.as_int(rotated.body.get("rev"), -1)
        self.note(
            "rotate_a42",
            rotated.code == "rotated"
            and (status, late.get("error"), late.get("currentRev")) == (409, "hold_superseded", fresh_rev)
            and fresh_rev == vc.as_int(stale.get("rev")) + 1,
            [rotated.to_json(), status, late],
        )

    def chat(self) -> None:
        status, sent = self.call(
            "POST", "/captain/api/chat/bot-c/send", {"text": "Is the build green?", "clientId": "c1"}
        )
        self.note("chat_send", status == 200 and isinstance(sent.get("id"), str), [status, sent])
        picture = self.done({"op": "media_put", "actor": "bot-c", "name": "shot.png", "content_hex": tiny_png().hex()})
        said = self.done(
            {
                "op": "seat_reply",
                "actor": "bot-c",
                "seat": "bot-c",
                "client_id": "r1",
                "text": "Yes, see the picture.",
                "answers": [sent.get("id")],
                "quote": {"msg_id": sent.get("id"), "text": "build green"},
                "attachments": [picture.body.get("sha256")],
            }
        )
        self.note("seat_reply", picture.code == "stored" and said.code == "sent", [picture.to_json(), said.to_json()])
        status, thread = self.call("GET", "/captain/api/chat/bot-c")
        messages = [vc.as_dict(item) for item in vc.as_list(thread.get("messages"))]
        mine = next((item for item in messages if item.get("id") == sent.get("id")), {})
        theirs = next((item for item in messages if item.get("id") == said.body.get("msg_id")), {})
        shas = [vc.as_dict(item).get("sha256") for item in vc.as_list(theirs.get("attachments"))]
        self.note(
            "thread",
            status == 200
            and vc.dig(mine, "receipt", "state") == "read"
            and vc.dig(theirs, "quote", "id") == sent.get("id")
            and shas == [picture.body.get("sha256")]
            and theirs.get("answers") == [sent.get("id")],
            [status, vc.jlist(messages)],
        )
        body: dict[str, JSON] = {"fromSeatId": "bot-c", "messageId": said.body.get("msg_id"), "clientId": "f1"}
        status, forwarded = self.call("POST", "/captain/api/chat/bot-a/forward", body)
        origin = vc.as_dict(forwarded.get("forwardedFrom"))
        self.note(
            "forward",
            status == 200 and (origin.get("seatId"), origin.get("messageId")) == ("bot-c", said.body.get("msg_id")),
            [status, forwarded],
        )

    def proof(self) -> None:
        card = self.card("a42")
        sha = vc.as_str(vc.as_dict(next(iter(vc.as_list(card.get("proof"))), None)).get("sha256"))
        ask = f"{vc.dig(card, 'origin', 'ledgerId')}:{card.get('epoch')}:a42"
        body: dict[str, JSON] = {"proofSha256": sha, "requestKey": "self-check-proof"}
        status, fetched = self.call("POST", f"/captain/asks/{ask}/fetch-proof", body)
        code, headers, raw = self.stack._http("GET", f"/captain/media/{sha}")
        problems = vc.inert_html_problems(headers)
        source = self.stack._home().proof_path("main", "a42", sha)
        self.note(
            "proof",
            (status, fetched.get("answerState"), code, hashlib.sha256(raw).hexdigest(), problems)
            == (200, "applied", 200, sha, [])
            and source is not None
            and source.read_bytes() == raw,
            [status, fetched, code, headers.get("content-security-policy"), vc.jlist(problems), str(source)],
        )

    def browser(self) -> None:
        config = self.stack.wire_config()
        cookie = vc.as_str(vc.dig(config, "credentials", vc.CAPTAIN, "cookie"))
        opened = self.stack.browser_url()
        base, _, token = opened.partition("/#bootstrap=")
        status, headers, _raw = self.stack._http("POST", "/captain/api/session", {"bootstrap": token}, session=False)
        page, served, html = self.stack._http("GET", "/queue", session=False)
        self.note(
            "browser",
            base == config.get("base_url")
            and cookie.startswith(SESSION_COOKIE + "=")
            and status == 200
            and SESSION_COOKIE in headers.get("set-cookie", "")
            and page == 200
            and served.get("content-type", "").startswith("text/html")
            and b"<script" in html,
            [base, status, page, served.get("content-type")],
        )


def self_check() -> int:
    stack = LocalStack()
    check = SelfCheck(stack)
    summary: dict[str, JSON] = {"self_check": "real_local"}
    try:
        began = time.monotonic()
        stack.reset(vc.SEED)
        summary["first_reset_seconds"] = round(time.monotonic() - began, 3)
        began = time.monotonic()
        stack.reset(vc.SEED)
        summary["reset_seconds"] = round(time.monotonic() - began, 3)
        check.fleets_and_cards()
        check.chat()
        check.proof()
        check.browser()
    finally:
        stack.close()
    summary["checks"] = check.held
    summary["ok"] = bool(check.held) and all(value is True for value in check.held.values())
    sys.stdout.write(json.dumps(summary, sort_keys=True) + "\n")
    return 0 if summary["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="real_local")
    parser.add_argument("--self-check", action="store_true")
    if not parser.parse_args().self_check:
        parser.print_usage()
        return 2
    return self_check()


if __name__ == "__main__":
    sys.exit(main())
