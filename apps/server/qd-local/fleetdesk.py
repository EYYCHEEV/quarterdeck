import hashlib
import json
import re
import socket
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import fleetbridge
import media_rules
from localfiles import read_plain, write_private
from localmedia import BlobStore, MediaRefusedError
from localstore import Card, Draft, LocalStore
from localwire import REQUEST_KEY, Json, RefusedError, iso, prose, whole

FLEET_CARD = re.compile(r"fleet:([0-9a-f-]{36}):([0-9]{1,9}):([A-Za-z0-9._-]{1,80})")
SEAT_CARD = re.compile(r"seat:[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}:[A-Za-z0-9._-]{1,80}")
ASK = re.compile(r"([0-9a-f-]{36}):([0-9]{1,9}):([a-z0-9][a-z0-9_-]{0,28})")
NOTE_CHARS = 4000
RANK_LIMIT = 2**31
SETTLED = ("applied", "already_resolved")
COUNTED = ("active", "waiting", "stalled", "done")


def machine_identity(home: Path) -> tuple[str, str]:
    path = home / "machine.json"
    try:
        held = json.loads(read_plain(path, 4096, private=True))
        machine_uid = str(uuid.UUID(held["machineUid"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        machine_uid = str(uuid.uuid4())
        write_private(path, json.dumps({"machineUid": machine_uid}).encode("utf-8"))
    return machine_uid, socket.gethostname().split(".")[0] or "local"


def seat_card_id(seat_id: str, card_id: str) -> str:
    return f"seat:{seat_id}:{card_id}"


def _reply(request_key: str, state: str, detail: Json) -> Json:
    return {"requestKey": request_key, "answerState": state, "detail": detail}


def _recorded(answer: Json) -> Json:
    state, detail = answer["answerState"], answer["detail"]
    if state == "superseded":
        extra = {"currentRev": detail.get("currentRev")}
        raise RefusedError(409, "hold_superseded", extra=extra)
    if detail.get("result") == "key_conflict":
        raise RefusedError(409, "key_conflict")
    return _reply(answer["requestKey"], state, detail)


def _ledger_view(ledger: fleetbridge.Ledger, actionable: int) -> Json:
    view: Json = {
        "ledgerId": ledger.ledger_id,
        "fleet": ledger.fleet,
        "ledgerState": ledger.state,
        "epoch": 0 if ledger.snapshot is None else ledger.snapshot.epoch,
        "seq": 0 if ledger.snapshot is None else ledger.snapshot.seq,
        "actionableCount": actionable,
    }
    if ledger.waiter_down is not None:
        view["waiterDown"] = {"since": ledger.waiter_down}
    return view


class FleetDesk:
    def __init__(
        self,
        store: LocalStore,
        watcher: fleetbridge.FleetWatcher,
        blobs: BlobStore,
        machine: tuple[str, str],
        *,
        transport: fleetbridge.Transport = fleetbridge.sock_call,
        read_only: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._watcher = watcher
        self._blobs = blobs
        self._machine_uid, self._machine_label = machine
        self._transport = transport
        self._read_only = read_only
        self._clock = clock
        self._commands = threading.Lock()

    @property
    def policy(self) -> str:
        return "read-only" if self._read_only else "deterministic-local"

    def tick(self) -> None:
        if self._watcher.scan():
            self._store.append_event("fleets", "projection")

    def watch(self, stop: threading.Event, seconds: float = 1.0) -> None:
        while not stop.wait(seconds):
            self.tick()

    def _ask_view(self, ledger: fleetbridge.Ledger, snapshot: fleetbridge.Snapshot, ask: Json) -> Json:
        card = ask.get("card")
        prefix = f"{snapshot.ledger_id}:{snapshot.epoch}"
        return {
            "id": f"{prefix}:{ask['id']}",
            "ledgerId": snapshot.ledger_id,
            "epoch": snapshot.epoch,
            "askId": ask["id"],
            "machineUid": self._machine_uid,
            "machineLabel": self._machine_label,
            "fleet": snapshot.fleet,
            "title": ask["title"],
            "project": ask["project"],
            "stage": ask["stage"],
            "stageName": ask["stage_name"],
            "lifecycle": ask["lifecycle"],
            "door": ask["door"],
            "waitingOn": ask["waiting_on"],
            "stageEnteredAt": ask.get("stage_entered_at"),
            "sort": ask["sort"],
            "ledgerState": ledger.state,
            "cardId": None if card is None else f"fleet:{prefix}:{card['raw_card_id']}",
        }

    def _live_answer(self, card_id: str, card: Json) -> Json | None:
        stored = self._store.card(card_id)
        if stored is None or stored.rev != card["rev"]:
            return None
        if stored.payload.get("offerHash") != card["offer_hash"]:
            return None
        answer = stored.payload.get("answer")
        if not isinstance(answer, dict) or answer["answerState"] == "superseded":
            return None
        return answer

    def _card_view(self, ask_view: Json, snapshot: fleetbridge.Snapshot, card: Json) -> Json:
        realm = "fleet:" + snapshot.ledger_id
        answer = self._live_answer(ask_view["cardId"], card)
        proofs = [
            {
                "kind": proof["kind"],
                "label": proof["label"],
                "sha256": proof["sha256"],
                "bytes": proof["bytes"],
                "verified": proof["verified"],
                "available": self._store.has_grant(proof["sha256"], realm),
            }
            for proof in card["proof"]
        ]
        return {
            "id": ask_view["cardId"],
            "answerState": "pending" if answer is None else answer["answerState"],
            "epoch": snapshot.epoch,
            "rev": card["rev"],
            "offerHash": card["offer_hash"],
            "origin": {
                "askId": ask_view["askId"],
                "commander": snapshot.commander_seat,
                "commanderHome": snapshot.commander_home,
                "fleet": snapshot.fleet,
                "ledgerId": snapshot.ledger_id,
                "machineLabel": self._machine_label,
                "machineUid": self._machine_uid,
                "rawCardId": card["raw_card_id"],
            },
            "title": ask_view["title"],
            "door": ask_view["door"],
            "effect": card["effect"],
            "whatChanged": card["what_changed"],
            "options": card["options"],
            "proof": proofs,
            "risk": card["risk"],
            "sort": ask_view["sort"],
            "ledgerState": ask_view["ledgerState"],
            "asOf": iso(self._clock()),
            "answer": answer,
        }

    def seat_cards(self) -> list[Json]:
        return [
            {
                "id": card.global_card_id,
                "answerState": card.state,
                "seatId": card.payload["seatId"],
                "sentAt": card.payload["sentAt"],
                "sort": [1, 1, 0, card.payload["sentAt"]],
                "title": card.payload["title"],
                "body": card.payload["body"],
                "options": card.payload["options"],
            }
            for card in self._store.seat_cards()
        ]

    def fleets(self) -> Json:
        ledgers = self._watcher.ledgers()
        asks: list[Json] = []
        cards: list[Json] = []
        queue: list[Json] = []
        actionable: dict[str, int] = {}
        shown: set[str] = set()
        for ledger in ledgers:
            snapshot = ledger.snapshot
            if snapshot is None or snapshot.ledger_id in shown:
                continue
            shown.add(snapshot.ledger_id)
            current = ledger.state == "current"
            for ask in snapshot.asks:
                ask_view = self._ask_view(ledger, snapshot, ask)
                asks.append(ask_view)
                if ask.get("card") is None:
                    continue
                card_view = self._card_view(ask_view, snapshot, ask["card"])
                cards.append(card_view)
                if card_view["answerState"] in SETTLED:
                    continue
                if ask["waiting_on"] != "captain":
                    continue
                queue.append(
                    {
                        "cardId": card_view["id"],
                        "kind": "fleet",
                        "sort": ask["sort"],
                        "askId": ask_view["id"],
                        "ledgerId": snapshot.ledger_id,
                        "actionable": current,
                    }
                )
                if current:
                    actionable[ledger.name] = actionable.get(ledger.name, 0) + 1
        queue.extend(
            {
                "cardId": card["id"],
                "kind": "seat",
                "sort": card["sort"],
                "askId": None,
                "ledgerId": None,
                "actionable": True,
            }
            for card in self.seat_cards()
            if card["answerState"] == "pending"
        )
        queue.sort(
            key=lambda entry: (
                entry["sort"],
                (entry["askId"] or entry["cardId"]).rsplit(":", 1)[-1],
                entry["ledgerId"] or "",
            )
        )
        projects: dict[str, Json] = {}
        for ask_view in asks:
            project = projects.setdefault(
                ask_view["project"],
                {
                    "project": ask_view["project"],
                    "counts": dict.fromkeys(COUNTED, 0),
                    "lanes": [],
                },
            )
            project["counts"][ask_view["lifecycle"]] += 1
            project["lanes"].append(ask_view["id"])
        machine = {
            "machineUid": self._machine_uid,
            "label": self._machine_label,
            "machineState": "connected",
            "heardAt": iso(self._clock()),
            "ledgers": [_ledger_view(ledger, actionable.get(ledger.name, 0)) for ledger in ledgers],
        }
        return {
            "machines": [machine],
            "asks": asks,
            "projects": [projects[name] for name in sorted(projects)],
            "queue": queue,
            "cards": cards,
        }

    def machines(self) -> list[Json]:
        machines: list[Json] = self.fleets()["machines"]
        return machines

    def _current(self, ledger_id: str) -> tuple[fleetbridge.Ledger, fleetbridge.Snapshot]:
        self.tick()
        ledger = self._watcher.ledger(ledger_id)
        if ledger is None or ledger.snapshot is None:
            raise RefusedError(404, "not_found")
        if ledger.state != "current":
            extra = {"ledgerState": ledger.state}
            raise RefusedError(409, "ledger_not_current", extra=extra)
        return ledger, ledger.snapshot

    def _request_key(self, body: Json) -> str:
        request_key = body["requestKey"]
        if not isinstance(request_key, str):
            raise RefusedError(400, "bad_request")
        if REQUEST_KEY.fullmatch(request_key) is None:
            raise RefusedError(400, "bad_request")
        return request_key

    def _settle(self, request_key: str, outcome: fleetbridge.Outcome) -> Json:
        self._store.append_event("answer", f"{request_key}:{outcome.state}")
        if outcome.conflict:
            raise RefusedError(409, "key_conflict")
        return _reply(request_key, outcome.state, outcome.detail)

    def answer(self, card_id: str, body: Json) -> Json:
        request_key = self._request_key(body)
        rev, offer_hash = whole(body["rev"]), body["offerHash"]
        pick, note = body["pick"], prose(body["note"], NOTE_CHARS)
        if rev is None or not isinstance(offer_hash, str) or not isinstance(pick, str):
            raise RefusedError(400, "bad_request")
        if note is None:
            raise RefusedError(400, "bad_request")
        asked = {
            "rev": rev,
            "offerHash": offer_hash,
            "pick": pick,
            "noteSha256": hashlib.sha256(note.encode("utf-8")).hexdigest(),
        }
        with self._commands:
            fleet = FLEET_CARD.fullmatch(card_id)
            if fleet is not None:
                return self._answer_fleet(fleet, request_key, asked, note)
            if SEAT_CARD.fullmatch(card_id) is None:
                raise RefusedError(404, "not_found")
            return self._answer_seat(card_id, request_key, asked, note)

    def _answer_seat(self, card_id: str, request_key: str, asked: Json, note: str) -> Json:
        card = self._store.card(card_id)
        if card is None or card.origin_kind != "seat":
            raise RefusedError(404, "not_found")
        payload = card.payload
        answer = payload.get("answer")
        if isinstance(answer, dict):
            if answer["requestKey"] != request_key:
                prior = {
                    "by": "web",
                    "option": payload["request"]["pick"],
                    "at": answer["at"],
                }
                return _reply(request_key, "already_resolved", prior)
            if payload["request"] != asked:
                raise RefusedError(409, "key_conflict")
            return _recorded(answer)
        labels = {option["key"]: option["label"] for option in payload["options"]}
        if asked["pick"] not in labels:
            raise RefusedError(400, "bad_request")
        recorded = {
            "requestKey": request_key,
            "commandKind": "card_resolve",
            "answerState": "applied",
            "detail": {},
            "at": int(self._clock()),
        }
        picked = f"{asked['pick']} ({labels[asked['pick']]})"
        text = f'Answer to card "{payload["title"]}": {picked}'
        seat_id = payload["seatId"]
        self._store.save_card(
            Card(
                card.global_card_id,
                "seat",
                None,
                None,
                card.raw_card_id,
                None,
                card.rev,
                {**payload, "request": asked, "answer": recorded},
                "applied",
                0,
            ),
            events=(
                ("refresh", f"card+chat:{seat_id}"),
                ("answer", f"{request_key}:applied"),
            ),
            note=Draft(
                seat_id=seat_id,
                sender="captain",
                text=text + ("\n\n" + note if note else ""),
                client_id="card-" + hashlib.sha256(card_id.encode("utf-8")).hexdigest(),
            ),
        )
        return _recorded(recorded)

    def _record_fleet(
        self,
        fleet: re.Match[str],
        ask_id: str,
        asked: Json,
        request_key: str,
        outcome: fleetbridge.Outcome,
    ) -> Json:
        answer = {
            "requestKey": request_key,
            "commandKind": "card_resolve",
            "answerState": outcome.state,
            "detail": outcome.detail,
            "at": int(self._clock()),
        }
        events = [("answer", f"{request_key}:{outcome.state}")]
        self._store.save_card(
            Card(
                fleet.group(0),
                "fleet",
                fleet.group(1),
                int(fleet.group(2)),
                fleet.group(3),
                ask_id,
                asked["rev"],
                {"offerHash": asked["offerHash"], "request": asked, "answer": answer},
                outcome.state,
                0,
            ),
            events=events if outcome.state != "unknown" else (),
        )
        return answer

    def _answer_fleet(self, fleet: re.Match[str], request_key: str, asked: Json, note: str) -> Json:
        card_id, ledger_id, raw_card_id = fleet.group(0), fleet.group(1), fleet.group(3)
        stored = self._store.card(card_id)
        unsettled: Card | None = None
        if stored is not None:
            held = stored.payload.get("answer")
            if isinstance(held, dict) and held["requestKey"] == request_key:
                if stored.payload.get("request") != asked:
                    raise RefusedError(409, "key_conflict")
                if held["answerState"] != "unknown":
                    return _recorded(held)
                unsettled = stored
        ledger, snapshot = self._current(ledger_id)
        if unsettled is not None:
            outcome = fleetbridge.fence(self._transport, ledger.directory, request_key)
            ask_id = unsettled.ask_id or ""
            return _recorded(self._record_fleet(fleet, ask_id, asked, request_key, outcome))
        ask = next(
            (ask for ask in snapshot.asks if ask.get("card") is not None and ask["card"]["raw_card_id"] == raw_card_id),
            None,
        )
        if ask is None or snapshot.epoch != int(fleet.group(2)):
            raise RefusedError(404, "not_found")
        card = ask["card"]
        if card["rev"] != asked["rev"] or card["offer_hash"] != asked["offerHash"]:
            raise RefusedError(409, "hold_superseded", extra={"currentRev": card["rev"]})
        option = next((item for item in card["options"] if item["key"] == asked["pick"]), None)
        if option is None:
            raise RefusedError(400, "bad_request")
        one_way = option.get("door", ask["door"]) == "one_way"
        if self._read_only and one_way:
            raise RefusedError(403, "read_only_decisions")
        live = self._live_answer(card_id, card)
        if live is not None and live["answerState"] in SETTLED and stored is not None:
            prior = {
                "by": "web",
                "option": stored.payload["request"]["pick"],
                "at": live["at"],
            }
            return _reply(request_key, "already_resolved", prior)
        try:
            token = fleetbridge.hold_token(ledger.directory, raw_card_id, asked["rev"], asked["offerHash"])
        except fleetbridge.HoldTokensRefusedError:
            if one_way:
                raise RefusedError(503, "unavailable") from None
            token = None
        request = {
            "op": "card_resolve",
            "ledger_id": ledger_id,
            "epoch": snapshot.epoch,
            "ask_id": ask["id"],
            "raw_card_id": raw_card_id,
            "expected_rev": asked["rev"],
            "expected_offer_hash": asked["offerHash"],
            "local_hold_token": token,
            "option_key": asked["pick"],
            "note": note,
            "note_sha256": asked["noteSha256"],
            "request_key": request_key,
        }
        pending = fleetbridge.Outcome("unknown", {})
        self._record_fleet(fleet, ask["id"], asked, request_key, pending)
        outcome = fleetbridge.command(self._transport, ledger.directory, request)
        return _recorded(self._record_fleet(fleet, ask["id"], asked, request_key, outcome))

    def _ask(self, ask_id: str) -> tuple[fleetbridge.Ledger, fleetbridge.Snapshot, Json]:
        named = ASK.fullmatch(ask_id)
        if named is None:
            raise RefusedError(404, "not_found")
        ledger, snapshot = self._current(named.group(1))
        ask = next((ask for ask in snapshot.asks if ask["id"] == named.group(3)), None)
        if ask is None or snapshot.epoch != int(named.group(2)):
            raise RefusedError(404, "not_found")
        return ledger, snapshot, ask

    def rank(self, ask_id: str, body: Json) -> Json:
        request_key, captain_rank = self._request_key(body), whole(body["captainRank"])
        if captain_rank is None or not -RANK_LIMIT <= captain_rank < RANK_LIMIT:
            raise RefusedError(400, "bad_request")
        with self._commands:
            ledger, snapshot, ask = self._ask(ask_id)
            request = {
                "op": "rank_edit",
                "ledger_id": snapshot.ledger_id,
                "epoch": snapshot.epoch,
                "ask_id": ask["id"],
                "captain_rank": captain_rank,
                "request_key": request_key,
            }
            outcome = fleetbridge.command(self._transport, ledger.directory, request)
            return self._settle(request_key, outcome)

    def fetch_proof(self, ask_id: str, body: Json) -> Json:
        request_key, sha256 = self._request_key(body), body["proofSha256"]
        if not isinstance(sha256, str) or media_rules.SHA256.fullmatch(sha256) is None:
            raise RefusedError(400, "bad_request")
        with self._commands:
            ledger, snapshot, ask = self._ask(ask_id)
            card = ask.get("card")
            if card is None or all(proof["sha256"] != sha256 for proof in card["proof"]):
                raise RefusedError(404, "not_found")
            realm = "fleet:" + snapshot.ledger_id
            fetched = {"sha256": sha256, "available": True}
            applied = fleetbridge.Outcome("applied", fetched)
            if self._store.has_grant(sha256, realm):
                return self._settle(request_key, applied)
            source = fleetbridge.find_proof(ledger.directory, ask["id"], sha256)
            if source is None:
                absent = fleetbridge.Outcome("rejected", {"reason": "absent"})
                return self._settle(request_key, absent)
            try:
                self._blobs.ingest_file(source, realm, sha256)
            except MediaRefusedError as refusal:
                refused = fleetbridge.Outcome("rejected", {"reason": refusal.code})
                return self._settle(request_key, refused)
            return self._settle(request_key, applied)
