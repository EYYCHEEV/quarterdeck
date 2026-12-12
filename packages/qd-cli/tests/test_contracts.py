import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import base64
import hashlib
import itertools
import json
import random
import shutil
import tempfile
import unittest

from qd_cli import command_verify, contracts
from qd_cli.command_verify import ALG_COMPOSITE, ALG_ED25519

REAL = contracts.default_contracts_dir()
SUMS = contracts.SUMS_NAME
NOT_CANONICAL = "not one canonical JSON object and a newline"
LEDGER = "00000000-0000-4000-8000-000000000001"
SEAT_NOTICE_BYTES = (
    b'{"ask_id":"a42","created_at_unix":1796847000,"event":"hold_opened","fleet":"main",'
    b'"format":"seat-notice/1","id":"notice-main-a42-1","kind":"fleet_notice",'
    b'"ledger_id":"00000000-0000-4000-8000-000000000001","summary":"Decision needed for a42","urgent":true}\n'
)
SEAT_DIR_BYTES = (
    b'{"entries":{"arm_failed":"file","beat":"file","gen":"file","grace":"file","journal":"file",'
    b'"outbox":"dir","owner":"file","spool":"dir","waiter.lock":"lock"},'
    b'"format":"seat-dir/1","mode_dir":"0700","mode_file":"0600"}\n'
)
SEAT_NOTICE_SHA256 = "4dfd235e271ff21c0fd42051b0d450fe71822678874c66a20ad4e1b9a73ea62d"
SEAT_DIR_SHA256 = "ace75ba6f830aab5d7ca6fb166444615c9141ff96ff304d91fc47faf4deede7a"
RFC_8032_TESTS = (
    (
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155",
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da",
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac",
        "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
)
OFF_CURVE = (2).to_bytes(32, "little")
ABOVE_FIELD = bytes([255] * 31 + [127])
SIGNED_ZERO = bytes([1] + [0] * 30 + [128])
OFFER_NAMES = ("effect", "options", "proof", "risk", "what_changed")
TEXT_ALPHABET = 'abzAZ09 _-."\\/\n\u00e9\u00fc\u4e2d'


def rfc_vectors():
    return [
        (bytes.fromhex(public), bytes.fromhex(message), bytes.fromhex(commitment + response))
        for public, message, commitment, response in RFC_8032_TESTS
    ]


def plain_canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def plain_digest(value):
    return hashlib.sha256(plain_canonical(value).encode("utf-8")).hexdigest()


def real(name):
    return json.loads((REAL / name).read_text(encoding="utf-8"))


def put(document, path, value):
    *parents, last = path
    for step in parents:
        document = document[step]
    document[last] = value


def seal(fleet):
    for ask in fleet["asks"]:
        card = ask["card"]
        card["offer_hash"] = plain_digest({name: card[name] for name in OFFER_NAMES})
    fleet["digest"] = plain_digest({name: item for name, item in fleet.items() if name != "digest"})


def sums_lines(directory):
    names = sorted(path.name for path in directory.glob("*.json"))
    return [f"{hashlib.sha256((directory / name).read_bytes()).hexdigest()}  {name}\n" for name in names]


def flip(data, index, bit):
    changed = bytearray(data)
    changed[index] ^= 1 << bit
    return bytes(changed)


def random_value(rng, depth):
    kind = rng.randrange(6 if depth else 4)
    if kind == 0:
        return rng.randrange(-(10**12), 10**12)
    if kind == 1:
        return rng.choice((True, False, None))
    if kind == 2:
        return rng.randrange(-4000, 4000) / 8
    if kind == 3:
        return random_text(rng)
    if kind == 4:
        return [random_value(rng, depth - 1) for _ in range(rng.randrange(4))]
    return random_object(rng, depth - 1, 0)


def random_text(rng):
    return "".join(rng.choice(TEXT_ALPHABET) for _ in range(rng.randrange(7)))


def random_object(rng, depth, least):
    names = {random_text(rng) for _ in range(rng.randrange(least, least + 5))}
    return {name: random_value(rng, depth) for name in names}


def reordered(rng, value):
    if isinstance(value, dict):
        names = list(value)
        rng.shuffle(names)
        return {name: reordered(rng, value[name]) for name in names}
    if isinstance(value, list):
        return [reordered(rng, item) for item in value]
    return value


def random_vectors(rng):
    pairs = [(ask, ledger) for ask in ("A1", "a1", "a10", "a2", "a9", "b") for ledger in ("l-1", "l-2", "l-10")]
    rng.shuffle(pairs)
    return [
        {
            "ask_id": ask,
            "ledger_id": ledger,
            "sort": [rng.randrange(3), rng.randrange(3), -rng.randrange(12), rng.choice((9, 10, 1796847000))],
        }
        for ask, ledger in pairs[: rng.randrange(2, len(pairs) + 1)]
    ]


def comes_first(left, right):
    for ours, theirs in zip(left["sort"], right["sort"], strict=True):
        if ours != theirs:
            return ours < theirs
    if left["ask_id"] != right["ask_id"]:
        return left["ask_id"] < right["ask_id"]
    return left["ledger_id"] < right["ledger_id"]


class RealContracts(unittest.TestCase):
    def test_real_directory_verifies_clean(self):
        self.assertEqual(REAL, pathlib.Path(__file__).resolve().parents[3] / "apps/server/api/contracts-v1")
        self.assertEqual(contracts.verify_checksums(REAL), [])
        self.assertEqual(contracts.verify_golden(REAL), [])
        self.assertEqual(contracts.verify_contracts(REAL), [])

    def test_sums_file_is_sha256sum_output_for_exactly_the_contract_files(self):
        self.assertEqual((REAL / SUMS).read_text(encoding="utf-8"), "".join(sums_lines(REAL)))
        self.assertEqual(sorted(path.name for path in REAL.glob("*.json")), list(contracts.CONTRACT_FILES))

    def test_shared_samples_have_the_exact_agreed_bytes(self):
        for name, expected, digest in (
            ("seat-notice-1.json", SEAT_NOTICE_BYTES, SEAT_NOTICE_SHA256),
            ("seat-dir-1.json", SEAT_DIR_BYTES, SEAT_DIR_SHA256),
        ):
            with self.subTest(name=name):
                data = (REAL / name).read_bytes()
                self.assertEqual(data, expected)
                self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
                self.assertEqual(contracts.sha256_hex(data), digest)

    def test_fleet_snapshot_hashes_recompute_and_carry_no_hold_token(self):
        text = (REAL / "fleet-1.json").read_text(encoding="utf-8")
        fleet = json.loads(text)
        self.assertNotIn("hold_token", text)
        self.assertEqual(fleet["digest"], plain_digest({name: fleet[name] for name in fleet if name != "digest"}))
        self.assertEqual(fleet["commander"]["seat_id"], "seat_bot-a")
        for ask in fleet["asks"]:
            card = ask["card"]
            self.assertEqual(card["offer_hash"], plain_digest({name: card[name] for name in OFFER_NAMES}))
            self.assertEqual([row["axis"] for row in card["risk"]], list(contracts.RISK_AXES))
        proof = fleet["asks"][0]["card"]["proof"][0]
        stated = b"99 passed in 4.12s\n"
        self.assertEqual((proof["sha256"], proof["bytes"]), (hashlib.sha256(stated).hexdigest(), len(stated)))

    def test_card_resolve_vector_is_signed_by_the_public_rfc_test_key_and_matches_the_fleet_card(self):
        resolve = real("card-resolve-1.json")
        signed = resolve["signed"]
        card = real("fleet-1.json")["asks"][0]["card"]
        self.assertEqual(signed["public_key_hex"], base64.b64decode(command_verify.SELF_TEST_PUBLIC).hex())
        self.assertEqual(signed["key_source"], "RFC 10073 Appendix E id-MLDSA87-ECDSA-P384-SHA512")
        self.assertEqual((signed["alg"], signed["context"]), (ALG_COMPOSITE, "quarterdeck-command/2"))
        self.assertEqual(signed["header"]["payload_sha256"], plain_digest(signed["payload"]))
        self.assertEqual(signed["payload"]["note_sha256"], hashlib.sha256(b"").hexdigest())
        self.assertEqual(signed["payload"]["offer_hash"], card["offer_hash"])
        self.assertEqual(resolve["request"]["local_hold_token"], "<local-only>")
        self.assertTrue(command_verify.signature_hex_valid(ALG_COMPOSITE, signed["signature_hex"]))
        self.assertTrue(
            command_verify.verify_signature(
                ALG_COMPOSITE,
                bytes.fromhex(signed["public_key_hex"]),
                plain_canonical(signed["header"]).encode("utf-8"),
                bytes.fromhex(signed["signature_hex"]),
                ctx=b"quarterdeck-command/2",
            )
        )

    def test_card_sample_points_at_the_fleet_card(self):
        fleet_card = real("card-2.json")["fleetCard"]
        card = real("fleet-1.json")["asks"][0]["card"]
        self.assertEqual(fleet_card["id"], f"fleet:{LEDGER}:3:card-a42-3")
        self.assertEqual((fleet_card["rev"], fleet_card["offerHash"]), (card["rev"], card["offer_hash"]))

    def test_chat_receipts_have_exactly_the_outbox_shape(self):
        sample = real("chat-receipt-1.json")
        self.assertEqual(sample["states"], ["delivered", "read"])
        for state in sample["states"]:
            receipt = sample[state]
            self.assertEqual(
                receipt,
                {
                    "at_unix": receipt["at_unix"],
                    "format": "chat-receipt/1",
                    "gen": receipt["gen"],
                    "id": f"receipt-{state}-m-0001",
                    "kind": "receipt",
                    "msg_id": "m-0001",
                    "seat_id": "seat_bot-a",
                    "state": state,
                },
            )

    def test_queue_vectors_cover_ties_negatives_plain_seats_and_shared_ask_ids(self):
        queue = real("queue-sort-vectors.json")
        vectors = queue["vectors"]
        sorts = [tuple(entry["sort"]) for entry in vectors]
        asks = [entry["ask_id"] for entry in vectors]
        self.assertGreaterEqual(len(vectors), 12)
        self.assertNotEqual([[entry["ask_id"], entry["ledger_id"]] for entry in vectors], queue["expected_order"])
        for width in (1, 2, 3, 4):
            prefixes = [key[:width] for key in sorts]
            self.assertLess(len(set(prefixes)), len(prefixes))
        self.assertTrue(any(key[2] < 0 for key in sorts))
        self.assertTrue(any(entry["sort"][:3] == [1, 1, 0] and entry["ledger_id"] == "seat_bot-b" for entry in vectors))
        self.assertLess(len(set(asks)), len(asks))


class Validators(unittest.TestCase):
    def test_seat_notice_sample_and_null_ask_are_valid(self):
        notice = json.loads(SEAT_NOTICE_BYTES)
        self.assertEqual(contracts.validate_seat_notice(notice), [])
        self.assertEqual(contracts.validate_seat_notice({**notice, "ask_id": None}), [])
        self.assertEqual(contracts.validate_seat_notice({**notice, "id": "A" + "z" * 127}), [])

    def test_seat_notice_rejects_wrong_types_keys_and_ids(self):
        notice = json.loads(SEAT_NOTICE_BYTES)
        for name, value in (
            ("ask_id", 42),
            ("created_at_unix", True),
            ("created_at_unix", 1796847000.0),
            ("created_at_unix", "1796847000"),
            ("event", None),
            ("fleet", 1),
            ("format", "seat-notice/2"),
            ("id", ""),
            ("id", "-leading"),
            ("id", "has space"),
            ("id", "a/b"),
            ("id", "notice-1\n"),
            ("id", "a" * 129),
            ("id", 7),
            ("kind", "captain_chat"),
            ("ledger_id", None),
            ("summary", ["Decision needed"]),
            ("urgent", 1),
            ("urgent", "true"),
        ):
            with self.subTest(name=name, value=value):
                self.assertEqual(
                    contracts.validate_seat_notice({**notice, name: value}), [f"seat-notice/1: bad value for {name}"]
                )
        self.assertEqual(
            contracts.validate_seat_notice({**notice, "text": "hello"}), ["seat-notice/1: unexpected key text"]
        )
        del notice["urgent"]
        self.assertEqual(contracts.validate_seat_notice(notice), ["seat-notice/1: missing key urgent"])
        for value in (None, [], "notice", 3):
            self.assertEqual(contracts.validate_seat_notice(value), ["seat-notice/1: not an object"])

    def test_seat_dir_contract_accepts_only_the_agreed_layout(self):
        layout = json.loads(SEAT_DIR_BYTES)
        self.assertEqual(contracts.contract_problems("seat-dir-1.json", layout), [])
        for name, value in (
            ("format", "seat-dir/2"),
            ("mode_dir", "0755"),
            ("mode_file", "0644"),
            ("mode_file", 600),
            ("entries", {**layout["entries"], "spool": "file"}),
            ("entries", {**layout["entries"], "inbox": "dir"}),
            ("entries", {entry: kind for entry, kind in layout["entries"].items() if entry != "journal"}),
            ("entries", None),
        ):
            with self.subTest(name=name, value=value):
                self.assertEqual(
                    contracts.contract_problems("seat-dir-1.json", {**layout, name: value}),
                    [f"seat-dir-1.json: bad value for {name}"],
                )
        self.assertEqual(contracts.contract_problems("seat-dir-1.json", []), ["seat-dir-1.json: not an object"])


class TamperedCopies(unittest.TestCase):
    def setUp(self):
        self.directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "contracts-v1"
        self.fresh()

    def fresh(self):
        shutil.rmtree(self.directory, ignore_errors=True)
        shutil.copytree(REAL, self.directory)

    def write_sums(self, lines=None):
        text = "".join(sums_lines(self.directory) if lines is None else lines)
        (self.directory / SUMS).write_bytes(text.encode("utf-8"))

    def write(self, name, text):
        self.fresh()
        (self.directory / name).write_bytes(text.encode("utf-8"))
        self.write_sums()

    def rewrite(self, name, edits, sealed=False):
        document = real(name)
        for path, value in edits:
            put(document, path, value)
        if sealed:
            seal(document)
        self.write(name, plain_canonical(document) + "\n")

    def assert_golden(self, expected):
        self.assertEqual(contracts.verify_checksums(self.directory), [])
        self.assertEqual(contracts.verify_golden(self.directory), expected)
        self.assertEqual(contracts.verify_contracts(self.directory), expected)

    def assert_golden_cases(self, name, cases):
        for edits, expected in cases:
            with self.subTest(edits=edits):
                self.rewrite(name, edits)
                self.assert_golden([f"{name}: {problem}" for problem in expected])

    def test_untouched_copy_verifies_clean(self):
        self.assert_golden([])

    def test_a_modified_byte_is_caught_in_every_file(self):
        for name in contracts.CONTRACT_FILES:
            with self.subTest(name=name):
                self.fresh()
                path = self.directory / name
                path.write_bytes(flip(path.read_bytes(), 12, 0))
                self.assertEqual(contracts.verify_checksums(self.directory), [f"{name}: sha256 does not match {SUMS}"])
                self.assertIn(f"{name}: sha256 does not match {SUMS}", contracts.verify_contracts(self.directory))

    def test_a_deleted_file_is_caught(self):
        for name in contracts.CONTRACT_FILES:
            with self.subTest(name=name):
                self.fresh()
                (self.directory / name).unlink()
                self.assertEqual(contracts.verify_checksums(self.directory), [f"{name}: listed in {SUMS} but missing"])
                self.assertEqual(contracts.verify_golden(self.directory), [f"{name}: missing or unreadable"])

    def test_an_unlisted_json_file_is_caught(self):
        (self.directory / "extra-1.json").write_bytes(b"{}\n")
        self.assertEqual(
            contracts.verify_checksums(self.directory), [f"extra-1.json: present but not listed in {SUMS}"]
        )
        self.assertEqual(contracts.verify_golden(self.directory), [])

    def test_a_dropped_sums_line_is_caught(self):
        lines = sums_lines(self.directory)
        for index, name in enumerate(contracts.CONTRACT_FILES):
            with self.subTest(name=name):
                self.write_sums(lines[:index] + lines[index + 1 :])
                self.assertEqual(
                    contracts.verify_checksums(self.directory),
                    [f"{name}: present but not listed in {SUMS}", f"{name}: required but not listed in {SUMS}"],
                )
        (self.directory / "seat-notice-1.json").unlink()
        self.assertEqual(
            contracts.verify_checksums(self.directory), [f"seat-notice-1.json: required but not listed in {SUMS}"]
        )

    def test_a_missing_or_undecodable_sums_file_is_caught(self):
        (self.directory / SUMS).write_bytes(b"\xff\xfe\n")
        self.assertEqual(contracts.verify_checksums(self.directory), [f"{SUMS}: missing or unreadable"])
        (self.directory / SUMS).unlink()
        self.assertEqual(contracts.verify_checksums(self.directory), [f"{SUMS}: missing or unreadable"])
        self.assertEqual(contracts.verify_contracts(self.directory), [f"{SUMS}: missing or unreadable"])
        self.assertEqual(contracts.verify_checksums(self.directory / "absent"), [f"{SUMS}: missing or unreadable"])

    def test_malformed_sums_lines_are_caught(self):
        lines = sums_lines(self.directory)
        first = lines[0]
        for changed in (
            first.replace("  ", " "),
            first.replace("  ", " *"),
            first.replace("  ", "\t"),
            first.upper(),
            first[1:],
            "0" + first,
            first.replace("  ", "  ./"),
            first.replace("  ", "  ../contracts-v1/"),
            first.replace("\n", " \n"),
            first.replace("\n", "\r\n"),
            "\n",
        ):
            with self.subTest(changed=changed):
                self.write_sums([changed, *lines[1:]])
                self.assertIn(f"{SUMS}: line 1 is malformed or repeated", contracts.verify_checksums(self.directory))
        self.write_sums([first, "\n", *lines[1:]])
        self.assertEqual(contracts.verify_checksums(self.directory), [f"{SUMS}: line 2 is malformed or repeated"])
        self.write_sums([*lines, lines[3]])
        self.assertEqual(contracts.verify_checksums(self.directory), [f"{SUMS}: line 9 is malformed or repeated"])
        self.write_sums([*lines[:-1], lines[-1].rstrip("\n")])
        self.assertEqual(contracts.verify_checksums(self.directory)[0], f"{SUMS}: last line has no newline")
        self.write_sums([lines[1], lines[0], *lines[2:]])
        self.assertEqual(contracts.verify_checksums(self.directory), [f"{SUMS}: names are not sorted"])
        self.write_sums([])
        self.assertEqual(len(contracts.verify_checksums(self.directory)), 2 * len(contracts.CONTRACT_FILES))

    def test_non_canonical_bytes_are_caught_even_with_matching_sums(self):
        for name in contracts.CONTRACT_FILES:
            document = real(name)
            canonical = plain_canonical(document)
            for text in (
                json.dumps(document, sort_keys=True, ensure_ascii=False) + "\n",
                json.dumps(document, sort_keys=True, ensure_ascii=False, indent=2) + "\n",
                json.dumps(dict(sorted(document.items(), reverse=True)), ensure_ascii=False, separators=(",", ":"))
                + "\n",
                canonical,
                canonical + "\n\n",
                canonical + "\r\n",
                " " + canonical + "\n",
                canonical[:-1] + " }\n",
                canonical[:-1] + ',"format":"x"}\n',
                "[" + canonical + "]\n",
                canonical[:-1] + "\n",
                "",
            ):
                with self.subTest(name=name, text=text[:24] + text[-8:]):
                    self.write(name, text)
                    self.assert_golden([f"{name}: {NOT_CANONICAL}"])

    def test_non_utf8_and_escaped_bytes_are_caught(self):
        self.fresh()
        (self.directory / "seat-dir-1.json").write_bytes(b"\xff" + SEAT_DIR_BYTES)
        self.write_sums()
        self.assert_golden([f"seat-dir-1.json: {NOT_CANONICAL}"])
        self.write("seat-notice-1.json", SEAT_NOTICE_BYTES.decode("utf-8").replace("Decision ", "Decision\\u0020"))
        self.assert_golden([f"seat-notice-1.json: {NOT_CANONICAL}"])

    def test_a_wrong_digest_or_offer_hash_is_caught(self):
        digest = "digest does not match the snapshot"
        offer = "offer_hash of card-a42-3 does not match the offer"
        self.assert_golden_cases(
            "fleet-1.json",
            (
                (((("digest",), "0" * 64),), [digest]),
                (((("seq",), 18423),), [digest]),
                (((("asks", 1, "title"), "Plan something else"),), [digest]),
                (((("asks", 0, "card", "effect"), "Deploy something else on host-a"),), [digest, offer]),
                (((("asks", 0, "card", "risk", 0, "level"), 3),), [digest, offer]),
                (((("asks", 0, "card", "proof", 0, "verified"), False),), [digest, offer]),
            ),
        )
        self.rewrite("fleet-1.json", ((("asks", 0, "card", "offer_hash"), "0" * 64),))
        self.assertEqual(len(contracts.verify_golden(self.directory)), 2)

    def test_a_planted_hold_token_is_caught_even_when_resealed(self):
        found = "fleet-1.json: contains a hold token"
        for edits, expected in (
            (((("asks", 0, "card", "effect"), "Deploy with hold_token h-1 on host-a"),), [found]),
            (((("asks", 1, "title"), "Plan with HOLD_TOKEN"),), [found]),
            (((("closed_recent",), [{"local_hold_token": "h-1"}]),), [found]),
            (((("hold_tokens",), {}),), ["fleet-1.json: unexpected key hold_tokens", found]),
            (((("asks", 0, "card", "hold_token"), "h-1"),), ["fleet-1.json: bad value for asks", found]),
        ):
            with self.subTest(edits=edits):
                self.rewrite("fleet-1.json", edits, sealed=True)
                self.assert_golden(expected)

    def test_a_resealed_fleet_change_breaks_the_card_resolve_binding(self):
        binding = ["card-resolve-1.json: request does not match a card offered in fleet-1.json"]
        for edits in (
            ((("asks", 0, "card", "effect"), "Deploy something else on host-a"),),
            ((("asks", 0, "card", "rev"), 4),),
            ((("asks", 0, "card", "raw_card_id"), "card-a42-4"),),
            ((("asks", 0, "id"), "a43"),),
            ((("epoch",), 4),),
            ((("ledger_id",), "00000000-0000-4000-8000-000000000002"),),
        ):
            with self.subTest(edits=edits):
                self.rewrite("fleet-1.json", edits, sealed=True)
                self.assert_golden(binding)

    def test_fleet_shape_rules_are_enforced_even_when_resealed(self):
        risk = real("fleet-1.json")["asks"][0]["card"]["risk"]
        for edits, expected in (
            (((("format",), "fleet/2"),), "format"),
            (((("lifecycle",), "sleeping"),), "lifecycle"),
            (((("commander", "home"), "cloud"),), "commander"),
            (((("health", "commander_waiter"), "maybe"),), "health"),
            (((("moved_to",), {"machine_uid": "machine-host-b"}),), "moved_to"),
            (((("epoch",), True),), "epoch"),
            (((("asks", 0, "card", "risk"), risk[:6]),), "asks"),
            (((("asks", 0, "card", "risk"), [risk[1], risk[0], *risk[2:]]),), "asks"),
            (((("asks", 0, "card", "risk", 3, "source"), "GUESSED"),), "asks"),
            (((("asks", 0, "card", "proof", 0, "sha256"), "abc"),), "asks"),
            (((("asks", 0, "card", "options", 0, "door"), "revolving"),), "asks"),
            (((("asks", 0, "sort"), [1, 1, -2]),), "asks"),
            (((("asks", 0, "sort"), [1, 1, -2, 1796847000.5]),), "asks"),
        ):
            with self.subTest(edits=edits):
                self.rewrite("fleet-1.json", edits, sealed=True)
                self.assert_golden([f"fleet-1.json: bad value for {expected}"])

    def test_a_signature_bit_flip_is_caught(self):
        signature = bytes.fromhex(real("card-resolve-1.json")["signed"]["signature_hex"])
        last = len(signature) - 1
        for index, bit in ((0, 0), (17, 3), (2400, 7), (4626, 0), (4627, 0), (4629, 5), (4680, 4), (last, 7)):
            with self.subTest(index=index, bit=bit):
                self.rewrite("card-resolve-1.json", ((("signed", "signature_hex"), flip(signature, index, bit).hex()),))
                self.assert_golden(["card-resolve-1.json: signature does not verify"])

    def test_signed_vector_changes_are_caught(self):
        unsigned = "signature does not verify"
        unhashed = "payload_sha256 does not match the payload"
        disagree = "request, fence and signed vector disagree"
        self.assert_golden_cases(
            "card-resolve-1.json",
            (
                (((("signed", "header", "expires_at_unix"), 1796847031),), [unsigned]),
                (((("signed", "header", "expires_at_unix"), None),), [unsigned]),
                (((("signed", "header", "key_id"), "qd-web-test-2"),), [unsigned]),
                (((("signed", "header", "command_kind"), "rank_edit"),), [unsigned]),
                (((("signed", "header", "epoch"), 4),), [unsigned, disagree]),
                (((("signed", "header", "payload_sha256"), "0" * 64),), [unhashed, unsigned]),
                (((("signed", "payload", "option_key"), "B"),), [unhashed, disagree]),
                (((("signed", "payload", "rev"), 4),), [unhashed, disagree]),
                (((("signed", "public_key_hex"), RFC_8032_TESTS[1][0]),), [unsigned]),
                (((("signed", "public_key_hex"), OFF_CURVE.hex()),), [unsigned]),
                (((("signed", "signature_hex"), "0" * 128),), [unsigned]),
                (((("signed", "signature_hex"), "00"),), [unsigned]),
                (((("signed", "alg"), ALG_ED25519),), [unsigned]),
                (((("request", "option_key"), "B"),), [disagree]),
                (((("request", "request_key"), "rk-a42-0002"),), [disagree]),
                (((("fence", "request", "target_request_key"), "rk-a42-0002"),), [disagree]),
            ),
        )

    def test_card_resolve_shape_rules_are_enforced(self):
        replies = real("card-resolve-1.json")["replies"]
        self.assert_golden_cases(
            "card-resolve-1.json",
            (
                (((("request", "local_hold_token"), "h-1"),), ["bad value for request"]),
                (((("request", "local_hold_token"), None),), ["bad value for request"]),
                (((("request", "op"), "card_set"),), ["bad value for request"]),
                (((("fence", "request", "void_if_absent"), False),), ["bad value for fence"]),
                (((("fence", "request", "void_if_absent"), 1),), ["bad value for fence"]),
                (((("fence", "request", "option_key"), "A"),), ["bad value for fence"]),
                (((("fence", "replies"), replies),), ["bad value for fence"]),
                (((("replies",), replies[:5]),), ["bad value for replies"]),
                (((("replies", 1), {"result": "hold_superseded"}),), ["bad value for replies"]),
                (((("replies", 2, "by"), 7),), ["bad value for replies"]),
                (((("signed", "message"), "header"),), ["bad value for signed"]),
                (((("signed", "signature_hex"), "0G"),), ["bad value for signed"]),
                (((("signed", "signature_hex"), "000"),), ["bad value for signed"]),
                (((("signed", "public_key_hex"), ""),), ["bad value for signed"]),
                (((("signed", "alg"), "rsa"),), ["bad value for signed"]),
                (((("signed", "context"), "quarterdeck-command/1"),), ["bad value for signed"]),
                (((("signed", "seed_hex"), "00"),), ["bad value for signed"]),
                (((("format",), "card-resolve/2"),), ["bad value for format"]),
            ),
        )

    def test_queue_vector_changes_are_caught(self):
        queue = real("queue-sort-vectors.json")
        vectors, order = queue["vectors"], queue["expected_order"]
        unsorted = "expected_order is not the sorted order of vectors"
        repeated = [*vectors, vectors[0]]
        moved = [{**vectors[0], "sort": [vectors[0]["sort"][0], 1, 1, 5]}, *vectors[1:]]
        self.assert_golden_cases(
            "queue-sort-vectors.json",
            (
                (((("expected_order",), [order[1], order[0], *order[2:]]),), [unsorted]),
                (((("expected_order",), order[:-1]),), [unsorted]),
                (((("expected_order",), [[entry["ask_id"], entry["ledger_id"]] for entry in vectors]),), [unsorted]),
                (((("vectors",), moved),), [unsorted]),
                (
                    ((("vectors",), vectors[:11]), (("expected_order",), contracts.queue_order(vectors[:11]))),
                    ["fewer than 12 vectors"],
                ),
                (
                    ((("vectors",), repeated), (("expected_order",), contracts.queue_order(repeated))),
                    ["repeated ask_id and ledger_id pair"],
                ),
                (((("vectors", 0, "sort", 2), True),), ["bad value for vectors"]),
                (((("vectors", 0, "sort"), [1, 1, 0]),), ["bad value for vectors"]),
                (((("vectors", 0, "ledger_id"), None),), ["bad value for vectors"]),
                (((("rule",), None),), ["bad value for rule"]),
                (((("format",), "queue-sort-vectors/2"),), ["bad value for format"]),
            ),
        )

    def test_card_rules_are_enforced(self):
        cards = real("card-2.json")
        risk = cards["fleetCard"]["risk"]
        sent_at = cards["seatCard"]["sentAt"]
        wrong_id = "fleetCard id is not fleet:<ledger_id>:<epoch>:<raw_card_id>"
        wrong_sort = "seatCard sort is not [1,1,0,sent_at]"
        self.assert_golden_cases(
            "card-2.json",
            (
                (((("fleetCard", "id"), f"fleet:{LEDGER}:4:card-a42-3"),), [wrong_id]),
                (((("fleetCard", "id"), "card-a42-3"),), [wrong_id]),
                (((("fleetCard", "epoch"), 4),), [wrong_id]),
                (((("fleetCard", "origin", "rawCardId"), "card-a42-4"),), [wrong_id]),
                (((("seatCard", "sort"), [1, 1, 0, sent_at + 1]),), [wrong_sort]),
                (((("seatCard", "sort"), [2, 1, 0, sent_at]),), [wrong_sort]),
                (((("seatCard", "sort"), [1, 1, -1, sent_at]),), [wrong_sort]),
                (((("seatCard", "sort"), [1, 1, 0]),), ["bad value for seatCard"]),
                (((("seatCard", "answerState"), "done"),), ["bad value for seatCard"]),
                (((("fleetCard", "answerState"), "done"),), ["bad value for fleetCard"]),
                (((("fleetCard", "sort"), [1, 1, -2, "now"]),), ["bad value for fleetCard"]),
                (((("fleetCard", "risk"), risk[1:]),), ["bad value for fleetCard"]),
                (((("fleetCard", "risk"), list(reversed(risk))),), ["bad value for fleetCard"]),
                (((("fleetCard", "risk", 0, "source"), "ledger"),), ["bad value for fleetCard"]),
                (((("fleetCard", "proof"), {}),), ["bad value for fleetCard"]),
                (((("fleetCard", "offerHash"), "A" * 64),), ["bad value for fleetCard"]),
                (((("fleetCard", "origin", "commander"), None),), ["bad value for fleetCard"]),
                (((("answerStates",), cards["answerStates"][:-1]),), ["bad value for answerStates"]),
                (((("format",), "card/1"),), ["bad value for format"]),
            ),
        )
        for state in contracts.ANSWER_STATES:
            with self.subTest(state=state):
                self.rewrite("card-2.json", ((("fleetCard", "answerState"), state),))
                self.assert_golden([])

    def test_receipt_enums_and_shapes_are_enforced(self):
        self.assert_golden_cases(
            "chat-receipt-1.json",
            (
                (((("read", "state"), "delivered"),), ["bad value for read"]),
                (((("read", "state"), "seen"),), ["bad value for read"]),
                (((("delivered", "id"), "receipt-read-m-0001"),), ["bad value for delivered"]),
                (((("delivered", "msg_id"), "m-0002"),), ["bad value for delivered"]),
                (((("delivered", "gen"), True),), ["bad value for delivered"]),
                (((("delivered", "kind"), "reply"),), ["bad value for delivered"]),
                (((("delivered", "text"), "hello"),), ["bad value for delivered"]),
                (((("states",), ["delivered", "read", "seen"]),), ["bad value for states"]),
                (((("states",), ["read", "delivered"]),), ["bad value for states"]),
                (((("format",), "chat-seen/1"),), ["bad value for format"]),
            ),
        )
        longest = "m" * 128
        for state in ("delivered", "read"):
            with self.subTest(longest_id_state=state):
                self.rewrite(
                    "chat-receipt-1.json",
                    (((state, "msg_id"), longest), ((state, "id"), f"receipt-{state}-{longest}")),
                )
                self.assert_golden([])
        too_long = "m" * 129
        self.rewrite(
            "chat-receipt-1.json",
            ((("read", "msg_id"), too_long), (("read", "id"), f"receipt-read-{too_long}")),
        )
        self.assert_golden(["chat-receipt-1.json: bad value for read"])
        terminal = real("answer-receipt-1.json")["terminal_states"]
        self.assert_golden_cases(
            "answer-receipt-1.json",
            (
                (((("samples", "superseded", "detail"), {}),), ["bad value for samples"]),
                (((("samples", "superseded", "detail", "current_rev"), "4"),), ["bad value for samples"]),
                (((("samples", "already_resolved", "detail"), {"by": "cli"}),), ["bad value for samples"]),
                (((("samples", "applied", "detail"), {"current_rev": 4}),), ["bad value for samples"]),
                (((("samples", "applied", "answer_state"), "voided"),), ["bad value for samples"]),
                (((("samples", "voided", "command_kind"), "delete"),), ["bad value for samples"]),
                (((("samples", "voided", "recorded_at_unix"), None),), ["bad value for samples"]),
                (((("samples", "unknown"), {}),), ["bad value for samples"]),
                (((("terminal_states",), [*terminal, "unknown"]),), ["bad value for terminal_states"]),
                (((("format",), "answer-receipt/2"),), ["bad value for format"]),
            ),
        )

    def test_shared_sample_changes_are_caught_even_with_matching_sums(self):
        self.assert_golden_cases(
            "seat-notice-1.json",
            (
                (((("urgent",), 1),), ["bad value for urgent"]),
                (((("id",), "notice main"),), ["bad value for id"]),
                (((("hold_token",), "h-1"),), ["unexpected key hold_token"]),
            ),
        )
        self.assert_golden_cases(
            "seat-dir-1.json",
            (
                (((("mode_file",), "0644"),), ["bad value for mode_file"]),
                (((("entries", "spool"), "file"),), ["bad value for entries"]),
                (((("entries", "inbox"), "dir"),), ["bad value for entries"]),
            ),
        )


def ed25519_verify(public, message, signature):
    return command_verify.verify_signature(ALG_ED25519, public, message, signature)


class Ed25519(unittest.TestCase):
    def test_rfc_8032_test_vectors_verify(self):
        for public, message, signature in rfc_vectors():
            with self.subTest(public=public.hex()):
                self.assertTrue(ed25519_verify(public, message, signature))

    def test_rfc_8032_test_vectors_reject_on_mutation(self):
        vectors = rfc_vectors()
        for number, (public, message, signature) in enumerate(vectors):
            other_public, other_message, other_signature = vectors[(number + 1) % len(vectors)]
            with self.subTest(public=public.hex()):
                self.assertFalse(ed25519_verify(public, message + b"\x00", signature))
                self.assertFalse(ed25519_verify(public, other_message, signature))
                self.assertFalse(ed25519_verify(other_public, message, signature))
                self.assertFalse(ed25519_verify(public, message, other_signature))
                self.assertFalse(ed25519_verify(public, message, signature[32:] + signature[:32]))
                for index in range(64):
                    self.assertFalse(ed25519_verify(public, message, flip(signature, index, index % 8)))
                for index in range(32):
                    self.assertFalse(ed25519_verify(flip(public, index, index % 8), message, signature))
                for index in range(len(message)):
                    self.assertFalse(ed25519_verify(public, flip(message, index, index % 8), signature))

    def test_wrong_lengths_are_rejected(self):
        public, message, signature = rfc_vectors()[0]
        for key in (b"", public[:31], public + b"\x00"):
            self.assertFalse(ed25519_verify(key, message, signature))
        for candidate in (b"", signature[:63], signature + b"\x00", signature[:32]):
            self.assertFalse(ed25519_verify(public, message, candidate))

    def test_non_canonical_response_scalar_is_rejected(self):
        order = command_verify.GROUP_ORDER
        for public, message, signature in rfc_vectors():
            response = int.from_bytes(signature[32:], "little")
            self.assertLess(response, order)
            shifted = signature[:32] + (response + order).to_bytes(32, "little")
            self.assertFalse(ed25519_verify(public, message, shifted))
        self.assertFalse(ed25519_verify(public, message, signature[:32] + order.to_bytes(32, "little")))
        self.assertFalse(ed25519_verify(public, message, signature[:32] + bytes([255] * 32)))

    def test_undecodable_points_are_rejected(self):
        public, message, signature = rfc_vectors()[0]
        for encoded in (OFF_CURVE, ABOVE_FIELD, SIGNED_ZERO, command_verify.FIELD_PRIME.to_bytes(32, "little")):
            with self.subTest(encoded=encoded.hex()):
                self.assertFalse(ed25519_verify(encoded, message, signature))
                self.assertFalse(ed25519_verify(public, message, encoded + signature[32:]))
                self.assertFalse(ed25519_verify(encoded, message, encoded + bytes(32)))


class SeededProperties(unittest.TestCase):
    def test_canonical_json_ignores_key_order_in_200_random_documents(self):
        for seed in range(200):
            rng = random.Random(seed)
            document = random_object(rng, 3, 2)
            text = contracts.canonical_json(document)
            with self.subTest(seed=seed):
                self.assertEqual(contracts.canonical_json(reordered(rng, document)), text)
                self.assertEqual(text, plain_canonical(document))
                self.assertEqual(json.loads(text), document)
                self.assertEqual(contracts.canonical_json(json.loads(text)), text)
                self.assertNotIn("\n", text)
                self.assertEqual(contracts.sha256_hex(text.encode("utf-8")), plain_digest(reordered(rng, document)))

    def test_canonical_json_refuses_values_json_cannot_carry(self):
        for value in (float("nan"), float("inf"), {"at": float("-inf")}):
            with self.assertRaises(ValueError):
                contracts.canonical_json(value)

    def test_queue_order_survives_200_random_shuffles_of_the_golden_vectors(self):
        queue = real("queue-sort-vectors.json")
        for seed in range(200):
            shuffled = list(queue["vectors"])
            random.Random(seed).shuffle(shuffled)
            with self.subTest(seed=seed):
                self.assertEqual(contracts.queue_order(shuffled), queue["expected_order"])

    def test_queue_order_matches_pairwise_comparison_on_200_random_queues(self):
        for seed in range(200):
            rng = random.Random(seed)
            vectors = random_vectors(rng)
            by_pair = {(entry["ask_id"], entry["ledger_id"]): entry for entry in vectors}
            shuffled = list(vectors)
            rng.shuffle(shuffled)
            order = contracts.queue_order(vectors)
            with self.subTest(seed=seed):
                self.assertEqual(contracts.queue_order(shuffled), order)
                self.assertEqual(sorted(map(tuple, order)), sorted(by_pair))
                ranked = [by_pair[tuple(pair)] for pair in order]
                for earlier, later in itertools.pairwise(ranked):
                    self.assertTrue(comes_first(earlier, later))

    def test_each_algorithm_rejects_200_random_single_bit_mutations(self):
        signed = real("card-resolve-1.json")["signed"]
        golden = (
            signed["alg"],
            bytes.fromhex(signed["public_key_hex"]),
            plain_canonical(signed["header"]).encode("utf-8"),
            bytes.fromhex(signed["signature_hex"]),
        )
        vectors = [*((ALG_ED25519, *vector) for vector in rfc_vectors()), golden]
        rng = random.Random(8032)
        for case in range(200):
            alg, *parts = rng.choice(vectors)
            self.assertTrue(command_verify.verify_signature(alg, *parts))
            which = rng.choice([index for index, part in enumerate(parts) if part])
            index, bit = rng.randrange(len(parts[which])), rng.randrange(8)
            parts[which] = flip(parts[which], index, bit)
            with self.subTest(case=case, alg=alg, which=which, index=index, bit=bit):
                self.assertFalse(command_verify.verify_signature(alg, *parts))


if __name__ == "__main__":
    unittest.main()
