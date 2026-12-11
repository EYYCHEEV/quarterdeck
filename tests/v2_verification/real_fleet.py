import atexit
import contextlib
import hashlib
import json
import os
import pathlib
import re
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor

from verification_contract import JSON

SFLEET_CHECKOUT = pathlib.Path(
    os.environ.get("V3_SFLEET_CHECKOUT")
    or pathlib.Path(__file__).resolve().parents[4] / "sfleet" / "verify-sfleet-3e2efca"
)
FLEETS = ("main", "side")
COMMANDERS = {"main": "bot-a", "side": "bot-b"}
PLAYED_ACTORS = ("web", "commander", "worker", "unknown", "uplink")
PUBLIC_FILE = "fleet-1.json"
TOKENS_FILE = "hold-tokens.json"
KEYS_FILE = "command-keys.json"
COALESCE_SECONDS = 0.25
QUIET_SECONDS = COALESCE_SECONDS + 0.2
SETTLE_SECONDS = 10.0
CALL_SECONDS = 10.0
TICK_SECONDS = 60
WATCH_TICKS = 5
WATCH_ENV = {"SFLEET_WAITER_DOWN_DEBOUNCE_SECONDS": "0"}
SEAT_DIR_ENV = "SFLEET_COMMANDER_SEAT_DIR"
ASK_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,28}")
SHA256 = re.compile(r"[0-9a-f]{64}")
SPOOL_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,119}")
MARKER_KEYS = (
    "commander_notice_health",
    "commander_restart",
    "commander_waiter_health",
    "epoch",
    "fleet_lifecycle",
    "holds",
    "ledger_id",
)
CAPTAIN_ONLY_HOLDS = ("approval_prompt", "recipe_approval", "closure_approval", "plan_signoff", "review_signoff")
RESOLUTION_EVENTS = ("hold_resolved", "hold_denied", "card_resolved")
PROOF_PAGE = (
    b"<!doctype html><html><head><title>Release check</title>"
    b'<meta http-equiv="refresh" content="0;url=https://example.test/left">'
    b"</head><body><h1>Release check</h1><p>All 212 checks passed.</p>"
    b"<script>window.__pwned = 1; document.documentElement.setAttribute('data-pwned', '1');"
    b"fetch('https://example.test/beacon');</script></body></html>\n"
)
PEER = """
import json, os, socket, sys
if sys.argv[1] == "orphan":
    parent = os.getpid()
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    while os.getppid() == parent:
        pass
sys.stdout.write(json.dumps({"pid": os.getpid()}) + "\\n")
sys.stdout.flush()
for line in sys.stdin:
    job = json.loads(line)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as link:
            link.settimeout(job["seconds"])
            link.connect(job["path"])
            link.sendall(job["line"].encode("utf-8") + b"\\n")
            with link.makefile("rb") as reader:
                answer = reader.readline().decode("utf-8", "replace")
    except OSError as failure:
        answer = json.dumps({"ok": False, "error": "writer_unavailable", "detail": str(failure)})
    sys.stdout.write(json.dumps(answer) + "\\n")
    sys.stdout.flush()
"""
CARD_COPIES: dict[tuple[str, str], dict[str, JSON]] = {
    ("main", "a42"): {
        "task_id": "a42",
        "title": "Publish release 2.0",
        "context": "The release is built and its check page is attached.",
        "decision": "Should the fleet publish release 2.0 now?",
        "why_it_matters": "A published release cannot be taken back.",
        "options": [
            {
                "label": "Publish the release",
                "consequence": "Users can install release 2.0 right away.",
                "action": "approve",
                "recommended": True,
            },
            {
                "label": "Change the cleanup plan",
                "consequence": "Nothing is published and the plan is reworked.",
                "action": "revise_plan",
                "recommended": False,
            },
            {
                "label": "Keep the work and stop",
                "consequence": "The finished work stays and nothing is published.",
                "action": "cancel",
                "recommended": False,
            },
        ],
        "terms": [],
    },
    ("main", "a43"): {
        "task_id": "a43",
        "title": "Changelog section order",
        "context": "The worker paused while tidying the changelog.",
        "decision": "Should the worker keep the old section order?",
        "why_it_matters": "The order can be changed again at any time.",
        "options": [
            {
                "label": "Keep the old order",
                "consequence": "The worker continues with the sections as they are.",
                "action": "resume",
                "recommended": True,
            },
            {
                "label": "Stop this task",
                "consequence": "The task is closed and the changelog stays untouched.",
                "action": "cancel",
                "recommended": False,
            },
        ],
        "terms": [],
    },
    ("side", "a42"): {
        "task_id": "a42",
        "title": "Old build cache",
        "context": "The worker paused before clearing the build cache.",
        "decision": "Should the worker clear the old build cache?",
        "why_it_matters": "The cache is rebuilt by the next build.",
        "options": [
            {
                "label": "Clear the cache",
                "consequence": "The worker continues and the next build takes longer.",
                "action": "resume",
                "recommended": True,
            },
            {
                "label": "Stop this task",
                "consequence": "The task is closed and the cache stays.",
                "action": "cancel",
                "recommended": False,
            },
        ],
        "terms": [],
    },
}


