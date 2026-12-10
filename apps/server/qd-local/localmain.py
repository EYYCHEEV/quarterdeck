import argparse
import contextlib
import json
import os
import signal
import sys
import threading
from collections.abc import Sequence
from pathlib import Path

import fleetbridge
import localguard
import peercred
from fleetdesk import FleetDesk, machine_identity
from localbundle import Bundle, BundleRefusedError
from localchat import ChatDesk
from localevents import EventFeed
from localfiles import private_folder, read_plain, write_private
from localhttp import POLL_SECONDS, LocalServer
from localmedia import BlobStore
from localroutes import LocalApp
from localstore import LocalStore, StoreRefusedError
from localwire import whole
from seatsock import (
    SOCKET_NAME,
    SeatDesk,
    SeatSocket,
    SeatSocketRefusedError,
    release_stale,
)

SERVER_FILE = "server.json"
PORTS = range(65536)


def port_number(text: str) -> int:
    if not text.isascii() or not text.isdigit() or int(text) not in PORTS:
        raise argparse.ArgumentTypeError("the port must be 0 to 65535")
    return int(text)


def default_home() -> Path:
    return Path.home() / ".quarterdeck" / "local"


def default_sfleet_home() -> Path:
    named = os.environ.get("SFLEET_HOME")
    return Path(named) if named else Path.home() / ".sfleet"


class Runtime:
    def __init__(
        self,
        home: Path,
        sfleet_home: Path,
        *,
        port: int,
        host: str = localguard.BIND_HOST,
        bundle: Path | None = None,
        read_only: bool = False,
        transport: fleetbridge.Transport = fleetbridge.sock_call,
        peer: peercred.PeerUid = peercred.peer_uid,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        localguard.check_bind(host)
        private_folder(home)
        release_stale(home / SOCKET_NAME)
        self.home = home
        self.store = LocalStore(home)
        self.blobs = BlobStore(home, self.store)
        self.watcher = fleetbridge.FleetWatcher(sfleet_home)
        self.fleet = FleetDesk(
            self.store,
            self.watcher,
            self.blobs,
            machine_identity(home),
            transport=transport,
            read_only=read_only,
        )
        self.sessions = localguard.Sessions(home)
        self.app = LocalApp(
            store=self.store,
            sessions=self.sessions,
            chat=ChatDesk(self.store, self.watcher.waiters_down, self.watcher.ledger_ids),
            fleet=self.fleet,
            blobs=self.blobs,
            feed=EventFeed(self.store),
            bundle=None if bundle is None else Bundle.load(bundle),
        )
        self.seats = SeatSocket(home, SeatDesk(self.store, self.blobs), peer)
        self.server = LocalServer(host, port, self.app, poll_seconds)
        self._watching: threading.Thread | None = None

    def start(self) -> None:
        self.seats.start()
        self.fleet.tick()
        self._watching = threading.Thread(target=self.fleet.watch, args=(self.server.stopping,), daemon=True)
        self._watching.start()
        self.server.start()
        record = {
            "port": self.server.port,
            "pid": os.getpid(),
            "boot_epoch": self.store.boot_epoch,
        }
        write_private(self.home / SERVER_FILE, json.dumps(record).encode("utf-8"))

    def stop(self) -> None:
        self.server.stop()
        self.seats.close()
        if self._watching is not None:
            self._watching.join(2.0)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.home / SERVER_FILE)
        self.store.close()


def running_port(home: Path) -> int:
    try:
        record = json.loads(read_plain(home / SERVER_FILE, 4096, private=True))
    except (OSError, ValueError):
        raise SystemExit("qd-local is not running here; start qd-local serve") from None
    port = whole(record.get("port")) if isinstance(record, dict) else None
    pid = whole(record.get("pid")) if isinstance(record, dict) else None
    if port is None or pid is None or port not in PORTS or pid <= 0:
        raise SystemExit("qd-local left an unreadable server.json")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        raise SystemExit("qd-local is not running here; start qd-local serve") from None
    except PermissionError:
        raise SystemExit("server.json names a process of another user") from None
    return port


def open_url(home: Path) -> str:
    port = running_port(home)
    token = localguard.mint_bootstrap(home)
    return f"http://{localguard.BIND_HOST}:{port}/#bootstrap={token}"


def serve(arguments: argparse.Namespace) -> int:
    try:
        runtime = Runtime(
            arguments.home,
            arguments.sfleet_home,
            port=arguments.port,
            bundle=arguments.bundle,
            read_only=arguments.read_only_decisions,
        )
        runtime.start()
    except (OSError, StoreRefusedError, SeatSocketRefusedError, BundleRefusedError) as refusal:
        print(f"qd-local: {refusal}", file=sys.stderr)
        return 1
    done = threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_details: done.set())
    address = f"http://{localguard.BIND_HOST}:{runtime.server.port}/"
    print(f"qd-local: {address}", flush=True)
    done.wait()
    runtime.stop()
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="qd-local")
    commands = top.add_subparsers(dest="command", required=True)
    served = commands.add_parser("serve")
    served.add_argument("--port", type=port_number, required=True, metavar="N")
    served.add_argument("--home", type=Path, default=None)
    served.add_argument("--sfleet-home", type=Path, default=None)
    served.add_argument("--bundle", type=Path, default=None)
    served.add_argument("--read-only-decisions", action="store_true")
    opened = commands.add_parser("open")
    opened.add_argument("--home", type=Path, default=None)
    return top


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    if arguments.home is None:
        arguments.home = default_home()
    if arguments.command == "open":
        print(open_url(arguments.home))
        return 0
    if arguments.sfleet_home is None:
        arguments.sfleet_home = default_sfleet_home()
    return serve(arguments)
