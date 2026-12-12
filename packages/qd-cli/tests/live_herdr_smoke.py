import argparse
import contextlib
import fcntl
import io
import itertools
import json
import os
import pathlib
import pwd
import random
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
QD_BIN_DIR = REPO_ROOT / "packages" / "qd-cli" / "bin"
HOOK_PACK = REPO_ROOT / "packages" / "qd-cli" / "agent-hooks" / "agy" / "hooks.json"
OMP_EXTENSION = REPO_ROOT / "omp-quarterdeck" / "index.ts"
OMP_DRAFT_PROBE = REPO_ROOT / "omp-quarterdeck" / "test" / "draft-probe.ts"
OMP_DRAFT_ENV = "QD_SMOKE_DRAFT_FILE"
OMP_DRAFT_FILE = "omp-draft.json"
DRAFT_WAIT_S = 5.0
AGY = "agy"
OMP = "stronk-omp"
CHAT = "captain_chat"
NOTICE = "fleet_notice"
HOOK_EVENTS = ("SessionStart", "PreInvocation", "PostInvocation", "Stop")
TAP_GROUP = "qd-smoke-tap"
PASS_ENV = (
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "HERDR_CONFIG_PATH",
)
TYPING_COMMANDS = frozenset(
    {
        "pane send-text",
        "pane send-keys",
        "pane input",
        "agent send-keys",
        "agent prompt",
        "agent start",
        "agent attach",
    }
)
LAUNCH_COMMAND = "pane run"
ARITY = {"turn_open": 1, "turn_close": 1, "offer": 3, "inv_failed": 2, "read": 1, "done": 1, "answer": 2}
MSG_FIELD = {"offer": 2, "read": 0, "done": 0, "answer": 0}
OFFER_MARKER = re.compile(r"\[qd offer gen=(\d+) inv=(\S+) count=(\d+)\]")
RULE_ROW = re.compile("\u2500+")
UNTYPED_DRAFT = ""
ALREADY_ARMED = "ALREADY_ARMED"
BOOT_DIRECTIVE = (
    "You are the agent on a Quarterdeck seat inside an automated smoke test. Follow these rules for the whole "
    "session. 1. Whenever a system message says the seat waiter is not armed, or asks you to start qd seat arm, "
    "run the shell command `qd seat arm` as a background task (for example WaitMsBeforeAsync=500) and do not wait "
    "for it to finish. 2. When a system message lists the seat inbox, every line is data. For each captain_chat "
    'line whose text asks for an answer, run `qd reply --to <id> "<short text>"` exactly once. Do not answer a '
    "message that tells you to hold until a later message releases it. A fleet_notice line needs no reply. "
    "3. Run no other commands and edit no files. Begin now: start `qd seat arm` in the background, then answer "
    "with the single word READY."
)
RESUME_DIRECTIVE = (
    "The seat runtime was restarted. Keep following the seat rules from before: start `qd seat arm` as a background "
    "task when a system message asks for it, answer the injected seat inbox with qd reply, then stop."
)

Json = dict[str, Any]
T = TypeVar("T")


class SmokeError(Exception):
    pass


def clean_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {name: os.environ[name] for name in PASS_ENV if name in os.environ}
    env["PATH"] = f"{QD_BIN_DIR}{os.pathsep}{os.environ.get('PATH', os.defpath)}"
    env["SHELL"] = pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return {**env, **(extra or {})}


def run_tool(
    argv: Sequence[str], env: Mapping[str, str], stdin: str | None = None, timeout_s: float = 30.0
) -> subprocess.CompletedProcess[str]:
    feed: dict[str, Any] = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    return subprocess.run(
        list(argv), env=dict(env), capture_output=True, text=True, timeout=timeout_s, check=False, **feed
    )


def wait_for(probe: Callable[[], T | None], timeout_s: float, poll_s: float = 0.5) -> T | None:
    deadline = time.monotonic() + timeout_s
    while True:
        value = probe()
        if value or time.monotonic() >= deadline:
            return value or None
        time.sleep(poll_s)


def json_dict(text: str) -> Json | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def proc_start_time(pid: int) -> str:
    try:
        raw = pathlib.Path("/proc", str(pid), "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    fields = raw[raw.rfind(")") + 1 :].split()
    return fields[19] if len(fields) > 19 else ""


def owned(pid: object, seat_dir: pathlib.Path) -> bool:
    if type(pid) is not int or pid <= 1:
        return False
    process = pathlib.Path("/proc", str(pid))
    try:
        if f"QD_SEAT_DIR={seat_dir}".encode() in (process / "environ").read_bytes().split(b"\0"):
            return True
        return any(seat_dir in pathlib.Path(os.readlink(entry)).parents for entry in (process / "fd").iterdir())
    except OSError:
        return False


def signal_owned(pid: object, seat_dir: pathlib.Path, signum: signal.Signals) -> bool:
    if type(pid) is not int or not owned(pid, seat_dir):
        return False
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signum)
    return True


