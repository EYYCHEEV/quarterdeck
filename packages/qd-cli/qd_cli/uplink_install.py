import os
import pathlib
import plistlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from qd_cli.fsutil import temporary_name
from qd_cli.seat_dir import DIR_MODE, FILE_MODE, fsync_dir, write_all
from qd_cli.wire import WireConfigError, unsafe_marks

SYSTEMD = "systemd"
LAUNCHD = "launchd"
SYSTEMD_UNIT = "qd-uplink.service"
LAUNCHD_LABEL = "ai.stronk.qd-uplink"
LAUNCHER = pathlib.Path(__file__).resolve().parents[1] / "bin" / "qd"
RESTART_SECONDS = 5
PRIVATE_UMASK = 0o077


@dataclass(frozen=True)
class Link:
    server: str
    machine_uid: str
    token_file: pathlib.Path
    state_dir: pathlib.Path
    keys_dir: pathlib.Path
    fleets: tuple[str, ...]


@dataclass(frozen=True)
class Service:
    manager: str
    path: pathlib.Path
    text: str
    enable: tuple[str, ...]


def absolute(path: pathlib.Path) -> str:
    return os.path.abspath(os.path.expanduser(path))


def run_command(python: str, link: Link) -> list[str]:
    command = [
        absolute(pathlib.Path(python)),
        "-B",
        str(LAUNCHER),
        "uplink",
        "run",
        "--state-dir",
        absolute(link.state_dir),
        "--server",
        link.server,
        "--token-file",
        absolute(link.token_file),
        "--keys-dir",
        absolute(link.keys_dir),
        "--machine-uid",
        link.machine_uid,
        *(part for fleet in link.fleets for part in ("--fleet", fleet)),
    ]
    if any(unsafe_marks(word) for word in command):
        raise WireConfigError("a service file cannot hold a path or value with control characters")
    return command


def systemd_word(word: str, expands_variables: bool) -> str:
    escaped = word.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (escaped.replace("$", "$$") if expands_variables else escaped) + '"'


def systemd_unit(command: Sequence[str], environment: Mapping[str, str]) -> str:
    lines = [
        "[Unit]",
        "Description=Quarterdeck machine uplink",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        "ExecStart=" + " ".join(systemd_word(word, True) for word in command),
        *(f"Environment={systemd_word(f'{name}={value}', False)}" for name, value in sorted(environment.items())),
        "Restart=always",
        f"RestartSec={RESTART_SECONDS}",
        f"UMask={PRIVATE_UMASK:04o}",
        "",
        "[Install]",
        "WantedBy=default.target",
    ]
    return "\n".join(lines) + "\n"


def launchd_plist(command: Sequence[str], environment: Mapping[str, str]) -> str:
    document: dict[str, object] = {
        "KeepAlive": True,
        "Label": LAUNCHD_LABEL,
        "ProcessType": "Background",
        "ProgramArguments": list(command),
        "RunAtLoad": True,
        "Umask": PRIVATE_UMASK,
    }
    if environment:
        document["EnvironmentVariables"] = dict(environment)
    return plistlib.dumps(document, sort_keys=True).decode("utf-8")


def service_for(
    platform: str,
    home: pathlib.Path,
    output_dir: pathlib.Path | None,
    command: Sequence[str],
    environment: Mapping[str, str],
) -> Service:
    if any(unsafe_marks(value) for value in environment.values()):
        raise WireConfigError("a service file cannot hold a path or value with control characters")
    if platform.startswith("linux"):
        path = pathlib.Path(absolute(output_dir or home / ".config" / "systemd" / "user")) / SYSTEMD_UNIT
        unit = SYSTEMD_UNIT if output_dir is None else str(path)
        started = ("systemctl", "--user", "enable", "--now", unit)
        return Service(SYSTEMD, path, systemd_unit(command, environment), started)
    if platform == "darwin":
        path = pathlib.Path(absolute(output_dir or home / "Library" / "LaunchAgents")) / f"{LAUNCHD_LABEL}.plist"
        loaded = ("launchctl", "bootstrap", f"gui/{os.getuid()}", str(path))
        return Service(LAUNCHD, path, launchd_plist(command, environment), loaded)
    raise WireConfigError(
        f"qd uplink install writes a systemd unit on Linux or a launchd plist on macOS, not {platform}"
    )


def write_private(service: Service) -> None:
    directory = service.path.parent
    directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    temporary = directory / f".tmp-{temporary_name()}"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, FILE_MODE)
    try:
        try:
            os.fchmod(descriptor, FILE_MODE)
            write_all(descriptor, service.text.encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.rename(temporary, service.path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    fsync_dir(directory)
