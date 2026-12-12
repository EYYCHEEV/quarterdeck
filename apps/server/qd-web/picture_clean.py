import struct
import zlib

JPEG_START = b"\xff\xd8"
JPEG_END = 0xD9
JPEG_SCAN = 0xDA
JPEG_COMMENT = 0xFE
JPEG_STUFFING = 0x00
JPEG_RESTART = frozenset(range(0xD0, 0xD8))
JPEG_BARE = JPEG_RESTART | {0x01}
JPEG_KEPT_APPLICATION = {0xE0: b"JFIF\x00", 0xE2: b"ICC_PROFILE\x00", 0xEE: b"Adobe"}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_END = b"IEND"
PNG_DROPPED = frozenset({b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"tIME"})
WEBP_DROPPED = frozenset({b"EXIF", b"XMP "})
WEBP_EXTENDED = b"VP8X"
WEBP_METADATA_FLAGS = 0x0C


class PictureRefusedError(ValueError):
    pass


def _jpeg_scan_end(data: bytes, start: int) -> int:
    last = len(data) - 1
    cursor = start
    while True:
        cursor = data.find(b"\xff", cursor)
        if cursor < 0 or cursor >= last:
            raise PictureRefusedError("jpeg has no end marker")
        follower = data[cursor + 1]
        if follower == 0xFF:
            cursor += 1
        elif follower == JPEG_STUFFING or follower in JPEG_RESTART:
            cursor += 2
        else:
            return cursor


def _keeps_jpeg_segment(data: bytes, marker: int, start: int, end: int, scanned: bool) -> bool:
    if marker == JPEG_COMMENT:
        return False
    if 0xE0 <= marker <= 0xEF:
        label = JPEG_KEPT_APPLICATION.get(marker)
        return label is not None and not scanned and data.startswith(label, start, end)
    return True


def _clean_jpeg(data: bytes) -> bytes:
    kept = bytearray(JPEG_START)
    size = len(data)
    offset = 2
    scanned = False
    while offset + 1 < size:
        if data[offset] != 0xFF:
            raise PictureRefusedError("jpeg marker is missing")
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        if marker == JPEG_END:
            if not scanned:
                break
            kept += data[offset : offset + 2]
            return bytes(kept)
        if marker in JPEG_BARE:
            kept += data[offset : offset + 2]
            offset += 2
            continue
        if offset + 4 > size:
            break
        (length,) = struct.unpack(">H", data[offset + 2 : offset + 4])
        end = offset + 2 + length
        if length < 2 or end > size:
            raise PictureRefusedError("jpeg segment is cut short")
        if _keeps_jpeg_segment(data, marker, offset + 4, end, scanned):
            kept += data[offset:end]
        offset = end
        if marker == JPEG_SCAN:
            end = _jpeg_scan_end(data, offset)
            kept += data[offset:end]
            offset = end
            scanned = True
    raise PictureRefusedError("jpeg has no image data")


def _clean_png(data: bytes) -> bytes:
    kept = bytearray(PNG_SIGNATURE)
    size = len(data)
    offset = len(PNG_SIGNATURE)
    while offset + 12 <= size:
        length, kind = struct.unpack(">I4s", data[offset : offset + 8])
        end = offset + 12 + length
        if end > size:
            raise PictureRefusedError("png chunk is cut short")
        (checksum,) = struct.unpack(">I", data[end - 4 : end])
        if zlib.crc32(data[offset + 4 : end - 4]) != checksum:
            raise PictureRefusedError("png chunk checksum is wrong")
        if kind not in PNG_DROPPED:
            kept += data[offset:end]
        if kind == PNG_END:
            return bytes(kept)
        offset = end
    raise PictureRefusedError("png has no end chunk")


def _clean_webp(data: bytes) -> bytes:
    body = bytearray(b"WEBP")
    size = len(data)
    offset = 12
    while offset + 8 <= size:
        kind = data[offset : offset + 4]
        (length,) = struct.unpack("<I", data[offset + 4 : offset + 8])
        end = offset + 8 + length
        if end > size:
            raise PictureRefusedError("webp chunk is cut short")
        chunk = bytearray(data[offset:end])
        if length & 1:
            chunk.append(0)
        if kind == WEBP_EXTENDED and length >= 1:
            chunk[8] &= ~WEBP_METADATA_FLAGS & 0xFF
        if kind not in WEBP_DROPPED:
            body += chunk
        offset = end + (length & 1)
    if len(body) == 4:
        raise PictureRefusedError("webp has no image data")
    return b"RIFF" + struct.pack("<I", len(body)) + bytes(body)


def clean(data: bytes) -> bytes:
    if data.startswith(JPEG_START):
        return _clean_jpeg(data)
    if data.startswith(PNG_SIGNATURE):
        return _clean_png(data)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _clean_webp(data)
    return data