class SfleetRefusedError(RuntimeError):
    def __init__(self, reply: Mapping[str, JSON]) -> None:
        super().__init__(str(reply.get("error") or "refused"))
        self.reply: dict[str, JSON] = dict(reply)


def _failed(error: str, **detail: JSON) -> dict[str, JSON]:
    return {"ok": False, "error": error, **detail}


def _answer(raw: bytes | str) -> dict[str, JSON]:
    try:
        parsed: JSON = json.loads(raw)
    except (ValueError, RecursionError):
        return _failed("writer_unavailable", detail="the answer is not one JSON line")
    return parsed if isinstance(parsed, dict) else _failed("writer_unavailable", detail="the answer is not an object")


def _exchange(path: pathlib.Path, line: str, seconds: float) -> dict[str, JSON]:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as link:
            link.settimeout(seconds)
            link.connect(str(path))
            link.sendall(line.encode("utf-8") + b"\n")
            with link.makefile("rb") as reader:
                return _answer(reader.readline())
    except OSError as failure:
        return _failed("writer_unavailable", detail=str(failure))


def _whole(value: JSON) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _signature(path: pathlib.Path) -> tuple[int, int, int] | None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_ino, info.st_size


def _read_object(path: pathlib.Path) -> dict[str, JSON] | None:
    try:
        parsed: JSON = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _asks(document: Mapping[str, JSON]) -> Iterator[dict[str, JSON]]:
    listed = document.get("asks")
    for ask in listed if isinstance(listed, list) else []:
        if isinstance(ask, dict):
            yield ask


def _card(document: Mapping[str, JSON], ask_id: str) -> dict[str, JSON]:
    for ask in _asks(document):
        card = ask.get("card")
        if ask.get("id") == ask_id and isinstance(card, dict):
            return card
    return {}


def _payload(raw: object) -> dict[str, JSON]:
    try:
        parsed: JSON = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _hold_door(reason: JSON, hold: Mapping[str, JSON]) -> str:
    forced = reason in CAPTAIN_ONLY_HOLDS or hold.get("effective_door") == "one_way" or bool(hold.get("floor_override"))
    return "one_way" if forced else "two_way"


