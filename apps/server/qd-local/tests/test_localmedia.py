import hashlib
import stat
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from localmedia import MediaRefusedError
from media_rules import MAX_MEDIA_BYTES
from picture_clean import clean

import support


class MediaCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = support.Home()
        self.addCleanup(self.home.close)
        self.home.register("bot-a")
        self.home.login()
        self.media_csp = support.contract()["mediaCsp"]

    def _get(self, sha256: str, span: str | None = None, query: str = "") -> support.Reply:
        headers: dict[str, str | None] = {} if span is None else {"Range": span}
        return self.home.call("GET", f"/captain/media/{sha256}{query}", headers=headers)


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

    def test_an_ungranted_blob_is_forbidden_whole_and_by_range(self) -> None:
        self.home.store._db.execute("DELETE FROM blob_grants")
        for span in (None, "bytes=0-9", "bytes=999999999-"):
            reply = self._get(self.sha256, span)
            self.assertEqual((reply.status, reply.json), (403, {"error": "forbidden"}))
            self.assertIsNone(reply.response.stream)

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
        saved = self._get(page, query="?download=1").header("Content-Disposition") or ""
        self.assertTrue(inline.startswith("inline"))
        self.assertTrue(saved.startswith("attachment"))
        self.assertEqual(self._get(page, query="?download=yes").status, 400)
        self.assertEqual(self._get(page, query="?path=/etc/hosts").status, 400)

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

    def test_head_answers_without_a_body(self) -> None:
        reply = self.home.call("HEAD", f"/captain/media/{self.sha256}")
        self.assertEqual((reply.status, reply.content()), (200, b""))
        self.assertEqual(reply.header("Content-Length"), str(len(self.data)))


if __name__ == "__main__":
    unittest.main()
