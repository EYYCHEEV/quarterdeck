import contextlib
import functools
import hashlib
import os
import re
import secrets
import stat
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import media_rules
import picture_clean
from media_store import backends, sigv4

DIRECTORY_MODE = 0o700
FILE_MODE = 0o600
BACKEND = "QD_MEDIA_BACKEND"
ENDPOINT = "QD_R2_ENDPOINT"
PUBLIC_ENDPOINT = "QD_R2_PUBLIC_ENDPOINT"
BUCKET = "QD_R2_BUCKET"
ACCESS_KEY_ID = "QD_R2_ACCESS_KEY_ID"
SECRET_ACCESS_KEY = "QD_R2_SECRET_ACCESS_KEY"
ACCESS_KEY_ID_FILE = "QD_R2_ACCESS_KEY_ID_FILE"
SECRET_ACCESS_KEY_FILE = "QD_R2_SECRET_ACCESS_KEY_FILE"
REGION = "QD_R2_REGION"
VERIFY_HEAD = "QD_R2_VERIFY_HEAD"
DEFAULT_REGION = "auto"
REGION_NAME = re.compile(r"[a-z0-9-]+")
HOST_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
PLAIN_TEXT = re.compile(r"[\x21-\x7e]+")
SECRET_FILE_MODES = (0o600, 0o400)
SECRET_FILE_BYTES = 4096
PROBE_TIMEOUT_S = 10.0
PROBE_HEADERS = {"x-amz-checksum-mode": "ENABLED"}
INVALID = "media storage configuration is invalid"


class MediaConfigError(RuntimeError):
    pass


class MediaRefusedError(ValueError):
    pass


class MediaTooLargeError(MediaRefusedError):
    pass


class ByteReader(Protocol):
    def read(self, size: int = ..., /) -> bytes: ...


@dataclass(frozen=True)
class Received:
    sha256: str
    mime: str
    size: int
    path: Path


@dataclass(frozen=True)
class Target:
    realm: str
    clean: bool
    request_key: str | None
    wanted: object


@dataclass(frozen=True)
class RemoteStore:
    presigner: sigv4.S3Presigner
    private: sigv4.Endpoint
    verified: bool


def _endpoint(raw: str, region: str) -> sigv4.Endpoint:
    try:
        address = urlsplit(raw)
        host, port = address.hostname, address.port
    except ValueError:
        raise MediaConfigError(INVALID) from None
    if (
        PLAIN_TEXT.fullmatch(raw) is None
        or address.scheme not in ("https", "http")
        or address.username is not None
        or address.password is not None
        or host is None
        or HOST_NAME.fullmatch(host) is None
        or port == 0
        or address.path not in ("", "/")
        or address.query
        or address.fragment
    ):
        raise MediaConfigError(INVALID)
    return sigv4.Endpoint(address.scheme, host if port is None else f"{host}:{port}", region)


def _secret_file(path: str) -> str:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            metadata = os.fstat(descriptor)
            raw = os.read(descriptor, SECRET_FILE_BYTES + 1)
        finally:
            os.close(descriptor)
        value = raw.decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise MediaConfigError(INVALID) from None
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) not in SECRET_FILE_MODES
        or len(raw) > SECRET_FILE_BYTES
        or PLAIN_TEXT.fullmatch(value) is None
    ):
        raise MediaConfigError(INVALID)
    return value


def _secret(environment: Mapping[str, str], name: str, file_name: str) -> str:
    inline = environment.get(name)
    path = environment.get(file_name)
    if bool(inline) == bool(path):
        raise MediaConfigError(INVALID)
    return inline or _secret_file(path or "")


def remote_store(environment: Mapping[str, str]) -> RemoteStore | None:
    chosen = environment.get(BACKEND) or "disk"
    if chosen == "disk":
        return None
    private = environment.get(ENDPOINT)
    public = environment.get(PUBLIC_ENDPOINT)
    bucket = environment.get(BUCKET)
    region = environment.get(REGION) or DEFAULT_REGION
    verified = environment.get(VERIFY_HEAD) or "0"
    if (
        chosen != "s3"
        or not (private or public)
        or not bucket
        or REGION_NAME.fullmatch(region) is None
        or verified not in ("0", "1")
    ):
        raise MediaConfigError(INVALID)
    reached = {raw: _endpoint(raw, region) for raw in (private, public) if raw}
    credentials = sigv4.Credentials(
        _secret(environment, ACCESS_KEY_ID, ACCESS_KEY_ID_FILE),
        _secret(environment, SECRET_ACCESS_KEY, SECRET_ACCESS_KEY_FILE),
    )
    presigner = sigv4.S3Presigner(credentials, reached[public or private or ""], bucket)
    return RemoteStore(presigner, reached[private or public or ""], verified == "1")


