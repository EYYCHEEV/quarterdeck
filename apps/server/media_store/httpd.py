from __future__ import annotations

import hashlib
import http
import json
import pathlib
import re
import resource
import signal
import sys
import threading
import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from socketserver import ThreadingMixIn
from typing import Any, Final, NoReturn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from wsgiref.types import StartResponse, WSGIEnvironment

from . import backends, sigv4

MEDIA_ROUTE: Final = re.compile(r"/(bot|captain)/media/([0-9a-f]{64})(/complete|/ticket)?")
PLAN_LIMIT_BYTES: Final = 16 * 1024
LOOPBACK: Final = "127.0.0.1"


class BoundedBody:
    def __init__(self, stream: backends.Readable, remaining: int) -> None:
        self._stream = stream
        self._remaining = remaining

    def read(self, size: int, /) -> bytes:
        if self._remaining == 0:
            return b""
        chunk = self._stream.read(min(size, self._remaining))
        if not chunk:
            raise backends.MediaRejectedError("upload ended before its Content-Length", code="incomplete_upload")
        self._remaining -= len(chunk)
        return chunk


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def json_response(status: int, payload: Mapping[str, object], *extra: tuple[str, str]) -> backends.MediaResponse:
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = (
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        *extra,
    )
    return backends.MediaResponse(status, headers, iter((body,)))


def error_response(error: backends.MediaError) -> backends.MediaResponse:
    extra = (("Retry-After", str(error.retry_after_s)),) if isinstance(error, backends.MediaUnavailableError) else ()
    return json_response(error.status, {"error": error.code, "message": error.message}, *extra)


def not_found() -> backends.MediaError:
    return backends.MediaError("request path is unknown", status=404, code="not_found")


def request_body(environ: WSGIEnvironment, limit: int) -> BoundedBody:
    declared = str(environ.get("CONTENT_LENGTH", ""))
    if not declared:
        raise backends.MediaRejectedError("upload needs a Content-Length", status=411, code="length_required")
    if not (declared.isascii() and declared.isdigit()):
        raise backends.MediaRejectedError("Content-Length must be one run of ASCII digits", code="bad_content_length")
    length = backends._clamped(declared, limit + 1)
    backends.require_size(length, limit)
    return BoundedBody(environ["wsgi.input"], length)


def fleet_upload(source: Mapping[str, Any]) -> backends.FleetUpload | None:
    ledger_id = source.get("ledger")
    if not isinstance(ledger_id, str):
        return None
    request_key = source.get("request_key")
    return backends.FleetUpload(ledger_id, request_key if isinstance(request_key, str) else None)


def reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not a JSON number")


def plan_intent(realm: str, raw: bytes) -> backends.UploadIntent:
    try:
        wanted = json.loads(raw, parse_constant=reject_constant)
        size = wanted["size"]
        if not isinstance(size, int) or isinstance(size, bool):
            raise TypeError("size must be a whole number of bytes")
        return backends.UploadIntent(realm, str(wanted["sha256"]), size, str(wanted["mime"]), fleet_upload(wanted))
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError) as error:
        raise backends.MediaRejectedError("upload plan request is malformed", code="plan_malformed") from error


