import os
import uuid
from pathlib import Path

def sync_folder(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def recover(path, prepare, checkpoint=lambda stage: None):
    path = Path(path)
    if path.is_symlink():
        raise OSError("state-link")
    temporary = path.with_name(path.name + ".replacement-" + uuid.uuid4().hex)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(descriptor)
    prepare(temporary)
    descriptor = os.open(temporary, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        checkpoint("before-replacement-fsync")
        os.fsync(descriptor)
        checkpoint("after-replacement-fsync")
    finally:
        os.close(descriptor)
    if path.exists():
        archive = path.with_name(path.name + ".previous")
        pending = path.with_name(path.name + ".link-" + uuid.uuid4().hex)
        os.link(path, pending, follow_symlinks=False)
        os.replace(pending, archive)
    checkpoint("after-link")
    os.replace(temporary, path)
    checkpoint("after-rename")
    sync_folder(path.parent)
    checkpoint("after-folder-fsync")
