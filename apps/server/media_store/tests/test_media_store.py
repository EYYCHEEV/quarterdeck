from __future__ import annotations

import base64
import datetime
import decimal
import functools
import hashlib
import http.client
import io
import json
import os
import pathlib
import random
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import zlib
from typing import Any, ClassVar
from unittest import mock

from media_store import backends, bench_minio_vs_disk, exif_clean, httpd, minio_local, sample_media, sigv4

REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]
REPO_PNG = REPO_ROOT / "apps/web/fixtures/evidence/media/fixture-picture-1.png"
SERVER_ROOT = REPO_ROOT / "apps/server"
BUCKET = "qd-media"
REALM_A = "seat:bot-a"
REALM_B = "seat:bot-b"
LEDGER = "0b7f6f0e-58a7-4f0b-9a43-3f1f6f6f2a11"
OTHER_LEDGER = "5d2c9a44-1e0b-4c7a-8f35-b0a6c1d2e3f4"
FIRST_BOOT = (
    "import sys, time\n"
    "from media_store import backends\n"
    "time.sleep(max(0.0, float(sys.argv[2]) - time.time()))\n"
    "backends.MediaCatalog(sys.argv[1]).close()\n"
)
AWS_DOCS_ID = "AKIAIOSFODNN7EXAMPLE"
AWS_DOCS_WORD = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
AWS_SUITE_ID = "AKIDEXAMPLE"
AWS_SUITE_WORD = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
S3_DOCS_HOST = "examplebucket.s3.amazonaws.com"
S3_DOCS_NOW = datetime.datetime(2013, 5, 24, tzinfo=datetime.UTC)
SUITE_NOW = datetime.datetime(2015, 8, 30, 12, 36, tzinfo=datetime.UTC)
SUITE_HEADERS = {"host": "example.amazonaws.com", "x-amz-date": "20150830T123600Z"}
JPEG_SCAN_HEADER = b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"


def required(value: str | None) -> str:
    if value is None:
        raise AssertionError("expected a value")
    return value


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def workspace(
    case: unittest.TestCase,
) -> tuple[backends.MediaCatalog, backends.DiskStreamingMediaBackend, pathlib.Path]:
    root = pathlib.Path(tempfile.mkdtemp(prefix="qd-media-test-"))
    case.addCleanup(shutil.rmtree, root, True)
    catalog = backends.MediaCatalog(root / "state.db")
    case.addCleanup(catalog.close)
    return catalog, backends.DiskStreamingMediaBackend(catalog, root / "media"), root


def start_site(
    case: unittest.TestCase,
    backend: backends.MediaBackend,
    catalog: backends.MediaCatalog,
) -> tuple[int, dict[str, str]]:
    owners = (REALM_A, REALM_B, backends.fleet_realm(LEDGER), backends.CAPTAIN_REALM)
    tokens = {realm: secrets.token_hex(16) for realm in owners}
    realms = {httpd.token_digest(token): realm for realm, token in tokens.items()}
    server = httpd.MediaHttpServer(httpd.MediaApp(backend, catalog, realms))
    server.start()
    case.addCleanup(server.stop)
    return server.port, tokens


def call(
    port: int,
    token: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> sigv4.HttpResult:
    sent = {"Authorization": f"Bearer {token}", **(headers or {})}
    return sigv4.send(method, f"http://127.0.0.1:{port}{path}", headers=sent, body=body)


def upload_with_lengths(port: int, token: str, lengths: tuple[str, ...], body: bytes) -> tuple[int, dict[str, Any]]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.putrequest("POST", "/bot/media")
        connection.putheader("Authorization", f"Bearer {token}")
        for length in lengths:
            connection.putheader("Content-Length", length)
        connection.endheaders(body)
        answer = connection.getresponse()
        return answer.status, json.loads(answer.read())
    finally:
        connection.close()


def comparable(result: sigv4.HttpResult) -> tuple[int, dict[str, str], bytes]:
    headers = {name: value for name, value in result.headers.items() if name not in ("date", "server")}
    return result.status, headers, result.body


def header_signature(
    credentials: sigv4.Credentials,
    service: str,
    now: datetime.datetime,
    method: str,
    path: str,
    query: tuple[tuple[str, str], ...],
    headers: dict[str, str],
    payload_hash: str,
) -> str:
    header = sigv4.authorization_header(
        credentials,
        region="us-east-1",
        service=service,
        method=method,
        path=path,
        query=query,
        headers=headers,
        payload_hash=payload_hash,
        now=now,
    )
    return header.rsplit("=", 1)[1]


def jpeg_segment(marker: int, payload: bytes) -> bytes:
    return bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload


def exif_payload(orientation: int) -> bytes:
    first_ifd = (
        struct.pack("<H", 2)
        + struct.pack("<HHIHH", 0x0112, 3, 1, orientation, 0)
        + struct.pack("<HHII", 0x8825, 4, 1, 38)
        + struct.pack("<I", 0)
    )
    gps_ifd = struct.pack("<H", 1) + struct.pack("<HHI4s", 1, 2, 2, b"N\x00\x00\x00") + struct.pack("<I", 0)
    return b"Exif\x00\x00II\x2a\x00" + struct.pack("<I", 8) + first_ifd + gps_ifd + b"GPS-PRIVATE"


def jpeg_scan(seed: int) -> bytes:
    rng = random.Random(seed)
    first, second = (rng.randbytes(600).replace(b"\xff", b"\xff\x00") for _ in range(2))
    return first + b"\xff\xd0" + second + b"\xff\xff\x00"


def structural_jpeg(orientation: int, scan: bytes) -> bytes:
    return b"".join(
        (
            b"\xff\xd8",
            jpeg_segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"),
            jpeg_segment(0xE1, exif_payload(orientation)),
            jpeg_segment(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta>XMP-PRIVATE</x:xmpmeta>"),
            jpeg_segment(0xED, b"Photoshop 3.0\x00IPTC-PRIVATE"),
            jpeg_segment(0xFE, b"COMMENT-PRIVATE"),
            jpeg_segment(0xE2, b"ICC_PROFILE\x00\x01\x01profile"),
            jpeg_segment(0xDB, b"\x00" + bytes(range(1, 65))),
            jpeg_segment(0xC0, b"\x08\x00\x10\x00\x10\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01"),
            jpeg_segment(0xC4, b"\x00" + bytes(16)),
            jpeg_segment(0xDA, JPEG_SCAN_HEADER),
            scan,
            b"\xff\xd9",
            b"TRAILING-PRIVATE",
        )
    )


def jpeg_markers(data: bytes) -> list[tuple[int, bytes]]:
    found = []
    offset = 2
    while data[offset + 1] != 0xDA:
        end = offset + 2 + int.from_bytes(data[offset + 2 : offset + 4], "big")
        found.append((data[offset + 1], data[offset + 4 : end]))
        offset = end
    return found


def png_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    found = []
    offset = 8
    while offset < len(data):
        length = int.from_bytes(data[offset : offset + 4], "big")
        found.append((data[offset + 4 : offset + 8], data[offset + 8 : offset + 8 + length]))
        offset += 12 + length
    return found


def png_pixels(data: bytes) -> bytes:
    return zlib.decompress(b"".join(payload for kind, payload in png_chunks(data) if kind == b"IDAT"))


class SigV4GoldenVectorTests(unittest.TestCase):
    def test_signing_key_matches_the_aws_derivation_example(self) -> None:
        derived = sigv4.signing_key(AWS_SUITE_WORD, "20120215", "us-east-1", "iam")
        self.assertEqual(derived.hex(), "f4780e2d9f65fa895f9c67b32ce1baf0b0d8a43505a000a1a9e090d414db404d")

    def test_s3_documentation_header_examples(self) -> None:
        credentials = sigv4.Credentials(AWS_DOCS_ID, AWS_DOCS_WORD)
        stamp = {"host": S3_DOCS_HOST, "x-amz-date": "20130524T000000Z"}
        empty = {**stamp, "x-amz-content-sha256": sigv4.EMPTY_SHA256}
        body_hash = digest(b"Welcome to Amazon S3.")
        put_headers = {
            **stamp,
            "date": "Fri, 24 May 2013 00:00:00 GMT",
            "x-amz-content-sha256": body_hash,
            "x-amz-storage-class": "REDUCED_REDUNDANCY",
        }
        cases = (
            (
                "GET",
                "/test.txt",
                (),
                {**empty, "range": "bytes=0-9"},
                sigv4.EMPTY_SHA256,
                "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
            ),
            (
                "PUT",
                "/test$file.text",
                (),
                put_headers,
                body_hash,
                "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd",
            ),
            (
                "GET",
                "/",
                (("lifecycle", ""),),
                empty,
                sigv4.EMPTY_SHA256,
                "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543",
            ),
            (
                "GET",
                "/",
                (("max-keys", "2"), ("prefix", "J")),
                empty,
                sigv4.EMPTY_SHA256,
                "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
            ),
        )
        for method, path, query, headers, payload_hash, expected in cases:
            with self.subTest(method=method, path=path, query=query):
                got = header_signature(credentials, "s3", S3_DOCS_NOW, method, path, query, headers, payload_hash)
                self.assertEqual(got, expected)

    def test_s3_documentation_presigned_url_example(self) -> None:
        endpoint = sigv4.Endpoint("https", "s3.amazonaws.com", "us-east-1", path_style=False)
        url = sigv4.presigned_url(
            sigv4.Credentials(AWS_DOCS_ID, AWS_DOCS_WORD),
            endpoint,
            "GET",
            "examplebucket",
            "test.txt",
            now=S3_DOCS_NOW,
            ttl_s=86400,
        )
        self.assertEqual(
            url,
            "https://examplebucket.s3.amazonaws.com/test.txt?X-Amz-Algorithm=AWS4-HMAC-SHA256"
            "&X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2F20130524%2Fus-east-1%2Fs3%2Faws4_request"
            "&X-Amz-Date=20130524T000000Z&X-Amz-Expires=86400&X-Amz-SignedHeaders=host"
            "&X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404",
        )

    def test_aws_sig_v4_test_suite_vectors(self) -> None:
        credentials = sigv4.Credentials(AWS_SUITE_ID, AWS_SUITE_WORD)
        cases = (
            ("GET", (), "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"),
            ("POST", (), "5da7c1a2acd57cee7505fc6676e4e544621c30862966e37dddb68e92efbe5d6b"),
            (
                "GET",
                (("Param2", "value2"), ("Param1", "value1")),
                "b97d918cfa904a5beff61c982a1b6f458b799221646efd99d3219ec94cdf2500",
            ),
            ("GET", (("Param1", "value1"),), "a67d582fa61cc504c4bae71f336f98b97f1ea3c7a6bfe1b6e45aec72011b9aeb"),
        )
        for method, query, expected in cases:
            with self.subTest(method=method, query=query):
                got = header_signature(
                    credentials, "service", SUITE_NOW, method, "/", query, SUITE_HEADERS, sigv4.EMPTY_SHA256
                )
                self.assertEqual(got, expected)

    def test_naive_clock_is_refused(self) -> None:
        with self.assertRaises(sigv4.SigV4Error):
            sigv4.timestamps(datetime.datetime(2026, 12, 10))


class PresignerPolicyTests(unittest.TestCase):
    def presigner(self, *, path_style: bool = True) -> sigv4.S3Presigner:
        credentials = sigv4.Credentials("qdtest-offline", secrets.token_hex(20))
        endpoint = sigv4.Endpoint("https", "objects.example.test", "auto", path_style=path_style)
        return sigv4.S3Presigner(credentials, endpoint, BUCKET)

    def test_default_lifetime_is_sixty_seconds_and_capped_at_three_hundred(self) -> None:
        presigner = self.presigner()
        now = datetime.datetime.now(datetime.UTC)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(presigner.get("k", now=now)).query))
        self.assertEqual(query["X-Amz-Expires"], "60")
        self.assertEqual(query["X-Amz-Algorithm"], "AWS4-HMAC-SHA256")
        self.assertIn("X-Amz-Expires=300", presigner.get("k", now=now, ttl_s=300))
        for ttl_s in (0, 301):
            with self.subTest(ttl_s=ttl_s), self.assertRaises(sigv4.SigV4Error):
                presigner.get("k", now=now, ttl_s=ttl_s)
        with self.assertRaises(sigv4.SigV4Error):
            sigv4.S3Presigner(presigner.credentials, presigner.endpoint, BUCKET, max_ttl_s=301)
        with self.assertRaises(sigv4.SigV4Error):
            sigv4.S3Presigner(presigner.credentials, presigner.endpoint, BUCKET, default_ttl_s=120, max_ttl_s=90)

    def test_path_style_and_virtual_host_style_locations(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        self.assertTrue(
            self.presigner().get("r/a/b", now=now).startswith("https://objects.example.test/qd-media/r/a/b?")
        )
        self.assertTrue(
            self.presigner(path_style=False)
            .head("r/a/b", now=now)
            .startswith("https://qd-media.objects.example.test/r/a/b?")
        )

    def test_response_overrides_are_signed_query_parameters(self) -> None:
        presigner = self.presigner()
        now = datetime.datetime.now(datetime.UTC)
        plain = presigner.get("k", now=now)
        forced = presigner.get(
            "k",
            now=now,
            response_content_type="application/octet-stream",
            response_content_disposition='attachment; filename="proof.bin"',
        )
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(forced).query))
        self.assertEqual(query["response-content-type"], "application/octet-stream")
        self.assertEqual(query["response-content-disposition"], 'attachment; filename="proof.bin"')
        self.assertNotEqual(plain.rsplit("=", 1)[1], forced.rsplit("=", 1)[1])

    def test_put_binds_hash_length_and_type(self) -> None:
        data = b"proof bytes"
        put = self.presigner().put(
            "k",
            now=datetime.datetime.now(datetime.UTC),
            sha256_hex=digest(data),
            size_bytes=11,
            content_type="image/png",
        )
        self.assertEqual(base64.b64decode(put.headers["x-amz-checksum-sha256"]), hashlib.sha256(data).digest())
        self.assertIn(
            "X-Amz-SignedHeaders=content-length%3Bcontent-type%3Bhost%3Bx-amz-checksum-sha256",
            put.url,
        )


