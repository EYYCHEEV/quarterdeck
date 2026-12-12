import contextlib
import json
import os
import pathlib
import re
import select
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import verification_contract as vc
from verification_contract import JSON, Op, Reply

REPO = pathlib.Path(__file__).resolve().parents[2]
QD = REPO / "packages" / "qd-cli" / "bin" / "qd"
LOCK_HOLDER = REPO / "omp-quarterdeck" / "lock-holder.py"
LOCK_NAME = "waiter.lock"
LOCKED = b"locked\n"
HELD_EXIT = 75
OWNER_PID_ENV = "QD_OWNER_PID"
RUNTIME = "agy"
TURN_OUTCOMES = {"normal": "NO_TOOL_CALL", "error": "ERROR", "canceled": "USER_CANCELED"}
MAX_INVOCATIONS = 256
MAX_PID = 4194304
DRAFT_CHARS = 131072
QD_SECONDS = 30.0
HOLD_SECONDS = 10.0
ACQUIRE_SECONDS = 5.0
WAKE_SECONDS = 0.6
POLL_SECONDS = 0.01
PLAIN_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,119}")
TRANSCRIPT_WRAP = (
    "<SYSTEM_MESSAGE>\nThe following system message was injected by a PreInvocation hook:\n{text}\n</SYSTEM_MESSAGE>"
)
UNSAFE_LOCK = "lock-holder.py refused waiter.lock: it is not one private plain file"
SILENT_WAITER = "the real waiter printed no wake line though the seat has something pending"
OWNED = frozenset({"waiter_arm", "waiter_kill", "waiter_wake", "runtime_turn", "seat_spool_drop", "fs_symlink"})
SENDS = {"chat_send": "seat", "chat_forward": "to_seat"}


def refused(status: int, code: str, reason: str = "") -> Reply:
    return Reply(status, code, {"reason": reason} if reason else {})


