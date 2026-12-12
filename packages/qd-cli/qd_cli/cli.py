import argparse
import json
import os
import pathlib
import signal
import sys
import threading
import time
from collections.abc import Sequence
from types import FrameType
from typing import TYPE_CHECKING

from qd_cli import VERSION
from qd_cli.card_cmd import CATEGORIES, DOOR_TWO_WAY, DOORS, LETTERS, MAX_NUMBER, CardError, CardRequest, create_card
from qd_cli.contracts import CONTRACT_FILES, ID_PATTERN, default_contracts_dir, verify_contracts
from qd_cli.envelope import KIND_CHAT, KIND_NOTICE, chat_envelope, envelope_from, notice_envelope
from qd_cli.home import HOME_DIR_ENV, RICH_HOME_ENVS, HomeStore, RichHome, home_from
from qd_cli.hooks import HOOKS, HookContext, run_hook
from qd_cli.journal import Journal, JournalError
from qd_cli.procinfo import system_table
from qd_cli.receipts import PULL_TIERS, TIERS, ReceiptError, ack, inbox, sync
from qd_cli.reply import flush_reads, mark_read, owed, reply
from qd_cli.reply_cmd import ReplyError, ReplyRequest, checked_client_id, mermaid_problems
from qd_cli.reply_cmd import reply as rich_reply
from qd_cli.seat_dir import Grace, SeatDir, SeatError, resolve_seat_path
from qd_cli.sendq import FlushResult, flush_queue
from qd_cli.status import seat_status
from qd_cli.waiter import EXIT_OWNER_STALE, OWNER_STALE, SystemClock, Waiter, WaiterConfig
from qd_cli.wire import MAX_ANSWERS, MAX_BODY_CHARS, WireConfigError

if TYPE_CHECKING:
    from qd_cli.uplink_install import Link

EXIT_INCOMPLETE = 1
EXIT_USAGE = 2
DEFAULT_LEDGER = "00000000-0000-4000-8000-000000000000"
TIER_ENV = "QD_PUSH_TIER"
UPLINK_SERVER_ENV = "QD_UPLINK_SERVER"
UPLINK_TOKEN_FILE_ENV = "QD_UPLINK_TOKEN_FILE"
UPLINK_STATE_DIR_ENV = "QD_UPLINK_STATE_DIR"
MACHINE_UID_ENV = "QD_MACHINE_UID"
SFLEET_HOME_ENV = "SFLEET_HOME"
RICH_HOME_NEEDED = "set QD_HOME_SOCK for the local home store or QD_HOME_URL for the hosted one"
DIR_HOME_FIRST = "QD_HOME_DIR or --home-dir picks the directory home store ahead of the others; drop it and "
REFUSALS = (SeatError, ReplyError, ReceiptError, CardError, WireConfigError)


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


def home_of(args: argparse.Namespace, seat: SeatDir) -> HomeStore:
    if args.home_dir or os.environ.get(HOME_DIR_ENV, ""):
        return home_from(os.environ, args.home_dir)
    if any(os.environ.get(name, "") for name in RICH_HOME_ENVS):
        from qd_cli.hosted_home import rich_home_from

        return rich_home_from(os.environ, seat) or home_from(os.environ, None)
    return home_from(os.environ, None)


def rich_home_needed(args: argparse.Namespace) -> str:
    directory = args.home_dir or os.environ.get(HOME_DIR_ENV, "")
    return DIR_HOME_FIRST + RICH_HOME_NEEDED if directory else RICH_HOME_NEEDED


def rich_home_of(args: argparse.Namespace, seat: SeatDir, command: str) -> RichHome:
    home = home_of(args, seat)
    if not isinstance(home, RichHome):
        raise SeatError(f"{command} needs a home store that takes it; {rich_home_needed(args)}")
    return home


def tokens(raw: str) -> list[str]:
    listed = [part for part in raw.split(",") if part]
    for part in listed:
        if not ID_PATTERN.fullmatch(part):
            raise SeatError(f"not a safe message id: {part!r}")
    return listed


def flush_json(flushed: FlushResult) -> dict[str, object]:
    return {
        "pending": flushed.pending,
        "reachable": flushed.reachable,
        "refused": list(flushed.refused),
        "sent": list(flushed.sent),
    }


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
    home = home_of(args, seat)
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


