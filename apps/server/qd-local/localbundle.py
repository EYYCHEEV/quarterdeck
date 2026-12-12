import base64
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from localfiles import read_plain

FILES = 4096
FILE_BYTES = 16 * 1024 * 1024
POLICY_TAIL = "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
LONG_CACHE = "public, max-age=31536000, immutable"
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/vnd.microsoft.icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".txt": "text/plain; charset=utf-8",
}
FILE_PATH = re.compile(r"/[A-Za-z0-9._~@+=-]+(?:/[A-Za-z0-9._~@+=-]+)*")
HASHED_CHUNK = re.compile(r"/assets/[A-Za-z0-9._~@+=-]*-[A-Za-z0-9_-]{8}\.[a-z0-9]+")
SEGMENT = r"[A-Za-z0-9._~%-]{1,128}"
APP_PATH = re.compile(
    rf"/|/queue|/queue/{SEGMENT}|/lanes/{SEGMENT}|/projects|/projects/{SEGMENT}"
    rf"|/projects/{SEGMENT}/pages|/projects/{SEGMENT}/pages/{SEGMENT}"
    rf"|/projects/{SEGMENT}/artifacts/{SEGMENT}|/chat/{SEGMENT}"
    rf"|/settings|/settings/{SEGMENT}|/settings/bots/{SEGMENT}"
)
INLINE_SCRIPT = re.compile(rb"<script\b([^>]*)>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
SOURCE_ATTRIBUTE = re.compile(rb"(?:^|\s)src\s*=", re.IGNORECASE)


class BundleRefusedError(RuntimeError):
    pass


@dataclass(frozen=True)
class Entry:
    body: bytes
    content_type: str
    cache: str
    etag: str | None


def _policy(page: bytes) -> str:
    hashes: list[str] = []
    for attributes, body in INLINE_SCRIPT.findall(page):
        if SOURCE_ATTRIBUTE.search(attributes):
            continue
        digest = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        if f"'sha256-{digest}'" not in hashes:
            hashes.append(f"'sha256-{digest}'")
    scripts = "script-src 'self' " + " ".join(hashes) + "; " if hashes else ""
    return "default-src 'self'; " + scripts + POLICY_TAIL


class Bundle:
    def __init__(self, entries: dict[str, Entry], page: Entry) -> None:
        self._entries = entries
        self._page = page
        self.csp = _policy(page.body)

    @classmethod
    def load(cls, root: Path) -> Self:
        if not root.is_dir():
            raise BundleRefusedError("the bundle folder is not a folder")
        entries: dict[str, Entry] = {}
        for folder, names, files in os.walk(root, followlinks=False):
            names[:] = sorted(name for name in names if not name.startswith("."))
            for name in sorted(files):
                full = Path(folder) / name
                url = "/" + full.relative_to(root).as_posix()
                kind = TYPES.get(full.suffix.lower())
                if name.startswith(".") or kind is None or full.is_symlink():
                    continue
                if FILE_PATH.fullmatch(url) is None or url.startswith("/captain"):
                    continue
                if len(entries) >= FILES:
                    raise BundleRefusedError("the bundle has too many files")
                try:
                    body = read_plain(full, FILE_BYTES)
                except OSError:
                    raise BundleRefusedError(f"the bundle file {url} is unreadable") from None
                if url == "/index.html":
                    entries[url] = Entry(body, kind, "no-store", None)
                    continue
                cache = LONG_CACHE if HASHED_CHUNK.fullmatch(url) else "no-cache"
                etag = '"' + hashlib.sha256(body).hexdigest() + '"'
                entries[url] = Entry(body, kind, cache, etag)
        page = entries.get("/index.html")
        if page is None:
            raise BundleRefusedError("the bundle has no index.html")
        return cls(entries, page)

    def find(self, path: str) -> Entry | None:
        entry = self._entries.get(path)
        if entry is None and APP_PATH.fullmatch(path) is not None:
            return self._page
        return entry
