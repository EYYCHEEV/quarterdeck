import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from collections.abc import Mapping
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

from comp2_uplink_support import KEY_ID, MACHINE, Signer, pin_ring, write_pin

from qd_cli import command_verify, uplink
from qd_cli.command_verify import (
    ALG_COMPOSITE,
    ALG_ED25519,
    KEY_FILE_FORMAT,
    KEYS_FORMAT,
    MLDSA87_PUB_BYTES,
    OpenSSLRequiredError,
)
from qd_cli.contracts import canonical_json
from qd_cli.uplink import FENCE, KEYS_FILE, CommandRejectedError, KeyRing, verify_command

OLD_KEY_ID = "qd-web-test-0"
OLD_OPENSSL = OpenSSLRequiredError("openssl_3_5_required")
FENCE_PAYLOAD: dict[str, object] = {"target_request_key": "rk-0", "void_if_absent": True}


class RingCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd2-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.keys_dir = self.tmp / "keys"
        self.new = Signer(b"the composite command key")
        self.old = Signer(b"the ed25519 command key", ALG_ED25519)
        self.keys = KeyRing(self.keys_dir)

    def entries(self) -> list[dict[str, object]]:
        return [self.old.entry(OLD_KEY_ID), self.new.entry(KEY_ID)]

    def pin(self, *entries: Mapping[str, object]) -> pathlib.Path:
        return pin_ring(self.keys_dir, entries or self.entries())

    def write_ring(self, text: str) -> pathlib.Path:
        self.keys_dir.mkdir(exist_ok=True)
        self.keys_dir.chmod(0o755)
        path = self.keys_dir / KEYS_FILE
        if path.exists():
            path.chmod(0o644)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o444)
        return path

    def assert_pinned(self, signer: Signer, key_id: str) -> None:
        pinned = self.keys.pinned_key(key_id)
        assert pinned is not None
        self.assertEqual((pinned.key_id, pinned.alg, pinned.public_key), (key_id, signer.alg, signer.public))

    def assert_unpinned(self, *key_ids: str) -> None:
        for key_id in key_ids or (KEY_ID, OLD_KEY_ID):
            self.assertIsNone(self.keys.pinned_key(key_id))

    def command(self, signer: Signer, key_id: str) -> dict[str, object]:
        return signer.command(FENCE, FENCE_PAYLOAD, "rk-1", key_id=key_id)

    def assert_rejected(self, command: object, reason: str) -> None:
        with self.assertRaises(CommandRejectedError) as caught:
            verify_command(command, self.keys, MACHINE)
        self.assertEqual(caught.exception.reason, reason)