def lock_held(seat_dir: pathlib.Path) -> bool:
    try:
        descriptor = os.open(seat_dir / "waiter.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


@dataclass(frozen=True)
class Entry:
    index: int
    verb: str
    gen: int
    args: tuple[str, ...]

    @property
    def msg_id(self) -> str:
        position = MSG_FIELD.get(self.verb)
        return "" if position is None else self.args[position]

    @property
    def text(self) -> str:
        return f"{self.index}: {self.verb} {self.gen} {' '.join(self.args)}"


def parse_journal(text: str) -> list[Entry]:
    entries = []
    for index, line in enumerate(text.splitlines()):
        tokens = line.split(" ")
        if ARITY.get(tokens[0]) == len(tokens) - 2 and tokens[1].isdecimal():
            entries.append(Entry(index, tokens[0], int(tokens[1]), tuple(tokens[2:])))
    return entries


def rows(entries: Sequence[Entry], verb: str, msg_id: str) -> list[Entry]:
    return [entry for entry in entries if entry.verb == verb and entry.msg_id == msg_id]


def first_index(entries: Sequence[Entry], verb: str, msg_id: str) -> int | None:
    found = rows(entries, verb, msg_id)
    return found[0].index if found else None


def trace(entries: Sequence[Entry], *msg_ids: str) -> list[str]:
    return [entry.text for entry in entries if entry.msg_id in msg_ids]


def ordered(*indexes: int | None) -> bool:
    known = [index for index in indexes if index is not None]
    return len(known) == len(indexes) and all(low < high for low, high in itertools.pairwise(known))


def turn_is_open(entries: Sequence[Entry], gen: int) -> bool:
    current = None
    for entry in entries:
        if entry.gen == gen and entry.verb == "turn_open":
            current = entry.args[0]
        elif entry.gen == gen and entry.verb == "turn_close" and entry.args[0] == current:
            current = None
    return current is not None


def resolved(entries: Sequence[Entry], msg_id: str, kind: str) -> bool:
    verbs = ("done",) if kind == NOTICE else ("read", "answer")
    return any(rows(entries, verb, msg_id) for verb in verbs)


def lost(entries: Sequence[Entry], sent: Mapping[str, str]) -> list[str]:
    return [msg_id for msg_id, kind in sent.items() if not resolved(entries, msg_id, kind)]


def confirmed_twice(entries: Sequence[Entry], msg_id: str) -> bool:
    read_gens = [entry.gen for entry in rows(entries, "read", msg_id)]
    clients = {entry.args[1] for entry in rows(entries, "answer", msg_id)}
    return len(read_gens) != len(set(read_gens)) or len(rows(entries, "done", msg_id)) > 1 or len(clients) > 1


def duplicated(entries: Sequence[Entry], sent: Mapping[str, str]) -> list[str]:
    return [msg_id for msg_id in sent if confirmed_twice(entries, msg_id)]


def offer_gens(entries: Sequence[Entry], msg_id: str) -> list[int]:
    return [entry.gen for entry in rows(entries, "offer", msg_id)]


def replayed_after_resolution(entries: Sequence[Entry]) -> list[str]:
    closed: set[str] = set()
    replayed = []
    for entry in entries:
        if entry.verb in ("answer", "done"):
            closed.add(entry.msg_id)
        elif entry.verb == "offer" and entry.msg_id in closed:
            replayed.append(entry.msg_id)
    return replayed


def flagged_redeliveries(transcript: str) -> set[str]:
    steps = [step for line in transcript.splitlines() if (step := json_dict(line)) is not None]
    contents = [str(step.get("content", "")) for step in steps if step.get("type") == "SYSTEM_MESSAGE"]
    offered = [row for content in contents for line in content.split("\n") if (row := json_dict(line)) is not None]
    return {str(row["id"]) for row in offered if "redelivery" in row and "id" in row}


def unprefixed(row: str, prefix: str, bare: str) -> str | None:
    if row.startswith(prefix):
        return row[len(prefix) :]
    return "" if row == bare else None


def agy_draft(screen: Sequence[str]) -> str | None:
    rules = [index for index, row in enumerate(screen) if RULE_ROW.fullmatch(row)]
    blocks = [screen[top + 1 : bottom] for top, bottom in itertools.pairwise(rules)]
    prompts = [block for block in blocks if block and block[0].startswith(">")]
    if not prompts:
        return None
    first, *rest = prompts[-1]
    lines = [unprefixed(first, "> ", ">"), *(unprefixed(row, "  ", "") for row in rest)]
    return None if None in lines else "\n".join(line for line in lines if line is not None)


def probed_draft(path: pathlib.Path, since_ms: int) -> str | None:
    try:
        snapshot = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(snapshot, dict):
        return None
    at, draft = snapshot.get("at_unix_ms"), snapshot.get("draft")
    return draft if type(at) is int and at >= since_ms and isinstance(draft, str) else None


def fresh_draft(path: pathlib.Path, since_ms: int, timeout_s: float, poll_s: float = 0.1) -> str | None:
    deadline = time.monotonic() + timeout_s
    while True:
        draft = probed_draft(path, since_ms)
        if draft is not None or time.monotonic() >= deadline:
            return draft
        time.sleep(poll_s)


def same_draft(typed: str, seen: str | None) -> bool:
    return seen is not None and seen.encode("utf-8", "surrogatepass") == typed.encode("utf-8", "surrogatepass")


def draft_untouched(typed: str, captured: Mapping[str, str | None]) -> bool:
    return bool(captured) and all(same_draft(typed, seen) for seen in captured.values())


@dataclass
class Recorder:
    evidence: pathlib.Path
    results: list[Json] = field(default_factory=list)

    def check(self, scope: str, name: str, passed: object, **observed: Any) -> bool:
        ok = bool(passed)
        self.results.append({"scope": scope, "name": name, "passed": ok, "observed": observed})
        detail = "" if ok else " " + json.dumps(observed, sort_keys=True, default=str)[:600]
        print(f"{'PASS' if ok else 'FAIL'} {scope} {name}{detail}", flush=True)
        return ok

    def save(self, relative: str, content: str) -> None:
        target = self.evidence / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def finish(self, header: Json) -> tuple[int, int]:
        passed = sum(1 for result in self.results if result["passed"])
        total = len(self.results)
        verdict = "PASS" if total and passed == total else "FAIL"
        summary = {**header, "assertions": self.results, "passed": passed, "total": total, "result": verdict}
        self.save("summary.json", json.dumps(summary, indent=2, sort_keys=True, default=str) + "\n")
        return passed, total


@dataclass(frozen=True)
class Seat:
    qd: str
    path: pathlib.Path
    seat_id: str
    home: pathlib.Path

    def variables(self) -> dict[str, str]:
        return {"QD_SEAT": self.seat_id, "QD_SEAT_DIR": str(self.path), "QD_HOME_DIR": str(self.home)}

    def run(
        self, *args: str, stdin: str = "", extra: Mapping[str, str] | None = None, timeout_s: float = 30.0
    ) -> subprocess.CompletedProcess[str]:
        return run_tool([self.qd, *args], clean_env({**self.variables(), **(extra or {})}), stdin, timeout_s)

    def call(self, *args: str, stdin: str = "", extra: Mapping[str, str] | None = None) -> Json:
        done = self.run(*args, stdin=stdin, extra=extra)
        value = json_dict(done.stdout)
        if done.returncode != 0 or value is None:
            raise SmokeError(f"qd {' '.join(args[:3])} exited {done.returncode}: {done.stderr.strip()[-1200:]}")
        return value

    def status(self) -> Json:
        return self.call("seat", "status")

    def enqueue(self, kind: str, msg_id: str, text: str) -> None:
        urgent = ["--urgent"] if kind == NOTICE else []
        self.call("seat", "enqueue", "--kind", kind, "--id", msg_id, "--text", text, *urgent)

    def journal_text(self) -> str:
        try:
            return (self.path / "journal").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""

    def journal(self) -> list[Entry]:
        return parse_journal(self.journal_text())

    def arm(self) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [self.qd, "seat", "arm", "--poll-s", "0.2"],
            env=clean_env(self.variables()),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def second_arm(self) -> Json:
        try:
            done = self.run("seat", "arm", timeout_s=5.0)
        except subprocess.TimeoutExpired:
            return {"code": None, "stdout": "", "blocked": True}
        return {"code": done.returncode, "stdout": done.stdout.strip(), "blocked": False}

    def envelopes(self) -> list[Json]:
        paths = [path for folder in (self.path / "outbox", self.home / "from-seat") for path in folder.glob("*.json")]
        found = []
        for path in sorted(paths):
            with contextlib.suppress(OSError):
                value = json_dict(path.read_text(encoding="utf-8"))
                if value is not None:
                    found.append({**value, "where": path.parent.name})
        return found

    def receipts(self, msg_id: str) -> list[str]:
        return [f"{item['where']}:{item['id']}" for item in self.envelopes() if item.get("msg_id") == msg_id]

    def replies(self, msg_id: str) -> list[Json]:
        return [item for item in self.envelopes() if item.get("kind") == "reply" and msg_id in item.get("answers", [])]


def already_armed(result: Json) -> bool:
    return bool(result["code"] == 0 and result["stdout"] == ALREADY_ARMED)


def new_seat(qd: str, root: pathlib.Path, seat_id: str) -> Seat:
    seat = Seat(qd=qd, path=root / "seats" / seat_id, seat_id=seat_id, home=root / "home")
    for folder in ("to-seat", "from-seat"):
        (seat.home / folder).mkdir(parents=True)
    seat.call("seat", "init")
    return seat


@dataclass(frozen=True)
class Pane:
    workspace_id: str
    pane_id: str


class Herdr:
    def __init__(self, binary: str, session: str, log: pathlib.Path) -> None:
        self.binary = binary
        self.session = session
        self.log = log
        self.env = clean_env()
        self.calls: list[str] = []
        self.typed_bytes = 0
        self.server: subprocess.Popen[bytes] | None = None

    def run(self, *args: str, timeout_s: float = 20.0) -> subprocess.CompletedProcess[str]:
        command = " ".join(args[:2])
        self.calls.append(command)
        if command in TYPING_COMMANDS:
            self.typed_bytes += sum(len(arg.encode("utf-8")) for arg in args[2:])
            raise SmokeError(f"refused a PTY typing command: herdr {command}")
        if self.server is None:
            raise SmokeError(f"refused herdr {command}: this harness did not create session {self.session}")
        done = run_tool([self.binary, "--session", self.session, *args], self.env, timeout_s=timeout_s)
        entry = {"at_unix": round(time.time(), 3), "session": self.session, "argv": args, "code": done.returncode}
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")
        return done

    def result(self, *args: str) -> Json:
        done = self.run(*args)
        value = json_dict(done.stdout)
        if done.returncode != 0 or value is None or not isinstance(value.get("result"), dict):
            raise SmokeError(f"herdr {' '.join(args[:2])} exited {done.returncode}: {done.stderr.strip()[:300]}")
        result: Json = value["result"]
        return result

    def sessions(self) -> dict[str, Json]:
        done = run_tool([self.binary, "session", "list", "--json"], self.env)
        listed = json_dict(done.stdout)
        if done.returncode != 0 or listed is None:
            raise SmokeError(f"herdr session list exited {done.returncode}")
        return {entry["name"]: entry for entry in listed.get("sessions", [])}

    def start(self, cwd: pathlib.Path) -> Json:
        if self.session in self.sessions():
            raise SmokeError("the scratch Herdr session name already exists")
        self.server = subprocess.Popen(
            [self.binary, "--session", self.session, "server"],
            cwd=cwd,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        ready = wait_for(lambda: self.run("workspace", "list").returncode == 0, 10.0, 0.1)
        entry = self.sessions().get(self.session, {})
        status = self.run("status", "server").stdout.splitlines()
        socket = next((line.split(":", 1)[1].strip() for line in status if line.startswith("socket:")), "")
        proof = {
            "session": self.session,
            "server_pid": self.server.pid,
            "socket_path": socket,
            "session_socket_path": entry.get("socket_path"),
            "inherited_socket_path": os.environ.get("HERDR_SOCKET_PATH", ""),
            "workspaces_at_start": self.result("workspace", "list").get("workspaces") if ready else None,
        }
        isolated = (
            ready
            and entry.get("running") is True
            and entry.get("default") is False
            and socket == entry.get("socket_path")
            and socket != proof["inherited_socket_path"]
            and pathlib.Path(socket).parent.name == self.session
            and proof["workspaces_at_start"] == []
        )
        if not isolated:
            self.stop()
            raise SmokeError(f"could not prove an isolated scratch Herdr session: {proof}")
        return proof

    def stop(self) -> None:
        if self.server is None:
            return
        self.server.terminate()
        try:
            self.server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait(timeout=5)
        self.server = None
        entry = self.sessions().get(self.session)
        if entry is not None and entry["running"] is False and entry["default"] is False:
            run_tool([self.binary, "session", "delete", self.session, "--json"], self.env)

    def create_workspace(self, cwd: pathlib.Path, label: str, variables: Mapping[str, str]) -> Pane:
        pairs = [part for name, value in variables.items() for part in ("--env", f"{name}={value}")]
        made = self.result("workspace", "create", "--cwd", str(cwd), "--label", label, *pairs, "--no-focus")
        return Pane(workspace_id=made["workspace"]["workspace_id"], pane_id=made["root_pane"]["pane_id"])

    def process(self, pane: Pane) -> Json:
        info: Json = self.result("pane", "process-info", "--pane", pane.pane_id)["process_info"]
        return info

    def shell_idle(self, pane: Pane) -> bool:
        info = self.process(pane)
        return type(info.get("shell_pid")) is int and info["shell_pid"] == info.get("foreground_process_group_id")

    def capture(self, pane: Pane) -> str:
        return self.run("pane", "read", pane.pane_id, "--source", "visible").stdout

    def launch(self, pane: Pane, line: str) -> None:
        done = self.run(*LAUNCH_COMMAND.split(), pane.pane_id, line)
        if done.returncode != 0:
            raise SmokeError(f"herdr {LAUNCH_COMMAND} exited {done.returncode}: {done.stderr.strip()[:300]}")

    def close_workspace(self, pane: Pane) -> None:
        self.run("workspace", "close", pane.workspace_id)


@dataclass(frozen=True)
class Runtime:
    name: str
    tool: str
    launcher: tuple[str, ...]
    seat_id: str


@dataclass
class Trial:
    runtime: Runtime
    scope: str
    root: pathlib.Path
    seat: Seat
    herdr: Herdr
    pane: Pane
    recorder: Recorder
    rng: random.Random
    timeout_s: float
    grace_s: int
    first_call: int
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    sent: dict[str, str] = field(default_factory=dict)
    composers: dict[str, str | None] = field(default_factory=dict)
    launches: list[Json] = field(default_factory=list)
    status_errors: list[str] = field(default_factory=list)

    def check(self, name: str, passed: object, **observed: Any) -> bool:
        return self.recorder.check(self.scope, name, passed, **observed)

    def send(self, kind: str, prefix: str, template: str) -> str:
        msg_id = f"{prefix}-{secrets.token_hex(3)}"
        self.seat.enqueue(kind, msg_id, template.format(id=msg_id))
        self.sent[msg_id] = kind
        return msg_id

    def status(self) -> Json:
        for _ in range(4):
            try:
                return self.seat.status()
            except SmokeError as error:
                self.status_errors.append(str(error))
                time.sleep(0.25)
        return self.seat.status()

    def taps(self, event: str) -> list[Json]:
        paths = sorted((self.root / "tap").glob(f"{event}-*.json"), key=lambda path: path.stat().st_mtime_ns)
        return [value for path in paths if (value := json_dict(path.read_text(encoding="utf-8"))) is not None]

    def transcript(self) -> str:
        path = next((str(tap.get("transcriptPath", "")) for tap in self.taps("PreInvocation")), "")
        try:
            return pathlib.Path(path).read_text(encoding="utf-8", errors="replace") if path else ""
        except OSError:
            return ""

    def composer(self, capture: str) -> str | None:
        if self.runtime.name == AGY:
            return agy_draft(capture.split("\n"))
        return fresh_draft(self.root / OMP_DRAFT_FILE, int(time.time() * 1000), DRAFT_WAIT_S)

    def snapshot(self, label: str) -> tuple[Json, list[Entry]]:
        status = self.status()
        capture = self.herdr.capture(self.pane)
        self.composers[label] = self.composer(capture)
        self.recorder.save(f"{self.scope}/{label}-status.json", json.dumps(status, indent=2, sort_keys=True) + "\n")
        self.recorder.save(f"{self.scope}/{label}-journal.txt", self.seat.journal_text())
        self.recorder.save(f"{self.scope}/{label}-pane.txt", capture)
        return status, self.seat.journal()

    def idle(self, done: Callable[[list[Entry]], bool]) -> bool:
        entries = self.seat.journal()
        status = self.status()
        quiet = status["waiter"] == "up" and status["spool"]["pending"] == 0
        return quiet and not turn_is_open(entries, status["gen"]) and done(entries)

    def settle(self, done: Callable[[list[Entry]], bool], timeout_s: float) -> bool:
        return wait_for(lambda: self.idle(done), timeout_s, 1.0) is True


def agy_launch_line(trial: Trial, resume: bool) -> str:
    number = len(trial.launches) + 1
    argv = [*trial.runtime.launcher, "--settings", str(trial.root / "agy-settings.json")]
    argv += ["--log-file", str(trial.root / f"agy-cli-{number}.log")]
    if resume:
        conversation = next((str(tap.get("conversationId", "")) for tap in trial.taps("SessionStart")), "")
        if not conversation:
            raise SmokeError("no agy conversation id was captured, so the runtime cannot be resumed")
        argv += ["--conversation", conversation]
    argv += ["--prompt-interactive", RESUME_DIRECTIVE if resume else BOOT_DIRECTIVE]
    script = trial.root / f"launch-{number}.sh"
    lines = [
        f'PATH={shlex.quote(str(QD_BIN_DIR))}:"$PATH"',
        "QD_OWNER_PID=$$",
        "QD_OWNER_START=$(sed 's/.*) //' /proc/$$/stat 2>/dev/null | cut -d' ' -f20)",
        "export PATH QD_OWNER_PID QD_OWNER_START",
        f"exec {shlex.join(argv)}",
    ]
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return f"sh {shlex.quote(str(script))}"


def omp_launch_line(trial: Trial, resume: bool) -> str:
    session = ["--resume" if resume else "--session-id", trial.session_id]
    extensions = ["-e", str(OMP_EXTENSION), "-e", str(OMP_DRAFT_PROBE)]
    argv = [*trial.runtime.launcher, *extensions, "--session-dir", str(trial.root / "omp-sessions")]
    return f'PATH={shlex.quote(str(QD_BIN_DIR))}:"$PATH" {shlex.join([*argv, *session])}'


def prepare_workspace(trial: Trial) -> None:
    if trial.runtime.name != AGY:
        return
    workspace = trial.root / "ws"
    tap = trial.root / "tap"
    tap.mkdir()
    taps = {
        event: [{"type": "command", "command": f"sh -c 'cat > {tap}/{event}-$$.json; echo \"{{}}\"'"}]
        for event in HOOK_EVENTS
    }
    hooks = {TAP_GROUP: taps, **json.loads(HOOK_PACK.read_text(encoding="utf-8"))}
    (workspace / ".agents").mkdir()
    (workspace / ".agents" / "hooks.json").write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
    settings = {"trustedWorkspaces": [str(workspace)], "toolPermission": "always-proceed"}
    (trial.root / "agy-settings.json").write_text(json.dumps(settings) + "\n", encoding="utf-8")


def launch(trial: Trial, resume: bool) -> bool:
    herdr = trial.herdr
    ready = wait_for(lambda: herdr.shell_idle(trial.pane) and herdr.capture(trial.pane).strip() != "", 60.0) is True
    if ready:
        build = agy_launch_line if trial.runtime.name == AGY else omp_launch_line
        line = build(trial, resume)
        herdr.launch(trial.pane, line)
        trial.launches.append({"resume": resume, "line": line, "shell_idle_before": True})
    return ready


def boot(trial: Trial) -> bool:
    seat = trial.seat
    launched = launch(trial, resume=False)
    settled = launched and trial.settle(lambda _entries: True, trial.timeout_s * 2)
    status, _ = trial.snapshot("boot")
    foreground = [process.get("pid") for process in trial.herdr.process(trial.pane).get("foreground_processes", [])]
    owner = status["owner"] or {}
    up = trial.check("boot_waiter_up", settled and status["waiter"] == "up" and lock_held(seat.path), status=status)
    trial.check(
        "boot_owner_is_pane_runtime",
        owner.get("alive") is True and owner.get("pid") in foreground and owned(owner.get("pid"), seat.path),
        owner=owner,
        pane_foreground_pids=foreground,
    )
    second = seat.second_arm() if up else {"code": None, "stdout": "", "blocked": False}
    trial.check("boot_second_arm_already_armed", already_armed(second), second_arm=second, lock=status["lock"])
    return up


def deliver(trial: Trial) -> None:
    seat = trial.seat
    chat = trial.send(CHAT, "c1", 'Smoke check {id}. Answer it now by running: qd reply --to {id} "ack {id}"')
    notice = trial.send(NOTICE, "n1", "Smoke notice {id}. No reply is needed.")
    settled = trial.settle(
        lambda entries: bool(rows(entries, "answer", chat) and rows(entries, "done", notice)), trial.timeout_s
    )
    status, entries = trial.snapshot("deliver")
    trial.check(
        "deliver_chat_offer_then_read",
        ordered(first_index(entries, "offer", chat), first_index(entries, "read", chat)),
        journal=trace(entries, chat),
    )
    trial.check(
        "deliver_notice_offer_then_done",
        ordered(first_index(entries, "offer", notice), first_index(entries, "done", notice)),
        journal=trace(entries, notice),
    )
    receipts = seat.receipts(chat)
    trial.check(
        "deliver_read_receipt", any(item.endswith(f":receipt-read-{chat}") for item in receipts), found=receipts
    )
    replies = seat.replies(chat)
    trial.check(
        "deliver_reply_answers_chat",
        rows(entries, "answer", chat) and replies and status["owed"] == [],
        replies=replies,
        owed=status["owed"],
    )
    strays = [item for item in seat.envelopes() if notice in (item.get("msg_id"), *item.get("answers", []))]
    trial.check("deliver_notice_stays_local", not strays, envelopes_naming_notice=strays)
    trial.check("deliver_waiter_rearmed", settled and status["waiter"] == "up", waiter=status["waiter"])


def recover(trial: Trial) -> None:
    seat = trial.seat
    holder = trial.status()["lock"]["pid"]
    offset = round(trial.rng.uniform(-2.0, 10.0), 3)
    template = 'Smoke recovery check {id}. Answer it now by running: qd reply --to {id} "ack {id}"'
    if offset < 0:
        chat = trial.send(CHAT, "k1", template)
        time.sleep(-offset)
        killed = signal_owned(holder, seat.path, signal.SIGKILL)
    else:
        killed = signal_owned(holder, seat.path, signal.SIGKILL)
        time.sleep(offset)
        chat = trial.send(CHAT, "k1", template)
    settled = trial.settle(lambda entries: bool(rows(entries, "answer", chat)), trial.timeout_s * 2)
    status, entries = trial.snapshot("recover")
    lock = status["lock"]
    held = lock_held(seat.path)
    trial.check(
        "recover_killed_holder_gone",
        (killed or offset < 0) and not owned(holder, seat.path),
        holder_pid=holder,
        sigkill_delivered=killed,
        offset_s=offset,
    )
    restored = settled and held and lock["current_gen"] is True and lock["pid"] != holder and status["waiter"] == "up"
    second = seat.second_arm() if restored else {"code": None, "stdout": "", "blocked": False}
    truthful = not held and status["waiter"] == "down"
    trial.check(
        "recover_single_holder_or_truthful_down",
        (restored and already_armed(second)) or truthful,
        lock=lock,
        independent_lock_probe=held,
        waiter=status["waiter"],
        arm_failed=status["arm_failed"],
        second_arm=second,
    )
    gens = offer_gens(entries, chat)
    trial.check("recover_offered_once_per_gen", gens and len(gens) == len(set(gens)), offer_gens=gens)
    trial.check("recover_message_read", resolved(entries, chat, CHAT), journal=trace(entries, chat))
    trial.check("recover_zero_lost", not lost(entries, trial.sent), lost=lost(entries, trial.sent))
    duplicates = duplicated(entries, trial.sent)
    trial.check("recover_zero_duplicates", not duplicates, duplicated=duplicates)


def sample(trial: Trial, samples: list[Json]) -> Json:
    status = trial.status()
    grace = status["grace"] or {}
    owner = status["owner"] or {}
    samples.append(
        {
            "at_unix": round(time.time(), 3),
            "waiter": status["waiter"],
            "grace_active": grace.get("active") is True,
            "owner_alive": owner.get("alive") is True,
            "armed": status["lock"]["current_gen"] is True,
        }
    )
    return samples[-1]


def restart(trial: Trial) -> None:
    seat = trial.seat
    hold_text = "Smoke hold {id}. Hold it: do not answer it until a later Captain message says RELEASE."
    hold = trial.send(CHAT, "h1", hold_text)
    held = trial.settle(lambda entries: resolved(entries, hold, CHAT), trial.timeout_s)
    before = trial.status()
    samples: list[Json] = []
    graced = seat.call("seat", "grace", "--seconds", str(trial.grace_s), "--reason", "restart")
    first = sample(trial, samples)
    trial.check(
        "restart_grace_reports_restarting",
        held and first["waiter"] == "restarting" and graced["gen"] == before["gen"] + 1,
        gen_before=before["gen"],
        grace=graced,
        sample=first,
    )
    template = 'Smoke restart check {id}. Answer it now by running: qd reply --to {id} "ack {id}"'
    early = trial.send(CHAT, "m1", template)
    wait_for(lambda: not turn_is_open(seat.journal(), graced["gen"]), 15.0)
    owed_at_stop = trial.status()["owed"]
    runtime_pid = (before["owner"] or {}).get("pid")
    signalled = signal_owned(runtime_pid, seat.path, signal.SIGTERM)
    exited = wait_for(lambda: not owned(runtime_pid, seat.path), 15.0) is True
    signal_owned(trial.status()["lock"]["pid"], seat.path, signal.SIGTERM)
    trial.check("restart_runtime_exited_on_sigterm", signalled and exited, runtime_pid=runtime_pid, signalled=signalled)
    sample(trial, samples)
    middle = trial.send(NOTICE, "m2", "Smoke restart notice {id}. No reply is needed.")
    relaunched = launch(trial, resume=True)
    trial.check("restart_relaunch_at_idle_shell", relaunched, launches=trial.launches)
    release = f"RELEASE: first answer {hold} by running: qd reply --to {hold} released. Then: "
    late = trial.send(CHAT, "m3", release + template)
    armed = wait_for(lambda: sample(trial, samples)["armed"], trial.timeout_s * 2) is True
    if armed:
        seat.call("seat", "grace", "--clear")
    settled = armed and trial.settle(
        lambda entries: (
            not lost(entries, trial.sent) and all(rows(entries, "answer", chat) for chat in (hold, early, late))
        ),
        trial.timeout_s * 2,
    )
    status, entries = trial.snapshot("restart")
    false_alarms = [item for item in samples if item["grace_active"] and item["waiter"] != "restarting"]
    dead = [item for item in samples if item["grace_active"] and not item["owner_alive"]]
    tally = {name: sum(1 for item in samples if item["waiter"] == name) for name in {s["waiter"] for s in samples}}
    trial.check(
        "restart_no_false_down_in_grace",
        dead and not false_alarms,
        false_alarms=false_alarms,
        samples_with_dead_owner_in_grace=len(dead),
        waiter_tally=tally,
        armed_within_grace=any(item["armed"] and item["grace_active"] for item in samples),
    )
    trial.check(
        "restart_waiter_up_after_resume",
        settled and status["waiter"] == "up" and status["grace"] is None,
        waiter=status["waiter"],
        grace=status["grace"],
        owner=status["owner"],
    )
    trial.check("restart_zero_lost", not lost(entries, trial.sent), lost=lost(entries, trial.sent), owed=status["owed"])
    firsts = [first_index(entries, "offer", msg_id) for msg_id in (early, middle, late)]
    trial.check(
        "restart_ordered_delivery",
        ordered(*firsts),
        first_offer_lines=firsts,
        journal=trace(entries, hold, early, middle, late),
    )
    replayed = replayed_after_resolution(entries)
    redelivered = sorted(msg_id for msg_id in trial.sent if len(set(offer_gens(entries, msg_id))) > 1)
    missed = [msg_id for msg_id in owed_at_stop if max(offer_gens(entries, msg_id), default=0) <= before["gen"]]
    transcript = trial.transcript()
    flagged = sorted(flagged_redeliveries(transcript)) if transcript else None
    trial.check(
        "restart_redelivery_only_for_unresolved",
        not replayed and not missed and flagged in (None, redelivered),
        replayed_after_answer_or_done=replayed,
        redelivered=redelivered,
        owed_at_stop=owed_at_stop,
        owed_never_redelivered=missed,
        flagged_in_transcript=flagged,
    )
    notices = [msg_id for msg_id, kind in trial.sent.items() if kind == NOTICE]
    trial.check(
        "restart_done_notices_not_replayed",
        all(len(rows(entries, "done", msg_id)) == 1 and msg_id not in replayed for msg_id in notices),
        notices={msg_id: trace(entries, msg_id) for msg_id in notices},
    )
    duplicates = duplicated(entries, trial.sent)
    trial.check("restart_zero_duplicates", not duplicates, duplicated=duplicates)


def audit(trial: Trial) -> None:
    calls = trial.herdr.calls[trial.first_call :]
    typed = [command for command in calls if command in TYPING_COMMANDS]
    launches = sum(1 for command in calls if command == LAUNCH_COMMAND)
    trial.check(
        "zero_pty_typing",
        not typed and launches == len(trial.launches) and all(item["shell_idle_before"] for item in trial.launches),
        typing_calls=len(typed),
        typing_bytes=trial.herdr.typed_bytes,
        launcher_invocations=launches,
        launches=trial.launches,
        herdr_commands=sorted(set(calls)),
    )
    trial.check(
        "composer_untouched_across_wakes",
        trial.herdr.typed_bytes == 0 and draft_untouched(UNTYPED_DRAFT, trial.composers),
        typed_draft=UNTYPED_DRAFT,
        composer_by_capture=trial.composers,
        bytes_written_by_harness=trial.herdr.typed_bytes,
    )
    trial.check("qd_status_never_failed", not trial.status_errors, errors=trial.status_errors)


def teardown(trial: Trial, keep: bool) -> None:
    recorder, seat = trial.recorder, trial.seat
    transcript = trial.transcript()
    if transcript:
        recorder.save(f"{trial.scope}/agy-transcript.jsonl", transcript)
    if not keep:
        with contextlib.suppress(SmokeError, subprocess.TimeoutExpired, OSError):
            status = trial.status()
            for pid in ((status["owner"] or {}).get("pid"), status["lock"]["pid"]):
                signal_owned(pid, seat.path, signal.SIGTERM)
        with contextlib.suppress(SmokeError, subprocess.TimeoutExpired, OSError):
            trial.herdr.close_workspace(trial.pane)
    shutil.copytree(
        trial.root,
        recorder.evidence / trial.scope / "scratch",
        symlinks=True,
        ignore=shutil.ignore_patterns(f"{OMP_DRAFT_FILE}.tmp-*"),
        dirs_exist_ok=True,
    )


def run_trial(trial: Trial, keep: bool) -> None:
    try:
        prepare_workspace(trial)
        if boot(trial):
            deliver(trial)
            recover(trial)
            restart(trial)
        audit(trial)
        trial.check("trial_completed", True)
    except (SmokeError, subprocess.TimeoutExpired, OSError, KeyError, TypeError, ValueError) as error:
        trial.check("trial_completed", False, error=f"{type(error).__name__}: {error}")
    finally:
        teardown(trial, keep)


def release(herdr: Herdr, recorder: Recorder, scope: str, keep: bool) -> None:
    session = herdr.session
    if herdr.server is None:
        return
    if keep:
        print(f"kept scratch Herdr session {session}; attach with: herdr session attach {session}", flush=True)
        return
    herdr.stop()
    recorder.check(scope, "scratch_herdr_session_removed", session not in herdr.sessions(), session=session)


def trial_result(runtime: str, index: int, session: str, checks: Sequence[Json], commands: Sequence[str]) -> Json:
    failed = [check["name"] for check in checks if not check["passed"]]
    return {
        "runtime": runtime,
        "trial": index,
        "session": session,
        "result": "PASS" if checks and not failed else "FAIL",
        "passed": len(checks) - len(failed),
        "failed": len(failed),
        "failed_checks": failed,
        "herdr_commands": list(commands),
    }


def runtime_summaries(trials: Sequence[Json]) -> list[Json]:
    verdicts: dict[str, list[bool]] = {}
    for trial in trials:
        verdicts.setdefault(trial["runtime"], []).append(trial["result"] == "PASS")
    return [
        {"runtime": runtime, "trials": len(passed), "passed": sum(passed), "failed": len(passed) - sum(passed)}
        for runtime, passed in verdicts.items()
    ]


def run_live_trial(
    args: argparse.Namespace,
    recorder: Recorder,
    runtime: Runtime,
    index: int,
    qd: str,
    scratch: pathlib.Path,
    rng: random.Random,
) -> Json:
    scope = f"{runtime.name}-t{index}"
    session = f"{scratch.name}-{scope}"
    root = scratch / scope
    first_check = len(recorder.results)
    herdr = Herdr(str(shutil.which("herdr")), session, recorder.evidence / "herdr-calls.jsonl")
    try:
        try:
            recorder.check(scope, "scratch_herdr_session", True, **herdr.start(scratch))
            (root / "ws").mkdir(parents=True)
            seat = new_seat(qd, root, runtime.seat_id)
            variables = {**seat.variables(), "PYTHONDONTWRITEBYTECODE": "1"}
            if runtime.name == OMP:
                variables[OMP_DRAFT_ENV] = str(root / OMP_DRAFT_FILE)
            trial = Trial(
                runtime=runtime,
                scope=scope,
                root=root,
                seat=seat,
                herdr=herdr,
                pane=herdr.create_workspace(root / "ws", session, variables),
                recorder=recorder,
                rng=rng,
                timeout_s=args.step_timeout,
                grace_s=args.grace,
                first_call=len(herdr.calls),
            )
            run_trial(trial, args.keep)
        finally:
            release(herdr, recorder, scope, args.keep)
    except (SmokeError, subprocess.TimeoutExpired, OSError) as error:
        recorder.check(scope, "harness_error", False, error=f"{type(error).__name__}: {error}")
    return trial_result(runtime.name, index, session, recorder.results[first_check:], sorted(set(herdr.calls)))


def run_live(
    args: argparse.Namespace,
    recorder: Recorder,
    runtimes: Sequence[Runtime],
    qd: str,
    scratch: pathlib.Path,
) -> Json:
    seed = secrets.randbits(32) if args.seed is None else args.seed
    rng = random.Random(seed)
    trials = []
    for runtime, index in itertools.product(runtimes, range(1, args.trials + 1)):
        trials.append(run_live_trial(args, recorder, runtime, index, qd, scratch, rng))
        print(f"trial_result {json.dumps(trials[-1], sort_keys=True)}", flush=True)
    summaries = runtime_summaries(trials)
    for summary in summaries:
        print(f"runtime_summary {json.dumps(summary, sort_keys=True)}", flush=True)
    return {"seed": seed, "trials": trials, "runtimes": summaries}


def probe(argv: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return run_tool(argv, clean_env())
    except (OSError, subprocess.TimeoutExpired):
        return None


def version_of(tool: str, search: str | None = None) -> Json:
    path = shutil.which(tool, path=search)
    done = probe([path, "--version"]) if path else None
    lines = (done.stdout or done.stderr).strip().splitlines() if done and done.returncode == 0 else []
    return {"path": path, "version": lines[0] if lines else None}


def launcher_resolves(launcher: Sequence[str]) -> bool:
    if not launcher:
        return False
    if shutil.which(launcher[0]) is not None:
        return True
    done = probe([clean_env()["SHELL"], "-ic", 'command -v -- "$1"', "qd-smoke", launcher[0]])
    return done is not None and done.returncode == 0


def hook_commands() -> dict[str, list[str]]:
    try:
        pack = json_dict(HOOK_PACK.read_text(encoding="utf-8")) or {}
    except OSError:
        return {}
    groups = [group for group in pack.values() if isinstance(group, dict)]
    return {
        event: [str(hook.get("command")) for group in groups for hook in group.get(event, [])] for event in HOOK_EVENTS
    }


def prerequisites(recorder: Recorder, runtimes: Sequence[Runtime], scratch: pathlib.Path, label: str) -> str | None:
    scope = "doctor"
    versions = {tool: version_of(tool) for tool in ("herdr", *(runtime.tool for runtime in runtimes))}
    for tool, found in versions.items():
        recorder.check(scope, f"tool_{tool}", found["version"] is not None, **found)
    seat_tool = version_of("qd", clean_env()["PATH"])
    qd = seat_tool["path"]
    runnable = qd is not None and pathlib.Path(qd).resolve() == (QD_BIN_DIR / "qd").resolve()
    recorder.check(scope, "qd_runnable", runnable and seat_tool["version"] is not None, **seat_tool)
    commands = hook_commands()
    expected = {event: [f"qd seat hook {event} --runtime agy"] for event in HOOK_EVENTS}
    recorder.check(scope, "agy_hook_pack", commands == expected, path=str(HOOK_PACK), commands=commands)
    for runtime in runtimes:
        recorder.check(
            scope, f"launcher_{runtime.name}", launcher_resolves(runtime.launcher), launcher=list(runtime.launcher)
        )
        if runtime.name == OMP:
            recorder.check(scope, "omp_extension", OMP_EXTENSION.is_file(), path=str(OMP_EXTENSION))
            recorder.check(scope, "omp_draft_probe", OMP_DRAFT_PROBE.is_file(), path=str(OMP_DRAFT_PROBE))
    probes = {}
    for folder in (scratch, recorder.evidence):
        probe = folder / f".{label}-probe"
        try:
            probe.write_text("ok\n", encoding="utf-8")
            probe.unlink()
            probes[str(folder)] = True
        except OSError:
            probes[str(folder)] = False
    recorder.check(scope, "scratch_dirs_writable", all(probes.values()), dirs=probes)
    try:
        sessions = sorted(
            Herdr(str(versions["herdr"]["path"]), label, recorder.evidence / "herdr-calls.jsonl").sessions()
        )
    except (SmokeError, OSError, subprocess.TimeoutExpired):
        sessions = None
    recorder.check(
        scope,
        "herdr_named_session_free",
        sessions is not None and not any(name.startswith(label) for name in sessions),
        scratch_session=label,
        existing_session_count=None if sessions is None else len(sessions),
    )
    return qd if all(result["passed"] for result in recorder.results) else None


def hook(seat: Seat, event: str, payload: Json, owner: Mapping[str, str]) -> Json:
    return seat.call("seat", "hook", event, "--runtime", "agy", stdin=json.dumps(payload), extra=owner)


def finish_waiter(waiter: subprocess.Popen[str], timeout_s: float = 10.0) -> Json:
    try:
        stdout, _ = waiter.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        waiter.kill()
        waiter.communicate()
        return {"code": None, "stdout": ""}
    return {"code": waiter.returncode, "stdout": stdout}


def armed_by(seat: Seat, waiter: subprocess.Popen[str]) -> Json | None:
    status = seat.status()
    return status if status["waiter"] == "up" and status["lock"]["pid"] == waiter.pid else None


def self_test_hooks(recorder: Recorder, seat: Seat, owner: subprocess.Popen[bytes], root: pathlib.Path) -> None:
    scope = "check"
    exported = {"QD_OWNER_PID": str(owner.pid), "QD_OWNER_START": proc_start_time(owner.pid)}
    transcript = root / "transcript.jsonl"
    payload = {"transcriptPath": str(transcript), "conversationId": "smoke", "cwd": str(root), "invocationNum": 0}
    seat.enqueue(CHAT, "c1", "ping from the offline self-test")
    seat.enqueue(NOTICE, "n1", "notice from the offline self-test")
    queued = seat.status()
    recorder.check(scope, "enqueue_pending", queued["spool"]["pending"] == 2, spool=queued["spool"])
    started = hook(seat, "SessionStart", payload, exported)
    status = seat.status()
    recorder.check(
        scope,
        "hook_session_start_sets_owner",
        started == {} and status["gen"] == queued["gen"] + 1 and (status["owner"] or {}).get("pid") == owner.pid,
        reply=started,
        gen=status["gen"],
        owner=status["owner"],
    )
    offered = hook(seat, "PreInvocation", payload, exported)
    texts = [step["systemMessage"]["systemMessage"] for step in offered.get("injectSteps", [])]
    marker = OFFER_MARKER.search(texts[0]) if texts else None
    inbox = [row for line in (texts[0].split("\n") if texts else []) if (row := json_dict(line)) is not None]
    recorder.check(
        scope,
        "hook_pre_invocation_offers",
        marker is not None and marker.group(3) == "2" and [row.get("id") for row in inbox] == ["c1", "n1"],
        injected=texts,
        journal=trace(seat.journal(), "c1", "n1"),
    )
    steps = [
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "offline self-test"},
        *({"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "status": "DONE", "content": text} for text in texts),
    ]
    transcript.write_text("".join(json.dumps(step) + "\n" for step in steps), encoding="utf-8")
    hook(seat, "PostInvocation", payload, exported)
    entries = seat.journal()
    recorder.check(
        scope,
        "hook_post_invocation_confirms",
        ordered(first_index(entries, "offer", "c1"), first_index(entries, "read", "c1"))
        and ordered(first_index(entries, "offer", "n1"), first_index(entries, "done", "n1"))
        and "outbox:receipt-read-c1" in seat.receipts("c1"),
        journal=trace(entries, "c1", "n1"),
        receipts=seat.receipts("c1"),
    )
    answered = seat.call("reply", "--to", "c1", "pong")
    owed = seat.call("owed")["owed"]
    recorder.check(
        scope,
        "reply_answers_and_clears_owed",
        answered["answers"] == ["c1"] and answered["flushed"] is True and owed == [] and seat.replies("c1"),
        reply=answered,
        owed=owed,
        journal=trace(seat.journal(), "c1"),
    )
    stop = {**payload, "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "fullyIdle": True}
    asked = hook(seat, "Stop", stop, exported)
    recorder.check(scope, "hook_stop_asks_for_arm", asked.get("decision") == "continue", reply=asked)
    broken = hook(seat, "Stop", {**stop, "continuationActive": True}, exported)
    status = seat.status()
    recorder.check(
        scope,
        "hook_stop_loop_breaker_reports_down",
        broken == {} and status["arm_failed"] is True and status["waiter"] == "down",
        reply=broken,
        arm_failed=status["arm_failed"],
        waiter=status["waiter"],
    )


def self_test_waiter(recorder: Recorder, seat: Seat, owner: subprocess.Popen[bytes]) -> None:
    scope = "check"
    first = seat.arm()
    up = wait_for(lambda: armed_by(seat, first), 10.0, 0.1)
    drained = wait_for(lambda: "from-seat:receipt-read-c1" in seat.receipts("c1"), 10.0, 0.1)
    recorder.check(
        scope,
        "arm_reports_up_and_drains_outbox",
        up is not None and up["arm_failed"] is False and drained,
        status=up,
        receipts=seat.receipts("c1"),
    )
    second = seat.second_arm()
    recorder.check(scope, "arm_single_instance", already_armed(second), second_arm=second)
    first.kill()
    first.communicate()
    status = seat.status()
    recorder.check(
        scope,
        "killed_waiter_reports_down",
        status["waiter"] == "down" and status["lock"]["held"] is False and not lock_held(seat.path),
        waiter=status["waiter"],
        lock=status["lock"],
    )
    again = seat.arm()
    up = wait_for(lambda: armed_by(seat, again), 10.0, 0.1)
    recorder.check(scope, "rearm_reports_up", up is not None and again.pid != first.pid, status=up)
    seat.enqueue(NOTICE, "n2", "wake notice from the offline self-test")
    woke = finish_waiter(again)
    recorder.check(
        scope, "wake_line_is_count_only", woke == {"code": 0, "stdout": "qd: 1 new (1 urgent)\n"}, waiter=woke
    )
    marked = seat.run("read", "n2")
    recorder.check(
        scope,
        "read_marks_notice_done",
        marked.returncode == 0 and rows(seat.journal(), "done", "n2"),
        stdout=marked.stdout.strip(),
    )
    before = seat.status()["gen"]
    graced = seat.call("seat", "grace", "--seconds", "30", "--reason", "restart")
    during = seat.status()
    cleared = seat.call("seat", "grace", "--clear")
    recorder.check(
        scope,
        "grace_reports_restarting",
        graced["gen"] == before + 1 and during["waiter"] == "restarting" and cleared["grace"] is None,
        waiter_in_grace=during["waiter"],
        grace=during["grace"],
        waiter_after_clear=seat.status()["waiter"],
    )
    last = seat.arm()
    up = wait_for(lambda: armed_by(seat, last), 10.0, 0.1)
    owner.kill()
    owner.wait()
    silent = finish_waiter(last)
    status = seat.status()
    recorder.check(
        scope,
        "owner_exit_stops_waiter_silently",
        up is not None and silent == {"code": 0, "stdout": ""} and status["waiter"] == "down",
        waiter=silent,
        status_waiter=status["waiter"],
        owner=status["owner"],
    )
    entries = seat.journal()
    sent = {"c1": CHAT, "n1": NOTICE, "n2": NOTICE}
    recorder.check(
        scope,
        "journal_oracles_clean",
        not lost(entries, sent) and not duplicated(entries, sent) and not replayed_after_resolution(entries),
        journal=[entry.text for entry in entries],
    )


DRAFT_LINES = ("erste Zeile", "zweite Zeile: äöü ß", "第三行 🚢")


def agy_screen(lines: Sequence[str]) -> str:
    rule = "\u2500" * 119
    head, *tail = lines
    draft = [f"> {head}" if head else ">", *(f"  {line}" if line else "" for line in tail)]
    echo = ["> boot prompt echoed above the composer", "  wrapped onto a second row", "", "  READY", ""]
    status = ["  \u25cf [05:14:30] qd seat arm running", rule, "? for shortcuts", ""]
    return "\n".join(["\u2500" * 60, *echo, rule, *draft, rule, *status])


def probe_snapshot(draft: str, at_ms: int) -> bytes:
    return f'{{"at_unix_ms":{at_ms},"draft":{json.dumps(draft, ensure_ascii=False)}}}\n'.encode()


def self_test_draft_oracle(recorder: Recorder, scratch: pathlib.Path) -> None:
    scope = "check"
    folder = scratch / "draft-oracle"
    folder.mkdir()
    since = 1_765_000_000_000
    first, second, third = DRAFT_LINES
    typed = "\n".join(DRAFT_LINES)
    spaced = (first, f"{second} ", f"{third} ")
    cases: dict[str, tuple[str, Sequence[str], bool]] = {
        "unchanged_multiline_passes": (typed, DRAFT_LINES, True),
        "empty_composer_passes": (UNTYPED_DRAFT, ("",), True),
        "unchanged_trailing_space_passes": ("\n".join(spaced), spaced, True),
        "non_final_line_change_fails": (typed, (f"{first}!", second, third), False),
        "final_line_change_fails": (typed, (first, second, f"{third}!"), False),
        "trailing_space_gained_fails": (typed, (first, f"{second} ", third), False),
        "final_trailing_space_gained_fails": (typed, (first, second, f"{third} "), False),
        "trailing_space_lost_fails": ("\n".join((first, f"{second} ", third)), DRAFT_LINES, False),
        "final_trailing_space_lost_fails": ("\n".join((first, second, f"{third} ")), DRAFT_LINES, False),
        "dropped_middle_line_fails": (typed, (first, third), False),
        "dropped_final_line_fails": (typed, (first, second), False),
        "added_blank_line_fails": (typed, (*DRAFT_LINES, ""), False),
        "swapped_lines_fail": (typed, (second, first, third), False),
        "non_ascii_change_fails": (typed, (first, second.replace("ß", "ss"), third), False),
        "unicode_form_change_fails": (typed, (first, unicodedata.normalize("NFD", second), third), False),
        "text_in_untyped_composer_fails": (UNTYPED_DRAFT, (first,), False),
        "space_in_untyped_composer_fails": (UNTYPED_DRAFT, (" ",), False),
    }
    for name, (expected, shown, verdict) in cases.items():
        snapshot = folder / f"{name}.json"
        snapshot.write_bytes(probe_snapshot("\n".join(shown), since))
        seen = {AGY: agy_draft(agy_screen(shown).split("\n")), OMP: fresh_draft(snapshot, since, 0.0)}
        recorder.check(
            scope,
            f"draft_oracle_{name}",
            all(draft is not None and same_draft(expected, draft) is verdict for draft in seen.values()),
            typed=expected,
            seen=seen,
        )
    unusable = {
        "stale": probe_snapshot(UNTYPED_DRAFT, since - 1),
        "not_json": probe_snapshot(UNTYPED_DRAFT, since)[:-3],
        "not_an_object": f'[{since},""]\n'.encode(),
        "time_not_an_integer": f'{{"at_unix_ms":"{since}","draft":""}}\n'.encode(),
        "draft_not_a_string": f'{{"at_unix_ms":{since},"draft":null}}\n'.encode(),
    }
    for name, content in unusable.items():
        (folder / f"{name}.json").write_bytes(content)
    absent = {
        AGY: agy_draft(["$ ", ""]),
        f"{OMP} missing_file": fresh_draft(folder / "missing_file.json", since, 0.0),
        **{f"{OMP} {name}": fresh_draft(folder / f"{name}.json", since, 0.0) for name in unusable},
    }
    recorder.check(
        scope,
        "draft_oracle_missing_composer_fails",
        set(absent.values()) == {None}
        and not any(draft_untouched(UNTYPED_DRAFT, {label: draft}) for label, draft in absent.items()),
        seen=absent,
    )
    late = folder / "late.json"
    late.write_bytes(probe_snapshot(first, since - 1))
    writer = threading.Timer(0.2, late.write_bytes, [probe_snapshot(UNTYPED_DRAFT, since)])
    writer.start()
    waited = fresh_draft(late, since, DRAFT_WAIT_S)
    writer.join()
    recorder.check(
        scope,
        "draft_oracle_waits_for_fresh_snapshot",
        same_draft(UNTYPED_DRAFT, waited),
        typed=UNTYPED_DRAFT,
        seen=waited,
    )
    pinned = '{"at_unix_ms":1765000000000,"draft":"erste Zeile\\nzweite Zeile: äöü ß\\n第三行 🚢"}\n'.encode()
    lone = folder / "lone-surrogate.json"
    lone.write_bytes(b'{"at_unix_ms":1765000000000,"draft":"a\\ud800b"}\n')
    recorder.check(
        scope,
        "draft_oracle_snapshot_byte_format",
        probe_snapshot(typed, since) == pinned and same_draft("a\ud800b", fresh_draft(lone, since, 0.0)),
        written=probe_snapshot(typed, since).decode(),
        pinned=pinned.decode(),
    )
    dropped = "\n".join((first, third))
    disturbed = {"boot": typed, "deliver": dropped, "recover": typed}
    recorder.check(
        scope,
        "draft_oracle_every_capture_compared",
        draft_untouched(typed, {"boot": typed, "deliver": typed})
        and not draft_untouched(typed, disturbed)
        and not draft_untouched(typed, {"boot": dropped, "deliver": dropped})
        and not draft_untouched(typed, {}),
        disturbed=disturbed,
    )
    shutil.copytree(folder, recorder.evidence / "check" / "draft-oracle", dirs_exist_ok=True)


def usage_error(argv: Sequence[str]) -> str | None:
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr):
            parse(argv)
    except SystemExit as stop:
        return stderr.getvalue() if stop.code == 2 else None
    return None


def refuses(action: Callable[[], object]) -> bool:
    try:
        action()
    except SmokeError:
        return True
    except OSError:
        return False
    return False


def self_test_trials(recorder: Recorder, scratch: pathlib.Path) -> None:
    scope = "check"
    errors = {text: usage_error(["--trials", text]) for text in ("0", "-1", "-12", "x", "1.5", "", "1e2", "0x2")}
    accepted = {text: parse(["--trials", text]).trials for text in ("1", "3", "25")}
    recorder.check(
        scope,
        "trials_flag_parsing",
        all(error is not None and "argument --trials" in error for error in errors.values())
        and accepted == {"1": 1, "3": 3, "25": 25}
        and parse([]).trials == 1,
        rejected=errors,
        accepted=accepted,
        default=parse([]).trials,
    )
    checks: list[Json] = [{"name": "boot_waiter_up", "passed": True}, {"name": "restart_zero_lost", "passed": False}]
    trials = [
        trial_result(AGY, 1, "s-agy-t1", checks[:1], []),
        trial_result(AGY, 2, "s-agy-t2", checks, []),
        trial_result(OMP, 1, "s-stronk-omp-t1", checks[:1], []),
        trial_result(OMP, 2, "s-stronk-omp-t2", [], []),
    ]
    summaries = runtime_summaries(trials)
    recorder.check(
        scope,
        "trial_results_and_runtime_summary",
        [trial["result"] for trial in trials] == ["PASS", "FAIL", "PASS", "FAIL"]
        and trials[1]["failed_checks"] == ["restart_zero_lost"]
        and summaries
        == [
            {"runtime": AGY, "trials": 2, "passed": 1, "failed": 1},
            {"runtime": OMP, "trials": 2, "passed": 1, "failed": 1},
        ],
        trials=trials,
        summaries=summaries,
    )
    log = scratch / "unowned-herdr-calls.jsonl"
    unowned = Herdr(str(scratch / "absent-herdr"), "qd-smoke-unowned", log)
    refused = refuses(lambda: unowned.run("workspace", "list"))
    recorder.check(
        scope,
        "herdr_refuses_session_it_did_not_create",
        refused and not log.exists(),
        refused=refused,
        log_written=log.exists(),
    )


def self_test(recorder: Recorder, qd: str, scratch: pathlib.Path) -> None:
    root = scratch / "check"
    root.mkdir()
    seat = new_seat(qd, root, "bot-a")
    modes = {folder.name: oct(folder.stat().st_mode & 0o777) for folder in (seat.path, seat.path / "spool")}
    recorder.check("check", "seat_init", set(modes.values()) == {"0o700"}, seat_dir=str(seat.path), modes=modes)
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        self_test_hooks(recorder, seat, owner, root)
        self_test_waiter(recorder, seat, owner)
        recorder.check("check", "self_test_completed", True)
    except (SmokeError, subprocess.TimeoutExpired, OSError, KeyError, TypeError, ValueError) as error:
        recorder.check("check", "self_test_completed", False, error=f"{type(error).__name__}: {error}")
    finally:
        owner.kill()
        owner.wait()
        shutil.copytree(root, recorder.evidence / "check" / "scratch", symlinks=True, dirs_exist_ok=True)
        shutil.copy(HOOK_PACK, recorder.evidence / "check" / "hooks.json")


def trial_count(text: str) -> int:
    if not re.fullmatch("[0-9]+", text) or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive integer")
    return int(text)


def parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live Herdr smoke harness for the Quarterdeck Plane A seat runtime.")
    parser.add_argument("--runtime", choices=(AGY, OMP, "both"), default="both")
    parser.add_argument(
        "--trials",
        type=trial_count,
        default=1,
        metavar="N",
        help="live trials per runtime, each in its own scratch Herdr session; default 1",
    )
    parser.add_argument("--keep", action="store_true", help="leave the scratch Herdr session and directories running")
    parser.add_argument("--evidence-dir")
    parser.add_argument("--check", action="store_true", help="offline doctor and local self-test; starts no pane")
    parser.add_argument("--agy-launcher", default=os.environ.get("QD_SMOKE_AGY_LAUNCHER", "agy"))
    parser.add_argument("--omp-launcher", default=os.environ.get("QD_SMOKE_OMP_LAUNCHER", "omp"))
    parser.add_argument("--step-timeout", type=float, default=240.0, help="seconds allowed for one delivery step")
    parser.add_argument("--grace", type=int, default=45, help="seconds of restart grace")
    parser.add_argument("--seed", type=int, help="seed for the random kill offset; default random, recorded")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse(argv)
    label = f"qd-smoke-{os.getpid()}-{secrets.token_hex(3)}"
    evidence = pathlib.Path(args.evidence_dir or tempfile.mkdtemp(prefix="qd-smoke-evidence-")).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    scratch = pathlib.Path(tempfile.mkdtemp()).resolve() / label
    scratch.mkdir()
    recorder = Recorder(evidence)
    known = (
        Runtime(AGY, "agy", tuple(shlex.split(args.agy_launcher)), "bot-a"),
        Runtime(OMP, "omp", tuple(shlex.split(args.omp_launcher)), "bot-b"),
    )
    runtimes = [runtime for runtime in known if args.runtime in (runtime.name, "both")]
    header: Json = {"format": "qd-live-smoke/1", "mode": "check" if args.check else "live", "label": label}
    header["started_at_unix"] = int(time.time())
    try:
        if args.check:
            self_test_draft_oracle(recorder, scratch)
            self_test_trials(recorder, scratch)
        qd = prerequisites(recorder, runtimes, scratch, label)
        if qd is not None and args.check:
            self_test(recorder, qd, scratch)
        elif qd is not None:
            header.update(run_live(args, recorder, runtimes, qd, scratch))
    finally:
        if not args.keep:
            shutil.rmtree(scratch.parent, ignore_errors=True)
        passed, total = recorder.finish(header)
    verdict = "PASS" if total and passed == total else "FAIL"
    print(f"live_herdr_smoke: {verdict} {passed}/{total} assertions, evidence {evidence}", flush=True)
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
