import os
import pathlib
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

SHELLS = frozenset({"sh", "bash", "dash", "zsh"})
MAX_ANCESTORS = 32
OWNER_PID_ENV = "QD_OWNER_PID"
OWNER_START_ENV = "QD_OWNER_START"
PS_FIELDS = ("-o", "ppid=", "-o", "lstart=", "-o", "comm=")
LSTART_TOKENS = 5


@dataclass(frozen=True)
class ProcessRow:
    parent: int
    start_time: str
    name: str


@dataclass(frozen=True)
class Owner:
    pid: int
    start_time: str
    runtime: str


class ProcessTable(Protocol):
    def row(self, pid: int) -> ProcessRow | None: ...


def normalize_start(value: str) -> str:
    return " ".join(value.split())


def parse_proc_stat(raw: str) -> ProcessRow | None:
    opened = raw.find("(")
    closed = raw.rfind(")")
    if opened < 0 or closed < opened:
        return None
    fields = raw[closed + 1 :].split()
    if len(fields) < 20 or fields[0] in {"Z", "X"}:
        return None
    try:
        parent = int(fields[1])
    except ValueError:
        return None
    return ProcessRow(parent=parent, start_time=fields[19], name=raw[opened + 1 : closed])


def parse_ps_row(raw: str) -> ProcessRow | None:
    tokens = raw.split()
    if len(tokens) < LSTART_TOKENS + 2:
        return None
    try:
        parent = int(tokens[0])
    except ValueError:
        return None
    command = " ".join(tokens[LSTART_TOKENS + 1 :])
    name = pathlib.PurePosixPath(command).name.lstrip("-")
    return ProcessRow(parent=parent, start_time=" ".join(tokens[1 : LSTART_TOKENS + 1]), name=name)


class ProcTable:
    def __init__(self, root: pathlib.Path = pathlib.Path("/proc")) -> None:
        self.root = root

    def row(self, pid: int) -> ProcessRow | None:
        try:
            raw = (self.root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return parse_proc_stat(raw)


def run_ps(pid: int) -> str | None:
    try:
        done = subprocess.run(
            ["ps", *PS_FIELDS, "-p", str(pid)],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


class PsTable:
    def __init__(self, run: Callable[[int], str | None] = run_ps) -> None:
        self.run = run

    def row(self, pid: int) -> ProcessRow | None:
        raw = self.run(pid)
        return None if raw is None else parse_ps_row(raw)


def system_table() -> ProcessTable:
    if sys.platform.startswith("linux") and pathlib.Path("/proc/self/stat").exists():
        return ProcTable()
    return PsTable()


def process_start_time(table: ProcessTable, pid: int) -> str | None:
    if pid <= 0:
        return None
    row = table.row(pid)
    return None if row is None else normalize_start(row.start_time)


def is_alive(table: ProcessTable, pid: int, start_time: str) -> bool:
    return process_start_time(table, pid) == normalize_start(start_time)


def runtime_ancestor(table: ProcessTable, child: int) -> tuple[int, str] | None:
    row = table.row(child)
    for _ in range(MAX_ANCESTORS):
        if row is None or row.parent <= 1:
            return None
        pid = row.parent
        row = table.row(pid)
        if row is not None and row.name not in SHELLS:
            return pid, normalize_start(row.start_time)
    return None


def exported_owner(table: ProcessTable, env: Mapping[str, str]) -> tuple[int, str] | None:
    raw_pid = env.get(OWNER_PID_ENV, "")
    if not raw_pid.isdecimal():
        return None
    pid = int(raw_pid)
    live = process_start_time(table, pid)
    if live is None:
        return None
    claimed = normalize_start(env.get(OWNER_START_ENV, "")) or live
    return (pid, live) if claimed == live else None


def resolve_owner(
    table: ProcessTable,
    env: Mapping[str, str],
    runtime: str,
    self_pid: int | None = None,
) -> Owner | None:
    found = exported_owner(table, env) or runtime_ancestor(table, os.getpid() if self_pid is None else self_pid)
    return None if found is None else Owner(pid=found[0], start_time=found[1], runtime=runtime)
