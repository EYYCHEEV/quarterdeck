import json
import re
import time
from collections.abc import Callable, Iterator, Mapping
from urllib.parse import parse_qsl

import v2_live
import v2_media
import v2_store

JSON_LIMIT = 1024 * 1024
RECEIPT_PATH = "/bot/chat/receipt"
SNAPSHOT_PATH = "/bot/fleet/snapshot"
COMMANDS_PATH = "/bot/fleet/commands"
ANSWER_PATH = "/bot/fleet/answer-receipt"
MEDIA_PATH = "/bot/media"
MEDIA_ITEM = re.compile(r"/bot/media/([0-9a-f]{64})")
ROUTES = {
    RECEIPT_PATH: "POST",
    SNAPSHOT_PATH: "POST",
    COMMANDS_PATH: "GET",
    ANSWER_PATH: "POST",
    MEDIA_PATH: "POST",
}
RECEIPT_FORMAT = "chat-receipt/1"
RECEIPT_KEYS = frozenset(
    {"at_unix", "format", "gen", "id", "kind", "msg_id", "seat_id", "state"}
)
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
BEARER = re.compile(r"Bearer ([\x21-\x7e]{1,200})")


def refused_credential() -> v2_live.RouteRefused:
    return v2_live.RouteRefused(401, "credential")


def bad_request() -> v2_live.RouteRefused:
    return v2_live.RouteRefused(400, "bad_request")


def forbidden() -> v2_live.RouteRefused:
    return v2_live.RouteRefused(403, "forbidden")


def not_found() -> v2_live.RouteRefused:
    return v2_live.RouteRefused(404, "not_found")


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


