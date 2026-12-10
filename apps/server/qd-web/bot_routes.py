import json
import re
import time
from collections.abc import Callable, Iterator, Mapping
from urllib.parse import parse_qsl

import v2_live
import v2_media
import v2_store
from media_store import backends

JSON_LIMIT = 1024 * 1024
RECEIPT_PATH = "/bot/chat/receipt"
SNAPSHOT_PATH = "/bot/fleet/snapshot"
COMMANDS_PATH = "/bot/fleet/commands"
ANSWER_PATH = "/bot/fleet/answer-receipt"
MEDIA_PATH = "/bot/media"
PLAN_PATH = "/bot/media/plan"
MEDIA_ITEM = re.compile(r"/bot/media/([0-9a-f]{64})")
MEDIA_COMPLETE = re.compile(r"/bot/media/([0-9a-f]{64})/complete")
ROUTES = {
    RECEIPT_PATH: "POST",
    SNAPSHOT_PATH: "POST",
    COMMANDS_PATH: "GET",
    ANSWER_PATH: "POST",
    MEDIA_PATH: "POST",
    PLAN_PATH: "POST",
}
RECEIPT_FORMAT = "chat-receipt/1"
RECEIPT_KEYS = frozenset({"at_unix", "format", "gen", "id", "kind", "msg_id", "seat_id", "state"})
SNAPSHOT_BODY = frozenset({"session_nonce", "snapshot"})
ANSWER_KEYS = frozenset(
    {
        "answer_state",
        "ask_id",
        "command_kind",
        "detail",
        "epoch",
        "ledger_id",
        "raw_card_id",
        "recorded_at_unix",
        "request_key",
    }
)
UPLOAD_QUERY = frozenset({"request_key", "ledger_id"})
PLAN_KEYS = frozenset({"sha256", "size", "mime"})
BEARER = re.compile(r"Bearer ([\x21-\x7e]{1,200})")


def refused_credential() -> v2_live.RouteRefusedError:
    return v2_live.RouteRefusedError(401, "credential")


def bad_request() -> v2_live.RouteRefusedError:
    return v2_live.RouteRefusedError(400, "bad_request")


def forbidden() -> v2_live.RouteRefusedError:
    return v2_live.RouteRefusedError(403, "forbidden")


def not_found() -> v2_live.RouteRefusedError:
    return v2_live.RouteRefusedError(404, "not_found")


def header(headers: Mapping[str, str], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


def json_object(headers: Mapping[str, str], body: bytes) -> dict[str, object]:
    if header(headers, "content-type") != "application/json" or len(body) > JSON_LIMIT:
        raise bad_request()
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise bad_request() from None
    if not isinstance(document, dict):
        raise bad_request()
    return document


def upload_fields(query: str) -> dict[str, str]:
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query))
    except ValueError:
        raise bad_request() from None
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise bad_request()
    return fields


def named_upload(document: Mapping[str, object], wanted: frozenset[str]) -> dict[str, str]:
    fields = {name: value for name, value in document.items() if name in UPLOAD_QUERY}
    if set(document) - UPLOAD_QUERY != wanted or not all(isinstance(value, str) for value in fields.values()):
        raise bad_request()
    return {name: str(value) for name, value in fields.items()}


