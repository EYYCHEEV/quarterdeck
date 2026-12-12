import base64
import hashlib
import importlib
import os
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
backends: Any = importlib.import_module("media_store.backends")

media = support.v2_media
rules = support.media_rules
pictures = support.picture_clean

JFIF = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
ICC = b"ICC_PROFILE\x00\x01\x01profile"
ADOBE = b"Adobe\x00\x64\x00\x00\x00\x00\x00"
EXIF = b"Exif\x00\x00LOCATION-EXAMPLE"
TABLE = b"\x00\x01\x02"
SCAN_HEADER = b"\x00\x00"
SCAN = b"\x11\xff\x00\xd9\x22\xff\xd0\x33\xff\x00"
END = b"\xff\xd9"
STORE = {
    media.BACKEND: "s3",
    media.ENDPOINT: "https://store.example.test",
    media.BUCKET: "qd-media",
    media.ACCESS_KEY_ID: "example-key-id",
    media.SECRET_ACCESS_KEY: "example-secret-key",
}
CLIP = b"\x1a\x45\xdf\xa3 clip from bot-b"
CLIP_SHA256 = hashlib.sha256(CLIP).hexdigest()
CLIP_CHECKSUM = base64.b64encode(hashlib.sha256(CLIP).digest()).decode()
REALM = "seat:bot-b"


def segment(marker: int, payload: bytes) -> bytes:
    return bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload


def scan(data: bytes = SCAN) -> bytes:
    return segment(0xDA, SCAN_HEADER) + data


def jpeg(*parts: bytes) -> bytes:
    return b"\xff\xd8" + b"".join(parts)


CLEAN_JPEG = jpeg(segment(0xE0, JFIF), segment(0xDB, TABLE), scan(), END)


