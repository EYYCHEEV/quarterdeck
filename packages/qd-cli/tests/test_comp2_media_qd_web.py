import base64
import hashlib
import http.server
import importlib
import io
import json
import os
import pathlib
import struct
import sys
import threading
import unittest
import urllib.parse
import zlib
from collections.abc import Mapping
from typing import Any
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

from comp2_uplink_support import (
    LEDGER_A,
    MACHINE,
    FakeLedger,
    FakeLedgerSockets,
    fleet_document,
    proof_entry,
    write_atomic,
    write_fleet,
    write_pin,
)

from qd_cli import mime
from qd_cli.command_verify import ALG_COMPOSITE, KEY_FILE_FORMAT
from qd_cli.home import StoredMedia
from qd_cli.hosted_home import BotRoutes
from qd_cli.httpwire import HttpBody, Secret, http_call
from qd_cli.uplink import FETCH_PROOF, HttpUplinkServer, KeyRing, Uplink, UplinkConfig

QD_WEB_TESTS = HERE.parents[2] / "apps" / "server" / "qd-web" / "tests"
HOME = "https://example.test"
SEAT = "bot-a"
SEAT_REALM = f"seat:{SEAT}"
FLEET_REALM = f"fleet:{LEDGER_A}"
BUCKET = "qd-media"
EBML = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84"
WEBM = EBML + b"webm" + bytes(range(256)) * 300
MATROSKA = EBML[:-1] + b"\x88matroska" + bytes(64)
QUICKTIME = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  "
PROOF = bytes(range(256)) * 600
PAGE = b"<!doctype html><html><body>pytest 99/99 passed</body></html>\n"
NOTES = b"Proof of the fix\n<p>It passes.</p>\n"
LOCATION = b"MM\x00*LOCATION-EXAMPLE"
SAMPLES = {
    "png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
    "jpeg": b"\xff\xd8\xff\xe0\x00\x10JFIF",
    "gif": b"GIF89a\x01\x00\x01\x00",
    "webp": b"RIFF\x1a\x00\x00\x00WEBPVP8 ",
    "webm": WEBM[:128],
    "matroska": MATROSKA,
    "mp4": b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
    "an ftyp box of another brand": QUICKTIME,
    "pdf": b"%PDF-1.7\n",
    "gzip": b"\x1f\x8b\x08\x00",
    "zip": b"PK\x03\x04\x14\x00",
    "zstd": b"\x28\xb5\x2f\xfd\x04",
    "tar": bytes(257) + b"ustar\x0000",
    "a page": PAGE,
    "a page behind a mark and blank lines": b"\xef\xbb\xbf \r\n\t<HTML lang='en'>",
    "a fragment": b"<p>It passes.</p>",
    "a comment": b"<!--note--><em>x</em>",
    "xml": b"<?xml version='1.0'?><a/>",
    "svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    "a tag that opens no page": b"<article>words</article>",
    "notes": NOTES,
    "notes cut inside a letter": "caf\u00e9 au lait \u00e9".encode()[:-1],
    "notes in another encoding": b"caf\xe9 au lait and more words",
    "a terminal colour": b"\x1b[0m done\n",
    "a control byte": b"done\x00\n",
    "bytes": PROOF[:512],
    "nothing": b"",
}
SNIFFED = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "webm": "video/webm",
    "matroska": "video/x-matroska",
    "mp4": "video/mp4",
    "an ftyp box of another brand": "application/octet-stream",
    "pdf": "application/pdf",
    "gzip": "application/gzip",
    "zip": "application/zip",
    "zstd": "application/zstd",
    "tar": "application/x-tar",
    "a page": "text/html",
    "a fragment": "text/html",
    "xml": "application/xml",
    "notes": "text/plain",
    "notes cut inside a letter": "text/plain",
    "notes in another encoding": "application/octet-stream",
    "bytes": "application/octet-stream",
    "nothing": "application/octet-stream",
}
NAMED = (
    (MATROSKA, "clip.webm", "video/webm"),
    (MATROSKA, "clip.mkv", "video/x-matroska"),
    (MATROSKA, "clip.txt", "video/x-matroska"),
    (QUICKTIME, "clip.MP4", "video/mp4"),
    (QUICKTIME, "clip.mov", "application/octet-stream"),
    (PROOF[:512], "clip.mp4", "application/octet-stream"),
    (NOTES, "notes.html", "text/html"),
    (NOTES, "NOTES.HTM", "text/html"),
    (NOTES, "notes.txt", "text/plain"),
    (NOTES, "notes.webm", "text/plain"),
    (PAGE, "page.txt", "text/html"),
    (PROOF[:512], "page.html", "application/octet-stream"),
    (SAMPLES["png"], "shot.html", "image/png"),
    (WEBM[:128], "clip.mkv", "video/webm"),
)


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