def cmd_flush(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    flushed = flush_queue(seat, journal, rich_home_of(args, seat, "qd seat flush"))
    emit(flush_json(flushed))
    return 0 if flushed.settled else EXIT_INCOMPLETE


def cmd_sync(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    synced = sync(seat, journal, home_of(args, seat), int(time.time()))
    emit({"outbox": flush_json(synced.flush), "pulled": synced.pulled, "spooled": list(synced.spooled)})
    return 0 if synced.reachable else EXIT_INCOMPLETE


def body_of(args: argparse.Namespace) -> str:
    if args.body_file:
        try:
            return pathlib.Path(args.body_file).read_text(encoding="utf-8")
        except OSError as unreadable:
            raise SeatError(f"--body-file cannot be read ({type(unreadable).__name__})") from unreadable
    if args.body == ["-"]:
        return sys.stdin.read()
    return " ".join(args.body)


def cmd_reply(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    body = body_of(args)
    to = None if args.to is None else [msg_id for raw in args.to for msg_id in tokens(raw)]
    if args.mermaid and (problems := mermaid_problems(body)):
        return fail("; ".join(problems))
    home = home_of(args, seat)
    rich_only = args.attach or args.quote is not None or args.require_target
    if isinstance(home, RichHome):
        request = ReplyRequest(
            body=body,
            to=None if to is None else tuple(to),
            client_id=args.client_id,
            quote_id=args.quote,
            quote_text=args.quote_text,
            attachments=tuple(pathlib.Path(path) for path in args.attach),
            require_target=args.require_target,
        )
        sent = rich_reply(seat, journal, home, request, int(time.time()))
        client_id, answers, candidates, flushed = sent.client_id, sent.answers, sent.candidates, sent.flushed
    elif rich_only:
        needed = rich_home_needed(args)
        return fail(f"--attach, --quote and --require-target need a home store that takes them; {needed}")
    else:
        client_id = checked_client_id(args.client_id)
        if len(body) > MAX_BODY_CHARS or len(to or ()) > MAX_ANSWERS:
            return fail(f"a reply holds at most {MAX_BODY_CHARS} characters and answers at most {MAX_ANSWERS} messages")
        result = reply(seat, journal, home, body, to, client_id, int(time.time()))
        answers, candidates, flushed = result.answers, result.candidates, result.flushed
    if to is None and len(candidates) > 1:
        sys.stderr.write(
            f"qd: {len(candidates)} offered Captain messages are unanswered; "
            "name the ones this reply answers with --to\n"
        )
    emit({"answers": list(answers), "client_id": client_id, "flushed": flushed})
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    wanted = [msg_id for raw in args.ids for msg_id in tokens(raw)]
    missing = mark_read(seat, journal, wanted, int(time.time()))
    flushed = flush_reads(seat, journal, home_of(args, seat), wanted)
    emit({"flushed": flushed, "missing": missing, "read": [msg_id for msg_id in wanted if msg_id not in missing]})
    return EXIT_INCOMPLETE if missing else 0


def cmd_owed(args: argparse.Namespace) -> int:
    seat, journal = open_seat(args)
    if not seat.exists():
        return fail("this seat directory does not exist; run qd seat init")
    emit({"owed": owed(seat, journal)})
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    tier = args.tier or os.environ.get(TIER_ENV, "") or TIERS[0]
    if tier not in TIERS:
        return fail(f"the wake tier must be one of {', '.join(TIERS)}")
    result = inbox(seat, journal, home_of(args, seat), tier, int(time.time()))
    emit(
        {
            "delivered": list(result.delivered),
            "items": [entry.as_json() for entry in result.entries],
            "outbox": flush_json(result.flush),
            "pull": tier in PULL_TIERS,
        }
    )
    return 0


def cmd_ack(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    emit({"ack_id": ack(seat, journal, rich_home_of(args, seat, "qd ack"), args.mail_id, int(time.time()))})
    return 0


def cmd_card(args: argparse.Namespace) -> int:
    seat, journal = open_ready_seat(args)
    request = CardRequest(
        title=args.title,
        options=tuple(args.option),
        pick=args.pick,
        pick_why=args.pick_why,
        project=args.project,
        lane=args.lane,
        about=args.about,
        context=args.context,
        categories=tuple(args.category),
        door=args.door,
        note=body_of(args),
        client_id=args.client_id,
        number=args.number,
    )
    made = create_card(seat, journal, rich_home_of(args, seat, "qd card"), request, int(time.time()))
    emit({"card_id": made.card_id, "flushed": made.flushed})
    return 0


def cmd_contracts(args: argparse.Namespace) -> int:
    directory = pathlib.Path(args.dir) if args.dir else default_contracts_dir()
    problems = verify_contracts(directory)
    for problem in problems:
        sys.stdout.write(problem + "\n")
    sys.stdout.write(f"contracts: {len(problems)} problem(s) in {len(CONTRACT_FILES)} contract files\n")
    return 1 if problems else 0


def user_home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("HOME", "") or pathlib.Path.home())


def uplink_state_dir(args: argparse.Namespace) -> pathlib.Path:
    configured = args.state_dir or os.environ.get(UPLINK_STATE_DIR_ENV, "")
    return pathlib.Path(configured) if configured else user_home() / ".quarterdeck" / "uplink"


def uplink_link(args: argparse.Namespace) -> "Link":
    from qd_cli.uplink import FLEET_NAME
    from qd_cli.uplink_install import Link

    server_url = args.server or os.environ.get(UPLINK_SERVER_ENV, "")
    machine_uid = args.machine_uid or os.environ.get(MACHINE_UID_ENV, "")
    token_file = args.token_file or os.environ.get(UPLINK_TOKEN_FILE_ENV, "")
    if not server_url or not token_file or not ID_PATTERN.fullmatch(machine_uid):
        raise WireConfigError(f"qd uplink {args.uplink_command} needs --server, --token-file and a safe --machine-uid")
    if any(not FLEET_NAME.fullmatch(name) for name in args.fleet):
        raise WireConfigError("a fleet name must be a lowercase letter, then letters, digits, - or _")
    state_dir = uplink_state_dir(args)
    return Link(
        server=server_url,
        machine_uid=machine_uid,
        token_file=pathlib.Path(token_file),
        state_dir=state_dir,
        keys_dir=pathlib.Path(args.keys_dir) if args.keys_dir else state_dir / "keys",
        fleets=tuple(args.fleet),
    )


def cmd_uplink_run(args: argparse.Namespace) -> int:
    from qd_cli import uplink
    from qd_cli.httpwire import read_secret

    link = uplink_link(args)
    sfleet_home = pathlib.Path(os.environ.get(SFLEET_HOME_ENV, "") or user_home() / ".sfleet")
    config = uplink.UplinkConfig(
        machine_uid=link.machine_uid,
        fleets_root=sfleet_home / "fleets",
        fleets=link.fleets,
        state_dir=link.state_dir,
    )
    server = uplink.HttpUplinkServer(link.server, read_secret(link.token_file))
    keys = uplink.KeyRing(link.keys_dir)
    stop = threading.Event()

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    uplink.Uplink(config, server, keys).run(stop)
    return 0


def cmd_uplink_install(args: argparse.Namespace) -> int:
    from qd_cli import uplink_install
    from qd_cli.httpwire import check_origin

    link = uplink_link(args)
    check_origin(link.server)
    sfleet_home = os.environ.get(SFLEET_HOME_ENV, "")
    service = uplink_install.service_for(
        sys.platform,
        user_home(),
        pathlib.Path(args.output_dir) if args.output_dir else None,
        uplink_install.run_command(sys.executable, link),
        {SFLEET_HOME_ENV: uplink_install.absolute(pathlib.Path(sfleet_home))} if sfleet_home else {},
    )
    if not args.dry_run:
        try:
            uplink_install.write_private(service)
        except OSError as error:
            return fail(f"the service file cannot be written ({type(error).__name__})")
    emit(
        {
            "enable": list(service.enable),
            "manager": service.manager,
            "path": str(service.path),
            "text": service.text,
            "written": not args.dry_run,
        }
    )
    return 0


def cmd_uplink_status(args: argparse.Namespace) -> int:
    from qd_cli.uplink import read_status

    status = read_status(uplink_state_dir(args), int(time.time()))
    emit(status)
    return 0 if status["running"] is True else EXIT_INCOMPLETE


def seat_options() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--seat", help="seat id; default QD_SEAT")
    shared.add_argument("--seat-dir", help="the seat directory itself; default QD_SEAT_DIR")
    return shared


def home_options() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--home-dir", help="directory home store bridge; default QD_HOME_DIR")
    return shared


def words_options() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("body", nargs="*", help="Markdown words, or - to read them from standard input")
    shared.add_argument("--body-file", help="read the Markdown words from this file")
    shared.add_argument("--client-id", help="idempotency key of 1 to 80 letters, digits or -")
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
    flush = seat.add_parser("flush", parents=[*shared, home_options()], help="send what waits in queue/")
    flush.set_defaults(handler=cmd_flush)
    pull = seat.add_parser(
        "sync",
        parents=[*shared, home_options()],
        help="pull Captain chat into spool/, then send what waits in outbox/ and queue/",
    )
    pull.set_defaults(handler=cmd_sync)


def add_reply_command(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    answer = commands.add_parser("reply", parents=[seat_options(), home_options(), words_options()])
    answer.add_argument("--to", action="append", help="Captain message ids this reply answers; repeat or use commas")
    answer.add_argument("--attach", action="append", default=[], metavar="PATH", help="image, video, HTML or file")
    answer.add_argument("--quote", metavar="MSG_ID", help="quote this Captain message")
    answer.add_argument("--quote-text", help="the exact quoted words; the whole message when omitted")
    answer.add_argument("--mermaid", action="store_true", help="require valid mermaid blocks in the words")
    answer.add_argument("--require-target", action="store_true", help="fail unless the answered ids are certain")
    answer.set_defaults(handler=cmd_reply)


def add_card_command(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    card = commands.add_parser(
        "card", parents=[seat_options(), home_options(), words_options()], help="ask the Captain a lettered question"
    )
    card.add_argument("--title", required=True, help="the ask in one line")
    card.add_argument("--project", required=True, help="the plain project name")
    card.add_argument("--lane", default="", help="the lane inside the project; default the seat id")
    card.add_argument("--about", required=True, help="one line saying what the project is")
    card.add_argument("--context", required=True, help="where it stands, in 1 to 3 lines")
    card.add_argument("--option", action="append", default=[], metavar="TEXT", help="two to four, lettered A to D")
    card.add_argument("--pick", required=True, choices=tuple(LETTERS), help="the letter of the suggested option")
    card.add_argument("--pick-why", required=True, help="the reason behind the pick")
    card.add_argument("--category", action="append", required=True, choices=CATEGORIES, help="one or two")
    card.add_argument("--door", choices=DOORS, default=DOOR_TWO_WAY)
    card.add_argument("--number", type=int, help=f"the n of the card id <seat>-<n>, 1 to {MAX_NUMBER}")
    card.set_defaults(handler=cmd_card)


def add_uplink_commands(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    uplink = commands.add_parser("uplink", help="machine uplink to the hosted home store")
    actions = uplink.add_subparsers(dest="uplink_command", required=True)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--state-dir", help="uplink state directory; default ~/.quarterdeck/uplink")
    link = argparse.ArgumentParser(add_help=False)
    link.add_argument("--server", help=f"hosted origin; default {UPLINK_SERVER_ENV}")
    link.add_argument("--machine-uid", help=f"this machine's id; default {MACHINE_UID_ENV}")
    link.add_argument("--token-file", help=f"private file with the machine token; default {UPLINK_TOKEN_FILE_ENV}")
    link.add_argument(
        "--keys-dir",
        help="directory of the pinned 0444 command-keys.json and <key_id>.pub files; default <state-dir>/keys",
    )
    link.add_argument("--fleet", action="append", default=[], help="registered fleet; default every fleet found")
    run = actions.add_parser("run", parents=[shared, link], help="sync fleet projections and run signed commands")
    run.set_defaults(handler=cmd_uplink_run)
    status = actions.add_parser("status", parents=[shared], help="print the running uplink's last status")
    status.set_defaults(handler=cmd_uplink_status)
    install = actions.add_parser(
        "install", parents=[shared, link], help="write the per-user service file that keeps qd uplink run going"
    )
    install.add_argument("--output-dir", help="write the service file here, not in the per-user service folder")
    install.add_argument("--dry-run", action="store_true", help="print the service file and write nothing")
    install.set_defaults(handler=cmd_uplink_install)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qd", description="Quarterdeck seat tools")
    parser.add_argument("--version", action="version", version=f"qd {VERSION}")
    commands = parser.add_subparsers(dest="command", required=True)
    add_seat_commands(commands)
    shared = [seat_options()]
    add_reply_command(commands)
    read = commands.add_parser("read", parents=[*shared, home_options()])
    read.add_argument("ids", nargs="+")
    read.set_defaults(handler=cmd_read)
    commands.add_parser("owed", parents=shared).set_defaults(handler=cmd_owed)
    listing = commands.add_parser("inbox", parents=[*shared, home_options()], help="list what still waits")
    listing.add_argument("--tier", help=f"wake tier A, B or C; default {TIER_ENV}, else A")
    listing.set_defaults(handler=cmd_inbox)
    acking = commands.add_parser("ack", parents=[*shared, home_options()], help="acknowledge bot-to-bot mail")
    acking.add_argument("mail_id")
    acking.set_defaults(handler=cmd_ack)
    add_card_command(commands)
    add_uplink_commands(commands)
    contracts = commands.add_parser("contracts").add_subparsers(dest="contracts_command", required=True)
    verify = contracts.add_parser("verify")
    verify.add_argument("--dir")
    verify.set_defaults(handler=cmd_contracts)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except REFUSALS as refusal:
        return fail(str(refusal))
    except (UnicodeDecodeError, UnicodeEncodeError) as error:
        return fail(f"the words, names and files must be valid UTF-8 text ({error.reason})")
