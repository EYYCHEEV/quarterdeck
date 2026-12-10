import copy
import importlib
import os
import pickle
import sys
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
signer: Any = support.signer

RFC_ONE = (
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
    "",
    (
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    ),
)
RFC_TWO = (
    "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
    "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
    "72",
    (
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
    ),
)


def pair(kind: str, payload: dict[str, Any], request: str = "req-0001") -> Any:
    return support.command_signer().sign_pair(
        kind,
        machine_uid="m-1",
        ledger_id=support.LEDGER,
        epoch=3,
        request_key=request,
        expires_at_unix=1_800_000_030,
        payload=payload,
    )


class CurveTests(unittest.TestCase):
    def test_the_published_vectors_give_the_published_answers(self) -> None:
        for seed, public, message, signature in (RFC_ONE, RFC_TWO):
            with self.subTest(public=public[:8]):
                raw = bytes.fromhex(seed)
                text = bytes.fromhex(message)
                self.assertEqual(signer.public_key(raw).hex(), public)
                self.assertEqual(signer.sign(raw, text).hex(), signature)
                self.assertTrue(
                    signer.verify(bytes.fromhex(public), text, bytes.fromhex(signature))
                )

    def test_a_changed_message_signature_or_public_value_does_not_verify(self) -> None:
        _, public, _, signature = RFC_ONE
        point = bytes.fromhex(public)
        mark = bytearray(bytes.fromhex(signature))
        self.assertFalse(signer.verify(point, b"x", bytes(mark)))
        mark[0] ^= 1
        self.assertFalse(signer.verify(point, b"", bytes(mark)))
        other = signer.public_key(support.SEED)
        self.assertFalse(signer.verify(other, b"", bytes.fromhex(signature)))
        self.assertFalse(signer.verify(point, b"", b"short"))
        self.assertFalse(signer.verify(b"short", b"", bytes.fromhex(signature)))


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.public = signer.public_key(support.SEED)

    def test_a_card_answer_is_signed_beside_its_void_only_fence(self) -> None:
        primary, fence = pair("card_resolve", support.resolve_payload())
        self.assertTrue(signer.verify_command(self.public, primary.envelope()))
        self.assertTrue(signer.verify_command(self.public, fence.envelope()))
        self.assertEqual(fence.header["command_kind"], "card_resolve_fence")
        self.assertEqual(fence.header["request_key"], "fence-req-0001")
        self.assertIsNone(fence.header["expires_at_unix"])
        self.assertEqual(
            fence.payload, {"target_request_key": "req-0001", "void_if_absent": True}
        )
        self.assertEqual(primary.header["expires_at_unix"], 1_800_000_030)
        self.assertEqual(primary.header["key_id"], support.SIGNER_ID)

    def test_a_rank_edit_is_fenced_and_a_proof_fetch_is_not(self) -> None:
        _, fence = pair("rank_edit", {"ask_id": "a42", "captain_rank": 0})
        self.assertIsNotNone(fence)
        _, none = pair("fetch_proof", {"ask_id": "a42", "proof_sha256": support.PROOF})
        self.assertIsNone(none)

    def test_any_changed_field_breaks_the_signature(self) -> None:
        primary, _ = pair("card_resolve", support.resolve_payload())
        changes = {
            "option": ("payload", "option_key", "B"),
            "revision": ("payload", "rev", 4),
            "machine": ("header", "machine_uid", "m-2"),
            "ledger": ("header", "ledger_id", support.SIBLING),
            "epoch": ("header", "epoch", 4),
            "expiry": ("header", "expires_at_unix", 1_900_000_000),
            "request": ("header", "request_key", "req-0002"),
        }
        for name, (part, field, value) in changes.items():
            with self.subTest(name):
                envelope = copy.deepcopy(primary.envelope())
                envelope[part][field] = value
                self.assertFalse(signer.verify_command(self.public, envelope))

    def test_a_payload_swapped_under_a_matching_digest_still_fails(self) -> None:
        primary, _ = pair("card_resolve", support.resolve_payload())
        envelope = copy.deepcopy(primary.envelope())
        envelope["payload"] = support.resolve_payload("B")
        envelope["header"]["payload_sha256"] = signer.payload_digest(
            envelope["payload"]
        )
        self.assertFalse(signer.verify_command(self.public, envelope))

    def test_another_signer_does_not_verify(self) -> None:
        primary, _ = pair("card_resolve", support.resolve_payload())
        other = signer.public_key(bytes(32))
        self.assertFalse(signer.verify_command(other, primary.envelope()))

    def test_a_bad_payload_or_a_lone_fence_is_never_signed(self) -> None:
        bad = dict(support.resolve_payload(), extra=1)
        with self.assertRaises(signer.SignerRefused):
            pair("card_resolve", bad)
        with self.assertRaises(signer.SignerRefused):
            pair("unknown_kind", {"ask_id": "a42"})
        with self.assertRaises(signer.SignerRefused):
            pair(
                "card_resolve_fence",
                {"target_request_key": "req-0001", "void_if_absent": True},
            )

    def test_a_fence_is_signed_for_the_longest_allowed_request_key(self) -> None:
        longest = "k" * 80
        primary, fence = pair("card_resolve", support.resolve_payload(), longest)
        self.assertEqual(fence.header["request_key"], "fence-" + longest)
        self.assertTrue(signer.verify_command(self.public, primary.envelope()))
        self.assertTrue(signer.verify_command(self.public, fence.envelope()))
        for bad in ("k" * 81, "k" * 7, "fence-" + longest):
            with self.subTest(length=len(bad)), self.assertRaises(signer.SignerRefused):
                pair("card_resolve", support.resolve_payload(), bad)


class LoadTests(unittest.TestCase):
    def write(self, mode: int, text: bytes | None = None) -> Path:
        path = support.folder(self) / "signing"
        path.write_bytes(support.SEED.hex().encode() + b"\n" if text is None else text)
        os.chmod(path, mode)
        return Path(path)

    def test_an_owner_read_only_file_loads_and_signs_like_the_seed(self) -> None:
        loaded = signer.CommandSigner.load(self.write(0o400), support.SIGNER_ID)
        self.assertEqual(loaded.public_key_hex, signer.public_key(support.SEED).hex())

    def test_any_wider_mode_is_refused(self) -> None:
        for mode in (0o600, 0o440, 0o444, 0o644):
            with self.subTest(mode=oct(mode)), self.assertRaises(signer.SignerRefused):
                signer.CommandSigner.load(self.write(mode), support.SIGNER_ID)

    def test_a_link_a_missing_file_and_a_malformed_file_are_refused(self) -> None:
        real = self.write(0o400)
        link = real.with_name("link")
        link.symlink_to(real)
        hard = real.with_name("hard")
        os.link(real, hard)
        cases = {
            "symbolic link": link,
            "second hard link": hard,
            "missing": real.with_name("absent"),
            "short": self.write(0o400, b"abcd\n"),
            "no newline": self.write(0o400, support.SEED.hex().encode()),
            "upper case": self.write(
                0o400, support.SEED.hex().upper().encode() + b"\n"
            ),
        }
        for name, path in cases.items():
            with self.subTest(name), self.assertRaises(signer.SignerRefused):
                signer.CommandSigner.load(path, support.SIGNER_ID)

    def test_the_seed_never_shows_in_text_and_cannot_be_copied_out(self) -> None:
        loaded = support.command_signer()
        for text in (repr(loaded), str(loaded)):
            self.assertNotIn(support.SEED.hex(), text)
        with self.assertRaises(TypeError):
            pickle.dumps(loaded)


if __name__ == "__main__":
    unittest.main()