class RingFileTest(RingCase):
    def test_the_ring_alone_pins_every_key_it_lists(self) -> None:
        self.pin()
        self.assert_pinned(self.new, KEY_ID)
        self.assert_pinned(self.old, OLD_KEY_ID)
        self.assert_unpinned("qd-web-test-9")

    def test_an_empty_ring_pins_nothing_and_leaves_the_single_files_alone(self) -> None:
        self.write_ring(canonical_json({"format": KEYS_FORMAT, "keys": []}))
        self.assert_unpinned()
        self.new.pin(self.keys_dir)
        self.assert_pinned(self.new, KEY_ID)

    def test_a_single_file_that_agrees_with_the_ring_changes_nothing(self) -> None:
        self.pin()
        self.new.pin(self.keys_dir)
        self.old.pin(self.keys_dir, OLD_KEY_ID)
        self.assert_pinned(self.new, KEY_ID)
        self.assert_pinned(self.old, OLD_KEY_ID)

    def test_a_single_file_adds_a_key_the_ring_does_not_list(self) -> None:
        self.pin(self.old.entry(OLD_KEY_ID))
        self.assert_unpinned(KEY_ID)
        self.new.pin(self.keys_dir)
        self.assert_pinned(self.new, KEY_ID)
        self.assert_pinned(self.old, OLD_KEY_ID)

    def test_a_single_file_that_disagrees_with_the_ring_unpins_that_key_only(self) -> None:
        self.pin()
        other = Signer(b"another composite key")
        for name, entry in (
            ("another key", other.entry(KEY_ID)),
            ("another algorithm", Signer(b"x", ALG_ED25519).entry(KEY_ID)),
        ):
            with self.subTest(name):
                write_pin(self.keys_dir / f"{KEY_ID}.pub", {"format": KEY_FILE_FORMAT, **entry})
                self.assert_unpinned(KEY_ID)
                self.assert_pinned(self.old, OLD_KEY_ID)
        self.new.pin(self.keys_dir)
        self.assert_pinned(self.new, KEY_ID)

    def test_a_ring_that_is_not_a_private_0444_file_pins_nothing(self) -> None:
        path = self.pin()
        for mode in (0o644, 0o600, 0o664, 0o400, 0o440, 0o445, 0o555):
            with self.subTest(mode=oct(mode)):
                path.chmod(mode)
                self.assert_unpinned()
        path.chmod(0o444)
        self.assert_pinned(self.new, KEY_ID)
        os.link(path, self.keys_dir / "second-name")
        self.assert_unpinned()
        (self.keys_dir / "second-name").unlink()
        self.assert_pinned(self.new, KEY_ID)
        real = self.keys_dir / "elsewhere"
        path.rename(real)
        path.symlink_to(real)
        self.assert_unpinned()

    def test_an_unsafe_ring_takes_the_single_files_down_with_it(self) -> None:
        path = self.pin(self.old.entry(OLD_KEY_ID))
        self.new.pin(self.keys_dir)
        self.assert_pinned(self.new, KEY_ID)
        path.chmod(0o644)
        self.assert_unpinned()
        with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            self.assert_unpinned()

    def test_a_ring_that_is_not_one_command_keys_2_document_pins_nothing(self) -> None:
        good = self.entries()
        public = self.new.public.hex()
        document = {"format": KEYS_FORMAT, "keys": good}
        off_curve = self.new.public[:-1] + bytes([self.new.public[-1] ^ 1])
        malformed = {
            "not json": "not json\n",
            "empty": "",
            "a list": canonical_json(good),
            "the old format": canonical_json({**document, "format": "command-keys/1"}),
            "no format": canonical_json({"keys": good}),
            "an extra field": canonical_json({**document, "note": "extra"}),
            "keys as an object": canonical_json({**document, "keys": {KEY_ID: good[1]}}),
            "a repeated key_id": canonical_json({**document, "keys": [good[1], self.old.entry(KEY_ID)]}),
            "the same entry twice": canonical_json({**document, "keys": [good[1], good[1]]}),
            "an entry with an extra field": canonical_json({**document, "keys": [{**good[1], "note": "x"}]}),
            "an entry without an algorithm": canonical_json(
                {**document, "keys": [{"key_id": KEY_ID, "public_key": public}]}
            ),
            "an unknown algorithm": canonical_json({**document, "keys": [good[0], {**good[1], "alg": "rsa"}]}),
            "the wrong algorithm": canonical_json({**document, "keys": [good[0], {**good[1], "alg": ALG_ED25519}]}),
            "upper case hex": canonical_json(
                {**document, "keys": [good[0], {**good[1], "public_key": public.upper()}]}
            ),
            "a short key": canonical_json({**document, "keys": [good[0], {**good[1], "public_key": public[:-2]}]}),
            "a point off the curve": canonical_json(
                {**document, "keys": [good[0], {**good[1], "public_key": off_curve.hex()}]}
            ),
            "a key_id with a slash": canonical_json({**document, "keys": [good[0], {**good[1], "key_id": "a/b"}]}),
            "a number for a key": canonical_json({**document, "keys": [good[0], {**good[1], "public_key": 7}]}),
            "a string for an entry": canonical_json({**document, "keys": [good[0], public]}),
            "NaN": '{"format": "command-keys/2", "keys": [], "x": NaN}',
            "too large": canonical_json(document) + " " * uplink.KEYS_FILE_BYTES,
        }
        for name, text in malformed.items():
            with self.subTest(name):
                self.write_ring(text)
                self.assert_unpinned()
        self.write_ring(f"  {canonical_json(document)}\n\n")
        self.assert_pinned(self.new, KEY_ID)
        self.assert_pinned(self.old, OLD_KEY_ID)

    def test_a_ring_of_the_largest_size_is_read_and_one_byte_more_is_not(self) -> None:
        text = canonical_json({"format": KEYS_FORMAT, "keys": self.entries()})
        self.write_ring(text + " " * (uplink.KEYS_FILE_BYTES - len(text)))
        self.assert_pinned(self.new, KEY_ID)
        self.write_ring(text + " " * (uplink.KEYS_FILE_BYTES - len(text) + 1))
        self.assert_unpinned()


