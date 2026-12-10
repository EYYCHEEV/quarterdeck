import re
from dataclasses import dataclass

MEDIA_CSP = (
    "sandbox; default-src 'none'; img-src data: blob:; "
    "style-src 'unsafe-inline'; script-src 'none'; connect-src 'none'; "
    "form-action 'none'; frame-ancestors 'self'"
)
MAX_MEDIA_BYTES = 20 * 1024 * 1024
CHUNK_BYTES = 65536
SNIFF_BYTES = 512
SHA256 = re.compile(r"[0-9a-f]{64}")
OCTETS = "application/octet-stream"
HTML = "text/html; charset=utf-8"
PLAIN = "text/plain; charset=utf-8"
PICTURES = frozenset({"image/jpeg", "image/png", "image/webp"})
EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/webm": ".webm",
    "video/mp4": ".mp4",
    "application/pdf": ".pdf",
    HTML: ".html",
    PLAIN: ".txt",
}
INLINE = frozenset(EXTENSIONS) - {"application/pdf"}
SINGLE_RANGE = re.compile(r"bytes=([0-9]{0,18})-([0-9]{0,18})")
HTML_START = re.compile(r"\s*(?:<!doctype\s+html|<html[\s>])", re.IGNORECASE)
TEXT_CONTROLS = frozenset(range(32)) - {9, 10, 12, 13}
HTML_VOID_OPENER = re.compile(rb"<(link|base|meta)(?=[\t\n\f\r />])", re.IGNORECASE)
HTML_HTTP_EQUIV = re.compile(rb"http-equiv", re.IGNORECASE)
HTML_INERT_OPENER = b"<wbr"


class RangeRefusedError(ValueError):
    pass


@dataclass(frozen=True)
class ByteRange:
    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


def _text_kind(head: bytes) -> str | None:
    if not head or any(octet in TEXT_CONTROLS for octet in head):
        return None
    for cut in range(4):
        try:
            text = head[: len(head) - cut].decode("utf-8")
        except UnicodeDecodeError:
            continue
        shown = text.removeprefix("\ufeff")
        return HTML if HTML_START.match(shown) is not None else PLAIN
    return None


def sniff(head: bytes) -> str:
    head = head[:SNIFF_BYTES]
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if head[4:8] == b"ftyp":
        return "video/mp4"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    return _text_kind(head) or OCTETS


def is_picture(mime: str) -> bool:
    return mime in PICTURES


def shown_inert(mime: str, download: bool) -> bool:
    return mime == HTML and not download


def inert_html(data: bytes) -> bytes:
    last_refresh = max((found.start() for found in HTML_HTTP_EQUIV.finditer(data)), default=-1)

    def inert(opener: re.Match[bytes]) -> bytes:
        if opener.group(1).lower() == b"meta" and opener.start() > last_refresh:
            return opener.group(0)
        return HTML_INERT_OPENER

    return HTML_VOID_OPENER.sub(inert, data).ljust(len(data))


def parse_range(header: str | None, size: int) -> ByteRange | None:
    if header is None:
        return None
    matched = SINGLE_RANGE.fullmatch(header.strip())
    if matched is None:
        return None
    first, last = matched.group(1), matched.group(2)
    if not first and not last:
        return None
    if not first:
        wanted = int(last)
        if wanted == 0 or size == 0:
            raise RangeRefusedError("range is not satisfiable")
        return ByteRange(max(0, size - wanted), size - 1)
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or end < start:
        raise RangeRefusedError("range is not satisfiable")
    return ByteRange(start, end)


def response_headers(
    mime: str,
    size: int,
    span: ByteRange | None,
    *,
    download: bool,
    sha256: str,
) -> list[tuple[str, str]]:
    length = size if span is None else span.length
    attached = download or mime not in INLINE
    name = sha256[:16] + EXTENSIONS.get(mime, ".bin")
    headers = [
        ("Content-Type", mime),
        ("Content-Length", str(length)),
        ("Accept-Ranges", "bytes"),
        ("ETag", f'"{sha256}"'),
        ("Cache-Control", "private, no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("Content-Security-Policy", MEDIA_CSP),
        ("Referrer-Policy", "no-referrer"),
        ("Cross-Origin-Resource-Policy", "same-origin"),
        (
            "Content-Disposition",
            f'{"attachment" if attached else "inline"}; filename="{name}"',
        ),
    ]
    if span is not None:
        headers.append(("Content-Range", f"bytes {span.start}-{span.end}/{size}"))
    return headers
