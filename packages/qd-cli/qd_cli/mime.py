import pathlib

SNIFF_BYTES = 4096
OCTET_STREAM = "application/octet-stream"
HTML = "text/html"
PLAIN = "text/plain"
XML = "application/xml"
WEBM = "video/webm"
MATROSKA = "video/x-matroska"
MP4 = "video/mp4"
MAGIC_PREFIXES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"%PDF-", "application/pdf"),
    (b"\x1f\x8b", "application/gzip"),
    (b"PK\x03\x04", "application/zip"),
    (b"\x28\xb5\x2f\xfd", "application/zstd"),
)
MP4_BRANDS = frozenset({b"mp41", b"mp42", b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"M4V ", b"avc1"})
HTML_OPENERS = (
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
XML_OPENERS = (b"<?xml", b"<svg")
OPENER_ENDS = (b"", b" ", b">", b"\t", b"\n", b"\r", b"/")
TEXT_CONTROL = frozenset(range(32)) - {9, 10, 12, 13, 27}
NAMED = {
    (MATROSKA, ".webm"): WEBM,
    (PLAIN, ".html"): HTML,
    (PLAIN, ".htm"): HTML,
}


def opens_with(text: bytes, openers: tuple[bytes, ...]) -> bool:
    lowered = text[:32].lower()
    return any(
        lowered.startswith(opener) and (opener == b"<!--" or lowered[len(opener) : len(opener) + 1] in OPENER_ENDS)
        for opener in openers
    )


def sniff_text(head: bytes) -> str:
    text = head.removeprefix(b"\xef\xbb\xbf").lstrip(b"\t\n\x0c\r ")
    if opens_with(text, HTML_OPENERS):
        return HTML
    if opens_with(text, XML_OPENERS):
        return XML
    if not head or any(byte in TEXT_CONTROL for byte in head):
        return OCTET_STREAM
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as error:
        if error.start < len(head) - 3:
            return OCTET_STREAM
    return PLAIN


def sniff_bytes(head: bytes) -> str:
    for prefix, mime in MAGIC_PREFIXES:
        if head.startswith(prefix):
            return mime
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return WEBM if b"webm" in head[:64] else MATROSKA
    if head[4:8] == b"ftyp":
        return MP4 if head[8:12] in MP4_BRANDS else OCTET_STREAM
    if head[257:262] == b"ustar":
        return "application/x-tar"
    return sniff_text(head)


def sniff_mime(head: bytes, name: str = "") -> str:
    sniffed = sniff_bytes(head)
    suffix = pathlib.PurePosixPath(name).suffix.lower()
    if sniffed == OCTET_STREAM and suffix == ".mp4" and head[4:8] == b"ftyp":
        return MP4
    return NAMED.get((sniffed, suffix), sniffed)