class ReuseTest(RingCase):
    def test_one_key_under_two_key_ids_pins_nothing(self) -> None:
        for name, signer in (("composite", self.new), ("ed25519", self.old)):
            with self.subTest(name):
                self.pin(signer.entry("first"), signer.entry("second"))
                self.assert_unpinned("first", "second")

    def test_a_component_key_shared_by_two_composite_keys_pins_nothing(self) -> None:
        other = Signer(b"another composite key")
        shared = {
            "ML-DSA-87": self.new.public[:MLDSA87_PUB_BYTES] + other.public[MLDSA87_PUB_BYTES:],
            "P-384": other.public[:MLDSA87_PUB_BYTES] + self.new.public[MLDSA87_PUB_BYTES:],
        }
        for name, public in shared.items():
            with self.subTest(name):
                self.assertTrue(command_verify.validate_public_key(ALG_COMPOSITE, public))
                reused = {"alg": ALG_COMPOSITE, "key_id": "second", "public_key": public.hex()}
                self.pin(self.new.entry(KEY_ID), reused, self.old.entry(OLD_KEY_ID))
                self.assert_unpinned(KEY_ID, "second", OLD_KEY_ID)
                self.assert_rejected(self.command(self.new, KEY_ID), "unpinned_key")
        self.pin(self.new.entry(KEY_ID), other.entry("second"), self.old.entry(OLD_KEY_ID))
        self.assert_pinned(self.new, KEY_ID)
        self.assert_pinned(other, "second")

    def test_a_single_file_that_reuses_a_ring_key_is_not_pinned(self) -> None:
        self.pin(self.new.entry(KEY_ID))
        self.new.pin(self.keys_dir, "second")
        self.assert_unpinned("second")
        self.assert_pinned(self.new, KEY_ID)
        (self.keys_dir / "second.pub").unlink()
        mixed = self.new.public[:MLDSA87_PUB_BYTES] + Signer(b"another").public[MLDSA87_PUB_BYTES:]
        entry = {"alg": ALG_COMPOSITE, "key_id": "third", "public_key": mixed.hex()}
        write_pin(self.keys_dir / "third.pub", {"format": KEY_FILE_FORMAT, **entry})
        self.assert_unpinned("third")
        self.assert_pinned(self.new, KEY_ID)


