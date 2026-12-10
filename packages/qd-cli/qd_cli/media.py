import contextlib
import hashlib
import mimetypes
import os
import pathlib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from qd_cli.envelope import is_int
from qd_cli.fsutil import NotRegularError, open_regular, process_alive, temporary_name
from qd_cli.home import HomeRefusedError
from qd_cli.seat_dir import FILE_MODE, TMP_PREFIX, fsync_dir, write_all
from qd_cli.wire import MAX_NAME_CHARS, unsafe_marks

CHUNK_BYTES = 64 * 1024
MAX_BYTES = 20 * 1024 * 1024
BLOB_SUFFIX = ".blob"
SNIFF_BYTES = 16
STALE_TEMPORARY_SECONDS = 60
KIND_IMAGE = "image"
KIND_VIDEO = "video"
KIND_HTML = "html"
KIND_FILE = "file"
ATTACHMENT_KINDS = (KIND_IMAGE, KIND_VIDEO, KIND_HTML, KIND_FILE)
ATTACHMENT_KEYS = frozenset({"bytes", "kind", "mime", "name", "sha256"})
SHA256_HEX = frozenset("0123456789abcdef")
BY_EXTENSION = {
    ".png": ("image/png", KIND_IMAGE),
    ".jpg": ("image/jpeg", KIND_IMAGE),
    ".jpeg": ("image/jpeg", KIND_IMAGE),
    ".gif": ("image/gif", KIND_IMAGE),
    ".webp": ("image/webp", KIND_IMAGE),
    ".webm": ("video/webm", KIND_VIDEO),
    ".mp4": ("video/mp4", KIND_VIDEO),
    ".html": ("text/html", KIND_HTML),
    ".htm": ("text/html", KIND_HTML),
}


class MediaError(Exception):
    pass


@dataclass(frozen=True)
class Attachment:
    name: str
    mime: str
    size_bytes: int
    sha256: str
    kind: str

    def as_json(self) -> dict[str, object]:
        return {
            "bytes": self.size_bytes,
            "kind": self.kind,
            "mime": self.mime,
            "name": self.name,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class Staged:
    attachment: Attachment
    temporary: pathlib.Path


def is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= SHA256_HEX


def sniff(head: bytes) -> tuple[str, str] | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", KIND_IMAGE
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", KIND_IMAGE
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", KIND_IMAGE
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", KIND_IMAGE
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm", KIND_VIDEO
    if head[4:8] == b"ftyp":
        return "video/mp4", KIND_VIDEO
    return None


def detect(name: str, head: bytes) -> tuple[str, str]:
    claimed = BY_EXTENSION.get(pathlib.PurePosixPath(name).suffix.lower())
    found = sniff(head)
    if claimed is not None and claimed[1] in (KIND_IMAGE, KIND_VIDEO):
        if found != claimed:
            raise MediaError(f"{name}: the content is not {claimed[0]}")
        return claimed
    if claimed is not None:
        if found is not None:
            raise MediaError(f"{name}: the content is {found[0]}, not HTML")
        return claimed
    if found is not None:
        return found
    guessed, _ = mimetypes.guess_type(name, strict=True)
    return guessed or "application/octet-stream", KIND_FILE


def safe_name(source: pathlib.Path) -> str:
    name = source.name
    plain = name and len(name) <= MAX_NAME_CHARS and "\\" not in name and not unsafe_marks(name)
    if not plain:
        raise MediaError("the attachment needs a plain file name without hidden or direction-changing characters")
    return name


def blob_path(queue_dir: pathlib.Path, sha256: str) -> pathlib.Path:
    return queue_dir / f"{sha256}{BLOB_SUFFIX}"


def blob_size(path: pathlib.Path) -> int:
    try:
        return path.stat().st_size
    except OSError as error:
        raise HomeRefusedError(f"the attachment bytes are missing ({type(error).__name__})") from error


def read_chunks(path: pathlib.Path) -> Iterator[bytes]:
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            yield chunk


def stage_attachment(queue_dir: pathlib.Path, source: pathlib.Path) -> Staged:
    name = safe_name(source)
    try:
        reader = open_regular(source)
    except NotRegularError as error:
        raise MediaError(f"{name}: not a regular file") from error
    except OSError as error:
        raise MediaError(f"{name}: cannot be read ({type(error).__name__})") from error
    temporary = queue_dir / f"{TMP_PREFIX}{temporary_name()}"
    try:
        if os.fstat(reader).st_size > MAX_BYTES:
            raise MediaError(f"{name}: larger than {MAX_BYTES} bytes")
        digest = hashlib.sha256()
        size = 0
        head = b""
        writer = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, FILE_MODE)
        try:
            while chunk := os.read(reader, CHUNK_BYTES):
                if not size:
                    head = chunk[:SNIFF_BYTES]
                size += len(chunk)
                if size > MAX_BYTES:
                    raise MediaError(f"{name}: larger than {MAX_BYTES} bytes")
                digest.update(chunk)
                write_all(writer, chunk)
            os.fsync(writer)
        finally:
            os.close(writer)
        if not size:
            raise MediaError(f"{name}: the file is empty")
        mime, kind = detect(name, head)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
        raise
    finally:
        os.close(reader)
    return Staged(Attachment(name=name, mime=mime, size_bytes=size, sha256=digest.hexdigest(), kind=kind), temporary)