class PictureCleanTests(unittest.TestCase):
    def test_a_second_picture_after_the_end_marker_is_dropped(self) -> None:
        index = segment(0xE2, b"MPF\x00MM\x00\x2a second picture at 4096")
        second = jpeg(segment(0xE1, EXIF), segment(0xDB, TABLE), scan(b"\x44\x55"), END)
        cleaned = pictures.clean(jpeg(segment(0xE0, JFIF), index, segment(0xDB, TABLE), scan(), END) + second)
        self.assertEqual(cleaned, CLEAN_JPEG)

    def test_a_video_or_any_other_bytes_after_the_end_marker_are_dropped(self) -> None:
        for trailer in (b"\x00\x00\x00\x18ftypmp42 MOTION-EXAMPLE", b"\x00", b"\xff\xd8\xff", EXIF):
            with self.subTest(trailer=trailer):
                self.assertEqual(pictures.clean(CLEAN_JPEG + trailer), CLEAN_JPEG)

    def test_metadata_between_two_scans_is_dropped_and_both_scans_are_kept(self) -> None:
        later = scan(b"\x44\xff\x00\x55")
        hidden = (segment(0xE1, EXIF), segment(0xE0, JFIF), segment(0xE2, ICC), segment(0xEE, ADOBE))
        raw = jpeg(segment(0xE0, JFIF), segment(0xDB, TABLE), scan(), *hidden, segment(0xFE, b"note"), later, END)
        self.assertEqual(pictures.clean(raw), CLEAN_JPEG[:-2] + later + END)

    def test_stuffed_bytes_restart_markers_and_fill_bytes_do_not_end_the_scan(self) -> None:
        restarts = b"".join(bytes((0x01, 0xFF, marker)) for marker in range(0xD0, 0xD8))
        for data in (SCAN, b"\xff\x00" * 3, restarts, b"\x01\xff"):
            raw = jpeg(segment(0xDB, TABLE), scan(data), END, b"TRAILER")
            with self.subTest(data=data):
                self.assertEqual(pictures.clean(raw), raw[: -len(b"TRAILER")])

    def test_only_the_colour_segments_before_the_first_scan_are_kept(self) -> None:
        kept = (segment(0xE0, JFIF), segment(0xE2, ICC), segment(0xEE, ADOBE))
        dropped = (
            segment(0xE1, EXIF),
            segment(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta>"),
            segment(0xE0, b"JFXX\x00\x10thumbnail"),
            segment(0xE2, b"MPF\x00"),
            segment(0xED, b"Photoshop 3.0\x00"),
            segment(0xEE, b"other"),
            segment(0xEB, b"JP"),
            segment(0xFE, b"note"),
        )
        tail = (segment(0xDB, TABLE), scan(), END)
        raw = jpeg(*dropped[:3], kept[0], *dropped[3:5], kept[1], *dropped[5:], kept[2], *tail)
        self.assertEqual(pictures.clean(raw), jpeg(*kept, *tail))

    def test_a_cleaned_jpeg_is_left_as_it_is(self) -> None:
        for raw in (CLEAN_JPEG, support.JPEG):
            cleaned = pictures.clean(raw)
            self.assertEqual(pictures.clean(cleaned), cleaned)
        self.assertNotIn(b"LOCATION-EXAMPLE", pictures.clean(support.JPEG))

    def test_a_jpeg_without_a_scan_or_an_end_marker_is_refused(self) -> None:
        broken = {
            "no scan": jpeg(segment(0xE0, JFIF), END),
            "no end": CLEAN_JPEG[:-2],
            "half an end": CLEAN_JPEG[:-1],
            "a short segment": jpeg(segment(0xE0, JFIF)[:-3]),
            "a segment length of one": jpeg(b"\xff\xe0\x00\x01", scan(), END),
            "no marker": jpeg(b"\x00\x00", scan(), END),
            "only the start": jpeg(),
        }
        for name, raw in broken.items():
            with self.subTest(name=name), self.assertRaises(pictures.PictureRefusedError):
                pictures.clean(raw)


class InertHtmlTests(unittest.TestCase):
    def inert(self, page: bytes) -> bytes:
        shown: bytes = rules.inert_html(page)
        self.assertEqual(len(shown), len(page))
        return shown

    def test_every_spelling_of_a_link_or_base_opener_is_renamed(self) -> None:
        openers = (
            b'<link rel="preconnect" href="https://example.test">',
            b"<LINK REL=dns-prefetch HREF=//example.test>",
            b"<LiNk/rel=preconnect/href=//example.test>",
            b"<link\nrel=prefetch\thref=//example.test",
            b"<link\x0crel=preload href=//example.test>",
            b"<link>",
            b"<link/>",
            b'<base href="https://example.test/">',
            b"<BASE\rtarget=_top>",
        )
        for opener in openers:
            for page in (opener, b"<p>" + opener + b"</p>", b"<li" + opener + b"nk>", b"<" + opener):
                with self.subTest(page=page):
                    shown = self.inert(page)
                    self.assertNotRegex(shown, rb"(?i)<(link|base)[\t\n\f\r />]")
                    self.assertEqual(shown, page.replace(opener[:5], b"<wbr").ljust(len(page)))

    def test_an_opener_is_renamed_wherever_a_browser_might_read_it(self) -> None:
        pages = (
            b"<!--><link rel=preconnect href=//example.test>-->",
            b"<!---><link rel=preconnect href=//example.test>-->",
            b"<![CDATA[><link rel=preconnect href=//example.test>]]>",
            b"<svg><style></svg><link rel=preconnect href=//example.test>",
            b"<svg><title><link rel=preconnect href=//example.test>",
            b"<math><annotation-xml><link rel=preconnect href=//example.test>",
            b'<p title="a>b"><link rel=preconnect href=//example.test>',
            b"<p title='><link rel=preconnect href=//example.test>",
            b"<textarea></textarea><link rel=preconnect href=//example.test>",
            b"<script></script><link rel=preconnect href=//example.test>",
            b"<noscript><link rel=preconnect href=//example.test></noscript>",
            b"<template><link rel=preconnect href=//example.test></template>",
        )
        for page in pages:
            with self.subTest(page=page):
                self.assertEqual(self.inert(page), page.replace(b"<link", b"<wbr") + b" ")

    def test_a_meta_refresh_is_renamed_however_its_attributes_are_ordered(self) -> None:
        pages = (
            b'<meta http-equiv="refresh" content="0;url=https://example.test/">',
            b"<META HTTP-EQUIV=refresh CONTENT=0;url=//example.test>",
            b'<meta content="a>b" http-equiv=refresh>',
            b"<meta content=x<link/http-equiv=refresh>",
            b"<meta\ncontent='0;url=//example.test'\nhttp-equiv='refresh'",
            b"<meta/http-equiv=refresh/content=0;url=//example.test>",
            b'<meta charset="utf-8"><meta name=a content=b><meta content=1 http-equiv=Refresh>',
            b'<meta http-equiv=content-security-policy content="default-src *">',
            b'<meta content=1 x="><p>http-equiv=refresh">',
        )
        for page in pages:
            with self.subTest(page=page):
                shown = self.inert(page)
                self.assertNotRegex(shown, rb"(?is)<(meta|link)[\t\n\f\r />]")

    def test_a_meta_tag_after_the_last_http_equiv_is_kept(self) -> None:
        late = b'<meta http-equiv=refresh content=1><meta charset="utf-8"><meta name="viewport" content="w">'
        shown = self.inert(late)
        self.assertTrue(shown.startswith(b"<wbr http-equiv=refresh content=1>"))
        self.assertIn(b'<meta charset="utf-8"><meta name="viewport" content="w">', shown)

    def test_a_page_with_nothing_to_rename_is_returned_as_it_is(self) -> None:
        pages = (
            support.PAGE_BYTES,
            b'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width"><p>proof</p>',
            b"<linker><metadata><basefont><links><meta-x><base64>",
            b"< link rel=preconnect><l\x00ink><&#108;ink rel=preconnect>",
            b"link rel=preconnect href=//example.test http-equiv",
            b"",
        )
        for page in pages:
            with self.subTest(page=page):
                self.assertEqual(self.inert(page), page)

    def test_only_an_html_page_shown_inline_is_made_inert(self) -> None:
        self.assertTrue(rules.shown_inert(rules.HTML, False))
        self.assertFalse(rules.shown_inert(rules.HTML, True))
        for mime in (rules.PLAIN, rules.OCTETS, "image/png", "text/html"):
            self.assertFalse(rules.shown_inert(mime, False), mime)

    def test_a_large_page_is_made_inert_in_one_pass(self) -> None:
        opener = b"<link rel=preconnect href=//example.test>"
        page = opener * 20_000 + b"<meta " * 20_000
        shown = self.inert(page)
        self.assertEqual(shown.count(b"<wbr "), 20_000)
        self.assertEqual(shown.count(b"<meta "), 20_000)


class EndpointSettingTests(unittest.TestCase):
    def test_a_plain_origin_is_taken_and_rebuilt_from_its_host_and_port(self) -> None:
        taken = {
            "https://store.example.test": "https://store.example.test",
            "https://store.example.test/": "https://store.example.test",
            "HTTPS://Store.Example.Test:8443": "https://store.example.test:8443",
            "http://127.0.0.1:9000": "http://127.0.0.1:9000",
            "https://a-b.example.test:443": "https://a-b.example.test:443",
        }
        for raw, origin in taken.items():
            with self.subTest(raw=raw):
                self.assertEqual(media.remote_origin({**STORE, media.ENDPOINT: raw}), origin)
                self.assertEqual(media.remote_origin({**STORE, media.PUBLIC_ENDPOINT: raw}), origin)

    def test_an_address_that_could_reach_a_response_header_is_refused(self) -> None:
        refused = (
            "https://media.example.test; script-src *",
            "https://media.example.test;script-src",
            "https://media.example.test script-src",
            "https://media.example.test\tx",
            "https://media.example.test\r\nX-Header: 1",
            " https://media.example.test",
            "https://media.example.test ",
            "https://user@media.example.test",
            "https://user:word@media.example.test",
            "https://@media.example.test",
            "https://media.example.test:99999",
            "https://media.example.test:0",
            "https://media.example.test:80a",
            "https://media.example.test:-1",
            "https://media.example.test/bucket",
            "https://media.example.test?x=1",
            "https://media.example.test#x",
            "https://media_example.test",
            "https://media.example.test,other.example.test",
            "https://media.example.test'",
            'https://media.example.test"',
            "https://*.example.test",
            "https://[::1]",
            "https://-media.example.test",
            "https://media.example.test-",
            "https://.example.test",
            "https://",
            "https:///",
            "https:media.example.test",
            "//media.example.test",
            "media.example.test",
            "ftp://media.example.test",
            "javascript://media.example.test",
            "https://m\u00e9dia.example.test",
        )
        for raw in refused:
            for name in (media.ENDPOINT, media.PUBLIC_ENDPOINT):
                with self.subTest(raw=raw, name=name), self.assertRaises(media.MediaConfigError):
                    media.remote_origin({**STORE, name: raw})

    def test_both_addresses_are_checked_even_though_only_one_is_handed_out(self) -> None:
        good = "https://media.example.test"
        bad = "https://store.example.test; script-src *"
        with self.assertRaises(media.MediaConfigError):
            media.remote_store({**STORE, media.ENDPOINT: bad, media.PUBLIC_ENDPOINT: good})
        with self.assertRaises(media.MediaConfigError):
            media.remote_store({**STORE, media.ENDPOINT: good, media.PUBLIC_ENDPOINT: bad})
        split = media.remote_store({**STORE, media.PUBLIC_ENDPOINT: good})
        self.assertEqual(
            (split.presigner.endpoint.authority, split.private.authority), ("media.example.test", "store.example.test")
        )
        public_only = media.remote_store({**STORE, media.ENDPOINT: "", media.PUBLIC_ENDPOINT: good})
        self.assertEqual(public_only.private, public_only.presigner.endpoint)

    def test_the_region_and_the_check_switch_take_only_their_own_words(self) -> None:
        self.assertEqual(media.remote_store(STORE).presigner.endpoint.region, "auto")
        self.assertEqual(
            media.remote_store({**STORE, media.REGION: "us-east-1"}).presigner.endpoint.region, "us-east-1"
        )
        for region in ("us east", "US-EAST-1", "auto;x", "auto\n", "a/b", " auto"):
            with self.subTest(region=region), self.assertRaises(media.MediaConfigError):
                media.remote_store({**STORE, media.REGION: region})
        self.assertEqual(
            [media.remote_store({**STORE, media.VERIFY_HEAD: word}).verified for word in ("", "0", "1")],
            [False, False, True],
        )
        for word in ("true", "yes", "2", "01", " 1"):
            with self.subTest(word=word), self.assertRaises(media.MediaConfigError):
                media.remote_store({**STORE, media.VERIFY_HEAD: word})

    def test_nothing_about_the_store_is_read_while_the_backend_is_disk(self) -> None:
        loose = {media.ENDPOINT: "not an address", media.REGION: "no region", media.ACCESS_KEY_ID_FILE: "/absent"}
        for chosen in ({}, {media.BACKEND: ""}, {media.BACKEND: "disk"}):
            self.assertIsNone(media.remote_store({**loose, **chosen}))


class SecretFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = support.folder(self)
        self.settings = {
            name: value for name, value in STORE.items() if name not in (media.ACCESS_KEY_ID, media.SECRET_ACCESS_KEY)
        }

    def secret(self, name: str, data: bytes, mode: int = 0o600) -> str:
        path = self.root / name
        path.write_bytes(data)
        os.chmod(path, mode)
        return str(path)

    def mounted(self, identifier: str, word: str) -> dict[str, str]:
        return {**self.settings, media.ACCESS_KEY_ID_FILE: identifier, media.SECRET_ACCESS_KEY_FILE: word}

    def test_both_keys_are_read_from_owner_only_files(self) -> None:
        for mode in (0o600, 0o400):
            with self.subTest(mode=oct(mode)):
                identifier = self.secret("id", b"example-key-id\n", mode)
                word = self.secret("word", b"  example-secret-key\r\n", mode)
                credentials = media.remote_store(self.mounted(identifier, word)).presigner.credentials
                self.assertEqual(
                    (credentials.access_key_id, credentials.secret_access_key), ("example-key-id", "example-secret-key")
                )
                os.chmod(identifier, 0o600)
                os.chmod(word, 0o600)

    def test_one_key_may_be_inline_while_the_other_is_a_file(self) -> None:
        word = self.secret("word", b"example-secret-key\n")
        mixed = {**self.settings, media.ACCESS_KEY_ID: "example-key-id", media.SECRET_ACCESS_KEY_FILE: word}
        self.assertEqual(media.remote_store(mixed).presigner.credentials.secret_access_key, "example-secret-key")

    def test_a_key_file_anyone_else_could_read_or_that_is_not_a_plain_file_is_refused(self) -> None:
        good = self.secret("id", b"example-key-id\n")
        link = self.root / "link"
        link.symlink_to(self.secret("target", b"example-secret-key\n"))
        folder = self.root / "folder"
        folder.mkdir(mode=0o700)
        refused = {
            "group readable": self.secret("group", b"example-secret-key\n", 0o640),
            "world readable": self.secret("world", b"example-secret-key\n", 0o644),
            "group writable": self.secret("shared", b"example-secret-key\n", 0o660),
            "executable": self.secret("run", b"example-secret-key\n", 0o700),
            "empty": self.secret("empty", b""),
            "blank": self.secret("blank", b" \n\t\n"),
            "two lines": self.secret("lines", b"example-secret-key\nsecond\n"),
            "a space inside": self.secret("spaced", b"example secret\n"),
            "not ascii": self.secret("bytes", b"\xff\xfe\n"),
            "too long": self.secret("long", b"k" * 4097),
            "missing": str(self.root / "absent"),
            "a symlink": str(link),
            "a folder": str(folder),
        }
        for name, path in refused.items():
            for settings in (self.mounted(good, path), self.mounted(path, good)):
                with self.subTest(name=name), self.assertRaises(media.MediaConfigError) as raised:
                    media.remote_store(settings)
                self.assertEqual(str(raised.exception), media.INVALID)
        longest = media.remote_store(self.mounted(good, self.secret("edge", b"k" * 4096)))
        self.assertEqual(longest.presigner.credentials.secret_access_key, "k" * 4096)

    def test_a_key_given_twice_or_not_at_all_is_refused(self) -> None:
        identifier = self.secret("id", b"example-key-id\n")
        word = self.secret("word", b"example-secret-key\n")
        both = {**self.mounted(identifier, word), media.SECRET_ACCESS_KEY: "example-secret-key"}
        twice = {**self.mounted(identifier, word), media.ACCESS_KEY_ID: "example-key-id"}
        neither = {**self.settings, media.ACCESS_KEY_ID_FILE: identifier}
        for name, settings in (
            ("both words", both),
            ("both ids", twice),
            ("no word", neither),
            ("none", self.settings),
        ):
            with self.subTest(name=name), self.assertRaises(media.MediaConfigError):
                media.remote_store(settings)

    def test_a_refusal_never_names_the_path_or_the_value(self) -> None:
        good = self.secret("id", b"example-key-id\n")
        for path in (self.secret("word", b"example secret\n", 0o644), str(self.root / "absent")):
            with self.assertRaises(media.MediaConfigError) as raised:
                media.remote_store(self.mounted(good, path))
            self.assertNotIn(str(self.root), str(raised.exception))
            self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)