class RolloverTest(RingCase):
    def setUp(self) -> None:
        super().setUp()
        self.pin()

    def test_each_key_verifies_its_own_commands_while_both_are_pinned(self) -> None:
        for signer, key_id in ((self.old, OLD_KEY_ID), (self.new, KEY_ID)):
            with self.subTest(alg=signer.alg):
                command = verify_command(self.command(signer, key_id), self.keys, MACHINE)
                self.assertEqual((command.kind, command.request_key, command.payload), (FENCE, "rk-1", FENCE_PAYLOAD))

    def test_a_signature_is_checked_with_the_algorithm_pinned_for_its_key_id(self) -> None:
        self.assert_rejected(self.command(self.old, KEY_ID), "bad_signature")
        self.assert_rejected(self.command(self.new, OLD_KEY_ID), "bad_signature")
        self.assert_rejected(self.command(Signer(b"a stranger"), KEY_ID), "bad_signature")
        self.assert_rejected(self.command(Signer(b"a stranger", ALG_ED25519), OLD_KEY_ID), "bad_signature")
        self.assert_rejected(self.command(self.new, "qd-web-test-9"), "unpinned_key")

    def test_one_half_of_a_composite_signature_is_never_enough(self) -> None:
        command = self.command(self.new, KEY_ID)
        signature = bytes.fromhex(str(command["signature_hex"]))
        stranger = bytes.fromhex(str(self.command(Signer(b"a stranger"), KEY_ID)["signature_hex"]))
        halves = {
            "the ML-DSA-87 half alone": signature[: command_verify.MLDSA87_SIG_BYTES],
            "the ECDSA half alone": signature[command_verify.MLDSA87_SIG_BYTES :],
            "a stranger's ECDSA half": signature[: command_verify.MLDSA87_SIG_BYTES]
            + stranger[command_verify.MLDSA87_SIG_BYTES :],
            "a stranger's ML-DSA-87 half": stranger[: command_verify.MLDSA87_SIG_BYTES]
            + signature[command_verify.MLDSA87_SIG_BYTES :],
            "an ed25519 signature": self.old.sign(canonical_json(command["header"]).encode("utf-8")),
        }
        for name, forged in halves.items():
            with self.subTest(name):
                self.assert_rejected({**command, "signature_hex": forged.hex()}, "bad_signature")

    def test_dropping_the_old_key_from_the_ring_stops_it_at_once(self) -> None:
        command = self.command(self.old, OLD_KEY_ID)
        verify_command(command, self.keys, MACHINE)
        self.pin(self.new.entry(KEY_ID))
        self.assert_rejected(command, "unpinned_key")
        verify_command(self.command(self.new, KEY_ID), self.keys, MACHINE)


class OldOpenSSLTest(RingCase):
    def setUp(self) -> None:
        super().setUp()
        self.pin()
        self.composite = self.command(self.new, KEY_ID)
        self.ed25519 = self.command(self.old, OLD_KEY_ID)
        patched = mock.patch.object(command_verify, "load_libcrypto", side_effect=OLD_OPENSSL)
        patched.start()
        self.addCleanup(patched.stop)

    def test_a_composite_command_is_refused_by_name(self) -> None:
        self.assert_rejected(self.composite, "openssl_3_5_required")
        with self.assertRaisesRegex(OpenSSLRequiredError, "^openssl_3_5_required$"):
            self.keys.pinned_key(KEY_ID)

    def test_an_ed25519_command_still_verifies_beside_a_composite_key(self) -> None:
        command = verify_command(self.ed25519, self.keys, MACHINE)
        self.assertEqual((command.kind, command.request_key), (FENCE, "rk-1"))
        self.assert_pinned(self.old, OLD_KEY_ID)
        tampered = {**self.ed25519, "signature_hex": self.old.sign(b"another message").hex()}
        self.assert_rejected(tampered, "bad_signature")

    def test_a_malformed_or_unpinned_command_keeps_its_own_reason(self) -> None:
        self.assert_rejected({**self.composite, "signature_hex": "ab" * 64}, "openssl_3_5_required")
        self.assert_rejected(self.command(self.new, "qd-web-test-9"), "unpinned_key")
        self.assert_rejected({**self.composite, "header": []}, "malformed")
        self.pin(self.old.entry(OLD_KEY_ID), {**self.new.entry(KEY_ID), "public_key": self.new.public.hex()[:-2]})
        self.assert_rejected(self.ed25519, "unpinned_key")


if __name__ == "__main__":
    unittest.main()