PICTURE = (
    b"\x89PNG\r\n\x1a\n"
    + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
    + chunk(b"eXIf", LOCATION)
    + chunk(b"tEXt", b"Comment\x00taken on host-a")
    + chunk(b"IDAT", zlib.compress(b"\x00\x00"))
    + chunk(b"IEND", b"")
)


def checksum(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")


class ObjectStore:
    def __init__(self) -> None:
        self.held: dict[str, bytes] = {}
        self.puts: list[tuple[str, dict[str, str]]] = []
        self.guard = threading.Lock()

        def dispatch(handler: http.server.BaseHTTPRequestHandler) -> None:
            self.serve(handler)

        handler = type(
            "Handler",
            (http.server.BaseHTTPRequestHandler,),
            {
                "do_HEAD": dispatch,
                "do_PUT": dispatch,
                "log_message": lambda *_args: None,
                "protocol_version": "HTTP/1.1",
            },
        )
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def serve(self, handler: http.server.BaseHTTPRequestHandler) -> None:
        parts = urllib.parse.urlsplit(handler.path)
        headers = {name.lower(): value for name, value in handler.headers.items()}
        body = handler.rfile.read(int(headers.get("content-length") or 0)) if handler.command == "PUT" else b""
        answered: dict[str, str] = {"Content-Length": "0"}
        with self.guard:
            if handler.command == "PUT":
                self.puts.append((parts.path, headers))
                signed = "X-Amz-Signature=" in parts.query and "content-type" in headers
                status = 200 if signed and headers.get("x-amz-checksum-sha256") == checksum(body) else 400
                if status == 200:
                    self.held[parts.path] = body
            else:
                kept = self.held.get(parts.path)
                status = 404 if kept is None else 200
                if kept is not None:
                    answered = {"Content-Length": str(len(kept)), "x-amz-checksum-sha256": checksum(kept)}
        handler.send_response(status)
        for name, value in {**answered, "Connection": "close"}.items():
            handler.send_header(name, value)
        handler.end_headers()
        handler.close_connection = True

    def close(self) -> None:
        self.httpd.shutdown()
        self.thread.join()
        self.httpd.server_close()


class SniffTest(unittest.TestCase):
    exif_clean: Any
    backends: Any

    @classmethod
    def setUpClass(cls) -> None:
        patch = mock.patch.object(sys, "path", [str(QD_WEB_TESTS), *sys.path])
        patch.start()
        cls.addClassCleanup(patch.stop)
        cls.backends = importlib.import_module("v2_support").v2_media.backends
        cls.exif_clean = cls.backends.exif_clean

    def test_the_first_bytes_name_the_type_the_server_would_name(self) -> None:
        for label, head in SAMPLES.items():
            with self.subTest(sample=label):
                self.assertEqual(mime.sniff_mime(head), self.exif_clean.sniff_mime(head))
        self.assertEqual({label: mime.sniff_mime(SAMPLES[label]) for label in SNIFFED}, SNIFFED)

    def test_the_sniffed_type_is_one_the_server_takes_under_that_name(self) -> None:
        for label, head in SAMPLES.items():
            with self.subTest(sample=label):
                self.assertEqual(self.exif_clean.resolve_mime(mime.sniff_mime(head), head), mime.sniff_mime(head))

    def test_a_name_only_settles_what_the_bytes_leave_open(self) -> None:
        for head, name, expected in NAMED:
            with self.subTest(name=name, expected=expected):
                self.assertEqual(mime.sniff_mime(head, name), expected)

    def test_only_a_file_the_server_need_not_read_is_named_as_one_for_the_object_store(self) -> None:
        presigned = {label for label, head in SAMPLES.items() if mime.sniff_mime(head) in self.backends.PRESIGN_TYPES}
        through_the_server = {
            "a page",
            "a page behind a mark and blank lines",
            "a fragment",
            "a comment",
            "xml",
            "svg",
            "a tag that opens no page",
            "notes",
            "notes cut inside a letter",
            "a terminal colour",
        }
        self.assertEqual(presigned, set(SAMPLES) - through_the_server)


class StoredCase(unittest.TestCase):
    qd_web: Any
    remote = True

    @classmethod
    def setUpClass(cls) -> None:
        for patch in (mock.patch.object(sys, "path", [str(QD_WEB_TESTS), *sys.path]), mock.patch.dict(os.environ)):
            patch.start()
            cls.addClassCleanup(patch.stop)
        cls.qd_web = importlib.import_module("v2_support")

    def setUp(self) -> None:
        web = self.qd_web
        media = web.v2_media
        self.objects = ObjectStore()
        self.addCleanup(self.objects.close)
        self.clock = web.Clock()
        self.root = web.folder(self)
        self.store, _ = web.open_store(self, self.clock, self.root)
        self.files = media.MediaFiles(self.root / "blobs")
        settings = {
            media.BACKEND: "s3",
            media.ENDPOINT: self.objects.url,
            media.BUCKET: BUCKET,
            media.ACCESS_KEY_ID: "example-key-id",
            media.SECRET_ACCESS_KEY: "example-secret-key",
            media.VERIFY_HEAD: "1",
        }
        self.bots = web.bot_routes.BotRoutes(
            self.store,
            self.files,
            web.v2_live.CommandHub(),
            backend=media.backend_from(settings if self.remote else {}, self.store.catalog, self.root),
            addressed=lambda _seat, _message: False,
            clock=self.clock,
        )
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.seat = Secret(web.seat(self.store, SEAT))
        self.home = BotRoutes(HOME, self.seat, self.call)

    def call(self, method: str, url: str, headers: Mapping[str, str], body: HttpBody) -> tuple[int, bytes]:
        self.calls.append((method, url, dict(headers)))
        if not url.startswith(f"{HOME}/"):
            return http_call(method, url, headers, body)
        parts = urllib.parse.urlsplit(url)
        data = body if isinstance(body, bytes) else b"".join(body or ())
        if (method, parts.path) == ("POST", "/bot/media"):
            reply = self.bots.upload(headers, parts.query, io.BytesIO(data), int(headers["Content-Length"]))
        elif parts.query:
            return 400, b'{"error":"bad_request"}'
        else:
            reply = self.bots.handle(method, parts.path, headers, data)
        return reply.status, json.dumps(reply.payload).encode("utf-8")

    def file(self, name: str, data: bytes) -> pathlib.Path:
        path = pathlib.Path(self.root) / name
        path.write_bytes(data)
        return path

    def object_path(self, realm: str, sha256: str) -> str:
        return f"/{BUCKET}/{self.qd_web.v2_media.backends.object_key(realm, sha256)}"

    def on_disk(self) -> list[str]:
        return sorted(entry.name for entry in (pathlib.Path(self.root) / "blobs").iterdir() if entry.is_file())

    def where(self, realm: str, sha256: str) -> tuple[str | None, str | None]:
        catalog = self.store.catalog
        local, remote = catalog.disk_blob(realm, sha256), catalog.remote_object(realm, sha256)
        return (None if local is None else local[0].location, None if remote is None else remote.info.location)

    def routes(self) -> list[tuple[str, str]]:
        return [(method, url.removeprefix(HOME).partition("?")[0]) for method, url, _ in self.calls]

    def machine_link(self, proof: bytes) -> tuple[Uplink, dict[str, object]]:
        web = self.qd_web
        _, bearer = self.store.mint_credential("machine", label=MACHINE, machine_uid=MACHINE)
        self.store.stream_opened(MACHINE)
        fleets_root = pathlib.Path(self.root) / "sfleet" / "fleets"
        digest = hashlib.sha256(proof).hexdigest()
        key = f"tasks/a42/proofs/0001-{digest[:12]}"
        fleet_root = write_fleet(
            fleets_root, "main", fleet_document(LEDGER_A, fleet="main", proofs=[proof_entry(proof)])
        )
        write_atomic(fleet_root / "bucket" / key, proof)
        ledger = FakeLedger(fleet_root)
        ledger.ask("a42")
        ledger.put("a42", key, proof)
        keys = pathlib.Path(self.root) / "keys"
        keys.mkdir(mode=0o755)
        pinned = {"alg": ALG_COMPOSITE, "format": KEY_FILE_FORMAT, "key_id": web.SIGNER_ID}
        write_pin(keys / f"{web.SIGNER_ID}.pub", {**pinned, "public_key": web.public_key().hex()})
        uplink = Uplink(
            UplinkConfig(MACHINE, fleets_root),
            HttpUplinkServer(HOME, Secret(bearer), self.call),
            KeyRing(keys),
            FakeLedgerSockets(),
            clock=self.clock,
            monotonic=self.clock,
        )
        uplink.rotate()
        uplink.scan()
        uplink.push()
        command, _ = web.command_signer().sign_pair(
            FETCH_PROOF,
            machine_uid=MACHINE,
            ledger_id=LEDGER_A,
            epoch=3,
            request_key="req-0002",
            expires_at_unix=int(self.clock.now) + 30,
            payload={"ask_id": "a42", "proof_sha256": digest},
        )
        self.store.record_command(command.envelope(), None)
        self.calls.clear()
        return uplink, command.envelope()


class ObjectStoreUploadTest(StoredCase):
    def test_a_seats_video_lands_in_the_object_store_and_never_on_the_servers_disk(self) -> None:
        sha256 = hashlib.sha256(WEBM).hexdigest()
        stored = self.home.put_media(self.file("clip.webm", WEBM))
        self.assertEqual(stored, StoredMedia(sha256=sha256, mime="video/webm", size_bytes=len(WEBM)))
        path = self.object_path(SEAT_REALM, sha256)
        self.assertEqual(self.objects.held, {path: WEBM})
        self.assertEqual((self.bots.backend.name, self.where(SEAT_REALM, sha256)), ("s3-presigned", (None, "s3")))
        self.assertEqual(self.on_disk(), [])
        self.assertEqual(
            self.routes(),
            [("POST", "/bot/media/plan"), ("PUT", self.objects.url + path), ("POST", f"/bot/media/{sha256}/complete")],
        )
        [(_, sent)] = self.objects.puts
        self.assertEqual(
            (sent["content-type"], sent["content-length"], sent["x-amz-checksum-sha256"]),
            ("video/webm", str(len(WEBM)), checksum(WEBM)),
        )
        self.assertNotIn("authorization", sent)
        self.assertNotIn(self.seat.bearer(), repr(self.calls[1]))

    def test_a_seats_picture_goes_through_the_server_and_is_kept_on_disk_without_its_metadata(self) -> None:
        stored = self.home.put_media(self.file("shot.png", PICTURE))
        kept = (pathlib.Path(self.root) / "blobs" / stored.sha256).read_bytes()
        self.assertEqual((stored.mime, stored.size_bytes), ("image/png", len(kept)))
        self.assertEqual(hashlib.sha256(kept).hexdigest(), stored.sha256)
        self.assertLess(len(kept), len(PICTURE))
        for metadata in (b"LOCATION", b"eXIf", b"host-a"):
            self.assertNotIn(metadata, kept)
        self.assertEqual(self.where(SEAT_REALM, stored.sha256), ("disk", None))
        self.assertEqual((self.objects.puts, self.objects.held), ([], {}))
        self.assertEqual(self.routes(), [("POST", "/bot/media/plan"), ("POST", "/bot/media")])

    def test_a_machines_binary_proof_lands_in_the_object_store_and_settles_its_fetch(self) -> None:
        sha256 = hashlib.sha256(PROOF).hexdigest()
        uplink, command = self.machine_link(PROOF)
        self.assertEqual(uplink.handle({"command": command, "note": ""}), "proof_uploaded")
        path = self.object_path(FLEET_REALM, sha256)
        self.assertEqual(self.objects.held, {path: PROOF})
        self.assertEqual(self.where(FLEET_REALM, sha256), (None, "s3"))
        self.assertEqual(self.on_disk(), [])
        self.assertEqual(
            self.routes(),
            [("POST", "/bot/media/plan"), ("PUT", self.objects.url + path), ("POST", f"/bot/media/{sha256}/complete")],
        )
        [(_, sent)] = self.objects.puts
        self.assertEqual(sent["content-type"], "application/octet-stream")
        self.assertNotIn("authorization", sent)
        self.assertNotIn("Authorization", self.calls[1][2])
        receipt = self.store.receipt("req-0002")
        self.assertEqual((receipt.answer_state, receipt.detail), ("applied", {"sha256": sha256, "available": True}))
        self.assertIsNone(self.store.pending("req-0002"))

    def test_a_machines_page_goes_through_the_server_and_settles_its_fetch(self) -> None:
        sha256 = hashlib.sha256(PAGE).hexdigest()
        uplink, command = self.machine_link(PAGE)
        self.assertEqual(uplink.handle({"command": command, "note": ""}), "proof_uploaded")
        self.assertEqual(self.where(FLEET_REALM, sha256), ("disk", None))
        self.assertEqual((self.on_disk(), self.objects.puts), ([sha256], []))
        self.assertEqual(self.routes(), [("POST", "/bot/media/plan"), ("POST", "/bot/media")])
        self.assertEqual(self.store.receipt("req-0002").answer_state, "applied")

    def test_an_upload_the_object_store_never_took_is_not_reported_stored(self) -> None:
        sha256 = hashlib.sha256(PROOF).hexdigest()
        uplink, command = self.machine_link(PROOF)
        self.objects.close()
        self.assertEqual(uplink.handle({"command": command, "note": ""}), "server_refused")
        self.assertEqual([route for _, route in self.routes() if route.endswith("/complete")], [])
        self.assertEqual(self.where(FLEET_REALM, sha256), (None, None))
        self.assertIsNotNone(self.store.pending("req-0002"))


class DiskUploadTest(StoredCase):
    remote = False

    def test_a_server_that_keeps_files_on_disk_still_takes_every_upload_itself(self) -> None:
        clip = hashlib.sha256(WEBM).hexdigest()
        proof = hashlib.sha256(PROOF).hexdigest()
        stored = self.home.put_media(self.file("clip.webm", WEBM))
        self.assertEqual(stored, StoredMedia(sha256=clip, mime="video/webm", size_bytes=len(WEBM)))
        uplink, command = self.machine_link(PROOF)
        self.assertEqual(uplink.handle({"command": command, "note": ""}), "proof_uploaded")
        self.assertEqual((self.where(SEAT_REALM, clip), self.where(FLEET_REALM, proof)), (("disk", None),) * 2)
        self.assertEqual((self.on_disk(), self.objects.puts), (sorted([clip, proof]), []))
        self.assertEqual(self.routes(), [("POST", "/bot/media/plan"), ("POST", "/bot/media")])
        self.assertEqual(self.store.receipt("req-0002").answer_state, "applied")


if __name__ == "__main__":
    unittest.main()
