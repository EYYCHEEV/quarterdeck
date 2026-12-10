from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import http.client
import os
import pathlib
import random
import re
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

from . import exif_clean, sigv4

CHUNK_BYTES: Final = 64 * 1024
MAX_OBJECT_BYTES: Final = 20 * 1024 * 1024
INLINE_MAX_BYTES: Final = 2 * 1024 * 1024
REVOCATION_RECHECK_BYTES: Final = 1024 * 1024
SNIFF_BYTES: Final = 4096
RETRY_AFTER_S: Final = 5
CATALOG_OPEN_RETRY_S: Final = 10.0
STALE_SPOOL_S: Final = 300.0
CAPTAIN_REALM: Final = "captain"
FLEET_REALM_PREFIX: Final = "fleet:"
UNAVAILABLE_MESSAGE: Final = "Media storage unavailable"
CAPTAIN_MEDIA_PATH: Final = "/captain/media/"
HTML_CSP: Final = (
    "sandbox; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; script-src 'none'; "
    "connect-src 'none'; form-action 'none'; frame-ancestors 'self'"
)
SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")
RANGE: Final = re.compile(r"bytes=([0-9]*)-([0-9]*)", re.IGNORECASE)
GRANT: Final = (
    "INSERT INTO blob_grants VALUES (?, ?, ?, ?) ON CONFLICT(realm, sha256) DO UPDATE SET mime = excluded.mime"
)
CLEANED_TYPES: Final = frozenset({"image/png", "image/jpeg"})
PICTURE_TYPES: Final = CLEANED_TYPES | {"image/webp"}
PRESIGN_INLINE_TYPES: Final = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "video/webm", "video/mp4"}
)
PRESIGN_TYPES: Final = PRESIGN_INLINE_TYPES | {
    exif_clean.MATROSKA,
    exif_clean.OCTET_STREAM,
    "application/pdf",
    "application/gzip",
    "application/zip",
    "application/zstd",
    "application/x-tar",
}
INLINE_TYPES: Final = PRESIGN_INLINE_TYPES | {exif_clean.HTML, exif_clean.PLAIN}
FILE_EXTENSIONS: Final = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "video/webm": ".webm",
    "video/mp4": ".mp4",
    exif_clean.MATROSKA: ".mkv",
    exif_clean.HTML: ".html",
    exif_clean.PLAIN: ".txt",
    exif_clean.XML: ".xml",
    "application/pdf": ".pdf",
    "application/gzip": ".gz",
    "application/zip": ".zip",
    "application/zstd": ".zst",
    "application/x-tar": ".tar",
}
SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS blobs(
  sha256 TEXT PRIMARY KEY CHECK(length(sha256) = 64),
  size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
  path TEXT NOT NULL,
  created_at INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS blob_grants(
  realm TEXT NOT NULL,
  sha256 TEXT NOT NULL CHECK(length(sha256) = 64),
  mime TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY(realm, sha256)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS remote_objects(
  realm TEXT NOT NULL,
  sha256 TEXT NOT NULL CHECK(length(sha256) = 64),
  mime TEXT NOT NULL,
  size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
  object_key TEXT NOT NULL,
  stored INTEGER NOT NULL CHECK(stored IN (0, 1)),
  request_key TEXT,
  created_at INTEGER NOT NULL,
  PRIMARY KEY(realm, sha256)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS fleet_media_policy(
  ledger_id TEXT PRIMARY KEY,
  auto_upload_bytes INTEGER NOT NULL CHECK(auto_upload_bytes IN (0, 1)),
  updated_at INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS proof_manifest(
  ledger_id TEXT NOT NULL,
  sha256 TEXT NOT NULL CHECK(length(sha256) = 64),
  size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
  label TEXT NOT NULL,
  PRIMARY KEY(ledger_id, sha256)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS proof_fetches(
  request_key TEXT PRIMARY KEY,
  ledger_id TEXT NOT NULL,
  sha256 TEXT NOT NULL CHECK(length(sha256) = 64),
  state TEXT NOT NULL CHECK(state IN ('requested', 'stored')),
  created_at INTEGER NOT NULL
) STRICT;
"""


class MediaError(Exception):
    status: int = 500
    code: str = "media_error"

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code


class MediaDeniedError(MediaError):
    status = 403
    code = "media_forbidden"

    def __init__(self) -> None:
        super().__init__("Media is not available to this realm")


class MediaRejectedError(MediaError):
    status = 400
    code = "media_rejected"


class MediaUnavailableError(MediaError):
    status = 503
    code = "media_unavailable"
    retry_after_s: int = RETRY_AFTER_S

    def __init__(self) -> None:
        super().__init__(UNAVAILABLE_MESSAGE)


class UploadNotOptedInError(MediaError):
    status = 409
    code = "fetch_on_demand"

    def __init__(self) -> None:
        super().__init__("Fleet proof bytes are opt-in: fetch on demand")


@dataclass(frozen=True, slots=True)
class BlobInfo:
    sha256: str
    mime: str
    size_bytes: int
    location: Literal["disk", "s3"]


@dataclass(frozen=True, slots=True)
class FleetUpload:
    ledger_id: str
    request_key: str | None = None


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    sha256: str
    size_bytes: int
    label: str


@dataclass(frozen=True, slots=True)
class ProofStatus:
    state: Literal["available", "syncing", "fetch_on_demand", "unknown"]
    size_bytes: int


@dataclass(frozen=True, slots=True)
class UploadPlan:
    mode: Literal["direct", "presigned"]
    url: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    expires_in_s: int = 0


@dataclass(frozen=True, slots=True)
class MediaTicket:
    url: str
    sha256: str
    size_bytes: int
    mime: str
    expires_in_s: int


@dataclass(frozen=True, slots=True)
class MediaResponse:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: Iterator[bytes]


@dataclass(frozen=True, slots=True)
class RemoteObject:
    info: BlobInfo
    object_key: str


@dataclass(frozen=True, slots=True)
class UploadIntent:
    realm: str
    sha256: str
    size_bytes: int
    declared_mime: str
    fleet: FleetUpload | None = None
    clean: bool = False


class Readable(Protocol):
    def read(self, size: int, /) -> bytes: ...


class MediaBackend(Protocol):
    name: str

    def begin_upload(self, intent: UploadIntent) -> UploadPlan: ...

    def ingest(
        self,
        realm: str,
        stream: Readable,
        *,
        declared_mime: str | None,
        name: str | None = None,
        expected_sha256: str | None = None,
        fleet: FleetUpload | None = None,
    ) -> BlobInfo: ...

    def complete_upload(self, realm: str, sha256: str) -> BlobInfo: ...

    def head(self, realm: str, sha256: str) -> BlobInfo | None: ...

    def serve(
        self,
        realm: str,
        sha256: str,
        *,
        range_header: str | None = None,
        download: bool = False,
    ) -> MediaResponse: ...

    def ticket(self, realm: str, sha256: str) -> MediaTicket: ...


def fleet_realm(ledger_id: str) -> str:
    return f"{FLEET_REALM_PREFIX}{ledger_id}"


def fleet_ledger(realm: str) -> str | None:
    return realm.removeprefix(FLEET_REALM_PREFIX) if realm.startswith(FLEET_REALM_PREFIX) else None


def require_sha256(sha256: str) -> str:
    if SHA256_HEX.fullmatch(sha256) is None:
        raise MediaRejectedError("sha256 must be 64 lowercase hex characters", code="sha256_invalid")
    return sha256


def require_size(size_bytes: int, limit: int) -> None:
    if not 0 < size_bytes <= limit:
        raise MediaRejectedError("upload is outside the media size limit", status=413, code="media_too_large")


def _magnitude(digits: str) -> tuple[int, str]:
    significant = digits.lstrip("0")
    return len(significant), significant


def _clamped(digits: str, ceiling: int) -> int:
    width, significant = _magnitude(digits)
    return ceiling if width > len(str(ceiling)) else min(int(significant or "0"), ceiling)


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    match = None if header is None else RANGE.fullmatch(header.strip())
    if match is None:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:
        suffix = _clamped(last, size)
        if suffix == 0:
            raise ValueError("range is not satisfiable")
        return size - suffix, size - 1
    if last and _magnitude(last) < _magnitude(first):
        return None
    start = _clamped(first, size)
    if start >= size:
        raise ValueError("range is not satisfiable")
    return start, _clamped(last, size - 1) if last else size - 1


def disposition(mime: str, sha256: str, *, inline: bool) -> str:
    if inline:
        return "inline"
    return f'attachment; filename="{sha256[:16]}{FILE_EXTENSIONS.get(mime, ".bin")}"'


def entity_headers(info: BlobInfo, *, download: bool) -> list[tuple[str, str]]:
    inline = info.mime in INLINE_TYPES and not download
    content_type = info.mime if inline else exif_clean.OCTET_STREAM
    if content_type.startswith("text/"):
        content_type += "; charset=utf-8"
    return [
        ("Content-Type", content_type),
        ("Content-Disposition", disposition(info.mime, info.sha256, inline=inline)),
        ("Accept-Ranges", "bytes"),
        ("ETag", f'"{info.sha256}"'),
        ("X-Content-Type-Options", "nosniff"),
        ("Content-Security-Policy", HTML_CSP),
        ("Cache-Control", "private, no-store"),
        ("Referrer-Policy", "no-referrer"),
        ("Cross-Origin-Resource-Policy", "same-origin"),
    ]


class MediaCatalog:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        deadline = time.monotonic() + CATALOG_OPEN_RETRY_S
        while True:
            try:
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA synchronous=FULL")
                self._db.execute("PRAGMA busy_timeout=5000")
                self._db.executescript(SCHEMA)
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    self._db.close()
                    raise
                time.sleep(random.uniform(0.001, 0.02))
            else:
                return

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _one(self, sql: str, *args: object) -> tuple[Any, ...] | None:
        with self._lock:
            row: tuple[Any, ...] | None = self._db.execute(sql, args).fetchone()
            return row

    def granted(self, realm: str, sha256: str) -> bool:
        return self._one("SELECT 1 FROM blob_grants WHERE realm = ? AND sha256 = ?", realm, sha256) is not None

    def revoke(self, realm: str, sha256: str) -> bool:
        with self._write() as db:
            db.execute("DELETE FROM remote_objects WHERE realm = ? AND sha256 = ?", (realm, sha256))
            removed = db.execute("DELETE FROM blob_grants WHERE realm = ? AND sha256 = ?", (realm, sha256))
            return removed.rowcount > 0

    def share(self, source_realm: str, target_realm: str, sha256: str) -> None:
        now = int(time.time())
        with self._write() as db:
            if not self.granted(source_realm, sha256):
                raise MediaDeniedError
            if self.granted(target_realm, sha256):
                return
            db.execute(
                "INSERT OR REPLACE INTO remote_objects "
                "SELECT ?, sha256, mime, size_bytes, object_key, 1, NULL, ? FROM remote_objects "
                "WHERE realm = ? AND sha256 = ? AND stored = 1",
                (target_realm, now, source_realm, sha256),
            )
            db.execute(
                "INSERT OR IGNORE INTO blob_grants SELECT ?, sha256, mime, ? FROM blob_grants "
                "WHERE realm = ? AND sha256 = ?",
                (target_realm, now, source_realm, sha256),
            )

    def disk_blob(self, realm: str, sha256: str) -> tuple[BlobInfo, str] | None:
        row = self._one(
            "SELECT g.mime, b.size_bytes, b.path FROM blobs b "
            "JOIN blob_grants g ON g.sha256 = b.sha256 "
            "WHERE g.realm = ? AND b.sha256 = ? AND NOT EXISTS ("
            "SELECT 1 FROM remote_objects r WHERE r.realm = g.realm AND r.sha256 = g.sha256 AND r.stored = 1)",
            realm,
            sha256,
        )
        if row is None:
            return None
        return BlobInfo(sha256, str(row[0]), int(row[1]), "disk"), str(row[2])

    def record_disk_blob(self, realm: str, info: BlobInfo, path: str, fleet: FleetUpload | None) -> None:
        now = int(time.time())
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?, ?, ?)", (info.sha256, info.size_bytes, path, now))
            db.execute("DELETE FROM remote_objects WHERE realm = ? AND sha256 = ?", (realm, info.sha256))
            db.execute(GRANT, (realm, info.sha256, info.mime, now))
            self._settle(db, realm, None if fleet is None else fleet.request_key, info.sha256)

    def remote_object(self, realm: str, sha256: str) -> RemoteObject | None:
        row = self._one(
            "SELECT r.mime, r.size_bytes, r.object_key FROM remote_objects r "
            "JOIN blob_grants g ON g.realm = r.realm AND g.sha256 = r.sha256 "
            "WHERE r.realm = ? AND r.sha256 = ? AND r.stored = 1",
            realm,
            sha256,
        )
        if row is None:
            return None
        return RemoteObject(BlobInfo(sha256, str(row[0]), int(row[1]), "s3"), str(row[2]))

    def planned_remote(self, realm: str, sha256: str) -> RemoteObject | None:
        row = self._one(
            "SELECT mime, size_bytes, object_key FROM remote_objects WHERE realm = ? AND sha256 = ?",
            realm,
            sha256,
        )
        if row is None:
            return None
        return RemoteObject(BlobInfo(sha256, str(row[0]), int(row[1]), "s3"), str(row[2]))

    def begin_remote(self, realm: str, info: BlobInfo, object_key: str, fleet: FleetUpload | None) -> None:
        request_key = None if fleet is None else fleet.request_key
        with self._write() as db:
            db.execute(
                "INSERT INTO remote_objects VALUES (?, ?, ?, ?, ?, 0, ?, ?) "
                "ON CONFLICT(realm, sha256) DO UPDATE SET "
                "mime = CASE stored WHEN 0 THEN excluded.mime ELSE mime END, "
                "size_bytes = CASE stored WHEN 0 THEN excluded.size_bytes ELSE size_bytes END, "
                "request_key = excluded.request_key",
                (realm, info.sha256, info.mime, info.size_bytes, object_key, request_key, int(time.time())),
            )

    def complete_remote(self, realm: str, sha256: str) -> BlobInfo:
        with self._write() as db:
            row = db.execute(
                "SELECT mime, size_bytes, request_key FROM remote_objects WHERE realm = ? AND sha256 = ?",
                (realm, sha256),
            ).fetchone()
            if row is None:
                raise MediaDeniedError
            db.execute("UPDATE remote_objects SET stored = 1 WHERE realm = ? AND sha256 = ?", (realm, sha256))
            db.execute(GRANT, (realm, sha256, str(row[0]), int(time.time())))
            self._settle(db, realm, row[2], sha256)
            return BlobInfo(sha256, str(row[0]), int(row[1]), "s3")

    def _settle(self, db: sqlite3.Connection, realm: str, request_key: str | None, sha256: str) -> None:
        ledger_id = fleet_ledger(realm)
        if ledger_id is not None and request_key is not None:
            db.execute(
                "UPDATE proof_fetches SET state = 'stored' WHERE request_key = ? AND ledger_id = ? AND sha256 = ?",
                (request_key, ledger_id, sha256),
            )

    def set_auto_upload(self, ledger_id: str, enabled: bool) -> None:
        with self._write() as db:
            db.execute(
                "INSERT INTO fleet_media_policy VALUES (?, ?, ?) ON CONFLICT(ledger_id) DO UPDATE SET "
                "auto_upload_bytes = excluded.auto_upload_bytes, updated_at = excluded.updated_at",
                (ledger_id, int(enabled), int(time.time())),
            )

    def auto_upload(self, ledger_id: str) -> bool:
        row = self._one("SELECT auto_upload_bytes FROM fleet_media_policy WHERE ledger_id = ?", ledger_id)
        return row is not None and bool(row[0])

    def sync_manifest(self, ledger_id: str, entries: Iterable[ManifestEntry]) -> None:
        rows = [(ledger_id, require_sha256(entry.sha256), entry.size_bytes, entry.label) for entry in entries]
        with self._write() as db:
            db.execute("DELETE FROM proof_manifest WHERE ledger_id = ?", (ledger_id,))
            db.executemany("INSERT OR REPLACE INTO proof_manifest VALUES (?, ?, ?, ?)", rows)

    def manifest(self, ledger_id: str) -> list[ManifestEntry]:
        with self._lock:
            rows = self._db.execute(
                "SELECT sha256, size_bytes, label FROM proof_manifest WHERE ledger_id = ? ORDER BY sha256",
                (ledger_id,),
            ).fetchall()
        return [ManifestEntry(str(row[0]), int(row[1]), str(row[2])) for row in rows]

    def _manifest_size(self, ledger_id: str, sha256: str) -> int | None:
        row = self._one(
            "SELECT size_bytes FROM proof_manifest WHERE ledger_id = ? AND sha256 = ?",
            ledger_id,
            sha256,
        )
        return None if row is None else int(row[0])

    def request_fetch(self, ledger_id: str, sha256: str, request_key: str) -> None:
        with self._write() as db:
            if self._manifest_size(ledger_id, sha256) is None:
                raise MediaRejectedError(
                    "proof is not in the live fleet manifest", status=422, code="proof_not_in_manifest"
                )
            db.execute(
                "INSERT OR IGNORE INTO proof_fetches VALUES (?, ?, ?, 'requested', ?)",
                (request_key, ledger_id, sha256, int(time.time())),
            )
            row = db.execute(
                "SELECT ledger_id, sha256 FROM proof_fetches WHERE request_key = ?", (request_key,)
            ).fetchone()
            if (str(row[0]), str(row[1])) != (ledger_id, sha256):
                raise MediaRejectedError("request key is bound to another proof", status=409, code="request_key_reused")

    def fetch_state(self, request_key: str) -> str | None:
        row = self._one("SELECT state FROM proof_fetches WHERE request_key = ?", request_key)
        return None if row is None else str(row[0])

    def authorize_upload(self, realm: str, fleet: FleetUpload | None, sha256: str | None) -> None:
        ledger_id = fleet_ledger(realm)
        if fleet is None:
            if ledger_id is None:
                return
            raise MediaRejectedError("fleet uploads must name their ledger", code="ledger_required")
        if fleet.ledger_id != ledger_id:
            raise MediaRejectedError(
                "upload names a ledger this realm does not own", status=403, code="ledger_mismatch"
            )
        if sha256 is None or self._manifest_size(fleet.ledger_id, sha256) is None:
            raise MediaRejectedError(
                "fleet proof uploads must name a proof in the live manifest", status=422, code="proof_not_in_manifest"
            )
        if self.auto_upload(fleet.ledger_id):
            return
        requested = fleet.request_key is not None and self._one(
            "SELECT 1 FROM proof_fetches WHERE request_key = ? AND ledger_id = ? AND sha256 = ?",
            fleet.request_key,
            fleet.ledger_id,
            sha256,
        )
        if not requested:
            raise UploadNotOptedInError

    def proof_status(self, ledger_id: str, sha256: str) -> ProofStatus:
        size = self._manifest_size(ledger_id, sha256)
        if size is None:
            return ProofStatus("unknown", 0)
        if self.granted(fleet_realm(ledger_id), sha256):
            return ProofStatus("available", size)
        return ProofStatus("syncing" if self.auto_upload(ledger_id) else "fetch_on_demand", size)


class DiskStreamingMediaBackend:
    name = "disk"

    def __init__(
        self,
        catalog: MediaCatalog,
        root: str | os.PathLike[str],
        *,
        max_bytes: int = MAX_OBJECT_BYTES,
        stale_spool_s: float = STALE_SPOOL_S,
    ) -> None:
        self._catalog = catalog
        self._blobs = pathlib.Path(root) / "blobs"
        self._spool_dir = pathlib.Path(root) / "tmp"
        self._max_bytes = max_bytes
        self._stale_spool_s = stale_spool_s
        self._sweep_due = 0.0
        self._clean_slots = threading.BoundedSemaphore(2)
        self._blobs.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._sweep_spool()

    def _sweep_spool(self) -> None:
        now = time.time()
        if now < self._sweep_due:
            return
        self._sweep_due = now + self._stale_spool_s
        with contextlib.suppress(OSError), os.scandir(self._spool_dir) as leftovers:
            for leftover in leftovers:
                with contextlib.suppress(OSError):
                    if leftover.stat(follow_symlinks=False).st_mtime < now - self._stale_spool_s:
                        os.unlink(leftover.path)

    def begin_upload(self, intent: UploadIntent) -> UploadPlan:
        require_size(intent.size_bytes, self._max_bytes)
        self._catalog.authorize_upload(intent.realm, intent.fleet, require_sha256(intent.sha256))
        return UploadPlan("direct")

    def ingest(
        self,
        realm: str,
        stream: Readable,
        *,
        declared_mime: str | None,
        name: str | None = None,
        expected_sha256: str | None = None,
        fleet: FleetUpload | None = None,
        max_bytes: int | None = None,
    ) -> BlobInfo:
        self._catalog.authorize_upload(realm, fleet, expected_sha256)
        self._sweep_spool()
        limit = self._max_bytes if max_bytes is None else min(max_bytes, self._max_bytes)
        try:
            descriptor, spool_name = tempfile.mkstemp(dir=self._spool_dir)
        except OSError as error:
            raise MediaUnavailableError from error
        spooled = pathlib.Path(spool_name)
        try:
            raw_sha256, size, head = self._spool(descriptor, stream, limit)
            try:
                mime = exif_clean.resolve_mime(declared_mime, head, name)
            except exif_clean.SpoofedMediaError as error:
                raise MediaRejectedError(str(error), status=415, code="media_spoofed") from error
            sha256, size = self._clean(spooled, mime, raw_sha256, size)
            if expected_sha256 is not None and sha256 != expected_sha256:
                if raw_sha256 == expected_sha256:
                    raise MediaRejectedError(
                        "image metadata must be stripped before a hash-pinned upload",
                        status=422,
                        code="metadata_not_stripped",
                    )
                raise MediaRejectedError("upload does not match its sha256", status=422, code="sha256_mismatch")
            target = self._blobs / sha256[:2] / sha256
            self._publish(spooled, target)
            info = BlobInfo(sha256, mime, size, "disk")
            self._catalog.record_disk_blob(realm, info, str(target), fleet)
            return info
        except OSError as error:
            raise MediaUnavailableError from error
        finally:
            spooled.unlink(missing_ok=True)

    def _spool(self, descriptor: int, stream: Readable, limit: int) -> tuple[str, int, bytes]:
        hasher = hashlib.sha256()
        size = 0
        head = b""
        with os.fdopen(descriptor, "wb") as handle:
            while chunk := stream.read(CHUNK_BYTES):
                size += len(chunk)
                if size > limit:
                    raise MediaRejectedError(
                        "upload is outside the media size limit", status=413, code="media_too_large"
                    )
                if len(head) < SNIFF_BYTES:
                    head += chunk[: SNIFF_BYTES - len(head)]
                hasher.update(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        if size == 0:
            raise MediaRejectedError("upload is empty", code="media_empty")
        return hasher.hexdigest(), size, head

    def _clean(self, spooled: pathlib.Path, mime: str, sha256: str, size: int) -> tuple[str, int]:
        if mime not in CLEANED_TYPES:
            return sha256, size
        with self._clean_slots:
            original = spooled.read_bytes()
            try:
                cleaned = exif_clean.clean_image(original, mime)
            except exif_clean.MediaFormatError as error:
                raise MediaRejectedError(str(error), status=422, code="media_malformed") from error
            if cleaned == original:
                return sha256, size
            with spooled.open("wb") as handle:
                handle.write(cleaned)
                handle.flush()
                os.fsync(handle.fileno())
            return hashlib.sha256(cleaned).hexdigest(), len(cleaned)

    def _publish(self, spooled: pathlib.Path, target: pathlib.Path) -> None:
        if target.exists():
            return
        target.parent.mkdir(mode=0o700, exist_ok=True)
        os.replace(spooled, target)
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def complete_upload(self, realm: str, sha256: str) -> BlobInfo:
        info = self.head(realm, sha256)
        if info is None:
            raise MediaDeniedError
        return info

    def head(self, realm: str, sha256: str) -> BlobInfo | None:
        found = self._catalog.disk_blob(realm, sha256)
        return None if found is None else found[0]

    def serve(
        self,
        realm: str,
        sha256: str,
        *,
        range_header: str | None = None,
        download: bool = False,
    ) -> MediaResponse:
        found = self._catalog.disk_blob(realm, sha256)
        if found is None:
            raise MediaDeniedError
        info, path = found
        try:
            size = os.stat(path).st_size
        except OSError as error:
            raise MediaUnavailableError from error
        headers = entity_headers(info, download=download)
        try:
            span = parse_range(range_header, size)
        except ValueError:
            headers += [("Content-Range", f"bytes */{size}"), ("Content-Length", "0")]
            return MediaResponse(416, tuple(headers), iter(()))
        start, end = span or (0, size - 1)
        if span is not None:
            headers.append(("Content-Range", f"bytes {start}-{end}/{size}"))
        headers.append(("Content-Length", str(end - start + 1)))
        if info.mime == exif_clean.HTML and not download:
            body = self._inert(path, start, end - start + 1)
        else:
            body = self._stream(path, start, end - start + 1, lambda: self._catalog.granted(realm, sha256))
        return MediaResponse(200 if span is None else 206, tuple(headers), body)

    def _inert(self, path: str, start: int, length: int) -> Iterator[bytes]:
        yield exif_clean.inert_html(pathlib.Path(path).read_bytes())[start : start + length]

    def _stream(self, path: str, start: int, length: int, still_granted: Callable[[], bool]) -> Iterator[bytes]:
        with pathlib.Path(path).open("rb") as handle:
            handle.seek(start)
            remaining = length
            unchecked = 0
            while remaining > 0:
                if unchecked >= REVOCATION_RECHECK_BYTES:
                    if not still_granted():
                        return
                    unchecked = 0
                chunk = handle.read(min(CHUNK_BYTES, remaining))
                if not chunk:
                    return
                remaining -= len(chunk)
                unchecked += len(chunk)
                yield chunk

    def ticket(self, realm: str, sha256: str) -> MediaTicket:
        info = self.complete_upload(realm, sha256)
        return MediaTicket(f"{CAPTAIN_MEDIA_PATH}{sha256}?download=1", sha256, info.size_bytes, info.mime, 0)


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def object_key(realm: str, sha256: str) -> str:
    return f"r/{hashlib.sha256(realm.encode()).hexdigest()[:32]}/{sha256}"


class S3PresignedMediaBackend:
    name = "s3-presigned"

    def __init__(
        self,
        catalog: MediaCatalog,
        presigner: sigv4.S3Presigner,
        inline: DiskStreamingMediaBackend,
        *,
        clock: Callable[[], datetime.datetime] = utc_now,
        inline_max_bytes: int = INLINE_MAX_BYTES,
        probe: Callable[[str], sigv4.HttpResult] | None = None,
    ) -> None:
        self._catalog = catalog
        self._presigner = presigner
        self._inline = inline
        self._clock = clock
        self._inline_max_bytes = inline_max_bytes
        self._probe = probe

    def begin_upload(self, intent: UploadIntent) -> UploadPlan:
        mime = exif_clean.normalize_mime(intent.declared_mime)
        cleaned = intent.clean and mime in PICTURE_TYPES
        presigned = mime in PRESIGN_TYPES and not cleaned
        require_size(intent.size_bytes, MAX_OBJECT_BYTES if presigned or cleaned else self._inline_max_bytes)
        self._catalog.authorize_upload(intent.realm, intent.fleet, require_sha256(intent.sha256))
        if not presigned:
            return UploadPlan("direct")
        key = object_key(intent.realm, intent.sha256)
        info = BlobInfo(intent.sha256, mime, intent.size_bytes, "s3")
        self._catalog.begin_remote(intent.realm, info, key, intent.fleet)
        put = self._presigner.put(
            key, now=self._clock(), sha256_hex=intent.sha256, size_bytes=intent.size_bytes, content_type=mime
        )
        return UploadPlan("presigned", put.url, put.headers, self._presigner.default_ttl_s)

    def ingest(
        self,
        realm: str,
        stream: Readable,
        *,
        declared_mime: str | None,
        name: str | None = None,
        expected_sha256: str | None = None,
        fleet: FleetUpload | None = None,
    ) -> BlobInfo:
        return self._inline.ingest(
            realm,
            stream,
            declared_mime=declared_mime,
            name=name,
            expected_sha256=expected_sha256,
            fleet=fleet,
            max_bytes=self._inline_max_bytes,
        )

    def _confirm_stored(self, realm: str, sha256: str, probe: Callable[[str], sigv4.HttpResult]) -> None:
        planned = self._catalog.planned_remote(realm, sha256)
        if planned is None:
            raise MediaDeniedError
        try:
            found = probe(planned.object_key)
        except (OSError, http.client.HTTPException) as error:
            raise MediaUnavailableError from error
        if found.status >= 500:
            raise MediaUnavailableError
        if (
            found.status != 200
            or found.headers.get("content-length") != str(planned.info.size_bytes)
            or found.headers.get("x-amz-checksum-sha256") != base64.b64encode(bytes.fromhex(sha256)).decode()
        ):
            raise MediaRejectedError("the stored object does not match its plan", status=409, code="upload_not_stored")

    def complete_upload(self, realm: str, sha256: str) -> BlobInfo:
        if self._probe is not None:
            self._confirm_stored(realm, sha256, self._probe)
        return self._catalog.complete_remote(realm, sha256)

    def head(self, realm: str, sha256: str) -> BlobInfo | None:
        remote = self._catalog.remote_object(realm, sha256)
        return self._inline.head(realm, sha256) if remote is None else remote.info

    def _get_url(self, remote: RemoteObject, *, inline: bool) -> str:
        return self._presigner.get(
            remote.object_key,
            now=self._clock(),
            ttl_s=self._presigner.max_ttl_s,
            response_content_type=remote.info.mime if inline else exif_clean.OCTET_STREAM,
            response_content_disposition=disposition(remote.info.mime, remote.info.sha256, inline=inline),
        )

    def serve(
        self,
        realm: str,
        sha256: str,
        *,
        range_header: str | None = None,
        download: bool = False,
    ) -> MediaResponse:
        remote = self._catalog.remote_object(realm, sha256)
        if remote is None:
            return self._inline.serve(realm, sha256, range_header=range_header, download=download)
        inline = remote.info.mime in PRESIGN_INLINE_TYPES and not download
        headers = (
            ("Location", self._get_url(remote, inline=inline)),
            ("Content-Length", "0"),
            ("X-Content-Type-Options", "nosniff"),
            ("Cache-Control", "private, no-store"),
            ("Referrer-Policy", "no-referrer"),
        )
        return MediaResponse(307, headers, iter(()))

    def ticket(self, realm: str, sha256: str) -> MediaTicket:
        remote = self._catalog.remote_object(realm, sha256)
        if remote is None:
            return self._inline.ticket(realm, sha256)
        url = self._get_url(remote, inline=False)
        return MediaTicket(url, sha256, remote.info.size_bytes, remote.info.mime, self._presigner.max_ttl_s)


def fetch_presigned(url: str, *, range_header: str | None = None, timeout_s: float = 10.0) -> sigv4.HttpResult:
    headers = {} if range_header is None else {"Range": range_header}
    try:
        result = sigv4.send("GET", url, headers=headers, timeout_s=timeout_s)
    except (OSError, http.client.HTTPException) as error:
        raise MediaUnavailableError from error
    if result.status >= 500:
        raise MediaUnavailableError
    return result
