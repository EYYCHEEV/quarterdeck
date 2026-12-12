from __future__ import annotations

import pathlib
import re
import zlib
from typing import Final, Literal

PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
PNG_KEPT_CHUNKS: Final = frozenset(
    {
        b"IHDR",
        b"PLTE",
        b"IDAT",
        b"IEND",
        b"tRNS",
        b"gAMA",
        b"cHRM",
        b"sRGB",
        b"iCCP",
        b"sBIT",
        b"bKGD",
        b"pHYs",
        b"hIST",
        b"acTL",
        b"fcTL",
        b"fdAT",
        b"cICP",
        b"mDCV",
        b"cLLI",
    }
)
JPEG_SOI: Final = b"\xff\xd8"
JPEG_EOI: Final = b"\xff\xd9"
EXIF_HEADER: Final = b"Exif\x00\x00"
ORIENTATION_TAG: Final = 0x0112
OCTET_STREAM: Final = "application/octet-stream"
HTML: Final = "text/html"
PLAIN: Final = "text/plain"
XML: Final = "application/xml"
TEXTUAL: Final = frozenset({HTML, PLAIN, XML})
MATROSKA: Final = "video/x-matroska"
MAGIC_TYPES: Final = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "video/webm",
        MATROSKA,
        "video/mp4",
        "application/pdf",
        "application/gzip",
        "application/zip",
        "application/zstd",
        "application/x-tar",
    }
)
TEXT_CLAIMS: Final = frozenset({HTML, PLAIN, XML, "text/markdown", "text/csv", "application/json", "image/svg+xml"})
EXTENSION_TYPES: Final = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".webm": "video/webm",
    ".mkv": MATROSKA,
    ".mp4": "video/mp4",
    ".pdf": "application/pdf",
    ".gz": "application/gzip",
    ".tgz": "application/gzip",
    ".zip": "application/zip",
    ".zst": "application/zstd",
    ".tar": "application/x-tar",
    ".html": HTML,
    ".htm": HTML,
    ".txt": PLAIN,
    ".md": "text/markdown",
    ".json": "application/json",
    ".svg": "image/svg+xml",
}
HTML_OPENERS: Final = (
    b"<!doctype html",
    b"<html",
    b"<head",
    b"<body",
    b"<script",
    b"<iframe",
    b"<style",
    b"<title",
    b"<table",
    b"<div",
    b"<font",
    b"<h1",
    b"<a",
    b"<b",
    b"<p",
    b"<br",
    b"<!--",
)
XML_OPENERS: Final = (b"<?xml", b"<svg")
TEXT_CONTROL: Final = frozenset(range(32)) - {9, 10, 12, 13, 27}
HTML_VOID_OPENER: Final = re.compile(rb"<(link|base|meta)(?=[\t\n\f\r />])", re.IGNORECASE)
HTML_HTTP_EQUIV: Final = re.compile(rb"http-equiv", re.IGNORECASE)
HTML_INERT_OPENER: Final = b"<wbr"