def _object(raw: bytes | str) -> dict[str, JSON]:
    try:
        parsed: JSON = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _lines(path: pathlib.Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


@dataclass
class Seat:
    seat_id: str
    path: pathlib.Path
    transcript: pathlib.Path
    gate: threading.RLock = field(default_factory=threading.RLock)
    holder: subprocess.Popen[bytes] | None = None
    alias: int = 0
    held_gen: int = -1
    killed: bool = False
    stale: bool = False
    draft: str | None = None


@dataclass(frozen=True)
class Offered:
    chats: tuple[str, ...]
    rows: int
    texts: tuple[str, ...]


class SeatRuntime:
    def __init__(
        self,
        root: pathlib.Path,
        outside: pathlib.Path,
        base_env: Mapping[str, str],
        home_env: Callable[[str], Mapping[str, str]],
        seats: tuple[str, ...] = vc.SEATS,
    ) -> None:
        self._root = root
        self._outside = outside
        self._base_env = dict(base_env)
        self._home_env = home_env
        self._names = seats
        self._seats: dict[str, Seat] = {}
        self._gate = threading.Lock()

    def owns(self, op: Op) -> bool:
        return op.get("op") in OWNED

    def note(self, op: Op) -> None:
        kind = op.get("op")
        name = op.get(SENDS[kind]) if isinstance(kind, str) and kind in SENDS else None
        seat = self._seats.get(name) if isinstance(name, str) else None
        if seat is not None:
            seat.stale = True

    def apply(self, op: Op) -> Reply:
        handlers: dict[str, Callable[[Seat, Op], Reply]] = {
            "waiter_arm": self._arm,
            "waiter_kill": self._kill,
            "waiter_wake": self._wake,
            "runtime_turn": self._turn,
            "seat_spool_drop": self._spool_drop,
            "fs_symlink": self._symlink,
        }
        seat = self._seat(op.get("seat"))
        if seat is None:
            return refused(404, "not_found", "no such seat")
        with seat.gate:
            return handlers[vc.as_str(op.get("op"))](seat, op)

    def observe(self) -> dict[str, JSON]:
        seen: dict[str, JSON] = {}
        for name in self._names:
            seat = self._seats.get(name)
            if seat is None:
                seen[name] = {"holders": [], "spool": [], "pty_writes": 0, "health": []}
                continue
            with seat.gate:
                armed = self._alive(seat)
                if armed and seat.stale:
                    self._sync(seat)
                seen[name] = {
                    "holders": [seat.alias] if armed else [],
                    "spool": vc.jlist(self._spooled(seat)),
                    "pty_writes": 0,
                    "health": [] if armed or not seat.killed else self._health(seat),
                }
        return seen

    def seat_dir(self, name: str) -> pathlib.Path | None:
        seat = self._seat(name)
        return None if seat is None else seat.path

    def close(self) -> None:
        with self._gate:
            seats, self._seats = list(self._seats.values()), {}
        for seat in seats:
            with seat.gate:
                self._stop(seat)

    def _environment(self, seat_id: str) -> dict[str, str]:
        return {**self._base_env, **self._home_env(seat_id), OWNER_PID_ENV: str(os.getpid())}

    def _qd(self, seat: Seat, *arguments: str, payload: JSON = None) -> tuple[int, dict[str, JSON], str]:
        done = subprocess.run(
            [sys.executable, "-B", str(QD), *arguments, "--seat", seat.seat_id, "--seat-dir", str(seat.path)],
            env=self._environment(seat.seat_id),
            input=b"" if payload is None else json.dumps(payload).encode("utf-8"),
            capture_output=True,
            timeout=QD_SECONDS,
            check=False,
        )
        return done.returncode, _object(done.stdout), done.stderr.decode("utf-8", "replace")

    def _hook(self, seat: Seat, event: str, **extra: JSON) -> dict[str, JSON]:
        payload: dict[str, JSON] = {
            "transcriptPath": str(seat.transcript),
            "conversationId": seat.seat_id,
            "cwd": str(seat.path),
            **extra,
        }
        return self._qd(seat, "seat", "hook", event, "--runtime", RUNTIME, payload=payload)[1]

    def _seat(self, name: JSON) -> Seat | None:
        if not isinstance(name, str) or name not in self._names:
            return None
        with self._gate:
            seat = self._seats.get(name)
            if seat is None:
                path = self._root / name
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                seat = Seat(name, path, self._root / f"{name}.transcript.jsonl")
                if self._qd(seat, "seat", "init")[0] != 0:
                    raise RuntimeError(f"qd seat init failed for {name}")
                self._hook(seat, "SessionStart")
                self._seats[name] = seat
            return seat

    def _gen(self, seat: Seat) -> int:
        try:
            raw = (seat.path / "gen").read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            return 0
        return int(raw) if raw.isdecimal() else 0

    def _alive(self, seat: Seat) -> bool:
        return seat.holder is not None and seat.holder.poll() is None

    def _hold(self, seat: Seat) -> str:
        gen = self._gen(seat)
        holder = subprocess.Popen(
            [sys.executable, "-B", str(LOCK_HOLDER), str(seat.path / LOCK_NAME), str(gen)],
            env=self._environment(seat.seat_id),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        said = b""
        if holder.stdout is not None and select.select([holder.stdout], [], [], HOLD_SECONDS)[0]:
            said = holder.stdout.readline()
        if said == LOCKED:
            seat.holder, seat.held_gen, seat.killed, seat.stale = holder, gen, False, True
            return "locked"
        if holder.poll() is None:
            holder.kill()
        code = holder.wait()
        self._shut(holder)
        return "held" if code == HELD_EXIT else "unsafe"

    def _shut(self, holder: subprocess.Popen[bytes]) -> None:
        for stream in (holder.stdin, holder.stdout, holder.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    def _stop(self, seat: Seat, hard: bool = False) -> None:
        holder, seat.holder = seat.holder, None
        if holder is None:
            return
        if hard and holder.poll() is None:
            holder.kill()
        self._shut(holder)
        try:
            holder.wait(HOLD_SECONDS)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait()

    def _rehold(self, seat: Seat) -> None:
        if self._alive(seat) and seat.held_gen != self._gen(seat):
            self._stop(seat)
            self._hold(seat)

    def _sync(self, seat: Seat) -> None:
        if self._qd(seat, "seat", "sync")[0] == 0:
            seat.stale = False

    def _status(self, seat: Seat) -> dict[str, JSON]:
        return self._qd(seat, "seat", "status")[1]

    def _health(self, seat: Seat) -> list[JSON]:
        status = self._status(seat)
        if status.get("waiter") != "down":
            return []
        return [{"kind": "waiter_down", "recovery": status.get("recovery")}]

    def _spooled(self, seat: Seat) -> list[str]:
        try:
            names = sorted(name for name in os.listdir(seat.path / "spool") if not name.startswith("."))
        except OSError:
            return []
        found: list[str] = []
        for name in names:
            try:
                held = _object((seat.path / "spool" / name).read_bytes()).get("id")
            except OSError:
                continue
            if isinstance(held, str):
                found.append(held)
        return found

    def _arm(self, seat: Seat, op: Op) -> Reply:
        pid = op.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or not 1 <= pid <= MAX_PID:
            return refused(400, "bad_request", "the pid is not a process id")
        if self._alive(seat):
            self._rehold(seat)
        outcome = self._hold(seat)
        if outcome == "held":
            return Reply(200, "already_armed", {"holder": seat.alias if self._alive(seat) else None})
        if outcome == "unsafe":
            return refused(409, "lock_unsafe", UNSAFE_LOCK)
        seat.alias = pid
        return Reply(200, "armed", {"holder": pid})

    def _kill(self, seat: Seat, _op: Op) -> Reply:
        if self._alive(seat):
            self._stop(seat, hard=True)
            seat.killed = True
        return Reply(200, "killed")

    def _one_shot(self, seat: Seat) -> str:
        waiter = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(QD),
                "seat",
                "arm",
                "--seat",
                seat.seat_id,
                "--seat-dir",
                str(seat.path),
                "--poll-s",
                "0.05",
                "--coalesce-s",
                "0",
            ],
            env=self._environment(seat.seat_id),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + ACQUIRE_SECONDS
            quiet_until: float | None = None
            while waiter.stdout is not None:
                if select.select([waiter.stdout], [], [], POLL_SECONDS)[0]:
                    return waiter.stdout.readline().decode("utf-8", "replace").rstrip("\n")
                now = time.monotonic()
                holds = _object("".join(_lines(seat.path / LOCK_NAME)))
                if quiet_until is None and holds.get("pid") == waiter.pid:
                    quiet_until = now + WAKE_SECONDS
                if now >= (deadline if quiet_until is None else quiet_until):
                    return ""
            return ""
        finally:
            if waiter.poll() is None:
                waiter.terminate()
            try:
                waiter.wait(HOLD_SECONDS)
            except subprocess.TimeoutExpired:
                waiter.kill()
                waiter.wait()
            self._shut(waiter)

    def _wake(self, seat: Seat, _op: Op) -> Reply:
        if not self._alive(seat):
            return refused(409, "not_armed", "no waiter holds this seat")
        self._sync(seat)
        self._stop(seat)
        line, outcome = "", "unsafe"
        try:
            line = self._one_shot(seat)
            if not line:
                counts = vc.as_dict(self._status(seat).get("spool"))
                if (counts.get("pending"), counts.get("urgent")) == (0, 0):
                    line = "qd: 0 new (0 urgent)"
        finally:
            outcome = self._hold(seat)
        if outcome == "unsafe":
            return refused(409, "lock_unsafe", UNSAFE_LOCK)
        if not line:
            return refused(409, "no_wake", SILENT_WAITER)
        return Reply(200, "wake", {"line": line})

    def _offer(self, seat: Seat, invocation: int) -> Offered:
        answer = self._hook(seat, "PreInvocation", invocationNum=invocation)
        texts = [
            vc.as_str(vc.dig(step, "systemMessage", "systemMessage")) for step in vc.as_list(answer.get("injectSteps"))
        ]
        rows = [_object(row) for text in texts for row in text.split("\n") if row.startswith("{")]
        chats = tuple(vc.as_str(row.get("id")) for row in rows if row.get("kind") == "captain_chat")
        return Offered(chats, len(rows), tuple(texts))

    def _record(self, seat: Seat, texts: tuple[str, ...]) -> None:
        with seat.transcript.open("a", encoding="utf-8") as out:
            for text in texts:
                row = {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM_SDK",
                    "status": "DONE",
                    "content": TRANSCRIPT_WRAP.format(text=text),
                }
                out.write(json.dumps(row) + "\n")

    def _turn(self, seat: Seat, op: Op) -> Reply:
        outcome, submit = op.get("outcome", "normal"), op.get("submit", False)
        if not isinstance(outcome, str) or outcome not in TURN_OUTCOMES or not isinstance(submit, bool):
            return refused(400, "bad_request", "unknown outcome or submit flag")
        if "draft" in op:
            draft = op.get("draft")
            if not isinstance(draft, str) or len(draft) > DRAFT_CHARS:
                return refused(400, "bad_request", "the draft is not text of a chat's length")
            seat.draft = draft
        if seat.draft is not None and not submit:
            return Reply(200, "held", {"draft": seat.draft, "offered": [], "read": [], "pty_writes": 0})
        submitted, seat.draft = seat.draft, None
        armed = self._alive(seat)
        if armed:
            self._sync(seat)
        before = len(_lines(seat.path / "journal"))
        offered: list[str] = []
        for invocation in range(MAX_INVOCATIONS):
            made = self._offer(seat, invocation)
            offered.extend(made.chats)
            if outcome != "normal":
                break
            self._record(seat, made.texts)
            self._hook(seat, "PostInvocation", invocationNum=invocation)
            if not made.rows:
                break
        self._hook(seat, "Stop", terminationReason=TURN_OUTCOMES[outcome], continuationActive=False, fullyIdle=True)
        journal = [line.split(" ") for line in _lines(seat.path / "journal")[before:]]
        if armed:
            self._rehold(seat)
            self._sync(seat)
        return Reply(
            200,
            "turn",
            {
                "offered": vc.jlist(offered),
                "read": vc.jlist(row[2] for row in journal if len(row) == 3 and row[0] == "read"),
                "done": vc.jlist(row[2] for row in journal if len(row) == 3 and row[0] == "done"),
                "submitted": submitted,
                "pty_writes": 0,
                "gen": self._gen(seat),
            },
        )

    def _symlink(self, seat: Seat, op: Op) -> Reply:
        target = op.get("target")
        if not isinstance(target, str) or PLAIN_NAME.fullmatch(target) is None:
            return refused(400, "bad_request", "the target is not one plain file name")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(seat.path / target)
        os.symlink(str(self._outside / target), seat.path / target)
        return Reply(200, "planted")

    def _spool_drop(self, seat: Seat, op: Op) -> Reply:
        name, target = op.get("name"), op.get("symlink_to")
        content = op.get("content")
        data = json.dumps(content).encode("utf-8") if isinstance(content, dict) else vc.content_bytes(op)
        planted = "symlink_to" in op
        if not isinstance(name, str) or PLAIN_NAME.fullmatch(name) is None or (planted and not isinstance(target, str)):
            return refused(400, "bad_request", "the name is not one plain file name inside the spool folder")
        if not planted and data is None:
            return refused(400, "bad_request", "the drop has no content")
        before = vc.as_dict(self._status(seat).get("spool"))
        entry = seat.path / "spool" / name
        with contextlib.suppress(FileNotFoundError):
            os.unlink(entry)
        if planted:
            os.symlink(vc.as_str(target), entry)
        else:
            entry.write_bytes(data or b"")
            os.chmod(entry, 0o600)
        after = vc.as_dict(self._status(seat).get("spool"))
        if vc.as_int(after.get("total")) > vc.as_int(before.get("total")):
            return Reply(200, "published", {"id": vc.as_str(_object(data or b"").get("id")), "spool": after})
        if vc.as_int(after.get("invalid")) > vc.as_int(before.get("invalid")):
            return Reply(422, "rejected_symlink" if planted else "rejected_malformed", {"spool": after})
        return Reply(422, "rejected_ignored", {"spool": after})
