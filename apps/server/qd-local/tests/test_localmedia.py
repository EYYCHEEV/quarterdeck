import hashlib
import io
import stat
import sys
import threading
import unittest
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from localmedia import MediaRefusedError
from media_rules import MAX_MEDIA_BYTES, inert_html
from picture_clean import clean

import support


class MediaCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = support.Home()
        self.addCleanup(self.home.close)
        self.home.register("bot-a")
        self.home.login()
        self.media_csp = support.contract()["mediaCsp"]

    def _get(
        self,
        sha256: str,
        span: str | None = None,
        query: str = "",
        realm: str | None = "seat:bot-a",
        method: str = "GET",
    ) -> support.Reply:
        headers: dict[str, str | None] = {} if span is None else {"Range": span}
        named = ([] if realm is None else [f"realm={quote(realm, safe='')}"]) + ([query] if query else [])
        path = f"/captain/media/{sha256}{'?' if named else ''}{'&'.join(named)}"
        return self.home.call(method, path, headers=headers)


class UploadTest(MediaCase):
    def test_an_upload_is_stored_once_under_its_hash(self) -> None:
        data = bytes(range(256)) * 600
        reply = self.home.upload("bot-a", data)
        sha256 = hashlib.sha256(data).hexdigest()
        self.assertEqual(
            reply,
            {
                "ok": True,
                "sha256": sha256,
                "mime": "application/octet-stream",
                "size": len(data),
            },
        )
        stored = self.home.blobs.path_of(sha256)
        self.assertEqual(stored.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(stored.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(stored.parent.stat().st_mode), 0o700)
        self.assertEqual(self.home.upload("bot-a", data), reply)
        self.assertEqual(list((stored.parent / "tmp").iterdir()), [])
        self.assertTrue(self.home.store.has_grant(sha256, "seat:bot-a"))
        self.assertFalse(self.home.store.has_grant(sha256, "seat:bot-b"))

    def test_a_picture_is_cleaned_before_it_is_hashed_and_stored(self) -> None:
        raw = support.png()
        reply = self.home.upload("bot-a", raw, "shot.png")
        cleaned = clean(raw)
        self.assertNotIn(b"example.test", cleaned)
        self.assertNotEqual(cleaned, raw)
        self.assertEqual(reply["mime"], "image/png")
        self.assertEqual(reply["sha256"], hashlib.sha256(cleaned).hexdigest())
        self.assertEqual(reply["size"], len(cleaned))
        self.assertEqual(self._get(reply["sha256"]).content(), cleaned)
        self.assertIsNone(self.home.store.blob(hashlib.sha256(raw).hexdigest()))

    def test_a_jpeg_is_cut_at_its_end_marker_and_loses_metadata_placed_after_a_scan(self) -> None:
        def segment(marker: int, payload: bytes) -> bytes:
            return bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload

        start = b"\xff\xd8" + segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
        table = segment(0xDB, b"\x00\x01\x02")
        scan = segment(0xDA, b"\x00\x00") + b"\x11\xff\x00\xd9\x22\xff\xd0\x33"
        hidden = segment(0xE1, b"Exif\x00\x00made on example.test")
        second = b"\xff\xd8" + hidden + table + scan + b"\xff\xd9"
        raw = start + hidden + table + scan + hidden + segment(0xFE, b"example.test") + scan + b"\xff\xd9" + second
        wanted = start + table + scan + scan + b"\xff\xd9"
        self.assertEqual(clean(raw), wanted)
        self.assertEqual(clean(wanted + b"\x00\x00\x00\x18ftypmp42 example.test"), wanted)
        reply = self.home.upload("bot-a", raw, "shot.jpg")
        self.assertEqual((reply["mime"], reply["size"]), ("image/jpeg", len(wanted)))
        self.assertEqual(self._get(reply["sha256"]).content(), wanted)

    def test_inert_html_renames_every_opener_that_could_open_a_connection(self) -> None:
        renamed = (
            b"<LINK/REL=dns-prefetch/HREF=//example.test>",
            b"<link\nrel=prefetch href=//example.test",
            b"<li<link rel=preload href=//example.test>nk>",
            b"<!--><link rel=preconnect href=//example.test>-->",
            b"<svg><style></svg><link rel=preconnect href=//example.test>",
            b'<base href="https://example.test/">',
            b'<meta content="a>b" http-equiv=refresh>',
            b"<meta content=x<link/http-equiv=refresh>",
        )
        for page in renamed:
            with self.subTest(page=page):
                shown = inert_html(page)
                self.assertEqual(len(shown), len(page))
                self.assertNotRegex(shown, rb"(?i)<(link|base|meta)[\t\n\f\r />]")
        for page in (support.HTML_PAGE, b'<meta charset="utf-8"><linker><metadata><basefont>', b""):
            with self.subTest(page=page):
                self.assertEqual(inert_html(page), page)

    def test_a_broken_picture_is_refused(self) -> None:
        reply = self.home.upload("bot-a", support.png()[:-20], "shot.png")
        self.assertEqual(reply, {"ok": False, "error": "picture_refused"})
        self.assertEqual(list((self.home.home / "blobs" / "tmp").iterdir()), [])

    def test_too_large_short_and_unknown_seat_uploads_are_refused(self) -> None:
        large = {
            "op": "media",
            "seat_id": "bot-a",
            "size": MAX_MEDIA_BYTES + 1,
            "name": "big.bin",
        }
        self.assertEqual(self.home.seat(large), {"ok": False, "error": "too_large"})
        short = {"op": "media", "seat_id": "bot-a", "size": 10, "name": "x.bin"}
        refused = self.home.seat(short, b"12345")
        self.assertEqual(refused, {"ok": False, "error": "short_body"})
        self.assertEqual(list((self.home.home / "blobs" / "tmp").iterdir()), [])
        unknown = {"op": "media", "seat_id": "bot-c", "size": 1, "name": "x.bin"}
        self.assertEqual(self.home.seat(unknown, b"1"), {"ok": False, "error": "unknown_seat"})
        for size in (0, -1, "5", True):
            bad = {"op": "media", "seat_id": "bot-a", "size": size, "name": "x"}
            self.assertEqual(self.home.seat(bad, b"12345")["error"], "bad_request")

    def test_a_proof_is_refused_when_its_hash_differs(self) -> None:
        source = self.home.root / "proof.txt"
        source.write_bytes(b"proof")
        with self.assertRaises(MediaRefusedError) as caught:
            self.home.blobs.ingest_file(source, "fleet:x", "0" * 64)
        self.assertEqual(caught.exception.code, "proof_mismatch")
        self.assertEqual(list((self.home.home / "blobs" / "tmp").iterdir()), [])


class ServeTest(MediaCase):
    def setUp(self) -> None:
        super().setUp()
        self.data = bytes(range(256)) * 600
        self.sha256 = self.home.upload("bot-a", self.data)["sha256"]

    def test_a_granted_blob_is_served_whole(self) -> None:
        reply = self._get(self.sha256)
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.content(), self.data)
        self.assertEqual(reply.header("Content-Length"), str(len(self.data)))
        self.assertEqual(reply.header("Accept-Ranges"), "bytes")
        self.assertEqual(reply.header("X-Content-Type-Options"), "nosniff")
        self.assertEqual(reply.header("Content-Security-Policy"), self.media_csp)
        self.assertIn("attachment", reply.header("Content-Disposition") or "")

    def test_it_is_streamed_in_64_kib_chunks(self) -> None:
        stream = self._get(self.sha256).response.stream
        self.assertIsNotNone(stream)
        if stream is not None:
            sizes = [len(chunk) for chunk in stream(threading.Event())]
            self.assertEqual(sizes, [65536, 65536, len(self.data) - 131072])

    def test_a_single_range_is_served_206(self) -> None:
        reply = self._get(self.sha256, "bytes=100-299")
        self.assertEqual(reply.status, 206)
        self.assertEqual(reply.content(), self.data[100:300])
        total = len(self.data)
        self.assertEqual(reply.header("Content-Range"), f"bytes 100-299/{total}")
        self.assertEqual(reply.header("Content-Length"), "200")
        tail = self._get(self.sha256, "bytes=-10")
        self.assertEqual((tail.status, tail.content()), (206, self.data[-10:]))
        rest = self._get(self.sha256, f"bytes={total - 5}-")
        self.assertEqual((rest.status, rest.content()), (206, self.data[-5:]))

    def test_an_unsatisfiable_range_is_416(self) -> None:
        total = len(self.data)
        for span in (f"bytes={total}-", "bytes=-0", "bytes=9-3"):
            reply = self._get(self.sha256, span)
            self.assertEqual((reply.status, reply.json), (416, {"error": "range"}))
            self.assertEqual(reply.header("Content-Range"), f"bytes */{total}")

    def test_an_ungranted_blob_is_not_found_whole_and_by_range(self) -> None:
        self.home.store._db.execute("DELETE FROM blob_grants")
        for span in (None, "bytes=0-9", "bytes=999999999-"):
            reply = self._get(self.sha256, span)
            self.assertEqual((reply.status, reply.json), (404, {"error": "not_found"}))
            self.assertIsNone(reply.response.stream)

    def test_a_blob_is_served_only_from_the_realm_that_holds_it(self) -> None:
        self.home.register("bot-b")
        for realm in (None, "captain", "seat:bot-b", "fleet:x", ""):
            for method in ("GET", "HEAD"):
                with self.subTest(realm=realm, method=method):
                    self.assertEqual(self._get(self.sha256, realm=realm, method=method).status, 404)
        self.assertEqual(self._get(self.sha256, query="realm=seat%3Abot-b").status, 400)
        note = b"notes from the captain\n"
        mine = self.home.blobs.ingest(io.BytesIO(note).read, len(note), "captain", clean=False).sha256
        self.assertEqual(self._get(mine, realm=None).content(), note)
        self.assertEqual(self._get(mine, realm="captain").status, 200)
        self.assertEqual(self._get(mine).status, 404)

    def test_an_unknown_blob_is_not_found(self) -> None:
        for span in (None, "bytes=0-9"):
            reply = self._get("0" * 64, span)
            self.assertEqual((reply.status, reply.json), (404, {"error": "not_found"}))

    def test_range_requests_need_the_session_too(self) -> None:
        reply = self.home.call(
            "GET",
            f"/captain/media/{self.sha256}",
            headers={"Range": "bytes=0-9"},
            session=False,
        )
        self.assertEqual((reply.status, reply.json), (401, {"error": "session"}))

    def test_download_marks_the_response_as_an_attachment(self) -> None:
        page = self.home.upload("bot-a", support.HTML_PAGE)["sha256"]
        inline = self._get(page).header("Content-Disposition") or ""
        saved = self._get(page, query="download=1").header("Content-Disposition") or ""
        self.assertTrue(inline.startswith("inline"))
        self.assertTrue(saved.startswith("attachment"))
        self.assertEqual(self._get(page, query="download=yes").status, 400)
        self.assertEqual(self._get(page, query="path=/etc/hosts").status, 400)

    def test_an_html_blob_is_inert(self) -> None:
        page = self.home.upload("bot-a", support.HTML_PAGE)["sha256"]
        for span in (None, "bytes=0-9"):
            reply = self._get(page, span)
            self.assertEqual(reply.header("Content-Type"), "text/html; charset=utf-8")
            self.assertEqual(reply.header("X-Content-Type-Options"), "nosniff")
            self.assertEqual(
                reply.header("Content-Security-Policy"),
                "sandbox; default-src 'none'; img-src data: blob:; "
                "style-src 'unsafe-inline'; script-src 'none'; connect-src 'none'; "
                "form-action 'none'; frame-ancestors 'self'",
            )
            self.assertEqual(reply.header("Content-Security-Policy"), self.media_csp)

    def test_an_html_blob_shown_inline_cannot_open_a_connection_and_a_download_is_byte_exact(self) -> None:
        page = (
            b'<!doctype html><html><head><meta charset="utf-8">'
            b'<LINK rel="preconnect" href="https://example.test">'
            b'<base href="https://example.test/"><meta http-equiv="refresh" content="0;url=https://example.test/">'
            b'<meta name="viewport" content="width=device-width"></head><body>proof</body></html>'
        )
        sha256 = self.home.upload("bot-a", page)["sha256"]
        reply = self._get(sha256)
        shown = reply.content()
        self.assertEqual((reply.header("Content-Length"), len(shown)), (str(len(page)), len(page)))
        self.assertEqual(shown, inert_html(page))
        self.assertNotRegex(shown, rb"(?i)<(link|base)[\s/>]")
        self.assertNotIn(b"<meta http-equiv", shown)
        self.assertIn(b'<meta name="viewport" content="width=device-width"></head><body>proof</body>', shown)
        part = self._get(sha256, "bytes=50-80")
        self.assertEqual((part.status, part.content()), (206, shown[50:81]))
        self.assertEqual(self._get(sha256, query="download=1").content(), page)

    def test_head_answers_without_a_body(self) -> None:
        reply = self._get(self.sha256, method="HEAD")
        self.assertEqual((reply.status, reply.content()), (200, b""))
        self.assertEqual(reply.header("Content-Length"), str(len(self.data)))


if __name__ == "__main__":
    unittest.main()