class ExifCleanTests(unittest.TestCase):
    def test_png_metadata_is_stripped_and_pixels_survive(self) -> None:
        original = sample_media.png(64, 48, 7) + b"TRAILING-PRIVATE"
        cleaned = exif_clean.strip_png(original)
        self.assertEqual([kind for kind, _ in png_chunks(cleaned)], [b"IHDR", b"IDAT", b"IEND"])
        for private in (b"tEXt", b"iTXt", b"eXIf", b"tIME", b"Alba", b"xmpmeta", b"GPS-PRIVATE", b"TRAILING"):
            self.assertNotIn(private, cleaned)
        self.assertEqual(png_pixels(cleaned), png_pixels(original[:-16]))
        self.assertEqual(png_chunks(cleaned)[0], png_chunks(original[:-16])[0])
        self.assertEqual(exif_clean.strip_png(cleaned), cleaned)

    @unittest.skipUnless(REPO_PNG.is_file(), "repository PNG fixture is absent")
    def test_repository_screenshot_keeps_its_pixels(self) -> None:
        original = REPO_PNG.read_bytes()
        cleaned = exif_clean.clean_image(original, exif_clean.sniff_mime(original[:64]))
        self.assertEqual(png_pixels(cleaned), png_pixels(original))
        self.assertTrue({kind for kind, _ in png_chunks(cleaned)} <= exif_clean.PNG_KEPT_CHUNKS)

    def test_malformed_png_is_refused(self) -> None:
        good = sample_media.png(8, 8, 1)
        flipped = good[:40] + bytes((good[40] ^ 1,)) + good[41:]
        unknown_critical = good[:-12] + sample_media.png_chunk(b"QDXX", b"x") + good[-12:]
        for name, data in (
            ("checksum", flipped),
            ("truncated", good[:-5]),
            ("critical", unknown_critical),
            ("signature", b"not a png"),
        ):
            with self.subTest(name=name), self.assertRaises(exif_clean.MediaFormatError):
                exif_clean.strip_png(data)

    def test_jpeg_metadata_is_stripped_and_scan_survives(self) -> None:
        scan = jpeg_scan(3)
        cleaned = exif_clean.strip_jpeg(structural_jpeg(6, scan))
        for private in (b"GPS-PRIVATE", b"XMP-PRIVATE", b"IPTC-PRIVATE", b"COMMENT-PRIVATE", b"TRAILING", b"xap"):
            self.assertNotIn(private, cleaned)
        self.assertTrue(cleaned.endswith(JPEG_SCAN_HEADER + scan + b"\xff\xd9"))
        markers = jpeg_markers(cleaned)
        self.assertEqual([marker for marker, _ in markers], [0xE0, 0xE1, 0xE2, 0xDB, 0xC0, 0xC4])
        self.assertEqual(
            markers[1][1],
            b"Exif\x00\x00MM\x00\x2a\x00\x00\x00\x08\x00\x01\x01\x12\x00\x03\x00\x00\x00\x01\x00\x06\x00\x00\x00\x00\x00\x00",
        )
        self.assertEqual(exif_clean.strip_jpeg(cleaned), cleaned)

    def test_upright_jpeg_keeps_no_exif_segment(self) -> None:
        cleaned = exif_clean.strip_jpeg(structural_jpeg(1, jpeg_scan(4)))
        self.assertNotIn(b"Exif", cleaned)
        self.assertEqual([marker for marker, _ in jpeg_markers(cleaned)], [0xE0, 0xE2, 0xDB, 0xC0, 0xC4])

    def test_everything_after_the_first_end_marker_is_dropped(self) -> None:
        cleaned = exif_clean.strip_jpeg(structural_jpeg(1, jpeg_scan(6)))
        second = structural_jpeg(6, jpeg_scan(7))
        for name, trailer in (
            ("second picture", second),
            ("video", b"\x00\x00\x00\x18ftypmp42 MOTION-PRIVATE"),
            ("one byte", b"\x00"),
            ("half a marker", b"\xff"),
        ):
            with self.subTest(name=name):
                self.assertEqual(exif_clean.strip_jpeg(cleaned[:-2] + b"\xff\xd9" + trailer), cleaned)

    def test_metadata_between_two_scans_is_dropped_and_both_scans_survive(self) -> None:
        first, later = jpeg_scan(8), jpeg_scan(9)
        hidden = (
            jpeg_segment(0xE1, exif_payload(6)),
            jpeg_segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"),
            jpeg_segment(0xE2, b"ICC_PROFILE\x00\x01\x01LATE-PRIVATE"),
            jpeg_segment(0xE2, b"MPF\x00MM\x00\x2aMPF-PRIVATE"),
            jpeg_segment(0xFE, b"COMMENT-PRIVATE"),
        )
        plain = exif_clean.strip_jpeg(structural_jpeg(1, first))
        raw = b"".join((plain[:-2], *hidden, jpeg_segment(0xDA, JPEG_SCAN_HEADER), later, b"\xff\xd9"))
        cleaned = exif_clean.strip_jpeg(raw)
        for private in (b"GPS-PRIVATE", b"LATE-PRIVATE", b"MPF", b"COMMENT-PRIVATE"):
            self.assertNotIn(private, cleaned)
        self.assertEqual(cleaned, b"".join((plain[:-2], jpeg_segment(0xDA, JPEG_SCAN_HEADER), later, b"\xff\xd9")))
        self.assertEqual(cleaned.count(b"JFIF\x00"), 1)

    def test_only_colour_segments_are_kept_from_the_application_range(self) -> None:
        scan = jpeg_scan(10)
        raw = b"".join(
            (
                b"\xff\xd8",
                jpeg_segment(0xE0, b"JFXX\x00\x10THUMB-PRIVATE"),
                jpeg_segment(0xE2, b"MPF\x00MPF-PRIVATE"),
                jpeg_segment(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x00"),
                jpeg_segment(0xEB, b"OTHER-PRIVATE"),
                jpeg_segment(0xDA, JPEG_SCAN_HEADER),
                scan,
                b"\xff\xd9",
            )
        )
        cleaned = exif_clean.strip_jpeg(raw)
        self.assertEqual([marker for marker, _ in jpeg_markers(cleaned)], [0xEE])
        self.assertNotIn(b"PRIVATE", cleaned)
        self.assertTrue(cleaned.endswith(scan + b"\xff\xd9"))

    def test_inert_html_renames_every_opener_that_could_open_a_connection(self) -> None:
        renamed = (
            b'<link rel="preconnect" href="https://example.test">',
            b"<LINK/REL=dns-prefetch/HREF=//example.test>",
            b"<link\nrel=prefetch href=//example.test",
            b"<li<link rel=preload href=//example.test>nk>",
            b"<!--><link rel=preconnect href=//example.test>-->",
            b"<![CDATA[><link rel=preconnect href=//example.test>]]>",
            b"<svg><style></svg><link rel=preconnect href=//example.test>",
            b'<base href="https://example.test/">',
            b'<meta content="a>b" http-equiv=refresh>',
            b"<meta content=x<link/http-equiv=refresh>",
            b'<meta charset="utf-8"><META HTTP-EQUIV=refresh content=0>',
        )
        for page in renamed:
            with self.subTest(page=page):
                shown = exif_clean.inert_html(page)
                self.assertEqual(len(shown), len(page))
                self.assertNotRegex(shown, rb"(?i)<(link|base|meta)[\t\n\f\r />]")
        kept = (
            sample_media.html_proof(4096, 1),
            b'<!doctype html><meta charset="utf-8"><meta name="viewport" content="w"><p>proof</p>',
            b"<linker><metadata><basefont><base64>< link>",
            b"",
        )
        for page in kept:
            with self.subTest(page=page):
                self.assertEqual(exif_clean.inert_html(page), page)

    def test_malformed_jpeg_is_refused(self) -> None:
        good = structural_jpeg(1, jpeg_scan(5))
        for name, data in (
            ("start", b"\x00\x00" + good[2:]),
            ("segment", good[:30]),
            ("scan", good[: good.index(JPEG_SCAN_HEADER) + 40]),
        ):
            with self.subTest(name=name), self.assertRaises(exif_clean.MediaFormatError):
                exif_clean.strip_jpeg(data)

    def test_magic_bytes_identify_each_sample(self) -> None:
        samples = {
            "image/png": sample_media.png(4, 4, 1),
            "image/jpeg": structural_jpeg(1, jpeg_scan(1)),
            "image/gif": b"GIF89a" + bytes(20),
            "image/webp": b"RIFF\x10\x00\x00\x00WEBPVP8 ",
            "video/webm": sample_media.webm(4096, 1),
            "video/mp4": b"\x00\x00\x00\x18ftypisom" + bytes(16),
            "application/pdf": b"%PDF-1.7\n",
            "application/gzip": sample_media.bundle(64, 1),
            "application/zip": b"PK\x03\x04" + bytes(20),
            "text/html": sample_media.html_proof(2048, 1),
            "text/plain": b"plain notes for the proof strip\n",
            "application/xml": b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>',
            "application/octet-stream": bytes(range(256)),
        }
        for mime, data in samples.items():
            with self.subTest(mime=mime):
                self.assertEqual(exif_clean.sniff_mime(data[: backends.SNIFF_BYTES]), mime)

    def test_spoofed_declarations_and_extensions_are_refused(self) -> None:
        png = sample_media.png(4, 4, 1)
        html = sample_media.html_proof(1024, 1)
        spoofs = (
            ("image/jpeg", png, None),
            ("image/png", html, None),
            ("text/html", png, None),
            (None, structural_jpeg(1, jpeg_scan(1)), "shot.png"),
            ("video/webm", sample_media.bundle(64, 1), "clip.webm"),
            ("application/octet-stream", html, "proof.png"),
        )
        for declared, data, name in spoofs:
            with self.subTest(declared=declared, name=name), self.assertRaises(exif_clean.SpoofedMediaError):
                exif_clean.resolve_mime(declared, data[: backends.SNIFF_BYTES], name)
        self.assertEqual(exif_clean.resolve_mime("image/png; q=1", png, "shot.PNG"), "image/png")
        self.assertEqual(exif_clean.resolve_mime("application/octet-stream", html), "text/html")
        self.assertEqual(exif_clean.resolve_mime("text/html", b"<section>fragment</section>"), "text/html")
        self.assertEqual(exif_clean.resolve_mime("text/plain", b"<section>fragment</section>"), "text/plain")

    def test_only_mp4_brands_are_labelled_mp4(self) -> None:
        for brand in (b"mp41", b"mp42", b"isom", b"M4V ", b"avc1"):
            with self.subTest(brand=brand):
                self.assertEqual(exif_clean.sniff_mime(b"\x00\x00\x00\x18ftyp" + brand + bytes(16)), "video/mp4")
        for brand in (b"heic", b"avif", b"qt  "):
            container = b"\x00\x00\x00\x18ftyp" + brand + bytes(16)
            with self.subTest(brand=brand):
                self.assertEqual(exif_clean.sniff_mime(container), "application/octet-stream")
                with self.assertRaises(exif_clean.SpoofedMediaError):
                    exif_clean.resolve_mime("video/mp4", container)


class CatalogPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog, self.disk, _ = workspace(self)
        self.proof = sample_media.png(16, 16, 2, metadata=False)
        self.sha256 = digest(self.proof)
        self.realm = backends.fleet_realm(LEDGER)
        self.catalog.sync_manifest(LEDGER, [backends.ManifestEntry(self.sha256, len(self.proof), "screenshot")])

    def upload(self, request_key: str | None = None) -> backends.BlobInfo:
        return self.disk.ingest(
            self.realm,
            io.BytesIO(self.proof),
            declared_mime="image/png",
            expected_sha256=self.sha256,
            fleet=backends.FleetUpload(LEDGER, request_key),
        )

    def test_manifest_syncs_without_opt_in_and_bytes_stay_on_demand(self) -> None:
        self.assertFalse(self.catalog.auto_upload(LEDGER))
        self.assertEqual(
            self.catalog.manifest(LEDGER), [backends.ManifestEntry(self.sha256, len(self.proof), "screenshot")]
        )
        self.assertEqual(
            self.catalog.proof_status(LEDGER, self.sha256), backends.ProofStatus("fetch_on_demand", len(self.proof))
        )
        with self.assertRaises(backends.UploadNotOptedInError):
            self.upload()
        self.assertIsNone(self.disk.head(self.realm, self.sha256))

    def test_opt_in_uploads_bytes_automatically(self) -> None:
        self.catalog.set_auto_upload(LEDGER, True)
        self.assertEqual(self.catalog.proof_status(LEDGER, self.sha256).state, "syncing")
        self.upload()
        self.assertEqual(self.catalog.proof_status(LEDGER, self.sha256).state, "available")
        self.catalog.set_auto_upload(LEDGER, False)
        self.assertFalse(self.catalog.auto_upload(LEDGER))

    def test_fetch_on_demand_admits_exactly_the_requested_proof(self) -> None:
        self.catalog.request_fetch(LEDGER, self.sha256, "request-1")
        self.catalog.request_fetch(LEDGER, self.sha256, "request-1")
        self.assertEqual(self.catalog.fetch_state("request-1"), "requested")
        with self.assertRaises(backends.UploadNotOptedInError):
            self.upload("request-other")
        self.upload("request-1")
        self.assertEqual(self.catalog.fetch_state("request-1"), "stored")
        self.assertEqual(self.catalog.proof_status(LEDGER, self.sha256).state, "available")

    def test_fetch_and_upload_refuse_proofs_outside_the_manifest(self) -> None:
        outside = digest(b"not in the manifest")
        with self.assertRaises(backends.MediaRejectedError) as refused:
            self.catalog.request_fetch(LEDGER, outside, "request-2")
        self.assertEqual(refused.exception.code, "proof_not_in_manifest")
        self.assertEqual(self.catalog.proof_status(LEDGER, outside).state, "unknown")
        self.catalog.set_auto_upload(LEDGER, True)
        with self.assertRaises(backends.MediaRejectedError):
            self.disk.ingest(self.realm, io.BytesIO(b"other"), declared_mime=None, fleet=backends.FleetUpload(LEDGER))
        self.catalog.request_fetch(LEDGER, self.sha256, "request-3")
        other = digest(b"second proof")
        self.catalog.sync_manifest(
            LEDGER,
            [backends.ManifestEntry(self.sha256, len(self.proof), "a"), backends.ManifestEntry(other, 12, "b")],
        )
        with self.assertRaises(backends.MediaRejectedError) as reused:
            self.catalog.request_fetch(LEDGER, other, "request-3")
        self.assertEqual(reused.exception.code, "request_key_reused")

    def test_a_manifest_that_records_one_proof_twice_keeps_the_later_record(self) -> None:
        first = backends.ManifestEntry(self.sha256, len(self.proof), "screenshot")
        again = backends.ManifestEntry(self.sha256, len(self.proof), "screenshot, retaken")
        self.catalog.sync_manifest(LEDGER, [first, again])
        self.assertEqual(self.catalog.manifest(LEDGER), [again])

    def test_sharing_grants_another_realm_and_revoking_removes_it(self) -> None:
        self.catalog.set_auto_upload(LEDGER, True)
        self.upload()
        with self.assertRaises(backends.MediaDeniedError):
            self.catalog.share(REALM_B, REALM_A, self.sha256)
        self.catalog.share(self.realm, REALM_A, self.sha256)
        self.assertIsNotNone(self.disk.head(REALM_A, self.sha256))
        self.assertTrue(self.catalog.revoke(REALM_A, self.sha256))
        self.assertFalse(self.catalog.revoke(REALM_A, self.sha256))
        self.assertIsNone(self.disk.head(REALM_A, self.sha256))
        self.assertIsNotNone(self.disk.head(self.realm, self.sha256))

    def test_fleet_realm_cannot_skip_the_policy_by_leaving_out_its_ledger(self) -> None:
        with self.assertRaises(backends.MediaRejectedError) as unnamed:
            self.disk.ingest(self.realm, io.BytesIO(self.proof), declared_mime="image/png", expected_sha256=self.sha256)
        self.assertEqual((unnamed.exception.status, unnamed.exception.code), (400, "ledger_required"))
        self.catalog.sync_manifest(OTHER_LEDGER, [backends.ManifestEntry(self.sha256, len(self.proof), "screenshot")])
        self.catalog.set_auto_upload(OTHER_LEDGER, True)
        with self.assertRaises(backends.MediaRejectedError) as borrowed:
            self.disk.ingest(
                self.realm,
                io.BytesIO(self.proof),
                declared_mime="image/png",
                expected_sha256=self.sha256,
                fleet=backends.FleetUpload(OTHER_LEDGER),
            )
        self.assertEqual((borrowed.exception.status, borrowed.exception.code), (403, "ledger_mismatch"))
        self.assertIsNone(self.disk.head(self.realm, self.sha256))
        self.assertEqual(self.catalog.proof_status(LEDGER, self.sha256).state, "fetch_on_demand")

    def test_only_the_owning_fleet_settles_a_fetch_request(self) -> None:
        self.catalog.request_fetch(LEDGER, self.sha256, "request-5")
        wanted = backends.FleetUpload(LEDGER, "request-5")
        with self.assertRaises(backends.MediaRejectedError) as refused:
            self.disk.ingest(
                REALM_A, io.BytesIO(self.proof), declared_mime="image/png", expected_sha256=self.sha256, fleet=wanted
            )
        self.assertEqual(refused.exception.code, "ledger_mismatch")
        self.assertIsNone(self.disk.head(REALM_A, self.sha256))
        info = backends.BlobInfo(self.sha256, "image/png", len(self.proof), "s3")
        for realm in (REALM_A, backends.fleet_realm(OTHER_LEDGER)):
            self.catalog.begin_remote(realm, info, backends.object_key(realm, self.sha256), wanted)
            self.catalog.complete_remote(realm, self.sha256)
        self.assertEqual(self.catalog.fetch_state("request-5"), "requested")
        self.assertEqual(self.catalog.proof_status(LEDGER, self.sha256).state, "fetch_on_demand")
        self.upload("request-5")
        self.assertEqual(self.catalog.fetch_state("request-5"), "stored")


class CatalogStartupTests(unittest.TestCase):
    def test_sixteen_processes_can_create_the_catalog_at_once(self) -> None:
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(SERVER_ROOT)}
        for attempt in range(5):
            root = pathlib.Path(tempfile.mkdtemp(prefix="qd-media-test-"))
            self.addCleanup(shutil.rmtree, root, True)
            command = [sys.executable, "-B", "-c", FIRST_BOOT, str(root / "state.db"), str(time.time() + 0.4)]
            openers = [subprocess.Popen(command, env=env, stderr=subprocess.PIPE) for _ in range(16)]
            outcomes = [(opener.communicate()[1], opener.returncode) for opener in openers]
            with self.subTest(attempt=attempt):
                self.assertEqual([stderr.decode().splitlines()[-1:] for stderr, code in outcomes if code], [])


class DiskBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog, self.disk, self.root = workspace(self)

    def ingest(self, data: bytes, mime: str | None, realm: str = REALM_A) -> backends.BlobInfo:
        return self.disk.ingest(realm, io.BytesIO(data), declared_mime=mime)

    def body(self, response: backends.MediaResponse) -> bytes:
        return b"".join(response.body)

    def test_ingest_strips_metadata_and_addresses_the_stored_bytes(self) -> None:
        original = sample_media.png(32, 32, 5)
        info = self.ingest(original, "image/png")
        stored = self.body(self.disk.serve(REALM_A, info.sha256))
        self.assertNotEqual(info.sha256, digest(original))
        self.assertEqual(info.sha256, digest(stored))
        self.assertEqual(stored, exif_clean.strip_png(original))
        self.assertEqual(info, backends.BlobInfo(info.sha256, "image/png", len(stored), "disk"))
        self.assertEqual(list((self.root / "media" / "tmp").iterdir()), [])

    def test_hash_pinned_upload_must_already_be_clean(self) -> None:
        original = sample_media.png(32, 32, 6)
        cleaned = exif_clean.strip_png(original)
        with self.assertRaises(backends.MediaRejectedError) as dirty:
            self.disk.ingest(REALM_A, io.BytesIO(original), declared_mime="image/png", expected_sha256=digest(original))
        self.assertEqual(dirty.exception.code, "metadata_not_stripped")
        with self.assertRaises(backends.MediaRejectedError) as wrong:
            self.disk.ingest(REALM_A, io.BytesIO(cleaned), declared_mime="image/png", expected_sha256=digest(b"x"))
        self.assertEqual(wrong.exception.code, "sha256_mismatch")
        info = self.disk.ingest(
            REALM_A, io.BytesIO(cleaned), declared_mime="image/png", expected_sha256=digest(cleaned)
        )
        self.assertEqual(info.sha256, digest(cleaned))

    def test_spoofed_malformed_empty_and_oversized_uploads_are_refused(self) -> None:
        png = sample_media.png(8, 8, 1)
        small = backends.DiskStreamingMediaBackend(self.catalog, self.root / "small", max_bytes=1024)
        cases = (
            (self.disk, sample_media.html_proof(512, 1), "image/png", 415, "media_spoofed"),
            (self.disk, png[:-20], "image/png", 422, "media_malformed"),
            (self.disk, b"", "text/plain", 400, "media_empty"),
            (small, bytes(200_000), None, 413, "media_too_large"),
        )
        for backend, data, mime, status, code in cases:
            with self.subTest(code=code), self.assertRaises(backends.MediaRejectedError) as refused:
                backend.ingest(REALM_A, io.BytesIO(data), declared_mime=mime)
            self.assertEqual((refused.exception.status, refused.exception.code), (status, code))
        self.assertEqual(list((self.root / "media" / "tmp").iterdir()), [])

    def test_full_response_carries_the_inert_security_headers(self) -> None:
        html = sample_media.html_proof(4096, 1)
        info = self.ingest(html, "text/html")
        response = self.disk.serve(REALM_A, info.sha256)
        headers = dict(response.headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.body(response), html)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(headers["Content-Disposition"], "inline")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(
            headers["Content-Security-Policy"],
            "sandbox; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; script-src 'none'; "
            "connect-src 'none'; form-action 'none'; frame-ancestors 'self'",
        )
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        self.assertEqual(headers["Content-Length"], str(len(html)))
        self.assertEqual(headers["ETag"], f'"{info.sha256}"')

    def test_html_shown_inline_cannot_open_a_connection_and_a_download_is_byte_exact(self) -> None:
        html = (
            b'<!doctype html><html><head><meta charset="utf-8">'
            b'<LINK rel="preconnect" href="https://example.test"><base href="https://example.test/">'
            b'<meta content="0;url=https://example.test/" http-equiv="refresh">'
            b'<meta name="viewport" content="width=device-width"></head><body>proof</body></html>'
        )
        info = self.ingest(html, "text/html")
        self.assertEqual((info.sha256, info.size_bytes), (digest(html), len(html)))
        response = self.disk.serve(REALM_A, info.sha256)
        shown = self.body(response)
        self.assertEqual((response.status, dict(response.headers)["Content-Length"]), (200, str(len(html))))
        self.assertEqual(shown, exif_clean.inert_html(html))
        self.assertNotRegex(shown, rb"(?i)<(link|base)[\s/>]")
        self.assertNotRegex(shown, rb"(?i)<meta[^>]*http-equiv")
        self.assertIn(b'<meta name="viewport" content="width=device-width"></head><body>proof</body>', shown)
        part = self.disk.serve(REALM_A, info.sha256, range_header="bytes=50-80")
        self.assertEqual((part.status, self.body(part)), (206, shown[50:81]))
        self.assertEqual(self.body(self.disk.serve(REALM_A, info.sha256, download=True)), html)
        with self.assertRaises(backends.MediaDeniedError):
            self.disk.serve(REALM_B, info.sha256)

    def test_downloads_and_unknown_types_are_attachments(self) -> None:
        bundle = self.ingest(sample_media.bundle(2048, 1), "application/gzip")
        picture = self.ingest(sample_media.png(8, 8, 1, metadata=False), "image/png")
        forced = dict(self.disk.serve(REALM_A, bundle.sha256).headers)
        self.assertEqual(forced["Content-Type"], "application/octet-stream")
        self.assertEqual(forced["Content-Disposition"], f'attachment; filename="{bundle.sha256[:16]}.gz"')
        self.assertEqual(dict(self.disk.serve(REALM_A, picture.sha256).headers)["Content-Type"], "image/png")
        download = dict(self.disk.serve(REALM_A, picture.sha256, download=True).headers)
        self.assertEqual(download["Content-Type"], "application/octet-stream")
        self.assertEqual(download["Content-Disposition"], f'attachment; filename="{picture.sha256[:16]}.png"')
        self.assertEqual(self.disk.ticket(REALM_A, picture.sha256).url, f"/captain/media/{picture.sha256}?download=1")

    def test_byte_ranges(self) -> None:
        video = sample_media.webm(300_000, 9)
        info = self.ingest(video, "video/webm")
        size = len(video)
        cases = (
            ("bytes=0-99", 206, f"bytes 0-99/{size}", video[:100]),
            ("bytes=65530-65545", 206, f"bytes 65530-65545/{size}", video[65530:65546]),
            (f"bytes={size - 10}-", 206, f"bytes {size - 10}-{size - 1}/{size}", video[-10:]),
            ("bytes=-50", 206, f"bytes {size - 50}-{size - 1}/{size}", video[-50:]),
            (f"bytes=100-{size + 500}", 206, f"bytes 100-{size - 1}/{size}", video[100:]),
            (f"bytes={size}-", 416, f"bytes */{size}", b""),
            ("bytes=-0", 416, f"bytes */{size}", b""),
            ("bytes=0-1,5-6", 200, None, video),
            ("bytes=9-3", 200, None, video),
            ("items=0-5", 200, None, video),
            ("BYTES=0-99", 206, f"bytes 0-99/{size}", video[:100]),
            ("Bytes=-50", 206, f"bytes {size - 50}-{size - 1}/{size}", video[-50:]),
            (f"bytes=0-{'9' * 5000}", 206, f"bytes 0-{size - 1}/{size}", video),
            (f"bytes=-{'9' * 5000}", 206, f"bytes 0-{size - 1}/{size}", video),
            (f"bytes={'0' * 5000}-", 206, f"bytes 0-{size - 1}/{size}", video),
            (f"bytes={'0' * 4999}1-", 206, f"bytes 1-{size - 1}/{size}", video[1:]),
            (f"bytes={'9' * 5000}-", 416, f"bytes */{size}", b""),
            (f"bytes={'9' * 5000}-{'9' * 4999}", 200, None, video),
            ("bytes=\u0660-\u0665", 200, None, video),
        )
        for header, status, content_range, expected in cases:
            with self.subTest(header=header):
                response = self.disk.serve(REALM_A, info.sha256, range_header=header)
                headers = dict(response.headers)
                self.assertEqual(response.status, status)
                self.assertEqual(headers.get("Content-Range"), content_range)
                self.assertEqual(self.body(response), expected)
                self.assertEqual(headers["Content-Length"], str(len(expected)))
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_every_range_request_checks_the_grant(self) -> None:
        info = self.ingest(sample_media.webm(200_000, 2), "video/webm")
        self.assertEqual(self.disk.serve(REALM_A, info.sha256, range_header="bytes=0-9").status, 206)
        self.catalog.revoke(REALM_A, info.sha256)
        with self.assertRaises(backends.MediaDeniedError):
            self.disk.serve(REALM_A, info.sha256, range_header="bytes=0-9")

    def test_revocation_cuts_a_stream_within_one_megabyte(self) -> None:
        data = sample_media.bundle(3 * 1024 * 1024, 4)
        info = self.ingest(data, "application/gzip")
        stream = self.disk.serve(REALM_A, info.sha256).body
        received = len(next(stream))
        self.catalog.revoke(REALM_A, info.sha256)
        received += sum(len(chunk) for chunk in stream)
        self.assertLess(received, len(data))
        self.assertLessEqual(received, backends.REVOCATION_RECHECK_BYTES)

    def test_realms_are_isolated_until_they_prove_possession(self) -> None:
        data = sample_media.bundle(4096, 8)
        info = self.ingest(data, "application/gzip")
        self.assertIsNone(self.disk.head(REALM_B, info.sha256))
        for attempt in (info.sha256, digest(b"never uploaded")):
            with self.subTest(attempt=attempt), self.assertRaises(backends.MediaDeniedError) as denied:
                self.disk.serve(REALM_B, attempt)
            self.assertEqual(
                (denied.exception.status, denied.exception.message), (403, "Media is not available to this realm")
            )
        self.assertEqual(self.ingest(data, "application/gzip", REALM_B), info)
        self.assertEqual(self.body(self.disk.serve(REALM_B, info.sha256)), data)

    def test_missing_blob_file_reports_storage_unavailable(self) -> None:
        info = self.ingest(sample_media.bundle(4096, 3), "application/gzip")
        shutil.rmtree(self.root / "media" / "blobs")
        with self.assertRaises(backends.MediaUnavailableError) as down:
            self.disk.serve(REALM_A, info.sha256)
        self.assertEqual((down.exception.status, down.exception.message), (503, "Media storage unavailable"))
        self.assertEqual(self.disk.head(REALM_A, info.sha256), info)

    def test_each_realm_is_served_the_type_it_declared_itself(self) -> None:
        for first, second in (("text/html", "text/plain"), ("text/plain", "text/html")):
            with self.subTest(first=first):
                notes = f"notes first declared as {first}\n".encode()
                sha256 = digest(notes)
                self.assertEqual(self.ingest(notes, first).mime, first)
                self.assertEqual(self.ingest(notes, second, REALM_B).mime, second)
                self.catalog.share(REALM_A, "seat:bot-c", sha256)
                for realm, mime in ((REALM_A, first), (REALM_B, second), ("seat:bot-c", first)):
                    self.assertEqual(self.disk.head(realm, sha256), backends.BlobInfo(sha256, mime, len(notes), "disk"))
                    served = dict(self.disk.serve(realm, sha256).headers)
                    self.assertEqual(served["Content-Type"], f"{mime}; charset=utf-8")

    def test_spool_files_left_by_a_crash_are_swept(self) -> None:
        spool = self.root / "media" / "tmp"
        crashed, running = spool / "crashed-upload", spool / "running-upload"
        for leftover in (crashed, running):
            leftover.write_bytes(b"partial upload")
        hour_ago = time.time() - 3600
        os.utime(crashed, (hour_ago, hour_ago))
        backends.DiskStreamingMediaBackend(self.catalog, self.root / "media")
        self.assertEqual(list(spool.iterdir()), [running])
        impatient = backends.DiskStreamingMediaBackend(self.catalog, self.root / "media", stale_spool_s=0.05)
        time.sleep(0.1)
        impatient.ingest(REALM_A, io.BytesIO(sample_media.bundle(1024, 6)), declared_mime="application/gzip")
        self.assertEqual(list(spool.iterdir()), [])


class HttpAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog, self.disk, self.root = workspace(self)
        self.port, self.tokens = start_site(self, self.disk, self.catalog)
        self.video = sample_media.webm(400_000, 11)
        created = call(
            self.port,
            self.tokens[REALM_A],
            "POST",
            "/bot/media",
            headers={"Content-Type": "video/webm"},
            body=self.video,
        )
        self.assertEqual(created.status, 201)
        self.sha256 = str(json.loads(created.body)["sha256"])

    def test_owner_streams_ranges_over_http(self) -> None:
        token = self.tokens[REALM_A]
        part = call(self.port, token, "GET", f"/captain/media/{self.sha256}", headers={"Range": "bytes=1000-1999"})
        self.assertEqual(part.status, 206)
        self.assertEqual(part.body, self.video[1000:2000])
        self.assertEqual(part.headers["content-range"], f"bytes 1000-1999/{len(self.video)}")
        self.assertEqual(part.headers["x-content-type-options"], "nosniff")
        self.assertEqual(part.headers["content-security-policy"], backends.HTML_CSP)
        head = call(self.port, token, "HEAD", f"/bot/media/{self.sha256}")
        self.assertEqual((head.status, head.headers["content-length"], head.body), (200, str(len(self.video)), b""))
        ticket = json.loads(call(self.port, token, "GET", f"/captain/media/{self.sha256}/ticket").body)
        self.assertEqual((ticket["sha256"], ticket["size_bytes"]), (self.sha256, len(self.video)))

    def test_head_answers_from_the_catalog_without_opening_the_file(self) -> None:
        token = self.tokens[REALM_A]
        path = f"/captain/media/{self.sha256}"
        shutil.rmtree(self.root / "media" / "blobs")
        self.assertEqual(call(self.port, token, "GET", path).status, 503)
        head = call(self.port, token, "HEAD", path)
        self.assertEqual((head.status, head.body), (200, b""))
        self.assertEqual(
            (head.headers["content-length"], head.headers["content-type"], head.headers["content-disposition"]),
            (str(len(self.video)), "video/webm", "inline"),
        )
        saved = call(self.port, token, "HEAD", f"{path}?download=1")
        self.assertTrue(saved.headers["content-disposition"].startswith("attachment; filename="))

    def test_head_of_a_remote_object_is_not_redirected(self) -> None:
        presigner = sigv4.S3Presigner(
            sigv4.Credentials("qdtest-offline", secrets.token_hex(20)),
            sigv4.Endpoint("https", "objects.example.test", "auto"),
            BUCKET,
        )
        remote = backends.S3PresignedMediaBackend(self.catalog, presigner, self.disk)
        port, tokens = start_site(self, remote, self.catalog)
        clip = sample_media.webm(50_000, 12)
        remote.begin_upload(backends.UploadIntent(REALM_B, digest(clip), len(clip), "video/webm"))
        remote.complete_upload(REALM_B, digest(clip))
        path = f"/captain/media/{digest(clip)}"
        self.assertEqual(call(port, tokens[REALM_B], "GET", path).status, 307)
        head = call(port, tokens[REALM_B], "HEAD", path)
        self.assertEqual((head.status, head.headers["content-length"]), (200, str(len(clip))))
        self.assertEqual(head.headers["content-type"], "video/webm")
        self.assertNotIn("location", head.headers)

    def test_other_realm_cannot_tell_a_foreign_blob_from_a_missing_one(self) -> None:
        token = self.tokens[REALM_B]
        missing = digest(b"never uploaded")
        probes = (
            ("GET", "/captain/media/{}", None, 403),
            ("GET", "/captain/media/{}", {"Range": "bytes=0-99"}, 403),
            ("HEAD", "/captain/media/{}", None, 403),
            ("GET", "/captain/media/{}?download=1", None, 403),
            ("GET", "/captain/media/{}/ticket", None, 403),
            ("HEAD", "/bot/media/{}", None, 404),
            ("POST", "/bot/media/{}/complete", None, 403),
        )
        for method, path, headers, status in probes:
            with self.subTest(method=method, path=path, headers=headers):
                foreign = call(self.port, token, method, path.format(self.sha256), headers=headers)
                absent = call(self.port, token, method, path.format(missing), headers=headers)
                self.assertEqual(foreign.status, status)
                self.assertEqual(comparable(foreign), comparable(absent))

    def test_revoked_grant_is_refused_on_the_next_range_request(self) -> None:
        token = self.tokens[REALM_A]
        path = f"/captain/media/{self.sha256}"
        self.assertEqual(call(self.port, token, "GET", path, headers={"Range": "bytes=0-9"}).status, 206)
        self.catalog.revoke(REALM_A, self.sha256)
        self.assertEqual(call(self.port, token, "GET", path, headers={"Range": "bytes=10-19"}).status, 403)

    def test_unauthenticated_and_unknown_requests_are_refused(self) -> None:
        anonymous = sigv4.send("GET", f"http://127.0.0.1:{self.port}/captain/media/{self.sha256}")
        self.assertEqual(anonymous.status, 401)
        self.assertEqual(call(self.port, "wrong", "GET", f"/captain/media/{self.sha256}").status, 401)
        self.assertEqual(call(self.port, self.tokens[REALM_A], "GET", "/captain/unknown").status, 404)
        self.assertEqual(call(self.port, self.tokens[REALM_A], "POST", "/bot/media", body=b"").status, 413)

    def test_storage_fault_degrades_media_and_leaves_state_routes_working(self) -> None:
        token = self.tokens[REALM_A]
        self.catalog.sync_manifest(LEDGER, [backends.ManifestEntry(self.sha256, len(self.video), "clip")])
        shutil.rmtree(self.root / "media" / "blobs")
        down = call(self.port, token, "GET", f"/captain/media/{self.sha256}")
        self.assertEqual(down.status, 503)
        self.assertEqual(down.headers["retry-after"], "5")
        self.assertEqual(json.loads(down.body)["message"], "Media storage unavailable")
        proofs = call(self.port, self.tokens[backends.CAPTAIN_REALM], "GET", f"/captain/api/proofs?ledger={LEDGER}")
        self.assertEqual(proofs.status, 200)
        self.assertEqual(json.loads(proofs.body)["proofs"][0]["state"], "fetch_on_demand")
        self.assertEqual(call(self.port, token, "GET", "/captain/api/meta").status, 200)

    def test_upload_without_a_declared_type_is_sniffed(self) -> None:
        bundle = sample_media.bundle(2048, 5)
        created = call(self.port, self.tokens[REALM_A], "POST", "/bot/media", body=bundle)
        self.assertEqual((created.status, json.loads(created.body)["mime"]), (201, "application/gzip"))

    def test_fleet_uploads_follow_the_opt_in_policy_over_http(self) -> None:
        token = self.tokens[backends.fleet_realm(LEDGER)]
        proof = sample_media.png(16, 16, 3, metadata=False)
        sha256 = digest(proof)
        self.catalog.sync_manifest(LEDGER, [backends.ManifestEntry(sha256, len(proof), "screenshot")])
        path = f"/bot/media?sha256={sha256}&ledger={LEDGER}"
        refused = call(self.port, token, "POST", path, headers={"Content-Type": "image/png"}, body=proof)
        self.assertEqual((refused.status, json.loads(refused.body)["error"]), (409, "fetch_on_demand"))
        self.catalog.request_fetch(LEDGER, sha256, "request-9")
        fetched = call(
            self.port, token, "POST", f"{path}&request_key=request-9", headers={"Content-Type": "image/png"}, body=proof
        )
        self.assertEqual(fetched.status, 201)
        self.assertEqual(self.catalog.fetch_state("request-9"), "stored")

    def test_fleet_upload_must_name_its_own_ledger_over_http(self) -> None:
        fleet = backends.fleet_realm(LEDGER)
        proof = sample_media.png(16, 16, 4, metadata=False)
        sha256 = digest(proof)
        self.catalog.sync_manifest(LEDGER, [backends.ManifestEntry(sha256, len(proof), "screenshot")])
        self.catalog.request_fetch(LEDGER, sha256, "request-10")
        attempts = (
            (fleet, f"?sha256={sha256}", 400, "ledger_required"),
            (fleet, f"?sha256={sha256}&ledger={OTHER_LEDGER}&request_key=request-10", 403, "ledger_mismatch"),
            (REALM_A, f"?sha256={sha256}&ledger={LEDGER}&request_key=request-10", 403, "ledger_mismatch"),
        )
        for realm, query, status, code in attempts:
            with self.subTest(realm=realm, code=code):
                refused = call(
                    self.port,
                    self.tokens[realm],
                    "POST",
                    f"/bot/media{query}",
                    headers={"Content-Type": "image/png"},
                    body=proof,
                )
                self.assertEqual((refused.status, json.loads(refused.body)["error"]), (status, code))
        plan = json.dumps({"sha256": sha256, "size": len(proof), "mime": "image/png"}).encode()
        unnamed = call(self.port, self.tokens[fleet], "POST", "/bot/media/plan", body=plan)
        self.assertEqual((unnamed.status, json.loads(unnamed.body)["error"]), (400, "ledger_required"))
        self.assertEqual(self.catalog.fetch_state("request-10"), "requested")
        self.assertEqual(self.catalog.proof_status(LEDGER, sha256).state, "fetch_on_demand")

    def test_proof_list_is_for_the_captain_and_the_owning_fleet_only(self) -> None:
        fleet = backends.fleet_realm(LEDGER)
        self.catalog.sync_manifest(LEDGER, [backends.ManifestEntry(self.sha256, len(self.video), "clip")])
        path = f"/captain/api/proofs?ledger={LEDGER}"
        for realm in (backends.CAPTAIN_REALM, fleet):
            with self.subTest(realm=realm):
                listed = call(self.port, self.tokens[realm], "GET", path)
                self.assertEqual((listed.status, len(json.loads(listed.body)["proofs"])), (200, 1))
        foreign = call(self.port, self.tokens[REALM_B], "GET", path)
        absent = call(self.port, self.tokens[REALM_B], "GET", f"/captain/api/proofs?ledger={OTHER_LEDGER}")
        self.assertEqual((foreign.status, json.loads(foreign.body)["error"]), (403, "media_forbidden"))
        self.assertEqual(comparable(foreign), comparable(absent))
        self.assertEqual(
            call(self.port, self.tokens[fleet], "GET", f"/captain/api/proofs?ledger={OTHER_LEDGER}").status, 403
        )

    def test_head_and_get_show_a_realm_its_own_declared_type(self) -> None:
        notes = b"notes that two realms upload\n"
        declared = ((REALM_A, "text/html"), (REALM_B, "text/plain"))
        for realm, mime in declared:
            created = call(
                self.port, self.tokens[realm], "POST", "/bot/media", headers={"Content-Type": mime}, body=notes
            )
            self.assertEqual((created.status, json.loads(created.body)["mime"]), (201, mime))
        for realm, mime in declared:
            with self.subTest(realm=realm):
                head = call(self.port, self.tokens[realm], "HEAD", f"/bot/media/{digest(notes)}")
                self.assertEqual((head.status, head.headers["content-type"]), (200, mime))
                read = call(self.port, self.tokens[realm], "GET", f"/captain/media/{digest(notes)}")
                self.assertEqual((read.status, read.headers["content-type"]), (200, f"{mime}; charset=utf-8"))

    def test_malformed_upload_plans_are_refused_without_a_server_error(self) -> None:
        token = self.tokens[REALM_A]
        template = '{{"sha256":"' + self.sha256 + '","size":{},"mime":"text/html"}}'
        sizes = ("1e400", "-1e400", "Infinity", "-Infinity", "NaN", "1.5", "1e3", "true", '"4096"', "null")
        malformed = [template.format(size).encode() for size in sizes]
        malformed += [b"[" * 8000, b'{"a":' * 3000, b"\xff\xfe", b'"plan"', b"[]"]
        for body in malformed:
            with self.subTest(body=body[:64]):
                refused = call(self.port, token, "POST", "/bot/media/plan", body=body)
                self.assertEqual((refused.status, json.loads(refused.body)["error"]), (400, "plan_malformed"))
        oversized = call(self.port, token, "POST", "/bot/media/plan", body=b"[" * 20_000)
        self.assertEqual((oversized.status, json.loads(oversized.body)["error"]), (413, "media_too_large"))
        with self.assertRaises(backends.MediaRejectedError) as nested:
            httpd.plan_intent(REALM_A, b"[" * 100_000)
        self.assertEqual(nested.exception.code, "plan_malformed")
        accepted = call(self.port, token, "POST", "/bot/media/plan", body=template.format(4096).encode())
        self.assertEqual((accepted.status, json.loads(accepted.body)["mode"]), (200, "direct"))

    def test_content_length_must_be_sent_once_as_ascii_digits(self) -> None:
        token = self.tokens[REALM_B]
        bundle = sample_media.bundle(2048, 13)
        exact = str(len(bundle))
        for lengths in (("1_0",), ("+10",), ("\xa010",), ("10 ",), (exact, exact), (exact, "10")):
            with self.subTest(lengths=lengths):
                status, refused = upload_with_lengths(self.port, token, lengths, bundle)
                self.assertEqual((status, refused["error"]), (400, "bad_content_length"))
        status, oversized = upload_with_lengths(self.port, token, ("9" * 5000,), bundle)
        self.assertEqual((status, oversized["error"]), (413, "media_too_large"))
        self.assertEqual(call(self.port, token, "HEAD", f"/bot/media/{digest(bundle)}").status, 404)
        self.assertEqual(list((self.root / "media" / "tmp").iterdir()), [])
        status, stored = upload_with_lengths(self.port, token, (exact,), bundle)
        self.assertEqual((status, stored["sha256"]), (201, digest(bundle)))

    def test_truncated_upload_is_refused_and_leaves_nothing_behind(self) -> None:
        token = self.tokens[REALM_A]
        bundle = sample_media.bundle(8192, 12)
        sent = bundle[: len(bundle) // 2]
        head = (
            f"POST /bot/media HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {token}\r\n"
            f"Content-Length: {len(bundle)}\r\n\r\n"
        ).encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as client:
            client.sendall(head + sent)
            client.shutdown(socket.SHUT_WR)
            answer = b"".join(iter(lambda: client.recv(65536), b""))
        self.assertEqual(answer.split(b" ", 2)[1], b"400")
        self.assertIn(b'"error":"incomplete_upload"', answer)
        self.assertEqual(call(self.port, token, "HEAD", f"/bot/media/{digest(sent)}").status, 404)
        self.assertEqual(list((self.root / "media" / "tmp").iterdir()), [])


class S3BackendZeroEgressTests(unittest.TestCase):
    def setUp(self) -> None:
        blocked = mock.patch.object(socket.socket, "connect", side_effect=AssertionError("qd-web opened a socket"))
        blocked.start()
        self.addCleanup(blocked.stop)
        self.catalog, self.inline, _ = workspace(self)
        credentials = sigv4.Credentials("qdtest-offline", secrets.token_hex(20))
        endpoint = sigv4.Endpoint("https", "objects.example.test", "auto")
        self.presigner = sigv4.S3Presigner(credentials, endpoint, BUCKET)
        self.backend = backends.S3PresignedMediaBackend(self.catalog, self.presigner, self.inline)
        self.video = sample_media.webm(100_000, 1)
        self.sha256 = digest(self.video)

    def plan(self, realm: str, mime: str = "video/webm") -> backends.UploadPlan:
        return self.backend.begin_upload(backends.UploadIntent(realm, self.sha256, len(self.video), mime))

    def location(self, realm: str, *, download: bool = False) -> urllib.parse.SplitResult:
        response = self.backend.serve(realm, self.sha256, download=download)
        self.assertEqual(response.status, 307)
        self.assertEqual(dict(response.headers)["Cache-Control"], "private, no-store")
        return urllib.parse.urlsplit(dict(response.headers)["Location"])

    def test_upload_plan_is_a_short_lived_put_bound_to_the_content(self) -> None:
        plan = self.plan(REALM_A)
        url = urllib.parse.urlsplit(required(plan.url))
        query = dict(urllib.parse.parse_qsl(url.query))
        self.assertEqual((plan.mode, plan.expires_in_s, query["X-Amz-Expires"]), ("presigned", 60, "60"))
        self.assertEqual(url.netloc, "objects.example.test")
        self.assertEqual(url.path, f"/{BUCKET}/{backends.object_key(REALM_A, self.sha256)}")
        self.assertEqual(plan.headers["content-length"], str(len(self.video)))
        self.assertEqual(plan.headers["content-type"], "video/webm")
        self.assertEqual(base64.b64decode(plan.headers["x-amz-checksum-sha256"]).hex(), self.sha256)

    def test_a_picture_that_must_be_cleaned_never_gets_an_upload_url(self) -> None:
        for mime in ("image/jpeg", "image/png", "image/webp", "IMAGE/JPEG; q=1"):
            for size in (len(self.video), backends.INLINE_MAX_BYTES + 1, backends.MAX_OBJECT_BYTES):
                intent = backends.UploadIntent(REALM_A, self.sha256, size, mime, clean=True)
                with self.subTest(mime=mime, size=size):
                    self.assertEqual(self.backend.begin_upload(intent), backends.UploadPlan("direct"))
        self.assertIsNone(self.catalog.planned_remote(REALM_A, self.sha256))
        with self.assertRaises(backends.MediaRejectedError):
            self.backend.begin_upload(
                backends.UploadIntent(REALM_A, self.sha256, backends.MAX_OBJECT_BYTES + 1, "image/jpeg", clean=True)
            )
        for mime in ("image/gif", "video/webm"):
            intent = backends.UploadIntent(REALM_A, self.sha256, len(self.video), mime, clean=True)
            self.assertEqual(self.backend.begin_upload(intent).mode, "presigned")
        self.assertEqual(self.plan(REALM_B, "image/jpeg").mode, "presigned")

    def test_completion_asks_the_store_when_a_probe_is_given(self) -> None:
        asked: list[str] = []
        answer: list[sigv4.HttpResult | Exception] = []

        def probe(key: str) -> sigv4.HttpResult:
            asked.append(key)
            current = answer[0]
            if isinstance(current, Exception):
                raise current
            return current

        checked = backends.S3PresignedMediaBackend(self.catalog, self.presigner, self.inline, probe=probe)
        with self.assertRaises(backends.MediaDeniedError):
            checked.complete_upload(REALM_A, self.sha256)
        self.assertEqual(asked, [])
        self.plan(REALM_A)
        checksum = base64.b64encode(bytes.fromhex(self.sha256)).decode()
        size = str(len(self.video))
        matching = {"content-length": size, "x-amz-checksum-sha256": checksum}
        refused = (
            sigv4.HttpResult(404, {}, b""),
            sigv4.HttpResult(403, matching, b""),
            sigv4.HttpResult(200, {"content-length": "1", "x-amz-checksum-sha256": checksum}, b""),
            sigv4.HttpResult(200, {"content-length": size}, b""),
            sigv4.HttpResult(200, {"content-length": size, "x-amz-checksum-sha256": checksum[::-1]}, b""),
        )
        for result in refused:
            answer[:] = [result]
            with self.subTest(result=result), self.assertRaises(backends.MediaRejectedError) as raised:
                checked.complete_upload(REALM_A, self.sha256)
            self.assertEqual((raised.exception.status, raised.exception.code), (409, "upload_not_stored"))
        for fault in (sigv4.HttpResult(503, matching, b""), ConnectionRefusedError(), http.client.IncompleteRead(b"")):
            answer[:] = [fault]
            with self.subTest(fault=fault), self.assertRaises(backends.MediaUnavailableError):
                checked.complete_upload(REALM_A, self.sha256)
        self.assertIsNone(checked.head(REALM_A, self.sha256))
        answer[:] = [sigv4.HttpResult(200, matching, b"")]
        self.assertEqual(checked.complete_upload(REALM_A, self.sha256).size_bytes, len(self.video))
        self.assertEqual(set(asked), {backends.object_key(REALM_A, self.sha256)})

    def test_grant_appears_only_after_completion_and_stays_in_the_realm(self) -> None:
        self.plan(REALM_A)
        self.assertIsNone(self.backend.head(REALM_A, self.sha256))
        with self.assertRaises(backends.MediaDeniedError):
            self.backend.serve(REALM_A, self.sha256)
        info = self.backend.complete_upload(REALM_A, self.sha256)
        self.assertEqual(info, backends.BlobInfo(self.sha256, "video/webm", len(self.video), "s3"))
        self.assertEqual(self.backend.head(REALM_A, self.sha256), info)
        self.assertIsNone(self.backend.head(REALM_B, self.sha256))
        for attempt in (self.sha256, digest(b"never uploaded")):
            with self.subTest(attempt=attempt), self.assertRaises(backends.MediaDeniedError):
                self.backend.serve(REALM_B, attempt)
            with self.subTest(ticket=attempt), self.assertRaises(backends.MediaDeniedError):
                self.backend.ticket(REALM_B, attempt)
            with self.subTest(complete=attempt), self.assertRaises(backends.MediaDeniedError):
                self.backend.complete_upload(REALM_B, attempt)

    def test_second_realm_gets_its_own_object_and_no_existence_signal(self) -> None:
        self.plan(REALM_A)
        self.backend.complete_upload(REALM_A, self.sha256)
        first = urllib.parse.urlsplit(required(self.plan(REALM_A).url)).path
        other_plan = self.plan(REALM_B)
        other = urllib.parse.urlsplit(required(other_plan.url)).path
        self.assertEqual(other_plan.mode, "presigned")
        self.assertNotEqual(first, other)
        self.backend.complete_upload(REALM_B, self.sha256)
        self.assertEqual(self.location(REALM_B).path, other)
        self.assertEqual(self.location(REALM_A).path, first)

    def test_redirect_forces_an_inert_type_or_an_attachment(self) -> None:
        self.plan(REALM_A)
        self.backend.complete_upload(REALM_A, self.sha256)
        inline = dict(urllib.parse.parse_qsl(self.location(REALM_A).query))
        self.assertEqual(
            (inline["response-content-type"], inline["response-content-disposition"]), ("video/webm", "inline")
        )
        download = dict(urllib.parse.parse_qsl(self.location(REALM_A, download=True).query))
        self.assertEqual(download["response-content-type"], "application/octet-stream")
        self.assertTrue(download["response-content-disposition"].startswith("attachment; filename="))
        ticket = self.backend.ticket(REALM_A, self.sha256)
        self.assertIn("response-content-disposition=attachment", ticket.url)
        self.assertEqual((ticket.sha256, ticket.size_bytes, ticket.expires_in_s), (self.sha256, len(self.video), 300))
        self.assertEqual((inline["X-Amz-Expires"], download["X-Amz-Expires"]), ("300", "300"))
        self.assertIn("X-Amz-Expires=300&", ticket.url)
        self.plan(REALM_B, "application/gzip")
        self.backend.complete_upload(REALM_B, self.sha256)
        bundle = dict(urllib.parse.parse_qsl(self.location(REALM_B).query))
        self.assertEqual(bundle["response-content-type"], "application/octet-stream")

    def test_html_never_gets_a_presigned_url(self) -> None:
        html = sample_media.html_proof(50_000, 1)
        intent = backends.UploadIntent(REALM_A, digest(html), len(html), "text/html")
        self.assertEqual(self.backend.begin_upload(intent), backends.UploadPlan("direct"))
        info = self.backend.ingest(REALM_A, io.BytesIO(html), declared_mime="text/html", expected_sha256=digest(html))
        response = self.backend.serve(REALM_A, info.sha256)
        headers = dict(response.headers)
        self.assertEqual((response.status, b"".join(response.body)), (200, html))
        self.assertNotIn("Location", headers)
        self.assertEqual(headers["Content-Security-Policy"], backends.HTML_CSP)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.backend.ticket(REALM_A, info.sha256).url, f"/captain/media/{info.sha256}?download=1")
        oversized = backends.UploadIntent(REALM_A, digest(html), backends.INLINE_MAX_BYTES + 1, "text/html")
        with self.assertRaises(backends.MediaRejectedError):
            self.backend.begin_upload(oversized)
        with self.assertRaises(backends.MediaRejectedError):
            self.backend.ingest(REALM_A, io.BytesIO(bytes(backends.INLINE_MAX_BYTES + 1)), declared_mime=None)

    def test_unverified_remote_claim_cannot_unlock_an_inline_blob(self) -> None:
        html = sample_media.html_proof(8192, 2)
        info = self.backend.ingest(REALM_A, io.BytesIO(html), declared_mime="text/html")
        claim = backends.UploadIntent(REALM_B, info.sha256, len(html), "image/png")
        self.assertEqual(self.backend.begin_upload(claim).mode, "presigned")
        self.backend.complete_upload(REALM_B, info.sha256)
        response = self.backend.serve(REALM_B, info.sha256)
        self.assertEqual(response.status, 307)
        self.assertIn(backends.object_key(REALM_B, info.sha256), dict(response.headers)["Location"])
        with self.assertRaises(backends.MediaDeniedError):
            self.inline.serve(REALM_B, info.sha256)
        self.assertEqual(self.backend.serve(REALM_A, info.sha256).status, 200)

    def test_revoked_realm_gets_no_new_urls(self) -> None:
        self.plan(REALM_A)
        self.backend.complete_upload(REALM_A, self.sha256)
        self.catalog.revoke(REALM_A, self.sha256)
        with self.assertRaises(backends.MediaDeniedError):
            self.backend.serve(REALM_A, self.sha256)
        with self.assertRaises(backends.MediaDeniedError):
            self.backend.ticket(REALM_A, self.sha256)

    def test_fleet_plan_follows_the_opt_in_policy(self) -> None:
        self.catalog.sync_manifest(LEDGER, [backends.ManifestEntry(self.sha256, len(self.video), "clip")])
        realm = backends.fleet_realm(LEDGER)
        blocked = backends.UploadIntent(realm, self.sha256, len(self.video), "video/webm", backends.FleetUpload(LEDGER))
        with self.assertRaises(backends.UploadNotOptedInError):
            self.backend.begin_upload(blocked)
        self.catalog.request_fetch(LEDGER, self.sha256, "request-4")
        wanted = backends.FleetUpload(LEDGER, "request-4")
        self.backend.begin_upload(backends.UploadIntent(realm, self.sha256, len(self.video), "video/webm", wanted))
        self.backend.complete_upload(realm, self.sha256)
        self.assertEqual(self.catalog.fetch_state("request-4"), "stored")
        self.assertEqual(self.catalog.proof_status(LEDGER, self.sha256).state, "available")

    def test_a_second_fetch_request_for_a_stored_proof_is_settled_too(self) -> None:
        self.catalog.sync_manifest(LEDGER, [backends.ManifestEntry(self.sha256, len(self.video), "clip")])
        realm = backends.fleet_realm(LEDGER)
        for request_key, mime in (("request-8", "video/webm"), ("request-9", "video/mp4")):
            self.catalog.request_fetch(LEDGER, self.sha256, request_key)
            wanted = backends.FleetUpload(LEDGER, request_key)
            self.backend.begin_upload(backends.UploadIntent(realm, self.sha256, len(self.video), mime, wanted))
            self.backend.complete_upload(realm, self.sha256)
            self.assertEqual(self.catalog.fetch_state(request_key), "stored")
        held = self.backend.head(realm, self.sha256)
        self.assertEqual(None if held is None else held.mime, "video/webm")

    def test_shared_remote_object_points_at_the_source_copy(self) -> None:
        self.plan(REALM_A)
        self.backend.complete_upload(REALM_A, self.sha256)
        self.catalog.share(REALM_A, REALM_B, self.sha256)
        self.assertEqual(self.location(REALM_B).path, self.location(REALM_A).path)

    def test_share_keeps_the_copy_the_target_realm_already_holds(self) -> None:
        captain = backends.CAPTAIN_REALM
        self.plan(REALM_A)
        self.backend.complete_upload(REALM_A, self.sha256)
        self.catalog.share(REALM_A, captain, self.sha256)
        self.plan(REALM_B)
        self.backend.complete_upload(REALM_B, self.sha256)
        self.catalog.share(REALM_B, captain, self.sha256)
        self.assertEqual(self.location(captain).path, self.location(REALM_A).path)
        self.assertNotEqual(self.location(captain).path, self.location(REALM_B).path)
        html = sample_media.html_proof(8192, 3)
        info = self.backend.ingest(REALM_A, io.BytesIO(html), declared_mime="text/html")
        self.catalog.share(REALM_A, captain, info.sha256)
        self.backend.begin_upload(backends.UploadIntent(REALM_B, info.sha256, len(html), "image/png"))
        self.backend.complete_upload(REALM_B, info.sha256)
        self.catalog.share(REALM_B, captain, info.sha256)
        response = self.backend.serve(captain, info.sha256)
        self.assertEqual((response.status, b"".join(response.body)), (200, html))

    def test_fleet_plan_must_name_its_own_ledger(self) -> None:
        realm, other = backends.fleet_realm(LEDGER), backends.fleet_realm(OTHER_LEDGER)
        for ledger_id in (LEDGER, OTHER_LEDGER):
            self.catalog.sync_manifest(ledger_id, [backends.ManifestEntry(self.sha256, len(self.video), "clip")])
        self.catalog.set_auto_upload(OTHER_LEDGER, True)
        self.catalog.request_fetch(LEDGER, self.sha256, "request-7")
        wanted = backends.FleetUpload(LEDGER, "request-7")
        attempts = (
            (realm, None, "ledger_required"),
            (REALM_A, wanted, "ledger_mismatch"),
            (other, wanted, "ledger_mismatch"),
        )
        for uploader, fleet, code in attempts:
            intent = backends.UploadIntent(uploader, self.sha256, len(self.video), "video/webm", fleet)
            with self.subTest(uploader=uploader), self.assertRaises(backends.MediaRejectedError) as refused:
                self.backend.begin_upload(intent)
            self.assertEqual(refused.exception.code, code)
            with self.subTest(completed=uploader), self.assertRaises(backends.MediaDeniedError):
                self.backend.complete_upload(uploader, self.sha256)
        borrowed = backends.FleetUpload(OTHER_LEDGER, "request-7")
        self.backend.begin_upload(backends.UploadIntent(other, self.sha256, len(self.video), "video/webm", borrowed))
        self.backend.complete_upload(other, self.sha256)
        self.assertEqual(self.catalog.fetch_state("request-7"), "requested")
        self.assertEqual(self.catalog.proof_status(LEDGER, self.sha256).state, "fetch_on_demand")
        self.assertEqual(self.catalog.proof_status(OTHER_LEDGER, self.sha256).state, "available")