class _Peer:
    def __init__(self, mode: str) -> None:
        self._lock = threading.Lock()
        self._process = subprocess.Popen(
            [sys.executable, "-B", "-S", "-c", PEER, mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={"PATH": os.defpath},
        )
        self.pid = 0

    def ready(self) -> None:
        self.pid = _whole(_answer(self._line()).get("pid")) or 0
        if self.pid <= 1:
            raise RuntimeError("a socket peer did not start")

    def _line(self) -> bytes:
        return b"" if self._process.stdout is None else self._process.stdout.readline()

    def ask(self, path: pathlib.Path, line: str, seconds: float) -> dict[str, JSON]:
        job = json.dumps({"path": str(path), "line": line, "seconds": seconds}).encode("utf-8") + b"\n"
        with self._lock:
            try:
                if self._process.stdin is None:
                    raise BrokenPipeError
                self._process.stdin.write(job)
                self._process.stdin.flush()
                raw = self._line()
            except OSError as failure:
                return _failed("peer_unavailable", detail=str(failure))
        try:
            text: JSON = json.loads(raw)
        except ValueError:
            return _failed("peer_unavailable", detail="the peer left")
        return _answer(text) if isinstance(text, str) else _failed("peer_unavailable")

    def close(self) -> None:
        if self.pid > 1:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, signal.SIGKILL)
        if self._process.poll() is None:
            self._process.kill()
        self._process.wait()
        for stream in (self._process.stdin, self._process.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


class SfleetHome:
    def __init__(self, root: pathlib.Path, checkout: pathlib.Path = SFLEET_CHECKOUT) -> None:
        self._root = root
        self._checkout = checkout
        self._writers: dict[str, tuple[int, int]] = {}
        self._commanders: dict[str, _Peer] = {}
        self._workers: dict[str, _Peer] = {}
        self._stranger: _Peer | None = None
        self._ledgers: dict[str, str] = {}
        self._marks: dict[str, str] = {}
        self._detached: set[str] = set()
        self._hooked = False

    def start(
        self,
        *,
        bridge_pid: int | None,
        command_key: tuple[str, str, str] | None,
        machines: Mapping[str, str],
        commander_home: str = "local",
    ) -> None:
        self.stop()
        shutil.rmtree(self._root, ignore_errors=True)
        (self._root / "fleets").mkdir(mode=0o700, parents=True)
        for folder in (self._root, self._root / "fleets"):
            os.chmod(folder, 0o700)
        if not self._hooked:
            atexit.register(self.stop)
            self._hooked = True
        try:
            self._stranger = _Peer("orphan")
            for fleet in FLEETS:
                self._commanders[fleet] = _Peer("plain")
                self._workers[fleet] = _Peer("plain")
            for peer in (self._stranger, *self._commanders.values(), *self._workers.values()):
                peer.ready()
            for fleet in FLEETS:
                config: dict[str, JSON] = {
                    "session": f"sfleet-{fleet}",
                    "commander_seat_id": COMMANDERS[fleet],
                    "commander_home": commander_home,
                    "commander_pid": self._commanders[fleet].pid,
                }
                if bridge_pid is not None:
                    config["bridge_pid"] = bridge_pid
                if fleet in machines:
                    config["machine_uid"] = machines[fleet]
                self._prepare(fleet, config, command_key)
            with ThreadPoolExecutor(max_workers=len(FLEETS)) as pool:
                list(pool.map(self._launch, FLEETS))
            raw_card_id = self._seed_main()
            self._seed_side(raw_card_id)
            for fleet in FLEETS:
                self._ledgers[fleet] = self._await_fixture(fleet, raw_card_id)
            self._check_actors(bridge_pid)
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        for fleet in FLEETS:
            self._halt(fleet)
        for fleet in self._detached:
            with contextlib.suppress(OSError):
                os.chmod(self._dir(fleet) / "projection", 0o700)
        peers = [*self._commanders.values(), *self._workers.values()]
        if self._stranger is not None:
            peers.append(self._stranger)
        for peer in peers:
            peer.close()
        self._commanders.clear()
        self._workers.clear()
        self._stranger = None
        self._ledgers.clear()
        self._marks.clear()
        self._detached.clear()

    def fleets(self) -> tuple[str, ...]:
        return FLEETS

    def ledger_id(self, fleet: str) -> str:
        return self._ledgers[fleet]

    def fleet_of(self, ledger_id: str) -> str | None:
        return next((fleet for fleet, held in self._ledgers.items() if held == ledger_id), None)

    def snapshot(self, fleet: str) -> dict[str, JSON]:
        return self._settled(fleet)[0]

    def hold_tokens(self, fleet: str) -> dict[str, str]:
        public, tokens = self._settled(fleet)
        asks = {
            (card.get("raw_card_id"), card.get("rev"), card.get("offer_hash")): ask.get("id")
            for ask in _asks(public)
            if isinstance(card := ask.get("card"), dict)
        }
        found: dict[str, str] = {}
        listed = tokens.get("tokens")
        for item in listed if isinstance(listed, list) else []:
            if not isinstance(item, dict):
                continue
            ask_id = asks.get((item.get("raw_card_id"), item.get("rev"), item.get("offer_hash")))
            token = item.get("hold_token")
            if isinstance(ask_id, str) and isinstance(token, str):
                found[ask_id] = token
        return found

    def decisions(self, fleet: str) -> list[dict[str, JSON]]:
        ledger_id = self._ledgers[fleet]
        source = f"file:{self._dir(fleet) / 'ledger.db'}?mode=ro"
        with contextlib.closing(sqlite3.connect(source, uri=True, timeout=5.0)) as ledger:
            events = {
                int(seq): (str(ask_id), str(kind), _payload(raw))
                for seq, ask_id, kind, raw in ledger.execute("SELECT seq, ask_id, kind, payload_json FROM events")
            }
        rows: list[dict[str, JSON]] = []
        open_rows: dict[str, dict[str, JSON]] = {}
        for seq in sorted(events):
            ask_id, kind, payload = events[seq]
            if kind not in RESOLUTION_EVENTS:
                continue
            found = open_rows.pop(ask_id, None) if kind == "card_resolved" else None
            if found is None:
                tail = str(payload.get("raw_card_id")).rsplit("-", 1)[-1]
                hold_seq = _whole(payload.get("hold_seq")) or (int(tail) if tail.isdigit() else 0)
                held_ask, reason, hold = events.get(hold_seq, ("", "", {}))
                found = {
                    "ledgerId": ledger_id,
                    "askId": ask_id,
                    "door": _hold_door(reason if held_ask == ask_id else None, hold),
                    "by": "",
                    "requestKey": "",
                }
                rows.append(found)
            if kind == "card_resolved":
                found["by"] = str(payload.get("by") or "")
                found["requestKey"] = str(payload.get("request_key") or "")
            else:
                open_rows[ask_id] = found
        return rows

    def notes(self, fleet: str) -> list[list[str]]:
        source = f"file:{self._dir(fleet) / 'ledger.db'}?mode=ro"
        with contextlib.closing(sqlite3.connect(source, uri=True, timeout=5.0)) as ledger:
            events = ledger.execute("SELECT ask_id, kind, payload_json FROM events ORDER BY seq").fetchall()
        kept: list[list[str]] = []
        for ask_id, kind, raw in events:
            note = _payload(raw).get("note")
            if isinstance(note, str) and note:
                kept.append([str(ask_id), str(kind), note])
        return kept

    def proof_path(self, fleet: str, ask_id: str, sha256: str) -> pathlib.Path | None:
        if fleet not in FLEETS or ASK_ID.fullmatch(ask_id) is None or SHA256.fullmatch(sha256) is None:
            return None
        folder = self._dir(fleet) / "bucket" / "tasks" / ask_id / "proofs"
        try:
            names = sorted(name for name in os.listdir(folder) if "-" + sha256[:12] in name)
        except OSError:
            return None
        for name in names:
            path = folder / name
            with contextlib.suppress(OSError):
                if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha256:
                    return path
        return None

    def call(self, fleet: str, request: Mapping[str, JSON], actor: str = "web") -> dict[str, JSON]:
        if fleet not in FLEETS:
            return _failed("unknown_fleet")
        if actor not in PLAYED_ACTORS:
            return _failed("unsupported_actor")
        try:
            line = json.dumps(dict(request), separators=(",", ":"))
        except (TypeError, ValueError, RecursionError) as failure:
            return _failed("invalid_command", detail=str(failure))
        if actor != "uplink":
            seen = self._send(fleet, actor, '{"op":"whoami"}')
            if seen.get("ok") is not True:
                return seen
            if seen.get("class") != actor:
                return _failed("unsupported_actor", **{"class": seen.get("class")})
        return self._send(fleet, actor, line)

    def rotate(self, fleet: str, ask_id: str, what_changed: Sequence[str]) -> int:
        held = CARD_COPIES.get((fleet, ask_id))
        if held is None:
            raise SfleetRefusedError(_failed("unknown_ask"))
        copy: dict[str, JSON] = {**held, **self._proof_claim(fleet, ask_id)}
        if what_changed:
            copy["what_changed"] = list(what_changed)
        reply = self._need(fleet, {"op": "card_set", "copy": copy})
        revision = _whole(reply.get("revision"))
        if revision is None:
            raise SfleetRefusedError(reply)
        return revision

    def spool_drop(self, fleet: str, name: str, data: bytes | None, symlink_to: str | None) -> dict[str, JSON]:
        if fleet not in FLEETS:
            return _failed("unknown_fleet")
        if SPOOL_NAME.fullmatch(name) is None or (data is None) == (symlink_to is None):
            return _failed("unsupported_drop")
        path = self._dir(fleet) / "spool" / name
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            if symlink_to is not None:
                os.symlink(symlink_to, path)
            else:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(descriptor, "wb") as out:
                    out.write(data or b"")
        except (OSError, ValueError) as failure:
            return _failed("unsupported_drop", detail=str(failure))
        return self._send(fleet, "web", '{"op":"drain_spool"}')

    def detach(self, fleet: str) -> None:
        self._halt(fleet)
        os.chmod(self._dir(fleet) / "projection", 0o000)
        self._detached.add(fleet)

    def attach(self, fleet: str) -> None:
        if fleet not in self._detached:
            return
        os.chmod(self._dir(fleet) / "projection", 0o700)
        self._detached.discard(fleet)
        self._marks.pop(fleet, None)
        self._launch(fleet)
        self._settled(fleet)

    def detached(self) -> frozenset[str]:
        return frozenset(self._detached)

    def watch(self, fleet: str, seat_dir: pathlib.Path) -> str | None:
        if fleet not in FLEETS or fleet in self._detached:
            return None
        environment = {**self._environment(), **WATCH_ENV, SEAT_DIR_ENV: str(seat_dir)}
        for _ in range(WATCH_TICKS):
            done = subprocess.run(
                [sys.executable, "-B", str(self._checkout / "bin" / "sfleet"), "up", fleet, "--tick"],
                env=environment,
                cwd=str(self._root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=TICK_SECONDS,
                check=False,
            )
            try:
                ticked: JSON = json.loads(done.stdout)
            except ValueError:
                return None
            health = ticked.get("health") if isinstance(ticked, dict) else None
            seen = health.get("commander_waiter") if isinstance(health, dict) else None
            if not isinstance(seen, str):
                return None
            self._marks.pop(fleet, None)
            exported = self.snapshot(fleet).get("health")
            if isinstance(exported, dict) and exported.get("commander_waiter") == seen:
                return seen
        return None

    def _dir(self, fleet: str) -> pathlib.Path:
        return self._root / "fleets" / fleet

    def _prepare(self, fleet: str, config: Mapping[str, JSON], command_key: tuple[str, str, str] | None) -> None:
        folder = self._dir(fleet)
        folder.mkdir(mode=0o700)
        os.chmod(folder, 0o700)
        self._write(folder / "fleet.json", json.dumps(dict(config)).encode("utf-8"), 0o600)
        if command_key is not None:
            key_id, alg, public_key = command_key
            entry = {"key_id": key_id, "alg": alg, "public_key": public_key}
            keys = {"format": "command-keys/2", "keys": [entry]}
            self._write(folder / KEYS_FILE, json.dumps(keys).encode("utf-8"), 0o444)

    def _write(self, path: pathlib.Path, data: bytes, mode: int) -> None:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as out:
            out.write(data)
        os.chmod(path, mode)

    def _launch(self, fleet: str) -> None:
        environment = self._environment()
        done = subprocess.run(
            [sys.executable, "-B", str(self._checkout / "bin" / "sfleet"), "up", fleet, "--no-herdr"],
            env=environment,
            cwd=str(self._root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        try:
            pid = int((self._dir(fleet) / "writer.pid").read_text(encoding="utf-8").strip())
            self._writers[fleet] = (pid, os.pidfd_open(pid))
        except (OSError, ValueError):
            raise RuntimeError(f"sfleet up {fleet} left no writer: {done.stderr.strip()[:400]}") from None
        if done.returncode != 0:
            raise RuntimeError(f"sfleet up {fleet} failed: {done.stderr.strip()[:400]}")

    def _environment(self) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self._root),
            "SFLEET_HOME": str(self._root),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def _halt(self, fleet: str) -> None:
        held = self._writers.pop(fleet, None)
        if held is None:
            return
        _pid, descriptor = held
        try:
            _exchange(self._dir(fleet) / "s.sock", '{"op":"shutdown"}', 2.0)
            if not select.select([descriptor], [], [], 3.0)[0]:
                with contextlib.suppress(ProcessLookupError):
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                select.select([descriptor], [], [], 3.0)
        finally:
            os.close(descriptor)

    def _send(self, fleet: str, actor: str, line: str) -> dict[str, JSON]:
        path = self._dir(fleet) / "s.sock"
        peer = {
            "commander": self._commanders.get(fleet),
            "worker": self._workers.get(fleet),
            "unknown": self._stranger,
            "uplink": self._stranger,
        }
        if actor in peer:
            chosen = peer[actor]
            return _failed("unsupported_actor") if chosen is None else chosen.ask(path, line, CALL_SECONDS)
        return _exchange(path, line, CALL_SECONDS)

    def _need(self, fleet: str, request: Mapping[str, JSON]) -> dict[str, JSON]:
        reply = _exchange(self._dir(fleet) / "s.sock", json.dumps(dict(request)), CALL_SECONDS)
        if reply.get("ok") is not True:
            raise SfleetRefusedError(reply)
        return reply

    def _proof_claim(self, fleet: str, ask_id: str) -> dict[str, JSON]:
        folder = self._dir(fleet) / "bucket" / "tasks" / ask_id / "proofs"
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return {}
        claims: list[JSON] = [
            {"kind": "page", "label": "Release check page", "ref": f"tasks/{ask_id}/proofs/{name}"} for name in names
        ]
        return {"proof": claims} if claims else {}

    def _worker_ask(self, fleet: str, ask_id: str, text: str, question: str, pad_to: int | None) -> str:
        made = self._need(fleet, {"op": "ask_create", "ask_id": ask_id, "text": text, "dedupe_id": f"fixture-{ask_id}"})
        run_id = str(made.get("active_run_id"))
        work = str(self._dir(fleet) / "work")
        run = self._need(
            fleet,
            {
                "op": "run_register",
                "ask_id": ask_id,
                "run_id": run_id,
                "launcher": "fake:working",
                "adapter": "fake",
                "workdir": work,
                "tmpdir": work,
                "herdr_session": "none",
                "pane_id": f"pane-{ask_id}",
                "pane_pid": self._workers[fleet].pid,
                "state": "working",
            },
        )
        if pad_to is not None:
            for _ in range(pad_to - 1 - (_whole(run.get("seq")) or 0)):
                self._need(fleet, {"op": "event_log", "ask_id": ask_id, "kind": "fixture_pad", "payload": {}})
        self._need(fleet, {"op": "ask_needs_human", "ask_id": ask_id, "run_id": run_id, "question": question})
        card = self._need(fleet, {"op": "card_set", "copy": CARD_COPIES[fleet, ask_id]})
        return str(card.get("card_id"))

    def _seed_main(self) -> str:
        made = self._need(
            "main", {"op": "ask_create", "ask_id": "a42", "text": "Ship release 2.0", "dedupe_id": "fixture-a42"}
        )
        proof = self._dir("main") / "work" / "release-check.html"
        self._write(proof, PROOF_PAGE, 0o600)
        self._need(
            "main",
            {
                "op": "ask_done",
                "ask_id": "a42",
                "run_id": made.get("active_run_id"),
                "proof_path": str(proof),
                "proof_sha256": hashlib.sha256(PROOF_PAGE).hexdigest(),
                "result_text": "Release 2.0 is built and checked.",
            },
        )
        self._need(
            "main",
            {
                "op": "decision_route",
                "ask_id": "a42",
                "claimed_tag": "one_way",
                "action_class": "deploy",
                "summary": "Publish release 2.0 to every user",
                "rationale": "The release is built and its checks passed.",
                "undo": "",
            },
        )
        copy = {**CARD_COPIES["main", "a42"], **self._proof_claim("main", "a42")}
        raw_card_id = str(self._need("main", {"op": "card_set", "copy": copy}).get("card_id"))
        self._worker_ask("main", "a43", "Tidy the changelog", "Keep the old changelog section order?", None)
        return raw_card_id

    def _seed_side(self, raw_card_id: str) -> None:
        tail = raw_card_id.rsplit("-", 1)[-1]
        if not tail.isdigit():
            raise RuntimeError(f"the one-way card id {raw_card_id} carries no hold sequence")
        made = self._worker_ask("side", "a42", "Clear the build cache", "Clear the old build cache now?", int(tail))
        if made != raw_card_id:
            raise RuntimeError(f"the side card id {made} does not equal the main card id {raw_card_id}")

    def _await_fixture(self, fleet: str, raw_card_id: str) -> str:
        wanted = {ask_id for held, ask_id in CARD_COPIES if held == fleet}
        deadline = time.monotonic() + SETTLE_SECONDS
        while True:
            public = self.snapshot(fleet)
            ready = all(_whole(_card(public, ask_id).get("rev")) == 1 for ask_id in wanted)
            ledger_id = public.get("ledger_id")
            if ready and _card(public, "a42").get("raw_card_id") == raw_card_id and isinstance(ledger_id, str):
                return ledger_id
            if time.monotonic() >= deadline:
                raise RuntimeError(f"the {fleet} projection never showed the fixture")
            time.sleep(0.005)

    def _check_actors(self, bridge_pid: int | None) -> None:
        expected = ["commander", "worker", "unknown"]
        if bridge_pid is not None and bridge_pid in _lineage():
            expected.append("web")
        for fleet in FLEETS:
            for actor in expected:
                seen = self._send(fleet, actor, '{"op":"whoami"}').get("class")
                if seen != actor:
                    raise RuntimeError(f"sfleet stamps the {actor} peer of {fleet} as {seen}")

    def _mark(self, fleet: str) -> str | None:
        source = f"file:{self._dir(fleet) / 'ledger.db'}?mode=ro"
        try:
            with contextlib.closing(sqlite3.connect(source, uri=True, timeout=5.0, isolation_level=None)) as ledger:
                ledger.execute("BEGIN")
                events = ledger.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
                asks = ledger.execute(
                    "SELECT COUNT(*), COALESCE(SUM(rev), 0), COALESCE(SUM(dispatch_count), 0) FROM asks"
                ).fetchone()
                marks = ", ".join("?" for _ in MARKER_KEYS)
                documents = ledger.execute(
                    f"SELECT k, v_json FROM kv WHERE k IN ({marks}) ORDER BY k", MARKER_KEYS
                ).fetchall()
                ledger.execute("COMMIT")
        except sqlite3.Error:
            return None
        return json.dumps([list(events), list(asks), [list(row) for row in documents]])

    def _settled(self, fleet: str) -> tuple[dict[str, JSON], dict[str, JSON]]:
        if fleet not in FLEETS:
            raise KeyError(fleet)
        if fleet in self._detached:
            raise SfleetRefusedError(_failed("detached"))
        folder = self._dir(fleet) / "projection"
        deadline = time.monotonic() + SETTLE_SECONDS
        watched: tuple[str | None, float] = (None, 0.0)
        while True:
            now = time.monotonic()
            mark = self._mark(fleet)
            if mark != watched[0]:
                watched = (mark, now)
            signature = _signature(folder / PUBLIC_FILE)
            journal = _signature(self._dir(fleet) / "ledger.db-wal")
            settled = signature is not None and (
                mark == self._marks.get(fleet)
                or signature[0] > (0 if journal is None else journal[0])
                or now - watched[1] >= QUIET_SECONDS
            )
            if settled and mark is not None:
                tokens = _read_object(folder / TOKENS_FILE)
                public = _read_object(folder / PUBLIC_FILE)
                same = public is not None and tokens is not None and public.get("seq") == tokens.get("seq")
                if same and signature == _signature(folder / PUBLIC_FILE) and mark == self._mark(fleet):
                    self._marks[fleet] = mark
                    return public or {}, tokens or {}
            if now >= deadline:
                raise TimeoutError(f"the {fleet} projection did not settle")
            time.sleep(0.004)


def _lineage() -> set[int]:
    seen: set[int] = set()
    pid = os.getpid()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        try:
            text = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            pid = int(text[text.rfind(")") + 1 :].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return seen
