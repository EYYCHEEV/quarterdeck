import hashlib
import stat
from pathlib import Path

import wake_key
from common import Refused
from install.config import validate
from runner.operations import RUNTIME, atomic_file

SOURCE = Path(__file__).parents[1]
STAGED = "usr/local/lib/qd-wake"
FOLDERS = ("etc/quarterdeck", "etc/quarterdeck/wake", "etc/quarterdeck/secrets")
FILES = (*RUNTIME, "wake_key.py")
WAKE = ("etc", "quarterdeck", "wake")
SENDER = ("etc", "quarterdeck", "secrets", "wake-sender")


class Stop(Exception):
    def __init__(self, word):
        self.word = word
        super().__init__(word)


def checked(config):
    try:
        validate(config)
    except Refused:
        raise Stop("config") from None


def private(path, owner):
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == owner and stat.S_IMODE(info.st_mode) == 0o700


def stage(config, root, owner):
    checked(config)
    root = Path(root)
    for folder in FOLDERS:
        path = root / folder
        if path.is_symlink() or (path.exists() and not private(path, owner)):
            raise Stop("stage")
    for folder in FOLDERS:
        path = root / folder
        try:
            path.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            continue
        path.chmod(0o700)
    runtime = root / STAGED
    for name in FILES:
        destination = runtime / name
        for folder in (runtime, destination.parent):
            folder.mkdir(mode=0o755, parents=True, exist_ok=True)
            folder.chmod(0o755)
        atomic_file(destination, (SOURCE / name).read_bytes(), 0o644, 0o755)


def preflight(config, root, owner):
    checked(config)
    root = Path(root)
    for name in FILES:
        path = root / STAGED / name
        try:
            info = path.lstat()
            current = path.read_bytes()
        except OSError:
            raise Stop("stage") from None
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o644 or current != (SOURCE / name).read_bytes():
            raise Stop("stage")
    if not all(private(root / folder, owner) for folder in FOLDERS):
        raise Stop("stage")
    try:
        store = wake_key.Store(root, owner=owner)
        with store.directory(WAKE) as broker, store.directory(SENDER) as sender:
            if store.metadata(broker, "hosts") is None or any(store.metadata(sender, bot) is None for bot in config["bots"]):
                raise Stop("keys")
    except (wake_key.Failure, OSError):
        raise Stop("keys") from None
    if not store.keycheck():
        raise Stop("keys")
    for entry in config["compose_files"]:
        try:
            current = (root / entry["path"].lstrip("/")).read_bytes()
        except OSError:
            raise Stop("compose") from None
        if hashlib.sha256(current).hexdigest() != entry["sha256"]:
            raise Stop("compose")
