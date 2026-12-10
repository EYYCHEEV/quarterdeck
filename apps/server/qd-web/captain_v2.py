import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

import signer
import v2_live
import v2_store

BODY_LIMIT = 16_384
NOTE_LIMIT = 4000
WAIT_SECONDS = 2.0
META_PATH = "/captain/api/meta"
PREFERENCES_PATH = "/captain/api/preferences"
FLEETS_PATH = "/captain/fleets"
CREDENTIALS_PATH = "/captain/api/credentials"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CARD_ANSWER = re.compile(rf"/captain/cards/fleet:({UUID}):([0-9]{{1,9}}):([A-Za-z0-9._-]{{1,80}})/answer")
ASK_ACTION = re.compile(
    rf"/captain/asks/({UUID}):([0-9]{{1,9}}):([a-z0-9][a-z0-9_-]{{0,28}})"
    r"/(rank|fetch-proof)"
)
MACHINE_FENCE = re.compile(r"/captain/api/machines/([A-Za-z0-9][A-Za-z0-9._-]{0,63})/fence")
LEDGER_EPOCH = re.compile(rf"/captain/api/ledgers/({UUID})/assign-epoch")
CREDENTIAL_REVOKE = re.compile(r"/captain/api/credentials/([0-9a-f]{16})/revoke")
FEATURES = (
    "quote",
    "delivered",
    "read",
    "answers",
    "media-range",
    "fleet-ledger",
    "forward",
    "preferences",
)
ANSWER_FIELDS = frozenset({"rev", "offerHash", "pick", "note", "requestKey", "csrf"})
RANK_FIELDS = frozenset({"captainRank", "requestKey", "csrf"})
FETCH_FIELDS = frozenset({"proofSha256", "requestKey", "csrf"})
PREFERENCE_FIELDS = frozenset({"theme", "csrf"})
CSRF_FIELDS = frozenset({"csrf"})
MINT_REQUIRED = frozenset({"kind", "label", "csrf"})
MINT_OPTIONAL = frozenset({"seatId", "machineUid", "pushTier"})


class Sessions(Protocol):
    def authenticate(self, request: object) -> object: ...

    def admit_post(self, request: object) -> None: ...

    def authorize_post(self, request: object, _csrf: str, /) -> object: ...

    def issue_csrf(self, owner: object) -> str: ...

    def fresh_until(self, owner: object) -> float: ...


def bad_request() -> v2_live.RouteRefusedError:
    return v2_live.RouteRefusedError(400, "bad_request")


def not_found() -> v2_live.RouteRefusedError:
    return v2_live.RouteRefusedError(404, "not_found")


