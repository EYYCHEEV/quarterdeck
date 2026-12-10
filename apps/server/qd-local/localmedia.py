import contextlib
import hashlib
import os
import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import media_rules
import picture_clean
from localfiles import open_plain, private_folder, sync_folder
from localstore import Blob, LocalStore
from localwire import RefusedError

Reader = Callable[[int], bytes]


class MediaRefusedError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Served:
    status: int
    headers: list[tuple[str, str]]
    chunks: Iterator[bytes]


def _span_chunks(path: Path, start: int, length: int) -> Iterator[bytes]:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as handle:
        handle.seek(start)
        left = length
        while left > 0:
            chunk = handle.read(min(media_rules.CHUNK_BYTES, left))
            if not chunk:
                return
            left -= len(chunk)
            yield chunk


class BlobStore:
    def __init__(self, home: Path, store: LocalStore) -> None:
        self._store = store
        self._root = home / "blobs"
        self._staging = self._root / "tmp"
        private_folder(self._root)
        private_folder(self._staging)
        for leftover in self._staging.iterdir():
            with contextlib.suppress(OSError):
                leftover.unlink()

    def path_of(self, sha256: str) -> Path:
        return self._root / sha256

    def _cleaned(self, staged: Path) -> tuple[str, int]:
        try:
            cleaned = picture_clean.clean(staged.read_bytes())
        except picture_clean.PictureRefusedError:
            raise MediaRefusedError("picture_refused") from None
        with staged.open("wb") as handle:
            handle.write(cleaned)
            handle.flush()
            os.fsync(handle.fileno())
        return hashlib.sha256(cleaned).hexdigest(), len(cleaned)

    def ingest(
        self,
        read: Reader,
        size: int,
        realm: str,
        *,
        clean: bool,
        expect: str | None = None,
    ) -> Blob:
        if size <= 0:
            raise MediaRefusedError("bad_request")
        if size > media_rules.MAX_MEDIA_BYTES:
            raise MediaRefusedError("too_large")
        staged = self._staging / secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        running = hashlib.sha256()
        head = b""
        try:
            with os.fdopen(os.open(staged, flags, 0o600), "wb") as handle:
                left = size
                while left > 0:
                    chunk = read(min(media_rules.CHUNK_BYTES, left))
                    if not chunk:
                        raise MediaRefusedError("short_body")
                    if len(head) < media_rules.SNIFF_BYTES:
                        head += chunk[: media_rules.SNIFF_BYTES - len(head)]
                    running.update(chunk)
                    handle.write(chunk)
                    left -= len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            sha256 = running.hexdigest()
            if expect is not None and sha256 != expect:
                raise MediaRefusedError("proof_mismatch")
            mime = media_rules.sniff(head)
            if clean and media_rules.is_picture(mime):
                sha256, size = self._cleaned(staged)
            with contextlib.suppress(FileExistsError):
                os.link(staged, self._root / sha256)
            sync_folder(self._root)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(staged)
        return self._store.add_blob(sha256, mime, size, realm)

    def ingest_file(self, source: Path, realm: str, expect: str) -> Blob:
        try:
            descriptor, info = open_plain(source)
        except OSError:
            raise MediaRefusedError("absent") from None
        try:

            def read(count: int) -> bytes:
                return os.read(descriptor, count)

            return self.ingest(read, info.st_size, realm, clean=False, expect=expect)
        finally:
            os.close(descriptor)

    def serve(self, sha256: str, realm: str, ranges: list[str], *, download: bool) -> Served:
        blob = self._store.blob(sha256)
        if blob is None or not self._store.has_grant(sha256, realm):
            raise RefusedError(404, "not_found")
        size = blob.size_bytes
        try:
            if len(ranges) > 1:
                raise media_rules.RangeRefusedError("one range only")
            span = media_rules.parse_range(ranges[0] if ranges else None, size)
        except media_rules.RangeRefusedError:
            unmet = [("Content-Range", f"bytes */{size}")]
            raise RefusedError(416, "range", headers=unmet) from None
        headers = media_rules.response_headers(blob.mime, size, span, download=download, sha256=sha256)
        start, length = (0, size) if span is None else (span.start, span.length)
        if media_rules.shown_inert(blob.mime, download):
            shown = media_rules.inert_html(b"".join(_span_chunks(self.path_of(sha256), 0, size)))
            chunks = iter((shown[start : start + length],))
        else:
            chunks = _span_chunks(self.path_of(sha256), start, length)
        return Served(200 if span is None else 206, headers, chunks)