class LiveMinioTests(unittest.TestCase):
    minio: ClassVar[minio_local.LocalMinio]

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.minio = minio_local.LocalMinio.launch()
        except minio_local.MinioUnavailableError as error:
            raise unittest.SkipTest(f"live MinIO is not available: {error}") from error
        cls.addClassCleanup(cls.minio.remove)
        if cls.minio.client().create_bucket(BUCKET).status != 200:
            raise AssertionError("MinIO refused the test bucket")

    def presigner(
        self, *, ttl_s: int = 60, held_s: int = sigv4.MAX_TTL_S, path_style: bool = True
    ) -> sigv4.S3Presigner:
        endpoint = self.minio.endpoint(path_style=path_style)
        return sigv4.S3Presigner(self.minio.credentials, endpoint, BUCKET, default_ttl_s=ttl_s, max_ttl_s=held_s)

    def backend(
        self, *, held_s: int = sigv4.MAX_TTL_S, verified: bool = False
    ) -> tuple[backends.MediaCatalog, backends.S3PresignedMediaBackend]:
        catalog, inline, _ = workspace(self)
        presigner = self.presigner(ttl_s=min(60, held_s), held_s=held_s)
        probe = None
        if verified:
            probe = functools.partial(
                self.minio.client().request, "HEAD", BUCKET, headers={"x-amz-checksum-mode": "ENABLED"}
            )
        return catalog, backends.S3PresignedMediaBackend(catalog, presigner, inline, probe=probe)

    def upload(self, backend: backends.MediaBackend, realm: str, data: bytes, mime: str) -> str:
        sha256 = digest(data)
        plan = backend.begin_upload(backends.UploadIntent(realm, sha256, len(data), mime))
        stored = sigv4.send("PUT", required(plan.url), headers=plan.headers, body=data)
        self.assertEqual(stored.status, 200)
        backend.complete_upload(realm, sha256)
        return sha256

    def redirect(self, backend: backends.MediaBackend, realm: str, sha256: str, *, download: bool = False) -> str:
        response = backend.serve(realm, sha256, download=download)
        self.assertEqual(response.status, 307)
        return dict(response.headers)["Location"]

    def put_directly(self, key: str, data: bytes, mime: str) -> None:
        put = self.presigner().put(
            key, now=backends.utc_now(), sha256_hex=digest(data), size_bytes=len(data), content_type=mime
        )
        self.assertEqual(sigv4.send("PUT", put.url, headers=put.headers, body=data).status, 200)

    def test_header_signed_client_round_trip(self) -> None:
        client = self.minio.client()
        data = sample_media.bundle(10_000, 1)
        self.assertEqual(
            client.put_object(BUCKET, "client/bundle.gz", data, content_type="application/gzip").status, 200
        )
        self.assertEqual(client.head_object(BUCKET, "client/bundle.gz").headers["content-length"], str(len(data)))
        part = client.get_object(BUCKET, "client/bundle.gz", byte_range="bytes=10-19")
        self.assertEqual((part.status, part.body), (206, data[10:20]))
        self.assertEqual(client.delete_object(BUCKET, "client/bundle.gz").status, 204)
        self.assertEqual(client.get_object(BUCKET, "client/bundle.gz").status, 404)

    def test_presigned_put_get_head_and_range(self) -> None:
        data = sample_media.webm(300_000, 21)
        self.put_directly("live/clip.webm", data, "video/webm")
        presigner = self.presigner()
        url = presigner.get("live/clip.webm", now=backends.utc_now())
        whole = sigv4.send("GET", url)
        self.assertEqual((whole.status, digest(whole.body)), (200, digest(data)))
        part = sigv4.send("GET", url, headers={"Range": "bytes=65530-65545"})
        self.assertEqual((part.status, part.body), (206, data[65530:65546]))
        self.assertEqual(part.headers["content-range"], f"bytes 65530-65545/{len(data)}")
        self.assertEqual(sigv4.send("GET", url, headers={"Range": f"bytes={len(data)}-"}).status, 416)
        head_url = presigner.head("live/clip.webm", now=backends.utc_now())
        head = sigv4.send("HEAD", head_url)
        self.assertEqual((head.status, head.headers["content-length"]), (200, str(len(data))))
        self.assertEqual(sigv4.send("GET", head_url).status, 403)

    def test_virtual_host_style_presign(self) -> None:
        data = sample_media.png(32, 32, 3, metadata=False)
        self.put_directly("live/vhost.png", data, "image/png")
        url = self.presigner(path_style=False).get("live/vhost.png", now=backends.utc_now())
        self.assertTrue(url.startswith(f"http://{BUCKET}.{minio_local.VHOST_DOMAIN}:"))
        part = sigv4.send("GET", url, headers={"Range": "bytes=0-7"}, connect=self.minio.address)
        self.assertEqual((part.status, part.body), (206, exif_clean.PNG_SIGNATURE))

    def test_presigned_put_refuses_other_bytes_length_and_type(self) -> None:
        data = sample_media.png(32, 32, 4, metadata=False)
        put = self.presigner().put(
            "live/bound.png",
            now=backends.utc_now(),
            sha256_hex=digest(data),
            size_bytes=len(data),
            content_type="image/png",
        )
        swapped = data[:-1] + bytes((data[-1] ^ 1,))
        self.assertEqual(sigv4.send("PUT", put.url, headers=put.headers, body=swapped).status, 400)
        longer = {**put.headers, "content-length": str(len(data) + 1)}
        self.assertEqual(sigv4.send("PUT", put.url, headers=longer, body=data + b"x").status, 403)
        retyped = {**put.headers, "content-type": "text/html"}
        self.assertEqual(sigv4.send("PUT", put.url, headers=retyped, body=data).status, 403)
        unbound = {name: value for name, value in put.headers.items() if name != "x-amz-checksum-sha256"}
        self.assertGreaterEqual(sigv4.send("PUT", put.url, headers=unbound, body=data).status, 400)
        self.assertEqual(sigv4.send("GET", self.presigner().get("live/bound.png", now=backends.utc_now())).status, 404)
        self.assertEqual(sigv4.send("PUT", put.url, headers=put.headers, body=data).status, 200)

    def test_expired_and_tampered_urls_are_refused(self) -> None:
        data = sample_media.png(32, 32, 5, metadata=False)
        self.put_directly("live/expiry.png", data, "image/png")
        presigner = self.presigner()
        short = presigner.get("live/expiry.png", now=backends.utc_now(), ttl_s=1)
        fresh = presigner.get("live/expiry.png", now=backends.utc_now(), response_content_type="image/png")
        self.assertEqual(sigv4.send("GET", short).status, 200)
        self.assertEqual(sigv4.send("GET", fresh.replace("image%2Fpng", "text%2Fhtml")).status, 403)
        self.assertEqual(sigv4.send("GET", fresh.replace("expiry.png", "other.png")).status, 403)
        self.assertEqual(sigv4.send("GET", fresh.replace("X-Amz-Expires=60", "X-Amz-Expires=300")).status, 403)
        time.sleep(2.2)
        expired = sigv4.send("GET", short, headers={"Range": "bytes=0-9"})
        self.assertEqual(expired.status, 403)
        self.assertIn(b"Request has expired", expired.body)
        self.assertEqual(sigv4.send("GET", fresh).status, 200)

    def test_backend_serves_ranges_and_isolates_realms_on_the_store(self) -> None:
        catalog, backend = self.backend()
        port, tokens = start_site(self, backend, catalog)
        data = sample_media.webm(500_000, 31)
        sha256 = self.upload(backend, REALM_A, data, "video/webm")
        hop = call(port, tokens[REALM_A], "GET", f"/captain/media/{sha256}", headers={"Range": "bytes=100-199"})
        self.assertEqual(hop.status, 307)
        part = backends.fetch_presigned(hop.headers["location"], range_header="bytes=100-199")
        self.assertEqual((part.status, part.body), (206, data[100:200]))
        self.assertEqual(part.headers["content-type"], "video/webm")
        foreign = call(port, tokens[REALM_B], "GET", f"/captain/media/{sha256}", headers={"Range": "bytes=100-199"})
        absent = call(
            port, tokens[REALM_B], "GET", f"/captain/media/{digest(b'never')}", headers={"Range": "bytes=100-199"}
        )
        self.assertEqual(foreign.status, 403)
        self.assertEqual(comparable(foreign), comparable(absent))
        backend.begin_upload(backends.UploadIntent(REALM_B, sha256, len(data), "video/webm"))
        backend.complete_upload(REALM_B, sha256)
        claimed = backends.fetch_presigned(self.redirect(backend, REALM_B, sha256), range_header="bytes=100-199")
        self.assertEqual(claimed.status, 404)

    def test_phantom_share_cannot_break_a_copy_shared_from_a_real_upload(self) -> None:
        captain = backends.CAPTAIN_REALM
        catalog, backend = self.backend()
        data = sample_media.webm(200_000, 41)
        sha256 = self.upload(backend, REALM_A, data, "video/webm")
        catalog.share(REALM_A, captain, sha256)
        backend.begin_upload(backends.UploadIntent(REALM_B, sha256, len(data), "video/webm"))
        backend.complete_upload(REALM_B, sha256)
        catalog.share(REALM_B, captain, sha256)
        self.assertEqual(backends.fetch_presigned(self.redirect(backend, REALM_B, sha256)).status, 404)
        kept = backends.fetch_presigned(self.redirect(backend, captain, sha256))
        self.assertEqual((kept.status, digest(kept.body)), (200, sha256))

    def test_revocation_window_is_the_remaining_lifetime(self) -> None:
        catalog, backend = self.backend(held_s=3)
        data = sample_media.webm(200_000, 41)
        sha256 = self.upload(backend, REALM_A, data, "video/webm")
        held = self.redirect(backend, REALM_A, sha256)
        issued = time.monotonic()
        catalog.revoke(REALM_A, sha256)
        with self.assertRaises(backends.MediaDeniedError):
            backend.serve(REALM_A, sha256)
        self.assertEqual(backends.fetch_presigned(held, range_header="bytes=0-9").status, 206)
        time.sleep(max(0.0, issued + 4.3 - time.monotonic()))
        self.assertEqual(backends.fetch_presigned(held, range_header="bytes=0-9").status, 403)

    def test_a_checked_completion_takes_only_an_object_that_is_really_stored(self) -> None:
        catalog, backend = self.backend(verified=True)
        data = sample_media.webm(200_000, 43)
        sha256 = digest(data)
        plan = backend.begin_upload(backends.UploadIntent(REALM_A, sha256, len(data), "video/webm"))
        with self.assertRaises(backends.MediaRejectedError) as refused:
            backend.complete_upload(REALM_A, sha256)
        self.assertEqual((refused.exception.status, refused.exception.code), (409, "upload_not_stored"))
        self.assertFalse(catalog.granted(REALM_A, sha256))
        self.assertEqual(sigv4.send("PUT", required(plan.url), headers=plan.headers, body=data).status, 200)
        backend.begin_upload(backends.UploadIntent(REALM_B, sha256, 1, "application/zip"))
        with self.assertRaises(backends.MediaRejectedError):
            backend.complete_upload(REALM_B, sha256)
        self.assertEqual(backend.complete_upload(REALM_A, sha256).size_bytes, len(data))
        fetched = backends.fetch_presigned(self.redirect(backend, REALM_A, sha256))
        self.assertEqual((fetched.status, digest(fetched.body)), (200, sha256))

    def test_store_cannot_enforce_the_html_policy_so_html_stays_same_origin(self) -> None:
        html = sample_media.html_proof(50_000, 1)
        self.put_directly("live/proof.html", html, "text/html")
        raw_url = sigv4.presigned_url(
            self.minio.credentials,
            self.minio.endpoint(),
            "GET",
            BUCKET,
            "live/proof.html",
            now=backends.utc_now(),
            ttl_s=60,
            query={"response-content-security-policy": backends.HTML_CSP},
        )
        raw = sigv4.send("GET", raw_url)
        self.assertEqual((raw.status, raw.headers["content-type"]), (200, "text/html"))
        self.assertNotIn("sandbox", raw.headers.get("content-security-policy", ""))
        forced = self.presigner().get(
            "live/proof.html",
            now=backends.utc_now(),
            response_content_type="application/octet-stream",
            response_content_disposition='attachment; filename="proof.html"',
        )
        download = sigv4.send("GET", forced)
        self.assertEqual(download.headers["content-type"], "application/octet-stream")
        self.assertEqual(download.headers["content-disposition"], 'attachment; filename="proof.html"')
        self.assertEqual(digest(download.body), digest(html))
        catalog, backend = self.backend()
        port, tokens = start_site(self, backend, catalog)
        plan = call(
            port,
            tokens[REALM_A],
            "POST",
            "/bot/media/plan",
            body=json.dumps({"sha256": digest(html), "size": len(html), "mime": "text/html"}).encode(),
        )
        self.assertEqual(json.loads(plan.body)["mode"], "direct")
        created = call(port, tokens[REALM_A], "POST", "/bot/media", headers={"Content-Type": "text/html"}, body=html)
        self.assertEqual(created.status, 201)
        preview = call(port, tokens[REALM_A], "GET", f"/captain/media/{digest(html)}")
        self.assertEqual((preview.status, preview.body), (200, html))
        self.assertEqual(preview.headers["content-security-policy"], backends.HTML_CSP)
        self.assertEqual(preview.headers["x-content-type-options"], "nosniff")

    def test_store_outage_degrades_media_only_and_recovers(self) -> None:
        catalog, backend = self.backend()
        port, tokens = start_site(self, backend, catalog)
        data = sample_media.png(64, 64, 51, metadata=False)
        sha256 = self.upload(backend, REALM_A, data, "image/png")
        catalog.sync_manifest(LEDGER, [backends.ManifestEntry(sha256, len(data), "screenshot")])
        self.minio.stop()
        try:
            hop = call(port, tokens[REALM_A], "GET", f"/captain/media/{sha256}")
            self.assertEqual(hop.status, 307)
            with self.assertRaises(backends.MediaUnavailableError) as down:
                backends.fetch_presigned(hop.headers["location"], timeout_s=2.0)
            self.assertEqual(down.exception.message, "Media storage unavailable")
            captain = tokens[backends.CAPTAIN_REALM]
            self.assertEqual(call(port, captain, "GET", f"/captain/api/proofs?ledger={LEDGER}").status, 200)
            self.assertEqual(call(port, tokens[REALM_A], "GET", "/captain/api/meta").status, 200)
        finally:
            self.minio.resume()
        retried = backends.fetch_presigned(self.redirect(backend, REALM_A, sha256))
        self.assertEqual((retried.status, digest(retried.body)), (200, sha256))


