import contextlib
import hashlib
import os
import secrets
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
REGION = "QD_R2_REGION"
DEFAULT_REGION = "auto"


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


def presigner_from(environment: Mapping[str, str]) -> sigv4.S3Presigner | None:
    chosen = environment.get(BACKEND) or "disk"
    if chosen == "disk":
        return None
    address = urlsplit(environment.get(PUBLIC_ENDPOINT) or environment.get(ENDPOINT) or "")
    bucket = environment.get(BUCKET)
    key_id = environment.get(ACCESS_KEY_ID)
    secret = environment.get(SECRET_ACCESS_KEY)
    if (
        chosen != "s3"
        or address.scheme not in ("https", "http")
        or not address.netloc
        or address.path not in ("", "/")
        or address.query
        or address.fragment
        or not bucket
        or not key_id
        or not secret
    ):
        raise MediaConfigError("media storage configuration is invalid")
    endpoint = sigv4.Endpoint(address.scheme, address.netloc, environment.get(REGION) or DEFAULT_REGION)
    return sigv4.S3Presigner(sigv4.Credentials(key_id, secret), endpoint, bucket)


def remote_origin(environment: Mapping[str, str]) -> str | None:
    presigner = presigner_from(environment)
    return None if presigner is None else f"{presigner.endpoint.scheme}://{presigner.endpoint.authority}"


def backend_from(
    environment: Mapping[str, str],
    catalog: backends.MediaCatalog,
    root: str | os.PathLike[str],
) -> backends.MediaBackend:
    disk = backends.DiskStreamingMediaBackend(catalog, root)
    presigner = presigner_from(environment)
    return disk if presigner is None else backends.S3PresignedMediaBackend(catalog, presigner, disk)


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

    def chunks(self, sha256: str, span: media_rules.ByteRange | None) -> Iterator[bytes]:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        with os.fdopen(os.open(self.path(sha256), flags), "rb") as source:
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
