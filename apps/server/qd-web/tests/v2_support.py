import functools
import hashlib
import importlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
lane_paths: Any = importlib.import_module("lane_paths")
if str(lane_paths.PKG) not in sys.path:
    sys.path.insert(0, str(lane_paths.PKG))
signer: Any = importlib.import_module("signer")
v2_store: Any = importlib.import_module("v2_store")
v2_live: Any = importlib.import_module("v2_live")
v2_media: Any = importlib.import_module("v2_media")
media_rules: Any = importlib.import_module("media_rules")
picture_clean: Any = importlib.import_module("picture_clean")
bot_routes: Any = importlib.import_module("bot_routes")
captain_v2: Any = importlib.import_module("captain_v2")

LEDGER = "00000000-0000-4000-8000-000000000001"
SIBLING = "00000000-0000-4000-8000-000000000002"
SEED = bytes(range(32))
P384_DER_HEAD = bytes.fromhex("303e0201010430")
P384_DER_TAIL = bytes.fromhex("a00706052b81040022")
SIGNER_ID = "qd-web-1"
START = 1_800_000_000.0
PROOF_BYTES = b"pytest 99/99 passed\n"
PROOF = hashlib.sha256(PROOF_BYTES).hexdigest()
PAGE_BYTES = b"<!doctype html><html><body><script>parent.x = 1</script></body></html>"
PAGE = hashlib.sha256(PAGE_BYTES).hexdigest()
OFFER = hashlib.sha256(b"offer").hexdigest()
EMPTY_NOTE = hashlib.sha256(b"").hexdigest()
CARD_ID = f"fleet:{LEDGER}:3:card-a42-3"
ASK_PATH = f"/captain/asks/{LEDGER}:3:a42"
EXIF = b"Exif\x00\x00LOCATION-EXAMPLE"
JPEG = (
    b"\xff\xd8"
    b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xe1"
    + (len(EXIF) + 2).to_bytes(2, "big")
    + EXIF
    + b"\xff\xdb\x00\x05\x00\x01\x02"
    + b"\xff\xda\x00\x04\x00\x00"
    + b"\x11\x22\x33"
    + b"\xff\xd9"
)


class Clock:
    def __init__(self, now: float = START) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def card(ask_id: str = "a42", rev: int = 3) -> dict[str, Any]:
    return {
        "raw_card_id": f"card-{ask_id}-{rev}",
        "rev": rev,
        "effect": "Deploy the prep script update on example.test",
        "offer_hash": OFFER,
        "what_changed": ["One file changed"],
        "options": [
            {"door": "one_way", "key": "A", "label": "Approve deploy"},
            {"door": "two_way", "key": "B", "label": "Send back"},
        ],
        "proof": [
            {
                "bytes": len(PROOF_BYTES),
                "kind": "check",
                "label": "pytest 99/99",
                "sha256": PROOF,
                "verified": True,
            },
            {
                "bytes": len(PAGE_BYTES),
                "kind": "page",
                "label": "Report page",
                "sha256": PAGE,
                "verified": True,
            },
        ],
        "risk": [
            {
                "axis": "Blast radius",
                "detail": "1 file touched",
                "level": 1,
                "source": "LEDGER",
            }
        ],
    }


def ask(
    ask_id: str = "a42",
    *,
    sort: tuple[int, int, int, int] = (1, 1, -2, 1_796_847_000),
    lifecycle: str = "waiting",
    holds: bool = True,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": ask_id,
        "title": f"Ask {ask_id}",
        "project": "workstation",
        "stage": 4,
        "stage_name": "review",
        "lifecycle": lifecycle,
        "door": "one_way",
        "waiting_on": "captain",
        "stage_entered_at": "2026-12-09T20:10:00Z",
        "sort": list(sort),
    }
    if holds:
        entry["card"] = card(ask_id)
    return entry


def snapshot(seq: int, *, epoch: int = 3, ledger: str = LEDGER, **changes: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "format": "fleet/1",
        "ledger_id": ledger,
        "epoch": epoch,
        "seq": seq,
        "fleet": "main",
        "lifecycle": "running",
        "grace_until": None,
        "moved_to": None,
        "commander": {"home": "hosted", "seat_id": "bot-a"},
        "health": {"writer": "up"},
        "asks": [ask()],
        "closed_recent": [],
    }
    document.update(changes)
    document["digest"] = v2_store.snapshot_digest(document)
    return document


def folder(case: unittest.TestCase) -> Path:
    root = Path(tempfile.mkdtemp(prefix="qd-v2-"))
    case.addCleanup(shutil.rmtree, root, ignore_errors=True)
    return root


def open_store(
    case: unittest.TestCase, clock: Clock, root: Path | None = None
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    base = folder(case) if root is None else root
    heard: list[tuple[str, dict[str, Any]]] = []
    store = v2_store.V2Store(
        base / "state.db",
        base / "projection.db",
        clock=clock,
        notify=lambda kind, data: heard.append((kind, data)),
    )
    case.addCleanup(store.close)
    return store, heard


def enrol(store: Any, machine_uid: str) -> str:
    _, bearer = store.mint_credential("machine", label=machine_uid, machine_uid=machine_uid)
    store.stream_opened(machine_uid)
    return str(bearer)


def seat(store: Any, seat_id: str, tier: str = "A") -> str:
    _, bearer = store.mint_credential("plain", label=seat_id, seat_id=seat_id, push_tier=tier)
    return str(bearer)


def signing_key(first: int = 1) -> bytes:
    return bytes(range(first - 1, first + 31)) + P384_DER_HEAD + bytes(range(first, first + 48)) + P384_DER_TAIL


SIGNING_KEY = signing_key()


@functools.cache
def public_key() -> bytes:
    return bytes(signer.public_key(SIGNING_KEY))


def write_signing_key(path: Path, mode: int = 0o400, private_key: bytes = SIGNING_KEY, **changes: Any) -> Path:
    document = {
        "format": signer.SIGNING_KEY_FORMAT,
        "alg": signer.ALG_COMPOSITE,
        "private_key_hex": private_key.hex(),
        **changes,
    }
    path.write_text(json.dumps(document) + "\n", encoding="ascii")
    os.chmod(path, mode)
    return path


def command_signer() -> Any:
    return signer.CommandSigner(SIGNING_KEY, SIGNER_ID)


def resolve_payload(option: str = "A") -> dict[str, Any]:
    return {
        "ask_id": "a42",
        "raw_card_id": "card-a42-3",
        "rev": 3,
        "offer_hash": OFFER,
        "option_key": option,
        "note_sha256": EMPTY_NOTE,
    }


def record(
    store: Any,
    kind: str,
    request_key: str,
    payload: dict[str, Any],
    expires: int,
    machine_uid: str = "m-1",
) -> tuple[Any, Any]:
    primary, fence = command_signer().sign_pair(
        kind,
        machine_uid=machine_uid,
        ledger_id=LEDGER,
        epoch=3,
        request_key=request_key,
        expires_at_unix=expires,
        payload=payload,
    )
    store.record_command(primary.envelope(), None if fence is None else fence.envelope())
    return primary, fence


def answer_receipt(request_key: str, state: str, *, kind: str = "card_resolve", **changes: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "request_key": request_key,
        "command_kind": kind,
        "ledger_id": LEDGER,
        "epoch": 3,
        "ask_id": "a42",
        "raw_card_id": "card-a42-3",
        "answer_state": state,
        "detail": {},
        "recorded_at_unix": int(START) + 1,
    }
    document.update(changes)
    return document


def bearer_headers(bearer: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"}