MAGIC_PREFIXES: Final = (
    (PNG_SIGNATURE, "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"%PDF-", "application/pdf"),
    (b"\x1f\x8b", "application/gzip"),
    (b"PK\x03\x04", "application/zip"),
    (b"\x28\xb5\x2f\xfd", "application/zstd"),
)
MP4_BRANDS: Final = frozenset({b"mp41", b"mp42", b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"M4V ", b"avc1"})


class MediaFormatError(ValueError):
    pass


class SpoofedMediaError(MediaFormatError):
    pass


def _opens_with(text: bytes, openers: tuple[bytes, ...]) -> bool:
    lowered = text[:32].lower()
    for opener in openers:
        if lowered.startswith(opener):
            tail = lowered[len(opener) : len(opener) + 1]
            if opener == b"<!--" or tail in (b"", b" ", b">", b"\t", b"\n", b"\r", b"/"):
                return True
    return False


def _sniff_text(head: bytes) -> str:
    text = head.removeprefix(b"\xef\xbb\xbf").lstrip(b"\t\n\x0c\r ")
    if _opens_with(text, HTML_OPENERS):
        return HTML
    if _opens_with(text, XML_OPENERS):
        return XML
    if not head or any(byte in TEXT_CONTROL for byte in head):
        return OCTET_STREAM
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as error:
        if error.start < len(head) - 3:
            return OCTET_STREAM
    return PLAIN


def sniff_mime(head: bytes) -> str:
    for prefix, mime in MAGIC_PREFIXES:
        if head.startswith(prefix):
            return mime
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm" if b"webm" in head[:64] else MATROSKA
    if head[4:8] == b"ftyp":
        return "video/mp4" if head[8:12] in MP4_BRANDS else OCTET_STREAM
    if head[257:262] == b"ustar":
        return "application/x-tar"
    return _sniff_text(head)


def normalize_mime(declared: str | None) -> str:
    return (declared or OCTET_STREAM).split(";", 1)[0].strip().lower() or OCTET_STREAM


def resolve_mime(declared: str | None, head: bytes, name: str | None = None) -> str:
    sniffed = sniff_mime(head)
    claims = {normalize_mime(declared)}
    if name is not None:
        claims.add(EXTENSION_TYPES.get(pathlib.PurePosixPath(name).suffix.lower(), OCTET_STREAM))
    for claim in claims:
        if claim in MAGIC_TYPES and claim != sniffed:
            raise SpoofedMediaError(f"content declared as {claim} has the magic bytes of {sniffed}")
        if claim in TEXT_CLAIMS and sniffed not in TEXTUAL:
            raise SpoofedMediaError(f"content declared as {claim} has the magic bytes of {sniffed}")
    if HTML in claims and sniffed == PLAIN:
        return HTML
    return sniffed


def inert_html(data: bytes) -> bytes:
    last_refresh = max((found.start() for found in HTML_HTTP_EQUIV.finditer(data)), default=-1)

    def inert(opener: re.Match[bytes]) -> bytes:
        if opener.group(1).lower() == b"meta" and opener.start() > last_refresh:
            return opener.group(0)
        return HTML_INERT_OPENER

    return HTML_VOID_OPENER.sub(inert, data).ljust(len(data))


def strip_png(data: bytes) -> bytes:
    if not data.startswith(PNG_SIGNATURE):
        raise MediaFormatError("PNG signature is missing")
    view = memoryview(data)
    kept: list[bytes | memoryview] = [PNG_SIGNATURE]
    offset = len(PNG_SIGNATURE)
    ended = False
    while not ended:
        if offset + 12 > len(data):
            raise MediaFormatError("PNG chunk is truncated")
        end = offset + 12 + int.from_bytes(view[offset : offset + 4], "big")
        if end > len(data):
            raise MediaFormatError("PNG chunk is truncated")
        kind = bytes(view[offset + 4 : offset + 8])
        if zlib.crc32(view[offset + 4 : end - 4]) != int.from_bytes(view[end - 4 : end], "big"):
            raise MediaFormatError("PNG chunk checksum is wrong")
        if kind in PNG_KEPT_CHUNKS:
            kept.append(view[offset:end])
        elif not kind[0] & 0x20:
            raise MediaFormatError("PNG has an unknown critical chunk")
        ended = kind == b"IEND"
        offset = end
    return b"".join(kept)


def _orientation(tiff: bytes) -> int | None:
    if tiff[:2] not in (b"II", b"MM") or len(tiff) < 8:
        return None
    order: Literal["little", "big"] = "little" if tiff[:2] == b"II" else "big"
    start = int.from_bytes(tiff[4:8], order)
    if start + 2 > len(tiff):
        return None
    for index in range(int.from_bytes(tiff[start : start + 2], order)):
        entry = tiff[start + 2 + index * 12 : start + 14 + index * 12]
        if len(entry) == 12 and int.from_bytes(entry[:2], order) == ORIENTATION_TAG:
            value = int.from_bytes(entry[8:10], order)
            return value if 2 <= value <= 8 else None
    return None


def _orientation_segment(value: int) -> bytes:
    entry = ORIENTATION_TAG.to_bytes(2, "big") + b"\x00\x03\x00\x00\x00\x01" + value.to_bytes(2, "big") + b"\x00\x00"
    payload = EXIF_HEADER + b"MM\x00\x2a\x00\x00\x00\x08\x00\x01" + entry + b"\x00\x00\x00\x00"
    return b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload


def _keeps_jpeg_segment(marker: int, payload: bytes, scanned: bool) -> bool:
    if marker == 0xFE:
        return False
    if 0xE0 <= marker <= 0xEF:
        return not scanned and (
            (marker == 0xE0 and payload.startswith(b"JFIF\x00"))
            or (marker == 0xE2 and payload.startswith(b"ICC_PROFILE\x00"))
            or (marker == 0xEE and payload.startswith(b"Adobe"))
        )
    return True


def _scan_end(data: bytes, start: int) -> int:
    cursor = start
    while True:
        cursor = data.find(b"\xff", cursor)
        if cursor < 0 or cursor + 1 >= len(data):
            raise MediaFormatError("JPEG scan is truncated")
        follower = data[cursor + 1]
        if follower == 0xFF:
            cursor += 1
        elif follower == 0x00 or 0xD0 <= follower <= 0xD7:
            cursor += 2
        else:
            return cursor


def strip_jpeg(data: bytes) -> bytes:
    if not data.startswith(JPEG_SOI):
        raise MediaFormatError("JPEG start marker is missing")
    kept: list[bytes] = []
    orientation: int | None = None
    scanned = False
    offset = 2
    while True:
        if offset + 2 > len(data) or data[offset] != 0xFF:
            raise MediaFormatError("JPEG marker is missing")
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        if marker == 0xD9:
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            kept.append(data[offset : offset + 2])
            offset += 2
            continue
        end = offset + 2 + int.from_bytes(data[offset + 2 : offset + 4], "big")
        if offset + 4 > len(data) or end < offset + 4 or end > len(data):
            raise MediaFormatError("JPEG segment is truncated")
        payload = data[offset + 4 : end]
        if _keeps_jpeg_segment(marker, payload, scanned):
            kept.append(data[offset:end])
        elif marker == 0xE1 and payload.startswith(EXIF_HEADER) and orientation is None and not scanned:
            orientation = _orientation(payload[len(EXIF_HEADER) :])
        offset = end
        if marker == 0xDA:
            end = _scan_end(data, offset)
            kept.append(data[offset:end])
            offset = end
            scanned = True
    if orientation is not None:
        kept.insert(1 if kept and kept[0].startswith(b"\xff\xe0") else 0, _orientation_segment(orientation))
    return b"".join((JPEG_SOI, *kept, JPEG_EOI))


def clean_image(data: bytes, mime: str) -> bytes:
    if mime == "image/png":
        return strip_png(data)
    if mime == "image/jpeg":
        return strip_jpeg(data)
    return data