def fields(
    body: bytes,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> dict[str, object]:
    if len(body) > BODY_LIMIT:
        raise v2_live.RouteRefusedError(413, "too_large")
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise bad_request() from None
    if (
        not isinstance(document, dict)
        or not required <= set(document) <= required | optional
        or not isinstance(document.get("csrf"), str)
    ):
        raise bad_request()
    return document


def request_key_of(document: Mapping[str, object]) -> str:
    key = document["requestKey"]
    if not isinstance(key, str) or signer.REQUEST_KEY.fullmatch(key) is None:
        raise bad_request()
    return key


class CaptainRoutes:
    def __init__(
        self,
        store: v2_store.V2Store,
        sessions: Sessions,
        command_signer: signer.CommandSigner | None,
        *,
        dispatch: Callable[[str, Mapping[str, object]], int],
        disconnect: Callable[[str], None],
        as_post: Callable[[object], object],
        stale: Callable[[], Exception],
        seat_cards: Callable[[], Sequence[tuple[str, int]]] = tuple,
        clock: Callable[[], float] = time.time,
        wait_seconds: float = WAIT_SECONDS,
    ) -> None:
        self.store = store
        self.sessions = sessions
        self._signer = command_signer
        self._dispatch = dispatch
        self._disconnect = disconnect
        self._as_post = as_post
        self._stale = stale
        self._seat_cards = seat_cards
        self._clock = clock
        self._wait_seconds = wait_seconds
        self._settled = threading.Condition()

    @staticmethod
    def allowed(path: str) -> str | None:
        if path in (META_PATH, FLEETS_PATH):
            return "GET"
        if path == PREFERENCES_PATH:
            return "GET, PUT"
        if path == CREDENTIALS_PATH:
            return "GET, POST"
        patterns = (
            CARD_ANSWER,
            ASK_ACTION,
            MACHINE_FENCE,
            LEDGER_EPOCH,
            CREDENTIAL_REVOKE,
        )
        if any(pattern.fullmatch(path) is not None for pattern in patterns):
            return "POST"
        return None

    def notice(self) -> None:
        with self._settled:
            self._settled.notify_all()

    def _one_way_policy(self) -> str:
        return "read-only" if self._signer is None else "signed-hosted"

    def _reply(self, owner: object, payload: dict[str, object]) -> v2_live.Reply:
        return v2_live.Reply(200, {**payload, "csrf": self.sessions.issue_csrf(owner)})

    def _preferences(self) -> dict[str, object]:
        theme, updated_at = self.store.theme()
        return {"preferences": {"theme": theme}, "updatedAt": updated_at}

    def _get(self, path: str, request: object) -> v2_live.Reply:
        owner = self.sessions.authenticate(request)
        if path == META_PATH:
            return self._reply(
                owner,
                {
                    "mode": "hosted",
                    "auth": "oidc-cookie",
                    "oneWayPolicy": self._one_way_policy(),
                    "machines": self.store.fleets()["machines"],
                    "features": list(FEATURES),
                    "preferences": {"theme": self.store.theme()[0]},
                },
            )
        if path == PREFERENCES_PATH:
            return self._reply(owner, self._preferences())
        if path == FLEETS_PATH:
            return self._reply(owner, dict(self.store.fleets(self._seat_cards())))
        return self._reply(owner, {"credentials": self.store.credentials()})

    def _authorized(
        self,
        request: object,
        document: Mapping[str, object],
        *,
        fresh: bool,
        put: bool = False,
    ) -> object:
        asked = self._as_post(request) if put else request
        owner = self.sessions.authorize_post(asked, str(document["csrf"]))
        if fresh and self.sessions.fresh_until(owner) <= self._clock():
            raise self._stale()
        return owner

    def _await(self, request_key: str) -> v2_store.Receipt | None:
        deadline = time.monotonic() + self._wait_seconds
        with self._settled:
            while True:
                receipt = self.store.receipt(request_key)
                remaining = deadline - time.monotonic()
                if receipt is not None or remaining <= 0:
                    return receipt
                self._settled.wait(remaining)

    @staticmethod
    def _outcome(
        known: v2_store.Receipt | v2_store.Pending | None,
    ) -> dict[str, object]:
        if isinstance(known, v2_store.Receipt):
            if known.answer_state == "superseded":
                raise v2_live.RouteRefusedError(
                    409,
                    "hold_superseded",
                    {
                        "currentRev": known.detail.get("current_rev"),
                        "requestKey": known.request_key,
                    },
                )
            return {
                "requestKey": known.request_key,
                "answerState": known.answer_state,
                "detail": known.detail,
            }
        return {
            "requestKey": "" if known is None else known.request_key,
            "answerState": "unknown",
            "detail": {},
        }

    def _resolved(self, held: v2_store.Receipt | v2_store.Pending) -> dict[str, object]:
        if isinstance(held, v2_store.Pending):
            return self._outcome(self._await(held.request_key) or held)
        return self._outcome(held)

    def _current(self, ledger_id: str) -> str:
        machine_uid = self.store.owner(ledger_id)
        if machine_uid is None:
            raise not_found()
        state = self.store.ledger_status(ledger_id)
        if state != "current":
            raise v2_live.RouteRefusedError(409, "ledger_not_current", {"ledgerState": state})
        return machine_uid

    def _send(
        self,
        kind: str,
        ledger_id: str,
        epoch: int,
        request_key: str,
        payload: dict[str, object],
        note: str,
    ) -> dict[str, object]:
        if self._signer is None:
            raise v2_live.RouteRefusedError(403, "read_only_decisions")
        machine_uid = self._current(ledger_id)
        primary, fence = self._signer.sign_pair(
            kind,
            machine_uid=machine_uid,
            ledger_id=ledger_id,
            epoch=epoch,
            request_key=request_key,
            expires_at_unix=int(self._clock()) + v2_store.COMMAND_TTL,
            payload=payload,
        )
        held, recorded = self.store.record_command(primary.envelope(), None if fence is None else fence.envelope())
        if not recorded:
            return self._replay(held, kind, ledger_id, epoch, payload)
        self._dispatch(machine_uid, {"command": primary.envelope(), "note": note})
        return self._resolved(held)

    def _document(
        self,
        request: object,
        body: bytes,
        required: frozenset[str],
        optional: frozenset[str] = frozenset(),
    ) -> dict[str, object]:
        try:
            return fields(body, required, optional)
        except v2_live.RouteRefusedError:
            self.sessions.admit_post(request)
            raise

    def _replay(
        self,
        held: v2_store.Receipt | v2_store.Pending,
        kind: str,
        ledger_id: str,
        epoch: int,
        payload: Mapping[str, object],
    ) -> dict[str, object]:
        asked = (kind, ledger_id, epoch, signer.payload_digest(payload))
        stored = (held.command_kind, held.ledger_id, held.epoch, held.payload_sha256)
        if stored != asked:
            raise v2_live.RouteRefusedError(409, "key_conflict")
        return self._resolved(held)

    def _answer(
        self,
        ledger_id: str,
        epoch: int,
        raw_card_id: str,
        document: dict[str, object],
    ) -> dict[str, object]:
        request_key = request_key_of(document)
        rev = document["rev"]
        offer = document["offerHash"]
        pick = document["pick"]
        note = document["note"]
        if (
            not v2_store.is_int(rev)
            or not isinstance(offer, str)
            or signer.HEX_64.fullmatch(offer) is None
            or not isinstance(pick, str)
            or not pick
            or not isinstance(note, str)
            or len(note) > NOTE_LIMIT
        ):
            raise bad_request()
        payload: dict[str, object] = {
            "raw_card_id": raw_card_id,
            "rev": rev,
            "offer_hash": offer,
            "option_key": pick,
            "note_sha256": hashlib.sha256(note.encode("utf-8")).hexdigest(),
        }
        held = self.store.known(request_key)
        if held is not None:
            asked = {**payload, "ask_id": held.ask_id}
            return self._replay(held, "card_resolve", ledger_id, epoch, asked)
        self._current(ledger_id)
        card = self.store.card(v2_store.fleet_card_id(ledger_id, epoch, raw_card_id))
        if card is None:
            raise not_found()
        payload["ask_id"] = card["ask_id"]
        if rev != card["rev"] or offer != card["offer_hash"]:
            raise v2_live.RouteRefusedError(409, "hold_superseded", {"currentRev": card["rev"]})
        body = card["card"]
        options = body.get("options") if isinstance(body, dict) else None
        keys = {
            option.get("key") for option in (options if isinstance(options, list) else []) if isinstance(option, dict)
        }
        if pick not in keys:
            raise bad_request()
        return self._send("card_resolve", ledger_id, epoch, request_key, payload, note)

    def _ask(self, ledger_id: str, epoch: int, ask_id: str) -> dict[str, object]:
        ask = self.store.ask(ledger_id, epoch, ask_id)
        if ask is None:
            raise not_found()
        return ask

    def _rank(self, ledger_id: str, epoch: int, ask_id: str, document: dict[str, object]) -> dict[str, object]:
        request_key = request_key_of(document)
        rank = document["captainRank"]
        if not v2_store.is_int(rank):
            raise bad_request()
        payload: dict[str, object] = {"ask_id": ask_id, "captain_rank": rank}
        held = self.store.known(request_key)
        if held is not None:
            return self._replay(held, "rank_edit", ledger_id, epoch, payload)
        self._current(ledger_id)
        self._ask(ledger_id, epoch, ask_id)
        return self._send("rank_edit", ledger_id, epoch, request_key, payload, "")

    def _fetch(self, ledger_id: str, epoch: int, ask_id: str, document: dict[str, object]) -> dict[str, object]:
        request_key = request_key_of(document)
        proof = document["proofSha256"]
        if not isinstance(proof, str) or signer.HEX_64.fullmatch(proof) is None:
            raise bad_request()
        payload: dict[str, object] = {"ask_id": ask_id, "proof_sha256": proof}
        held = self.store.known(request_key)
        if held is not None:
            return self._replay(held, v2_store.FETCH_KIND, ledger_id, epoch, payload)
        self._current(ledger_id)
        card = self._ask(ledger_id, epoch, ask_id).get("card")
        proofs = card.get("proof") if isinstance(card, dict) else None
        listed = {
            entry.get("sha256") for entry in (proofs if isinstance(proofs, list) else []) if isinstance(entry, dict)
        }
        if proof not in listed:
            raise not_found()
        if self.store.granted(proof, f"fleet:{ledger_id}"):
            return {
                "requestKey": request_key,
                "answerState": "applied",
                "detail": {"sha256": proof, "available": True},
            }
        return self._send(v2_store.FETCH_KIND, ledger_id, epoch, request_key, payload, "")

    def _mint(self, document: dict[str, object]) -> dict[str, object]:
        kind = document["kind"]
        label = document["label"]
        seat_id = document.get("seatId")
        machine_uid = document.get("machineUid")
        tier = document.get("pushTier", "B")
        if (
            not isinstance(kind, str)
            or not isinstance(label, str)
            or not isinstance(tier, str)
            or (seat_id is not None and not isinstance(seat_id, str))
            or (machine_uid is not None and not isinstance(machine_uid, str))
        ):
            raise bad_request()
        try:
            credential_id, token = self.store.mint_credential(
                kind,
                label=label,
                seat_id=seat_id,
                machine_uid=machine_uid,
                push_tier=tier,
            )
        except v2_store.StoreRefusedError:
            raise bad_request() from None
        return {"credentialId": credential_id, "token": token}

    def _post(self, path: str, body: bytes, request: object) -> v2_live.Reply:
        answer = CARD_ANSWER.fullmatch(path)
        action = ASK_ACTION.fullmatch(path)
        fence = MACHINE_FENCE.fullmatch(path)
        epoch = LEDGER_EPOCH.fullmatch(path)
        revoke = CREDENTIAL_REVOKE.fullmatch(path)
        if answer is not None:
            document = self._document(request, body, ANSWER_FIELDS)
            owner = self._authorized(request, document, fresh=True)
            card = (answer.group(1), int(answer.group(2)), answer.group(3))
            return self._reply(owner, self._answer(*card, document))
        if action is not None:
            ranked = action.group(4) == "rank"
            wanted = RANK_FIELDS if ranked else FETCH_FIELDS
            document = self._document(request, body, wanted)
            owner = self._authorized(request, document, fresh=False)
            target = (action.group(1), int(action.group(2)), action.group(3))
            run = self._rank if ranked else self._fetch
            return self._reply(owner, run(*target, document))
        if path == CREDENTIALS_PATH:
            document = self._document(request, body, MINT_REQUIRED, MINT_OPTIONAL)
            owner = self._authorized(request, document, fresh=True)
            return self._reply(owner, self._mint(document))
        document = self._document(request, body, CSRF_FIELDS)
        owner = self._authorized(request, document, fresh=True)
        try:
            if fence is not None:
                result = self.store.fence_machine(fence.group(1))
                self._disconnect(fence.group(1))
            elif epoch is not None:
                assigned = self.store.assign_epoch(epoch.group(1))
                result = {"ledgerId": epoch.group(1), "assignedEpoch": assigned}
            elif revoke is not None:
                revoked = self.store.revoke_credential(revoke.group(1))
                result = {"credentialId": revoke.group(1), "revoked": revoked}
            else:
                raise not_found()
        except v2_store.StoreRefusedError:
            raise not_found() from None
        return self._reply(owner, result)

    def _put(self, body: bytes, request: object) -> v2_live.Reply:
        document = self._document(request, body, PREFERENCE_FIELDS)
        owner = self._authorized(request, document, fresh=False, put=True)
        theme = document["theme"]
        if not isinstance(theme, str) or theme not in v2_store.THEMES:
            raise bad_request()
        self.store.set_theme(theme)
        return self._reply(owner, self._preferences())

    def handle(self, method: str, path: str, body: bytes, request: object) -> v2_live.Reply:
        allowed = self.allowed(path)
        if allowed is None:
            raise not_found()
        if method not in allowed.split(", "):
            return v2_live.Reply(405, {"error": "method not allowed"}, (("Allow", allowed),))
        if method == "GET":
            return self._get(path, request)
        if method == "PUT":
            return self._put(body, request)
        return self._post(path, body, request)