def presigner_from(environment: Mapping[str, str]) -> sigv4.S3Presigner | None:
    remote = remote_store(environment)
    return None if remote is None else remote.presigner


def remote_origin(environment: Mapping[str, str]) -> str | None:
    presigner = presigner_from(environment)
    return None if presigner is None else f"{presigner.endpoint.scheme}://{presigner.endpoint.authority}"


def backend_from(
    environment: Mapping[str, str],
    catalog: backends.MediaCatalog,
    root: str | os.PathLike[str],
) -> backends.MediaBackend:
    disk = backends.DiskStreamingMediaBackend(catalog, root)
    remote = remote_store(environment)
    if remote is None:
        return disk
    probe = None
    if remote.verified:
        client = sigv4.S3Client(remote.presigner.credentials, remote.private, PROBE_TIMEOUT_S)
        probe = functools.partial(client.request, "HEAD", remote.presigner.bucket, headers=PROBE_HEADERS)
    return backends.S3PresignedMediaBackend(catalog, remote.presigner, disk, probe=probe)


class MediaFiles:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        self.scratch = self.root / "tmp"
        for folder in (self.root, self.scratch):
            folder.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
        for leftover in self.scratch.iterdir():
            with contextlib.suppress(OSError):
                leftover.unlink()

    def _scratch_file(self) -> tuple[int, Path]:
        path = self.scratch / secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        return os.open(path, flags, FILE_MODE), path

    @staticmethod
    def _write(descriptor: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            view = view[written:]

    def _stored(self, data: bytes) -> Received:
        descriptor, path = self._scratch_file()
        try:
            self._write(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        digest = hashlib.sha256(data).hexdigest()
        return Received(digest, media_rules.sniff(data), len(data), path)

    def receive(self, reader: ByteReader, length: int, *, clean: bool) -> Received:
        if length < 0 or length > media_rules.MAX_MEDIA_BYTES:
            raise MediaTooLargeError("media is too large")
        descriptor, path = self._scratch_file()
        digest = hashlib.sha256()
        head = b""
        remaining = length
        try:
            while remaining:
                chunk = reader.read(min(media_rules.CHUNK_BYTES, remaining))
                if not chunk:
                    raise MediaRefusedError("media ended early")
                if len(head) < media_rules.SNIFF_BYTES:
                    head += chunk[: media_rules.SNIFF_BYTES - len(head)]
                digest.update(chunk)
                self._write(descriptor, chunk)
                remaining -= len(chunk)
            os.fsync(descriptor)
        except BaseException:
            os.close(descriptor)
            self.discard(path)
            raise
        os.close(descriptor)
        mime = media_rules.sniff(head)
        received = Received(digest.hexdigest(), mime, length, path)
        if not clean or not media_rules.is_picture(mime):
            return received
        try:
            cleaned = picture_clean.clean(path.read_bytes())
        except picture_clean.PictureRefusedError:
            self.discard(path)
            raise MediaRefusedError("picture is malformed") from None
        self.discard(path)
        return self._stored(cleaned)

    def discard(self, path: Path) -> None:
        with contextlib.suppress(OSError):
            path.unlink()

    def commit(self, received: Received) -> Path:
        target = self.path(received.sha256)
        if target.exists():
            self.discard(received.path)
            return target
        os.replace(received.path, target)
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return target

    def path(self, sha256: str) -> Path:
        if media_rules.SHA256.fullmatch(sha256) is None:
            raise MediaRefusedError("media name is invalid")
        return self.root / sha256

    def chunks(self, sha256: str, span: media_rules.ByteRange | None, *, inert: bool = False) -> Iterator[bytes]:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        with os.fdopen(os.open(self.path(sha256), flags), "rb") as source:
            if inert:
                shown = media_rules.inert_html(source.read())
                yield shown if span is None else shown[span.start : span.end + 1]
                return
            remaining = os.fstat(source.fileno()).st_size
            if span is not None:
                source.seek(span.start)
                remaining = span.length
            while remaining > 0:
                chunk = source.read(min(media_rules.CHUNK_BYTES, remaining))
                if not chunk:
                    return
                remaining -= len(chunk)
                yield chunk
