import pathlib
from collections.abc import Callable, Iterable, Mapping

from qd_cli import sockline
from qd_cli.envelope import KIND_RECEIPT, KIND_REPLY
from qd_cli.home import HomeDeferredError, HomeRefusedError, HomeStoreError, StoredMedia
from qd_cli.httpwire import Secret
from qd_cli.media import blob_size, read_chunks
from qd_cli.wire import KIND_CARD, local_card, local_reply, seat_chat

MEDIA_TIMEOUT_SECONDS = 30.0
REFUSALS = frozenset({"attachment", "bad_request", "key_conflict", "picture_refused", "quote"})
DEFERRALS = frozenset({"not_addressed", "short_body", "too_large"})
CODE_CHARS = 40
BEARER = "Bearer "

SocketCall = Callable[[pathlib.Path, Mapping[str, object], Iterable[bytes], float], dict[str, object]]


def local_receipt(item: Mapping[str, object]) -> dict[str, object]:
    return {**item, "op": "receipt"}


REQUESTS: Mapping[object, Callable[[Mapping[str, object]], dict[str, object]]] = {
    KIND_RECEIPT: local_receipt,
    KIND_REPLY: local_reply,
    KIND_CARD: local_card,
}


class SeatSocketHome:
    def __init__(self, path: pathlib.Path, seat_id: str, token: Secret, call: SocketCall = sockline.call) -> None:
        self.path = path
        self.seat_id = seat_id
        self.token = token
        self.call = call

    def _ask(
        self,
        request: Mapping[str, object],
        body: Iterable[bytes] = (),
        timeout: float = sockline.TIMEOUT_SECONDS,
    ) -> dict[str, object]:
        signed = {**request, "seat_id": self.seat_id, "token": self.token.bearer().removeprefix(BEARER)}
        try:
            reply = self.call(self.path, signed, body, timeout)
        except sockline.FAILURES as error:
            raise HomeStoreError(f"seat.sock is not reachable ({type(error).__name__})") from error
        if reply.get("ok") is True:
            return reply
        code = str(reply.get("error") or "unknown")[:CODE_CHARS]
        if code in REFUSALS:
            raise HomeRefusedError(f"the local home store refused it: {code}")
        if code in DEFERRALS:
            raise HomeDeferredError(f"the local home store set it aside for now: {code}")
        if code == "forbidden":
            raise HomeStoreError("the local home store does not take this seat's token; check QD_BOT_TOKEN_FILE")
        raise HomeStoreError(f"the local home store answered {code!r}")

    def fetch(self) -> list[dict[str, object]]:
        messages = self._ask({"op": "inbox"}).get("messages")
        return (
            [seat_chat(message) for message in messages if isinstance(message, dict)]
            if isinstance(messages, list)
            else []
        )

    def send(self, item: Mapping[str, object]) -> None:
        request = REQUESTS.get(item.get("kind"))
        if request is None:
            raise HomeRefusedError(f"the local home store takes no {item.get('kind')}")
        self._ask(request(item))

    def put_media(self, name: str, path: pathlib.Path) -> StoredMedia:
        request = {"name": name, "op": "media", "size": blob_size(path)}
        reply = self._ask(request, read_chunks(path), MEDIA_TIMEOUT_SECONDS)
        sha256, mime, size = reply.get("sha256"), reply.get("mime"), reply.get("size")
        if not isinstance(sha256, str) or not isinstance(mime, str) or type(size) is not int:
            raise HomeStoreError("the local home store's media answer is malformed")
        return StoredMedia(sha256=sha256, mime=mime, size_bytes=size)