@dataclass(frozen=True, slots=True)
class MediaApp:
    backend: backends.MediaBackend
    catalog: backends.MediaCatalog
    realms: Mapping[str, str]

    def __call__(self, environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        try:
            response = self._route(environ)
        except backends.MediaError as error:
            response = error_response(error)
        start_response(f"{response.status} {http.HTTPStatus(response.status).phrase}", list(response.headers))
        return () if environ["REQUEST_METHOD"] == "HEAD" else response.body

    def _realm(self, environ: WSGIEnvironment) -> str:
        scheme, _, token = str(environ.get("HTTP_AUTHORIZATION", "")).partition(" ")
        realm = self.realms.get(token_digest(token)) if scheme == "Bearer" else None
        if realm is None:
            raise backends.MediaError("sign in to read media", status=401, code="unauthenticated")
        return realm

    def _route(self, environ: WSGIEnvironment) -> backends.MediaResponse:
        method = str(environ["REQUEST_METHOD"])
        path = str(environ.get("PATH_INFO", ""))
        query = dict(urllib.parse.parse_qsl(str(environ.get("QUERY_STRING", ""))))
        realm = self._realm(environ)
        if (method, path) == ("GET", "/captain/api/meta"):
            return self._meta()
        if (method, path) == ("GET", "/captain/api/proofs"):
            return self._proofs(realm, query.get("ledger", ""))
        if (method, path) == ("POST", "/bot/media/plan"):
            return self._plan(realm, environ)
        if (method, path) == ("POST", "/bot/media"):
            return self._ingest(realm, environ, query)
        match = MEDIA_ROUTE.fullmatch(path)
        if match is None:
            raise not_found()
        return self._media(realm, method, (match[1], match[2], match[3]), environ.get("HTTP_RANGE"), query)

    def _meta(self) -> backends.MediaResponse:
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return json_response(200, {"backend": self.backend.name, "features": ["media-range"], "peakRssKib": peak})

    def _proofs(self, realm: str, ledger_id: str) -> backends.MediaResponse:
        if realm not in (backends.CAPTAIN_REALM, backends.fleet_realm(ledger_id)):
            raise backends.MediaDeniedError
        proofs = [
            {**asdict(entry), "state": self.catalog.proof_status(ledger_id, entry.sha256).state}
            for entry in self.catalog.manifest(ledger_id)
        ]
        return json_response(200, {"ledgerId": ledger_id, "proofs": proofs})

    def _plan(self, realm: str, environ: WSGIEnvironment) -> backends.MediaResponse:
        body = request_body(environ, PLAN_LIMIT_BYTES)
        raw = b"".join(iter(lambda: body.read(PLAN_LIMIT_BYTES), b""))
        return json_response(200, asdict(self.backend.begin_upload(plan_intent(realm, raw))))

    def _ingest(self, realm: str, environ: WSGIEnvironment, query: Mapping[str, str]) -> backends.MediaResponse:
        info = self.backend.ingest(
            realm,
            request_body(environ, backends.MAX_OBJECT_BYTES),
            declared_mime=environ.get("CONTENT_TYPE"),
            name=query.get("name"),
            expected_sha256=query.get("sha256"),
            fleet=fleet_upload(query),
        )
        return json_response(201, asdict(info))

    def _media(
        self,
        realm: str,
        method: str,
        route: tuple[str, str, str | None],
        range_header: str | None,
        query: Mapping[str, str],
    ) -> backends.MediaResponse:
        scope, sha256, action = route
        if (scope, action, method) == ("bot", "/complete", "POST"):
            return json_response(200, asdict(self.backend.complete_upload(realm, sha256)))
        if (scope, action, method) == ("bot", None, "HEAD"):
            info = self.backend.head(realm, sha256)
            if info is None:
                raise not_found()
            return backends.MediaResponse(
                200, (("Content-Type", info.mime), ("Content-Length", str(info.size_bytes))), iter(())
            )
        if (scope, action, method) == ("captain", "/ticket", "GET"):
            return json_response(200, asdict(self.backend.ticket(realm, sha256)))
        download = query.get("download") == "1"
        if (scope, action, method) == ("captain", None, "HEAD"):
            held = self.backend.head(realm, sha256)
            if held is None:
                raise backends.MediaDeniedError
            described = (*backends.entity_headers(held, download=download), ("Content-Length", str(held.size_bytes)))
            return backends.MediaResponse(200, described, iter(()))
        if (scope, action, method) == ("captain", None, "GET"):
            return self.backend.serve(realm, sha256, range_header=range_header, download=download)
        raise not_found()


class _Handler(WSGIRequestHandler):
    def log_message(self, *_: object) -> None:
        pass

    def get_environ(self) -> dict[str, Any]:
        environ = super().get_environ()
        if self.headers.get("content-type") is None:
            del environ["CONTENT_TYPE"]
        lengths = self.headers.get_all("content-length", [])
        if len(lengths) > 1:
            environ["CONTENT_LENGTH"] = ",".join(lengths)
        return environ


class _ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    request_queue_size = 128


class MediaHttpServer:
    def __init__(self, app: MediaApp, *, port: int = 0) -> None:
        self._server = make_server(LOOPBACK, port, app, server_class=_ThreadingServer, handler_class=_Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self.port = self._server.server_port

    def start(self) -> None:
        self._thread.start()

    def serve_forever(self) -> None:
        self._server.serve_forever()

    def stop(self) -> None:
        if self._thread.is_alive():
            self._server.shutdown()
            self._thread.join()
        self._server.server_close()


def backend_from_config(config: Mapping[str, Any]) -> tuple[backends.MediaCatalog, backends.MediaBackend]:
    root = pathlib.Path(config["root"])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    catalog = backends.MediaCatalog(root / "state.db")
    disk = backends.DiskStreamingMediaBackend(catalog, root / "media")
    store = config.get("s3")
    if store is None:
        return catalog, disk
    presigner = sigv4.S3Presigner(
        sigv4.Credentials(store["access_key_id"], store["secret_access_key"]),
        sigv4.Endpoint(store["scheme"], store["authority"], store["region"]),
        store["bucket"],
        default_ttl_s=store["ttl_s"],
    )
    return catalog, backends.S3PresignedMediaBackend(catalog, presigner, disk)


def _terminate(*_: object) -> None:
    raise SystemExit(0)


def main() -> int:
    config = json.load(sys.stdin)
    catalog, backend = backend_from_config(config)
    server = MediaHttpServer(MediaApp(backend, catalog, config["realms"]), port=config.get("port", 0))
    signal.signal(signal.SIGTERM, _terminate)
    sys.stdout.write(json.dumps({"port": server.port}) + "\n")
    sys.stdout.flush()
    try:
        server.serve_forever()
    finally:
        server.stop()
        catalog.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