class BotRoutes:
    def __init__(
        self,
        store: v2_store.V2Store,
        media: v2_media.MediaFiles,
        hub: v2_live.CommandHub,
        *,
        addressed: Callable[[str, str], bool],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.media = media
        self.hub = hub
        self._addressed = addressed
        self._clock = clock

    @staticmethod
    def owns(path: str) -> bool:
        return path == "/bot" or path.startswith("/bot/")

    @staticmethod
    def allowed(path: str) -> str | None:
        if MEDIA_ITEM.fullmatch(path) is not None:
            return "HEAD"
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
            return [f"fleet:{ledger_id}" for ledger_id in ledgers]
        return [] if credential.realm is None else [credential.realm]

    def _receipt(
        self, credential: v2_store.Credential, document: dict[str, object]
    ) -> v2_live.Reply:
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
            marks = self.store.record_chat_receipt(
                credential.seat_id, msg_id, state, int(self._clock())
            )
        except v2_store.StoreRefused:
            raise bad_request() from None
        return v2_live.Reply(200, {"ok": True, "state": marks.state})

    def _snapshot(
        self, credential: v2_store.Credential, document: dict[str, object]
    ) -> v2_live.Reply:
        machine_uid = self._machine(credential)
        nonce = document.get("session_nonce")
        snapshot = document.get("snapshot")
        if (
            set(document) != SNAPSHOT_BODY
            or not isinstance(nonce, str)
            or not isinstance(snapshot, dict)
        ):
            raise bad_request()
        try:
            ingest = self.store.ingest_snapshot(machine_uid, nonce, snapshot)
        except v2_store.StoreRefused:
            raise bad_request() from None
        return v2_live.Reply(200, ingest.acknowledgement())

    def _answer(
        self, credential: v2_store.Credential, document: dict[str, object]
    ) -> v2_live.Reply:
        machine_uid = self._machine(credential)
        if set(document) != ANSWER_KEYS:
            raise bad_request()
        try:
            receipt = self.store.record_receipt(machine_uid, document)
        except v2_store.StoreRefused:
            raise not_found() from None
        return v2_live.Reply(200, {"ok": True, "answerState": receipt.answer_state})

    def _head(self, credential: v2_store.Credential, sha256: str) -> v2_live.Reply:
        blob = self.store.blob(sha256)
        realms = self._realms(credential)
        if blob is None or not any(
            self.store.granted(sha256, realm) for realm in realms
        ):
            raise not_found()
        return v2_live.Reply(
            200,
            None,
            (
                ("Content-Type", blob.mime),
                ("Content-Length", str(blob.size_bytes)),
                ("X-Content-Type-Options", "nosniff"),
            ),
        )

    def handle(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> v2_live.Reply:
        try:
            item = MEDIA_ITEM.fullmatch(path)
            allowed = self.allowed(path)
            if allowed is None or path in (COMMANDS_PATH, MEDIA_PATH):
                raise not_found()
            if method != allowed:
                return v2_live.Reply(
                    405, {"error": "method not allowed"}, (("Allow", allowed),)
                )
            credential = self.credential(headers)
            if item is not None:
                return self._head(credential, item.group(1))
            document = json_object(headers, body)
            if path == RECEIPT_PATH:
                return self._receipt(credential, document)
            if path == SNAPSHOT_PATH:
                return self._snapshot(credential, document)
            return self._answer(credential, document)
        except v2_live.RouteRefused as refused:
            return refused.reply()

    def _upload_target(
        self, credential: v2_store.Credential, query: str
    ) -> tuple[str, bool, v2_store.Pending | None, str | None]:
        try:
            pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query))
        except ValueError:
            raise bad_request() from None
        fields = dict(pairs)
        if len(fields) != len(pairs) or not set(fields) <= UPLOAD_QUERY:
            raise bad_request()
        if credential.kind in v2_store.SEAT_KINDS:
            if fields or credential.realm is None:
                raise bad_request()
            return credential.realm, True, None, None
        machine_uid = self._machine(credential)
        request_key = fields.get("request_key")
        ledger_id = fields.get("ledger_id")
        if (request_key is None) == (ledger_id is None):
            raise bad_request()
        if request_key is not None:
            pending = self.store.pending(request_key)
            if pending is not None:
                if (
                    pending.machine_uid != machine_uid
                    or pending.command_kind != v2_store.FETCH_KIND
                ):
                    raise forbidden()
                return f"fleet:{pending.ledger_id}", False, pending, request_key
            receipt = self.store.receipt(request_key)
            if (
                receipt is None
                or receipt.command_kind != v2_store.FETCH_KIND
                or self.store.owner(receipt.ledger_id) != machine_uid
            ):
                raise not_found()
            return f"fleet:{receipt.ledger_id}", False, None, request_key
        if ledger_id is None or self.store.owner(ledger_id) != machine_uid:
            raise forbidden()
        return f"fleet:{ledger_id}", False, None, None

    def upload(
        self,
        headers: Mapping[str, str],
        query: str,
        reader: v2_media.ByteReader,
        length: int,
    ) -> v2_live.Reply:
        try:
            credential = self.credential(headers)
            realm, clean, pending, request_key = self._upload_target(credential, query)
            try:
                received = self.media.receive(reader, length, clean=clean)
            except v2_media.MediaTooLarge:
                raise v2_live.RouteRefused(413, "too_large") from None
            except v2_media.MediaRefused:
                raise bad_request() from None
            wanted = None if pending is None else pending.payload.get("proof_sha256")
            if request_key is not None and pending is None:
                receipt = self.store.receipt(request_key)
                wanted = None if receipt is None else receipt.detail.get("sha256")
            if request_key is not None and wanted != received.sha256:
                self.media.discard(received.path)
                raise v2_live.RouteRefused(422, "proof_mismatch")
            self.media.commit(received)
            settled = self.store.put_blob(
                received.sha256,
                received.mime,
                received.size,
                realm,
                request_key=request_key,
            )
            payload: dict[str, object] = {
                "sha256": received.sha256,
                "mime": received.mime,
                "size": received.size,
                "realm": realm,
            }
            if settled is not None:
                payload["answerState"] = settled.answer_state
            return v2_live.Reply(200, payload)
        except v2_live.RouteRefused as refused:
            return refused.reply()

    def commands(self, headers: Mapping[str, str]) -> Iterator[str]:
        machine_uid = self._machine(self.credential(headers))
        store = self.store
        return self.hub.frames(
            machine_uid,
            opened=lambda: store.stream_opened(machine_uid),
            closed=lambda: store.stream_closed(machine_uid),
            beat=lambda: store.heard(machine_uid),
        )

    def sweep(self) -> None:
        for machine_uid, fence in self.store.expired_fences():
            self.hub.publish(machine_uid, "fence", fence)
        self.store.settle_fetches(int(self._clock()))
        self.store.watch_states()