class BotRoutes:
    def __init__(
        self,
        store: v2_store.V2Store,
        media: v2_media.MediaFiles,
        hub: v2_live.CommandHub,
        *,
        backend: backends.MediaBackend,
        addressed: Callable[[str, str], bool],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.media = media
        self.hub = hub
        self.backend = backend
        self._addressed = addressed
        self._clock = clock

    @staticmethod
    def owns(path: str) -> bool:
        return path == "/bot" or path.startswith("/bot/")

    @staticmethod
    def allowed(path: str) -> str | None:
        if MEDIA_ITEM.fullmatch(path) is not None:
            return "HEAD"
        if MEDIA_COMPLETE.fullmatch(path) is not None:
            return "POST"
        return ROUTES.get(path)

    def credential(self, headers: Mapping[str, str]) -> v2_store.Credential:
        matched = BEARER.fullmatch(header(headers, "authorization") or "")
        if matched is None:
            raise refused_credential()
        credential = self.store.authenticate(matched.group(1))
        if credential is None:
            raise refused_credential()
        if credential.machine_uid is not None:
            self.store.heard(credential.machine_uid)
        return credential

    @staticmethod
    def _machine(credential: v2_store.Credential) -> str:
        if credential.kind != "machine" or credential.machine_uid is None:
            raise forbidden()
        return credential.machine_uid

    def _realms(self, credential: v2_store.Credential) -> list[str]:
        if credential.machine_uid is not None:
            ledgers = self.store.machine_ledgers(credential.machine_uid)
            return [backends.fleet_realm(ledger_id) for ledger_id in ledgers]
        return [] if credential.realm is None else [credential.realm]

    def _receipt(self, credential: v2_store.Credential, document: dict[str, object]) -> v2_live.Reply:
        if credential.kind not in v2_store.SEAT_KINDS or credential.seat_id is None:
            raise forbidden()
        msg_id = document.get("msg_id")
        state = document.get("state")
        if (
            set(document) != RECEIPT_KEYS
            or document["format"] != RECEIPT_FORMAT
            or document["kind"] != "receipt"
            or not isinstance(msg_id, str)
            or not isinstance(state, str)
            or document["id"] != f"receipt-{state}-{msg_id}"
            or not v2_store.is_int(document["gen"])
            or not v2_store.is_int(document["at_unix"])
        ):
            raise bad_request()
        if document["seat_id"] != credential.seat_id:
            raise forbidden()
        if not self._addressed(credential.seat_id, msg_id):
            raise not_found()
        try:
            marks = self.store.record_chat_receipt(credential.seat_id, msg_id, state, int(self._clock()))
        except v2_store.StoreRefusedError:
            raise bad_request() from None
        return v2_live.Reply(200, {"ok": True, "state": marks.state})

    def _snapshot(self, credential: v2_store.Credential, document: dict[str, object]) -> v2_live.Reply:
        machine_uid = self._machine(credential)
        nonce = document.get("session_nonce")
        snapshot = document.get("snapshot")
        if set(document) != SNAPSHOT_BODY or not isinstance(nonce, str) or not isinstance(snapshot, dict):
            raise bad_request()
        try:
            ingest = self.store.ingest_snapshot(machine_uid, nonce, snapshot)
        except v2_store.StoreRefusedError:
            raise bad_request() from None
        return v2_live.Reply(200, ingest.acknowledgement())

    def _answer(self, credential: v2_store.Credential, document: dict[str, object]) -> v2_live.Reply:
        machine_uid = self._machine(credential)
        if set(document) != ANSWER_KEYS:
            raise bad_request()
        try:
            receipt = self.store.record_receipt(machine_uid, document)
        except v2_store.StoreRefusedError:
            raise not_found() from None
        return v2_live.Reply(200, {"ok": True, "answerState": receipt.answer_state})

    def _head(self, credential: v2_store.Credential, sha256: str) -> v2_live.Reply:
        for realm in self._realms(credential):
            held = self.backend.head(realm, sha256)
            if held is not None:
                return v2_live.Reply(
                    200,
                    None,
                    (
                        ("Content-Type", held.mime),
                        ("Content-Length", str(held.size_bytes)),
                        ("X-Content-Type-Options", "nosniff"),
                    ),
                )
        raise not_found()

    def _plan(self, credential: v2_store.Credential, document: dict[str, object]) -> v2_live.Reply:
        target = self._upload_target(credential, named_upload(document, PLAN_KEYS))
        sha256, size, mime = document["sha256"], document["size"], document["mime"]
        if not isinstance(sha256, str) or not v2_store.is_int(size) or not isinstance(mime, str):
            raise bad_request()
        ledger_id = backends.fleet_ledger(target.realm)
        if ledger_id is not None and target.request_key is None:
            return v2_live.Reply(200, {"mode": "direct", "url": None, "headers": {}, "expiresIn": 0})
        fleet = None
        try:
            if ledger_id is not None and target.request_key is not None:
                self._pinned(target, sha256)
                self.store.catalog.request_fetch(ledger_id, sha256, target.request_key)
                fleet = backends.FleetUpload(ledger_id, target.request_key)
            intent = backends.UploadIntent(target.realm, sha256, v2_store.as_int(size), mime, fleet, target.clean)
            plan = self.backend.begin_upload(intent)
        except backends.MediaError as refused:
            raise v2_live.RouteRefusedError(refused.status, refused.code) from None
        return v2_live.Reply(
            200,
            {"mode": plan.mode, "url": plan.url, "headers": dict(plan.headers), "expiresIn": plan.expires_in_s},
        )

    def _complete(self, credential: v2_store.Credential, sha256: str, document: dict[str, object]) -> v2_live.Reply:
        target = self._upload_target(credential, named_upload(document, frozenset()))
        self._pinned(target, sha256)
        try:
            held = self.backend.complete_upload(target.realm, sha256)
        except backends.MediaError as refused:
            raise v2_live.RouteRefusedError(refused.status, refused.code) from None
        settled = self.store.blob_arrived(sha256, target.request_key)
        return self._stored(held.sha256, held.mime, held.size_bytes, target.realm, settled)

    def handle(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> v2_live.Reply:
        try:
            item = MEDIA_ITEM.fullmatch(path)
            completed = MEDIA_COMPLETE.fullmatch(path)
            allowed = self.allowed(path)
            if allowed is None or path in (COMMANDS_PATH, MEDIA_PATH):
                raise not_found()
            if method != allowed:
                return v2_live.Reply(405, {"error": "method not allowed"}, (("Allow", allowed),))
            credential = self.credential(headers)
            if item is not None:
                return self._head(credential, item.group(1))
            document = json_object(headers, body)
            if completed is not None:
                return self._complete(credential, completed.group(1), document)
            if path == PLAN_PATH:
                return self._plan(credential, document)
            if path == RECEIPT_PATH:
                return self._receipt(credential, document)
            if path == SNAPSHOT_PATH:
                return self._snapshot(credential, document)
            return self._answer(credential, document)
        except v2_live.RouteRefusedError as refused:
            return refused.reply()

    def _upload_target(self, credential: v2_store.Credential, fields: Mapping[str, str]) -> v2_media.Target:
        if not set(fields) <= UPLOAD_QUERY:
            raise bad_request()
        if credential.kind in v2_store.SEAT_KINDS:
            if fields or credential.realm is None:
                raise bad_request()
            return v2_media.Target(credential.realm, True, None, None)
        machine_uid = self._machine(credential)
        request_key = fields.get("request_key")
        ledger_id = fields.get("ledger_id")
        if (request_key is None) == (ledger_id is None):
            raise bad_request()
        if request_key is not None:
            pending = self.store.pending(request_key)
            if pending is not None:
                if pending.machine_uid != machine_uid or pending.command_kind != v2_store.FETCH_KIND:
                    raise forbidden()
                wanted = pending.payload.get("proof_sha256")
                return v2_media.Target(backends.fleet_realm(pending.ledger_id), False, request_key, wanted)
            receipt = self.store.receipt(request_key)
            if (
                receipt is None
                or receipt.command_kind != v2_store.FETCH_KIND
                or self.store.owner(receipt.ledger_id) != machine_uid
            ):
                raise forbidden()
            wanted = receipt.detail.get("sha256")
            return v2_media.Target(backends.fleet_realm(receipt.ledger_id), False, request_key, wanted)
        if ledger_id is None or self.store.owner(ledger_id) != machine_uid:
            raise forbidden()
        return v2_media.Target(backends.fleet_realm(ledger_id), False, None, None)

    @staticmethod
    def _pinned(target: v2_media.Target, sha256: str) -> None:
        if target.request_key is not None and target.wanted != sha256:
            raise v2_live.RouteRefusedError(422, "proof_mismatch")

    @staticmethod
    def _stored(
        sha256: str,
        mime: str,
        size: int,
        realm: str,
        settled: v2_store.Receipt | None,
    ) -> v2_live.Reply:
        payload: dict[str, object] = {"sha256": sha256, "mime": mime, "size": size, "realm": realm}
        if settled is not None:
            payload["answerState"] = settled.answer_state
        return v2_live.Reply(200, payload)

    def keep(
        self,
        reader: v2_media.ByteReader,
        length: int,
        target: v2_media.Target,
    ) -> v2_live.Reply:
        try:
            received = self.media.receive(reader, length, clean=target.clean)
        except v2_media.MediaTooLargeError:
            raise v2_live.RouteRefusedError(413, "too_large") from None
        except v2_media.MediaRefusedError:
            raise bad_request() from None
        try:
            self._pinned(target, received.sha256)
        except v2_live.RouteRefusedError:
            self.media.discard(received.path)
            raise
        settled = self.store.put_blob(
            received.sha256,
            received.mime,
            received.size,
            target.realm,
            self.media.commit(received),
            request_key=target.request_key,
        )
        return self._stored(received.sha256, received.mime, received.size, target.realm, settled)

    def upload(
        self,
        headers: Mapping[str, str],
        query: str,
        reader: v2_media.ByteReader,
        length: int,
    ) -> v2_live.Reply:
        try:
            credential = self.credential(headers)
            return self.keep(reader, length, self._upload_target(credential, upload_fields(query)))
        except v2_live.RouteRefusedError as refused:
            return refused.reply()

    def commands(self, headers: Mapping[str, str]) -> Iterator[str]:
        machine_uid = self._machine(self.credential(headers))
        store = self.store
        return self.hub.frames(
            machine_uid,
            opened=lambda: store.stream_opened(machine_uid),
            closed=lambda: store.stream_closed(machine_uid),
        )

    def sweep(self) -> None:
        for machine_uid, fence in self.store.expired_fences():
            self.hub.publish(machine_uid, "fence", fence)
        self.store.settle_fetches(int(self._clock()))
        self.store.watch_states()