class ObjectStore(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    answers: ClassVar[dict[str, tuple[int, dict[str, str]]]] = {}
    seen: ClassVar[list[tuple[str, str, dict[str, str]]]] = []

    def do_HEAD(self) -> None:
        self.seen.append((self.command, self.path, {name.lower(): value for name, value in self.headers.items()}))
        status, headers = self.answers.get(self.path, (404, {}))
        self.send_response(status)
        for name, value in {"Content-Length": "0", **headers}.items():
            self.send_header(name, value)
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        return None


class StoredCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = support.folder(self)
        self.catalog = backends.MediaCatalog(self.root / "catalog.sqlite3")
        self.addCleanup(self.catalog.close)
        ObjectStore.answers = {}
        ObjectStore.seen = []
        self.site = ThreadingHTTPServer(("127.0.0.1", 0), ObjectStore)
        thread = threading.Thread(target=self.site.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.site.server_close)
        self.addCleanup(self.site.shutdown)
        self.address = f"http://127.0.0.1:{self.site.server_address[1]}"
        self.key = f"/qd-media/{backends.object_key(REALM, CLIP_SHA256)}"

    def backend(self, **settings: str) -> Any:
        chosen = {**STORE, media.ENDPOINT: self.address, media.VERIFY_HEAD: "1", **settings}
        return media.backend_from(chosen, self.catalog, self.root)

    def planned(self, backend: Any, realm: str = REALM) -> Any:
        return backend.begin_upload(backends.UploadIntent(realm, CLIP_SHA256, len(CLIP), "video/webm"))

    def stored(self, size: int = len(CLIP), checksum: str | None = CLIP_CHECKSUM, status: int = 200) -> None:
        headers = {"Content-Length": str(size)}
        if checksum is not None:
            headers["x-amz-checksum-sha256"] = checksum
        ObjectStore.answers = {self.key: (status, headers)}

    def test_a_stored_object_that_matches_its_plan_is_completed_after_one_signed_head(self) -> None:
        backend = self.backend()
        self.assertEqual(self.planned(backend).mode, "presigned")
        self.assertEqual(ObjectStore.seen, [])
        self.stored()
        info = backend.complete_upload(REALM, CLIP_SHA256)
        self.assertEqual((info.sha256, info.size_bytes, info.mime), (CLIP_SHA256, len(CLIP), "video/webm"))
        ((method, path, headers),) = ObjectStore.seen
        self.assertEqual((method, path, headers["x-amz-checksum-mode"]), ("HEAD", self.key, "ENABLED"))
        self.assertTrue(headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=example-key-id/"))
        self.assertIn("x-amz-checksum-mode", headers["authorization"])
        self.assertNotIn(STORE[media.SECRET_ACCESS_KEY], repr(headers))
        self.assertEqual(backend.serve(REALM, CLIP_SHA256).status, 307)

    def test_a_claim_with_no_matching_object_is_refused_and_grants_nothing(self) -> None:
        backend = self.backend()
        self.planned(backend)
        other = base64.b64encode(hashlib.sha256(b"other bytes").digest()).decode()
        answers = {
            "nothing stored": lambda: None,
            "another size": lambda: self.stored(size=len(CLIP) + 1),
            "an empty object": lambda: self.stored(size=0),
            "another hash": lambda: self.stored(checksum=other),
            "no checksum kept": lambda: self.stored(checksum=None),
            "forbidden": lambda: self.stored(status=403),
            "partial": lambda: self.stored(status=206),
        }
        for name, answer in answers.items():
            ObjectStore.answers = {}
            answer()
            with self.subTest(name=name), self.assertRaises(backends.MediaRejectedError) as refused:
                backend.complete_upload(REALM, CLIP_SHA256)
            self.assertEqual((refused.exception.status, refused.exception.code), (409, "upload_not_stored"))
            self.assertIsNone(backend.head(REALM, CLIP_SHA256))
            self.assertFalse(self.catalog.granted(REALM, CLIP_SHA256))
        self.stored()
        self.assertEqual(backend.complete_upload(REALM, CLIP_SHA256).size_bytes, len(CLIP))

    def test_another_realms_object_does_not_vouch_for_this_one(self) -> None:
        backend = self.backend()
        self.planned(backend, "seat:bot-c")
        self.planned(backend)
        ObjectStore.answers = {
            f"/qd-media/{backends.object_key('seat:bot-c', CLIP_SHA256)}": (
                200,
                {"Content-Length": str(len(CLIP)), "x-amz-checksum-sha256": CLIP_CHECKSUM},
            )
        }
        with self.assertRaises(backends.MediaRejectedError):
            backend.complete_upload(REALM, CLIP_SHA256)
        self.assertEqual(backend.complete_upload("seat:bot-c", CLIP_SHA256).sha256, CLIP_SHA256)

    def test_a_store_that_cannot_be_reached_or_is_failing_is_not_taken_as_a_no(self) -> None:
        backend = self.backend()
        self.planned(backend)
        self.stored(status=503)
        with self.assertRaises(backends.MediaUnavailableError):
            backend.complete_upload(REALM, CLIP_SHA256)
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            closed = self.backend(**{media.ENDPOINT: f"http://127.0.0.1:{taken.getsockname()[1]}"})
            with self.assertRaises(backends.MediaUnavailableError):
                closed.complete_upload(REALM, CLIP_SHA256)
        self.assertFalse(self.catalog.granted(REALM, CLIP_SHA256))

    def test_an_upload_that_was_never_planned_is_refused_before_the_store_is_asked(self) -> None:
        backend = self.backend()
        with self.assertRaises(backends.MediaDeniedError):
            backend.complete_upload(REALM, CLIP_SHA256)
        self.assertEqual(ObjectStore.seen, [])

    def test_the_check_goes_to_the_private_address_and_the_upload_url_to_the_public_one(self) -> None:
        backend = self.backend(**{media.PUBLIC_ENDPOINT: "https://media.example.test"})
        self.assertTrue(self.planned(backend).url.startswith("https://media.example.test/qd-media/"))
        self.stored()
        backend.complete_upload(REALM, CLIP_SHA256)
        self.assertEqual([seen[:2] for seen in ObjectStore.seen], [("HEAD", self.key)])

    def test_with_the_check_off_no_socket_is_opened(self) -> None:
        blocked = mock.patch.object(socket.socket, "connect", side_effect=AssertionError("qd-web opened a socket"))
        for word in ("0", ""):
            backend = self.backend(**{media.VERIFY_HEAD: word})
            self.planned(backend)
            with blocked:
                self.assertEqual(backend.complete_upload(REALM, CLIP_SHA256).sha256, CLIP_SHA256)
        self.assertEqual(ObjectStore.seen, [])


if __name__ == "__main__":
    unittest.main()