class BenchmarkToolingTests(unittest.TestCase):
    def test_r2_cost_rounds_usage_up_to_whole_billing_units(self) -> None:
        self.assertEqual(bench_minio_vs_disk.billed(10, 1_000_000, 10_000_000), (0, 0, 0))
        units = bench_minio_vs_disk.billed(decimal.Decimal("10.5"), 1_000_001, 10_500_000)
        self.assertEqual(units, (1, 1, 1))
        self.assertEqual(bench_minio_vs_disk.monthly_usd(units, "0.015"), decimal.Decimal("4.875"))
        self.assertEqual(bench_minio_vs_disk.monthly_usd(units, "0.0185"), decimal.Decimal("4.8785"))

    def test_cost_section_gives_both_2027_start_dates_and_the_scenario_prices(self) -> None:
        section = "\n".join(bench_minio_vs_disk.render_cost({"r2_cost": bench_minio_vs_disk.r2_cost()}))
        self.assertIn(
            "0.0185 from 2027-01-01 for new subscriptions and from 2027-03-15 for existing subscriptions", section
        )
        self.assertIn("| 1 | 50,000 | 1,024 | 0 | 0.00 | 0.00 | 0.00 |", section)
        self.assertIn("| 20 | 500,000 | 20,480 | 10 | 0.00 | 0.15 | 0.185 |", section)
        self.assertIn("| 100 | 5,000,000 | 102,400 | 90 | 0.00 | 1.35 | 1.665 |", section)

    def test_benchmark_writes_outside_the_repository_unless_told_where(self) -> None:
        options = bench_minio_vs_disk.parse_options([])
        for path in (options.json_out, options.report_out):
            with self.subTest(path=path.name):
                self.assertEqual(path.parent, pathlib.Path(tempfile.gettempdir()))
                self.assertFalse(path.resolve().is_relative_to(REPO_ROOT))
        named = bench_minio_vs_disk.parse_options(["--json-out", "run.json", "--report-out", "run.md"])
        self.assertEqual((named.json_out, named.report_out), (pathlib.Path("run.json"), pathlib.Path("run.md")))

    def test_image_pin_path_comes_from_the_environment(self) -> None:
        root = pathlib.Path(tempfile.mkdtemp(prefix="qd-media-test-"))
        self.addCleanup(shutil.rmtree, root, True)
        image = "cgr.dev/chainguard/minio@sha256:" + "ab" * 32
        (root / "minio-image.pin").write_text(image + "\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {minio_local.PIN_ENV: str(root / "minio-image.pin")}):
            self.assertEqual(minio_local.pinned_image(), image)
        with (
            mock.patch.dict(os.environ) as environment,
            mock.patch.object(minio_local, "FALLBACK_PIN_PATH", root / "absent.pin"),
            self.assertRaises(minio_local.MinioUnavailableError) as unset,
        ):
            environment.pop(minio_local.PIN_ENV, None)
            minio_local.pinned_image()
        self.assertIn(minio_local.PIN_ENV, str(unset.exception))


if __name__ == "__main__":
    unittest.main()