@contextlib.contextmanager
def staged_attachments(queue_dir: pathlib.Path, sources: Sequence[pathlib.Path]) -> Iterator[list[Staged]]:
    with contextlib.ExitStack() as cleanup:
        staged: list[Staged] = []
        for source in sources:
            entry = stage_attachment(queue_dir, source)
            cleanup.callback(entry.temporary.unlink, missing_ok=True)
            staged.append(entry)
        yield staged


def commit_attachments(queue_dir: pathlib.Path, staged: Sequence[Staged]) -> None:
    for entry in staged:
        os.rename(entry.temporary, blob_path(queue_dir, entry.attachment.sha256))
    if staged:
        fsync_dir(queue_dir)


def attachment_from(value: object) -> Attachment | None:
    if not isinstance(value, dict) or set(value) != ATTACHMENT_KEYS:
        return None
    name, mime, size, sha256, kind = (value[key] for key in ("name", "mime", "bytes", "sha256", "kind"))
    if not isinstance(name, str) or not isinstance(mime, str) or not isinstance(sha256, str):
        return None
    if not is_int(size) or size <= 0 or not is_sha256(sha256) or kind not in ATTACHMENT_KINDS or not name or not mime:
        return None
    return Attachment(name=name, mime=mime, size_bytes=size, sha256=sha256, kind=str(kind))


def attachments_of(raw: Mapping[str, object]) -> list[Attachment]:
    listed = raw.get("attachments")
    if not isinstance(listed, list):
        return []
    return [found for found in map(attachment_from, listed) if found is not None]


def prune_blobs(queue_dir: pathlib.Path, keep: set[str]) -> None:
    try:
        names = [name for name in os.listdir(queue_dir) if name.endswith(BLOB_SUFFIX) and not name.startswith(".")]
    except FileNotFoundError:
        return
    stale = [name for name in names if name.removesuffix(BLOB_SUFFIX) not in keep]
    for name in stale:
        with contextlib.suppress(FileNotFoundError):
            (queue_dir / name).unlink()
    if stale:
        fsync_dir(queue_dir)


def temporary_is_stale(path: pathlib.Path, now: float) -> bool:
    try:
        age = now - path.lstat().st_mtime
    except FileNotFoundError:
        return False
    owner = path.name.removeprefix(TMP_PREFIX).split("-")[1:2]
    orphaned = bool(owner) and owner[0].isdecimal() and not process_alive(int(owner[0]))
    return orphaned or age >= STALE_TEMPORARY_SECONDS


def sweep_temporaries(directory: pathlib.Path, now: float) -> None:
    try:
        names = [name for name in os.listdir(directory) if name.startswith(TMP_PREFIX)]
    except FileNotFoundError:
        return
    stale = [directory / name for name in names if temporary_is_stale(directory / name, now)]
    for path in stale:
        with contextlib.suppress(OSError):
            path.unlink()
    if stale:
        fsync_dir(directory)
