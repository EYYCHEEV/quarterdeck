import argparse
import json
import os
import pathlib
import secrets
import signal
import sys
import time
from collections.abc import Sequence
from types import FrameType

from qd_cli import VERSION
from qd_cli.contracts import CONTRACT_FILES, ID_PATTERN, default_contracts_dir, verify_contracts
from qd_cli.envelope import KIND_CHAT, KIND_NOTICE, chat_envelope, envelope_from, notice_envelope
from qd_cli.home import home_from
from qd_cli.hooks import HOOKS, HookContext, run_hook
from qd_cli.journal import Journal, JournalError
from qd_cli.procinfo import system_table
from qd_cli.reply import flush_reads, mark_read, owed, reply
from qd_cli.seat_dir import Grace, SeatDir, SeatError, resolve_seat_path
from qd_cli.status import seat_status
from qd_cli.waiter import EXIT_OWNER_STALE, OWNER_STALE, SystemClock, Waiter, WaiterConfig

EXIT_USAGE = 2
DEFAULT_LEDGER = "00000000-0000-4000-8000-000000000000"


def emit(value: object) -> None:
    sys.stdout.write(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def fail(message: str) -> int:
    sys.stderr.write(f"qd: {message}\n")
    return EXIT_USAGE


def open_seat(args: argparse.Namespace) -> tuple[SeatDir, Journal]:
    path, seat_id = resolve_seat_path(os.environ, args.seat, args.seat_dir)
    seat = SeatDir(path, seat_id)
    return seat, Journal(seat.journal_path)


def open_ready_seat(args: argparse.Namespace) -> tuple[SeatDir, Journal]:
    seat, journal = open_seat(args)
    seat.init()
    return seat, journal


def tokens(raw: str) -> list[str]:
    listed = [part for part in raw.split(",") if part]
    for part in listed:
        if not ID_PATTERN.fullmatch(part):
            raise SeatError(f"not a safe message id: {part!r}")
    return listed


def cmd_init(args: argparse.Namespace) -> int:
    seat, _ = open_ready_seat(args)
    emit({"gen": seat.read_gen(), "seat_dir": str(seat.path), "seat_id": seat.seat_id})
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    seat, journal = open_seat(args)
    if not seat.exists():
        return fail("this seat directory does not exist; run qd seat init")
    emit(seat_status(seat, journal, system_table(), time.time()))
    return 0


def cmd_enqueue(args: argparse.Namespace) -> int:
    seat, _ = open_ready_seat(args)
    now = int(time.time())
    if args.kind == KIND_CHAT:
        payload = chat_envelope(args.id, args.sender, args.text, now)
    else:
        payload = notice_envelope(
            args.id, args.text, args.urgent, now, args.fleet, args.ask_id, args.event, args.ledger_id
        )
    if envelope_from(payload) is None:
        return fail("the envelope is not valid for its kind")
    emit({"file": seat.publish_spool(payload).name, "id": args.id})
    return 0


def stop_waiting(_signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(0)


def cmd_arm(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    signal.signal(signal.SIGTERM, stop_waiting)
    signal.signal(signal.SIGINT, stop_waiting)
    config = WaiterConfig(poll_s=args.poll_s, coalesce_s=args.coalesce_s)
    home = home_from(os.environ, args.home_dir)
    code = Waiter(seat, journal, home, system_table(), SystemClock(), config, sys.stdout, os.environ).run()
    if code == EXIT_OWNER_STALE:
        sys.stderr.write(f"{OWNER_STALE}\n")
    return code


def cmd_hook(args: argparse.Namespace) -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    try:
        seat, journal = open_seat(args)
        context = HookContext(seat, journal, system_table(), os.environ, args.runtime, int(time.time()))
        answer = run_hook(args.event, context, payload if isinstance(payload, dict) else {})
    except (OSError, SeatError, JournalError) as error:
        sys.stderr.write(f"qd: hook {args.event} failed: {type(error).__name__}\n")
        answer = {}
    emit(answer)
    return 0


def cmd_grace(args: argparse.Namespace) -> int:
    seat, _ = open_ready_seat(args)
    if args.clear:
        seat.clear_grace()
        emit({"gen": seat.read_gen(), "grace": None})
        return 0
    until = int(time.time()) + args.seconds
    seat.write_grace(Grace(until_unix=until, reason=args.reason))
    emit({"gen": seat.bump_gen(), "grace": {"reason": args.reason, "until_unix": until}})
    return 0


def cmd_reply(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    body = sys.stdin.read() if args.body == ["-"] else " ".join(args.body)
    to = None if args.to is None else tokens(args.to)
    client_id = args.client_id or f"c-{secrets.token_hex(8)}"
    if not ID_PATTERN.fullmatch(client_id):
        return fail("the client id is not a safe token")
    home = home_from(os.environ, args.home_dir)
    result = reply(seat, journal, home, body, to, client_id, int(time.time()))
    if to is None and len(result.candidates) > 1:
        sys.stderr.write(
            f"qd: {len(result.candidates)} offered Captain messages are unanswered; "
            "name the ones this reply answers with --to\n"
        )
    emit({"answers": list(result.answers), "client_id": result.client_id, "flushed": result.flushed})
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    wanted = [msg_id for raw in args.ids for msg_id in tokens(raw)]
    missing = mark_read(seat, journal, wanted, int(time.time()))
    flushed = flush_reads(seat, journal, home_from(os.environ, args.home_dir), wanted)
    emit({"flushed": flushed, "missing": missing, "read": [msg_id for msg_id in wanted if msg_id not in missing]})
    return 1 if missing else 0


def cmd_owed(args: argparse.Namespace) -> int:
    seat, journal = open_seat(args)
    if not seat.exists():
        return fail("this seat directory does not exist; run qd seat init")
    emit({"owed": owed(seat, journal)})
    return 0


def cmd_contracts(args: argparse.Namespace) -> int:
    directory = pathlib.Path(args.dir) if args.dir else default_contracts_dir()
    problems = verify_contracts(directory)
    for problem in problems:
        sys.stdout.write(problem + "\n")
    sys.stdout.write(f"contracts: {len(problems)} problem(s) in {len(CONTRACT_FILES)} contract files\n")
    return 1 if problems else 0


def seat_options() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--seat", help="seat id; default QD_SEAT")
    shared.add_argument("--seat-dir", help="the seat directory itself; default QD_SEAT_DIR")
    return shared


def home_options() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--home-dir", help="directory home store bridge; default QD_HOME_DIR")
    return shared


def add_seat_commands(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    seat = commands.add_parser("seat", help="Plane A seat runtime").add_subparsers(dest="seat_command", required=True)
    shared = [seat_options()]
    seat.add_parser("init", parents=shared).set_defaults(handler=cmd_init)
    seat.add_parser("status", parents=shared).set_defaults(handler=cmd_status)
    enqueue = seat.add_parser("enqueue", parents=shared)
    enqueue.add_argument("--kind", choices=(KIND_CHAT, KIND_NOTICE), required=True)
    enqueue.add_argument("--id", required=True)
    enqueue.add_argument("--text", required=True)
    enqueue.add_argument("--sender", default="captain")
    enqueue.add_argument("--urgent", action="store_true")
    enqueue.add_argument("--fleet", default="main")
    enqueue.add_argument("--ask-id")
    enqueue.add_argument("--event", default="notice")
    enqueue.add_argument("--ledger-id", default=DEFAULT_LEDGER)
    enqueue.set_defaults(handler=cmd_enqueue)
    arm = seat.add_parser("arm", parents=[*shared, home_options()])
    arm.add_argument("--poll-s", type=float, default=WaiterConfig.poll_s)
    arm.add_argument("--coalesce-s", type=float, default=WaiterConfig.coalesce_s)
    arm.set_defaults(handler=cmd_arm)
    hook = seat.add_parser("hook", parents=shared)
    hook.add_argument("event", choices=tuple(HOOKS))
    hook.add_argument("--runtime", default="agy")
    hook.set_defaults(handler=cmd_hook)
    grace = seat.add_parser("grace", parents=shared)
    grace.add_argument("--seconds", type=int, default=45)
    grace.add_argument("--reason", default="restart")
    grace.add_argument("--clear", action="store_true")
    grace.set_defaults(handler=cmd_grace)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qd", description="Quarterdeck seat tools")
    parser.add_argument("--version", action="version", version=f"qd {VERSION}")
    commands = parser.add_subparsers(dest="command", required=True)
    add_seat_commands(commands)
    shared = [seat_options()]
    answer = commands.add_parser("reply", parents=[*shared, home_options()])
    answer.add_argument("--to", help="comma separated Captain message ids this reply answers")
    answer.add_argument("--client-id")
    answer.add_argument("body", nargs="+", help="the reply text, or - to read it from standard input")
    answer.set_defaults(handler=cmd_reply)
    read = commands.add_parser("read", parents=[*shared, home_options()])
    read.add_argument("ids", nargs="+")
    read.set_defaults(handler=cmd_read)
    commands.add_parser("owed", parents=shared).set_defaults(handler=cmd_owed)
    contracts = commands.add_parser("contracts").add_subparsers(dest="contracts_command", required=True)
    verify = contracts.add_parser("verify")
    verify.add_argument("--dir")
    verify.set_defaults(handler=cmd_contracts)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except SeatError as error:
        return fail(str(error))
