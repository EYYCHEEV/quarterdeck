import base64
import copy
import hashlib
import importlib
import json
import os
import pickle
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
signer: Any = support.signer
command_verify: Any = signer.command_verify

ALG_COMPOSITE = command_verify.ALG_COMPOSITE
ALG_ED25519 = command_verify.ALG_ED25519
VECTORS = json.loads((HERE / "signer_vectors.json").read_text(encoding="utf-8"))
RFC_PRIVATE = base64.b64decode(VECTORS["rfc10073_private"])
RFC_PUBLIC = base64.b64decode(command_verify.SELF_TEST_PUBLIC)
RFC_MESSAGE = command_verify.SELF_TEST_MESSAGE
RFC_CONTEXT = command_verify.SELF_TEST_CONTEXT
RFC_SIGNATURES = (
    (b"", base64.b64decode(command_verify.SELF_TEST_SIGNATURE)),
    (RFC_CONTEXT, base64.b64decode(command_verify.SELF_TEST_SIGNATURE_WITH_CONTEXT)),
)
MLDSA_BYTES = command_verify.MLDSA87_SIG_BYTES
PKCS8_P384_HEAD = bytes.fromhex("304e020100301006072a8648ce3d020106052b81040022043730350201010430")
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


def pair(kind: str, payload: dict[str, Any], request: str = "req-0001", command_signer: Any = None) -> Any:
    return (command_signer or support.command_signer()).sign_pair(
        kind,
        machine_uid="m-1",
        ledger_id=support.LEDGER,
        epoch=3,
        request_key=request,
        expires_at_unix=1_800_000_030,
        payload=payload,
    )


def flipped(data: bytes, index: int) -> bytes:
    return data[:index] + bytes([data[index] ^ 1]) + data[index + 1 :]


def p384_der(scalar: bytes) -> bytes:
    return support.P384_DER_HEAD + scalar.rjust(48, b"\x00") + support.P384_DER_TAIL


def uncompressed(qx: str, qy: str) -> bytes:
    return b"\x04" + bytes.fromhex(qx).rjust(48, b"\x00") + bytes.fromhex(qy).rjust(48, b"\x00")


def crypto() -> Any:
    return signer.libcrypto()


def generated_der(group: bytes) -> bytes:
    lib = crypto().lib
    with signer.generated_key(lib, b"EC", (command_verify.text(b"group", group),)) as key:
        return bytes(signer.ec_private_der(lib, key))


class CompositeTests(unittest.TestCase):
    def test_the_rfc_10073_private_key_derives_the_published_public_key(self) -> None:
        self.assertEqual(signer.public_key(RFC_PRIVATE), RFC_PUBLIC)
        self.assertEqual(len(RFC_PUBLIC), command_verify.COMPOSITE_PUB_BYTES)
        self.assertTrue(command_verify.validate_public_key(ALG_COMPOSITE, RFC_PUBLIC))

    def test_the_published_signatures_verify_with_and_without_a_context(self) -> None:
        for ctx, signature in RFC_SIGNATURES:
            with self.subTest(ctx=ctx):
                self.assertTrue(signer.verify(RFC_PUBLIC, RFC_MESSAGE, signature, ctx=ctx))

    def test_a_fresh_signature_is_hedged_and_random_and_still_verifies(self) -> None:
        for ctx in (b"", RFC_CONTEXT, command_verify.COMMAND_CONTEXT):
            with self.subTest(ctx=ctx):
                first = signer.sign(RFC_PRIVATE, RFC_MESSAGE, ctx=ctx)
                second = signer.sign(RFC_PRIVATE, RFC_MESSAGE, ctx=ctx)
                self.assertNotEqual(first[:MLDSA_BYTES], second[:MLDSA_BYTES])
                self.assertNotEqual(first[MLDSA_BYTES:], second[MLDSA_BYTES:])
                for signature in (first, second):
                    self.assertTrue(signer.verify(RFC_PUBLIC, RFC_MESSAGE, signature, ctx=ctx))
                    self.assertTrue(command_verify.signature_hex_valid(ALG_COMPOSITE, signature.hex()))

    def test_the_deterministic_switches_give_the_same_bytes_every_time(self) -> None:
        once = signer.sign(RFC_PRIVATE, RFC_MESSAGE, deterministic=True, deterministic_rfc6979=True)
        again = signer.sign(RFC_PRIVATE, RFC_MESSAGE, deterministic=True, deterministic_rfc6979=True)
        self.assertEqual(once, again)
        self.assertTrue(signer.verify(RFC_PUBLIC, RFC_MESSAGE, once))
        half = signer.sign(RFC_PRIVATE, RFC_MESSAGE, deterministic=True)
        self.assertEqual(half[:MLDSA_BYTES], once[:MLDSA_BYTES])
        self.assertNotEqual(half[MLDSA_BYTES:], once[MLDSA_BYTES:])

    def test_a_corrupted_signature_context_or_message_does_not_verify(self) -> None:
        ctx, signature = RFC_SIGNATURES[1]
        cases = {
            "ML-DSA half flipped": (RFC_MESSAGE, flipped(signature, 100), ctx),
            "ECDSA half flipped": (RFC_MESSAGE, flipped(signature, len(signature) - 3), ctx),
            "empty context": (RFC_MESSAGE, signature, b""),
            "command context": (RFC_MESSAGE, signature, command_verify.COMMAND_CONTEXT),
            "other message": (RFC_MESSAGE + b"!", signature, ctx),
            "truncated": (RFC_MESSAGE, signature[:-1], ctx),
            "trailing byte": (RFC_MESSAGE, signature + b"\x00", ctx),
            "ML-DSA half alone": (RFC_MESSAGE, signature[:MLDSA_BYTES], ctx),
            "halves swapped": (RFC_MESSAGE, signature[MLDSA_BYTES:] + signature[:MLDSA_BYTES], ctx),
        }
        for name, (message, candidate, context) in cases.items():
            with self.subTest(name):
                self.assertFalse(signer.verify(RFC_PUBLIC, message, candidate, ctx=context))
        self.assertFalse(signer.verify(RFC_PUBLIC, RFC_MESSAGE, RFC_SIGNATURES[0][1], ctx=ctx))
        self.assertFalse(signer.verify(signer.public_key(support.SIGNING_KEY), RFC_MESSAGE, signature, ctx=ctx))

    def test_a_context_longer_than_255_bytes_is_never_signed(self) -> None:
        with self.assertRaises(signer.SignerRefusedError):
            signer.sign(RFC_PRIVATE, RFC_MESSAGE, ctx=bytes(256))
        self.assertTrue(
            signer.verify(RFC_PUBLIC, RFC_MESSAGE, signer.sign(RFC_PRIVATE, RFC_MESSAGE, ctx=bytes(255)), ctx=bytes(255))
        )


class AcvpTests(unittest.TestCase):
    def test_deterministic_ecdsa_gives_the_published_r_and_s(self) -> None:
        lib = crypto().lib
        for group in VECTORS["acvp_det_ecdsa_p384_sha384"]:
            public = uncompressed(group["qx"], group["qy"])
            with signer.p384_der_key(lib, p384_der(bytes.fromhex(group["d"]))) as key:
                self.assertEqual(signer.octet_param(lib, key, b"pub"), public)
                for case in group["tests"]:
                    with self.subTest(tg=group["tg"], tc=case["tc"]):
                        message = base64.b64decode(case["message"])
                        signature = signer.p384_sign(lib, key, message, deterministic_rfc6979=True)
                        self.assertEqual(
                            command_verify.parse_strict_ecdsa_der_sig(signature),
                            (int(case["r"], 16), int(case["s"], 16)),
                        )
                        self.assertTrue(command_verify.p384_verify(crypto(), public, message, signature))
                        self.assertNotEqual(signer.p384_sign(lib, key, message), signature)

    def test_key_generation_from_a_seed_gives_the_published_keys(self) -> None:
        lib = crypto().lib
        for case in VECTORS["acvp_mldsa87_keygen"]:
            with self.subTest(tc=case["tc"]), signer.mldsa87_seed_key(lib, bytes.fromhex(case["seed"])) as key:
                public = signer.octet_param(lib, key, b"pub")
                private = signer.octet_param(lib, key, b"priv")
                self.assertEqual(hashlib.sha256(public).hexdigest(), case["public_sha256"])
                self.assertEqual(hashlib.sha256(private).hexdigest(), case["private_sha256"])

    def test_ml_dsa_signing_gives_the_published_bytes_deterministic_and_hedged(self) -> None:
        loaded = crypto()
        seen = set()
        for case in VECTORS["acvp_mldsa87_siggen"]:
            pushes = (command_verify.octets(b"priv", base64.b64decode(case["private"])),)
            entropy = bytes.fromhex(case["entropy"]) if "entropy" in case else None
            seen.add((case["deterministic"], entropy is None))
            with (
                self.subTest(tg=case["tg"], tc=case["tc"]),
                command_verify.key_from_data(loaded.lib, b"ML-DSA-87", signer.SELECT_KEYPAIR, pushes) as key,
            ):
                message, context = base64.b64decode(case["message"]), base64.b64decode(case["context"])
                signature = signer.mldsa87_sign(
                    loaded,
                    key,
                    message,
                    context=context,
                    deterministic=case["deterministic"],
                    test_entropy=entropy,
                )
                self.assertEqual(hashlib.sha256(signature).hexdigest(), case["signature_sha256"])
                public = signer.octet_param(loaded.lib, key, b"pub")
                self.assertTrue(command_verify.mldsa87_verify(loaded, public, message, signature, context))
        self.assertEqual(seen, {(True, True), (False, False)})


class Ed25519Tests(unittest.TestCase):
    def test_the_published_vectors_give_the_published_answers(self) -> None:
        for seed, public, message, signature in (RFC_ONE, RFC_TWO):
            with self.subTest(public=public[:8]):
                raw = bytes.fromhex(seed)
                text = bytes.fromhex(message)
                self.assertEqual(signer.public_key(raw, ALG_ED25519).hex(), public)
                self.assertEqual(signer.sign(raw, text, alg=ALG_ED25519).hex(), signature)
                self.assertTrue(signer.verify(bytes.fromhex(public), text, bytes.fromhex(signature), alg=ALG_ED25519))

    def test_a_changed_message_signature_or_public_value_does_not_verify(self) -> None:
        _, public, _, signature = RFC_ONE
        point = bytes.fromhex(public)
        mark = bytearray(bytes.fromhex(signature))
        self.assertFalse(signer.verify(point, b"x", bytes(mark), alg=ALG_ED25519))
        mark[0] ^= 1
        self.assertFalse(signer.verify(point, b"", bytes(mark), alg=ALG_ED25519))
        other = signer.public_key(support.SEED, ALG_ED25519)
        self.assertFalse(signer.verify(other, b"", bytes.fromhex(signature), alg=ALG_ED25519))
        self.assertFalse(signer.verify(point, b"", b"short", alg=ALG_ED25519))
        self.assertFalse(signer.verify(b"short", b"", bytes.fromhex(signature), alg=ALG_ED25519))
        self.assertFalse(signer.verify(point, b"", bytes.fromhex(signature)))

    def test_a_seed_of_the_wrong_length_and_an_unknown_algorithm_are_refused(self) -> None:
        for seed in (b"", bytes(31), bytes(33), RFC_PRIVATE):
            with self.subTest(length=len(seed)), self.assertRaises(signer.SignerRefusedError):
                signer.public_key(seed, ALG_ED25519)
        calls = (
            lambda: signer.public_key(support.SEED, "rsa"),
            lambda: signer.generate_keypair("rsa"),
            lambda: signer.sign(support.SEED, b"", alg="rsa"),
            lambda: signer.CommandSigner(support.SEED, "k", "rsa"),
        )
        for call in calls:
            with self.assertRaises(signer.SignerRefusedError):
                call()


class KeyTests(unittest.TestCase):
    def refused(self, private_key: bytes) -> None:
        for call in (signer.public_key, lambda key: signer.sign(key, b"x"), lambda key: signer.CommandSigner(key, "k")):
            with self.assertRaises(signer.SignerRefusedError):
                call(private_key)

    def test_a_private_key_on_another_curve_is_refused(self) -> None:
        seed = RFC_PRIVATE[:32]
        for group in (b"prime256v1", b"secp521r1", b"brainpoolP384r1", b"secp384r1"):
            with self.subTest(group=group):
                der = generated_der(group)
                if group == b"secp384r1":
                    self.assertEqual(len(signer.public_key(seed + der)), command_verify.COMPOSITE_PUB_BYTES)
                else:
                    self.refused(seed + der)

    def test_a_private_key_that_is_not_exactly_one_rfc_5915_structure_is_refused(self) -> None:
        seed, der = RFC_PRIVATE[:32], RFC_PRIVATE[32:]
        scalar = der[7:55]
        cases = {
            "no ECDSA half": seed,
            "trailing byte": seed + der + b"\x00",
            "truncated": seed + der[:-1],
            "short seed": seed[:31] + der,
            "PKCS#8 wrapping": seed + PKCS8_P384_HEAD + scalar,
            "no curve": seed + bytes.fromhex("30350201010430") + scalar,
            "zero scalar": seed + p384_der(bytes(48)),
            "scalar at the group order": seed + p384_der(command_verify.P384_ORDER.to_bytes(48, "big")),
            "empty": b"",
        }
        for name, private_key in cases.items():
            with self.subTest(name):
                self.refused(private_key)

    def test_a_private_key_that_carries_its_public_point_loads_to_the_same_key(self) -> None:
        seed, der = RFC_PRIVATE[:32], RFC_PRIVATE[32:]
        point = RFC_PUBLIC[command_verify.MLDSA87_PUB_BYTES :]
        body = der[2:] + bytes.fromhex("a164036200") + point
        carried = b"\x30\x81" + bytes([len(body)]) + body
        self.assertEqual(signer.public_key(seed + carried), RFC_PUBLIC)

    def test_a_generated_composite_pair_has_the_rfc_10073_shapes_and_signs(self) -> None:
        private_key, public = signer.generate_keypair()
        other_private, other_public = signer.generate_keypair()
        self.assertEqual((len(private_key), len(public)), (96, command_verify.COMPOSITE_PUB_BYTES))
        self.assertEqual(private_key[32:39], support.P384_DER_HEAD)
        self.assertEqual(private_key[-9:], support.P384_DER_TAIL)
        self.assertEqual(public[command_verify.MLDSA87_PUB_BYTES], 4)
        self.assertEqual(signer.public_key(private_key), public)
        self.assertTrue(command_verify.validate_public_key(ALG_COMPOSITE, public))
        self.assertTrue(signer.verify(public, b"fresh", signer.sign(private_key, b"fresh")))
        self.assertFalse(signer.verify(other_public, b"fresh", signer.sign(private_key, b"fresh")))
        self.assertNotEqual(private_key[:32], other_private[:32])
        self.assertNotEqual(private_key[32:], other_private[32:])
        command_verify.validate_key_ring(
            {
                "a": command_verify.PinnedKey("a", ALG_COMPOSITE, public),
                "b": command_verify.PinnedKey("b", ALG_COMPOSITE, other_public),
            }
        )

    def test_a_generated_ed25519_pair_signs(self) -> None:
        seed, public = signer.generate_keypair(ALG_ED25519)
        self.assertEqual((len(seed), len(public)), (32, 32))
        signature = signer.sign(seed, b"fresh", alg=ALG_ED25519)
        self.assertTrue(signer.verify(public, b"fresh", signature, alg=ALG_ED25519))
        self.assertTrue(command_verify.validate_public_key(ALG_ED25519, public))

    def test_without_openssl_3_5_nothing_is_signed(self) -> None:
        refusal = command_verify.OpenSSLRequiredError("openssl_3_5_required")
        with mock.patch.object(command_verify, "load_libcrypto", side_effect=refusal):
            calls = (
                lambda: signer.sign(RFC_PRIVATE, b"x"),
                lambda: signer.sign(support.SEED, b"x", alg=ALG_ED25519),
                lambda: signer.public_key(RFC_PRIVATE),
                lambda: signer.generate_keypair(),
                lambda: signer.CommandSigner(RFC_PRIVATE, "k"),
            )
            for call in calls:
                with self.assertRaisesRegex(signer.SignerRefusedError, "^openssl_3_5_required$"):
                    call()
            with self.assertRaisesRegex(command_verify.OpenSSLRequiredError, "^openssl_3_5_required$"):
                signer.verify(RFC_PUBLIC, RFC_MESSAGE, RFC_SIGNATURES[0][1], ctx=b"")
            _, public, _, signature = RFC_ONE
            self.assertTrue(signer.verify(bytes.fromhex(public), b"", bytes.fromhex(signature), alg=ALG_ED25519))
            self.assertFalse(signer.verify(bytes.fromhex(public), b"x", bytes.fromhex(signature), alg=ALG_ED25519))


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.public = support.public_key()

    def test_a_card_answer_is_signed_beside_its_void_only_fence(self) -> None:
        primary, fence = pair("card_resolve", support.resolve_payload())
        self.assertTrue(signer.verify_command(self.public, primary.envelope()))
        self.assertTrue(signer.verify_command(self.public, fence.envelope()))
        self.assertEqual(fence.header["command_kind"], "card_resolve_fence")
        self.assertEqual(fence.header["request_key"], "fence-req-0001")
        self.assertIsNone(fence.header["expires_at_unix"])
        self.assertEqual(fence.payload, {"target_request_key": "req-0001", "void_if_absent": True})
        self.assertEqual(primary.header["expires_at_unix"], 1_800_000_030)
        self.assertEqual(primary.header["key_id"], support.SIGNER_ID)

    def test_the_envelope_names_no_algorithm(self) -> None:
        primary, _ = pair("card_resolve", support.resolve_payload())
        envelope = primary.envelope()
        self.assertEqual(set(envelope), {"header", "payload", "signature_hex"})
        self.assertEqual(set(envelope["header"]), signer.HEADER_KEYS)
        self.assertNotIn("alg", envelope["header"])
        self.assertTrue(command_verify.signature_hex_valid(ALG_COMPOSITE, envelope["signature_hex"]))

    def test_the_signature_is_over_the_canonical_header_under_the_command_context(self) -> None:
        primary, _ = pair("card_resolve", support.resolve_payload())
        message = signer.canonical_json(primary.header).encode("utf-8")
        signature = bytes.fromhex(primary.signature_hex)
        self.assertTrue(signer.verify(self.public, message, signature, ctx=b"quarterdeck-command/2"))
        self.assertFalse(signer.verify(self.public, message, signature, ctx=b"quarterdeck-command/1"))
        self.assertFalse(signer.verify(self.public, message, signature, ctx=b""))

    def test_an_ed25519_signer_signs_commands_that_verify_only_as_ed25519(self) -> None:
        old = signer.CommandSigner(support.SEED, support.SIGNER_ID, ALG_ED25519)
        public = signer.public_key(support.SEED, ALG_ED25519)
        self.assertEqual((old.alg, old.public_key_hex), (ALG_ED25519, public.hex()))
        primary, fence = pair("card_resolve", support.resolve_payload(), command_signer=old)
        for envelope in (primary.envelope(), fence.envelope()):
            self.assertEqual(len(envelope["signature_hex"]), 128)
            self.assertTrue(signer.verify_command(public, envelope, alg=ALG_ED25519))
            self.assertFalse(signer.verify_command(public, envelope))
            self.assertFalse(signer.verify_command(self.public, envelope))
        composite, _ = pair("card_resolve", support.resolve_payload())
        self.assertFalse(signer.verify_command(self.public, composite.envelope(), alg=ALG_ED25519))
        self.assertFalse(signer.verify_command(self.public, composite.envelope(), alg="rsa"))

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

    def test_a_malformed_signature_field_never_verifies(self) -> None:
        primary, _ = pair("card_resolve", support.resolve_payload())
        good = primary.signature_hex
        for bad in ("", "00", good[:-2], good + "00", good.upper(), good[:-1] + "g", good[:-1], None, 7):
            with self.subTest(bad=str(bad)[:12]):
                self.assertFalse(signer.verify_command(self.public, {**primary.envelope(), "signature_hex": bad}))

    def test_a_payload_swapped_under_a_matching_digest_still_fails(self) -> None:
        primary, _ = pair("card_resolve", support.resolve_payload())
        envelope = copy.deepcopy(primary.envelope())
        envelope["payload"] = support.resolve_payload("B")
        envelope["header"]["payload_sha256"] = signer.payload_digest(envelope["payload"])
        self.assertFalse(signer.verify_command(self.public, envelope))

    def test_another_signer_does_not_verify(self) -> None:
        primary, _ = pair("card_resolve", support.resolve_payload())
        other = signer.public_key(support.signing_key(2))
        self.assertNotEqual(other, self.public)
        self.assertFalse(signer.verify_command(other, primary.envelope()))

    def test_a_bad_payload_or_a_lone_fence_is_never_signed(self) -> None:
        bad = dict(support.resolve_payload(), extra=1)
        with self.assertRaises(signer.SignerRefusedError):
            pair("card_resolve", bad)
        with self.assertRaises(signer.SignerRefusedError):
            pair("unknown_kind", {"ask_id": "a42"})
        with self.assertRaises(signer.SignerRefusedError):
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
            with self.subTest(length=len(bad)), self.assertRaises(signer.SignerRefusedError):
                pair("card_resolve", support.resolve_payload(), bad)


class LoadTests(unittest.TestCase):
    def document(self, **changes: Any) -> bytes:
        fields = {
            "format": signer.SIGNING_KEY_FORMAT,
            "alg": ALG_COMPOSITE,
            "private_key_hex": support.SIGNING_KEY.hex(),
            **changes,
        }
        return json.dumps(fields).encode("ascii")

    def write(self, mode: int = 0o400, text: bytes | None = None) -> Path:
        path = Path(support.folder(self)) / "signing"
        path.write_bytes(self.document() if text is None else text)
        os.chmod(path, mode)
        return path

    def test_an_owner_read_only_file_loads_and_signs_like_the_key(self) -> None:
        loaded = signer.CommandSigner.load(self.write(), support.SIGNER_ID)
        self.assertEqual((loaded.key_id, loaded.alg), (support.SIGNER_ID, ALG_COMPOSITE))
        self.assertEqual(loaded.public_key_hex, support.public_key().hex())
        primary, _ = pair("fetch_proof", {"ask_id": "a42", "proof_sha256": support.PROOF}, command_signer=loaded)
        self.assertTrue(signer.verify_command(support.public_key(), primary.envelope()))

    def test_an_ed25519_file_loads_as_an_ed25519_signer(self) -> None:
        text = self.document(alg=ALG_ED25519, private_key_hex=support.SEED.hex())
        loaded = signer.CommandSigner.load(self.write(text=text), support.SIGNER_ID)
        self.assertEqual(loaded.alg, ALG_ED25519)
        self.assertEqual(loaded.public_key_hex, signer.public_key(support.SEED, ALG_ED25519).hex())

    def test_any_wider_mode_is_refused(self) -> None:
        for mode in (0o600, 0o440, 0o444, 0o644):
            with self.subTest(mode=oct(mode)), self.assertRaises(signer.SignerRefusedError):
                signer.CommandSigner.load(self.write(mode), support.SIGNER_ID)

    def test_a_link_a_missing_file_and_a_malformed_file_are_refused(self) -> None:
        real = self.write()
        link = real.with_name("link")
        link.symlink_to(real)
        hard = real.with_name("hard")
        os.link(real, hard)
        good = support.SIGNING_KEY.hex()
        texts = {
            "old seed line": support.SEED.hex().encode() + b"\n",
            "not JSON": b"abcd\n",
            "a list": b"[" + self.document() + b"]",
            "old format": self.document(format="command-signing-key/1"),
            "extra field": self.document(note="x"),
            "upper case": self.document(private_key_hex=good.upper()),
            "odd hex": self.document(private_key_hex=good[:-1]),
            "empty key": self.document(private_key_hex=""),
            "key is not text": self.document(private_key_hex=[good]),
            "unknown algorithm": self.document(alg="rsa"),
            "algorithm is not text": self.document(alg=None),
            "ed25519 seed as composite": self.document(private_key_hex=support.SEED.hex()),
            "composite key as ed25519": self.document(alg=ALG_ED25519),
            "short ed25519 seed": self.document(alg=ALG_ED25519, private_key_hex=support.SEED.hex()[:-2]),
            "other curve": self.document(private_key_hex=(support.SEED + generated_der(b"prime256v1")).hex()),
            "too large": self.document() + b" " * signer.KEY_FILE_BYTES,
        }
        cases = {"symbolic link": link, "second hard link": hard, "missing": real.with_name("absent")}
        for name, path in cases.items():
            with self.subTest(name), self.assertRaises(signer.SignerRefusedError):
                signer.CommandSigner.load(path, support.SIGNER_ID)
        for name, text in texts.items():
            with self.subTest(name), self.assertRaises(signer.SignerRefusedError):
                signer.CommandSigner.load(self.write(text=text), support.SIGNER_ID)
        padded = self.document().ljust(signer.KEY_FILE_BYTES)
        self.assertEqual(signer.CommandSigner.load(self.write(text=padded), "k").alg, ALG_COMPOSITE)
        with self.assertRaises(signer.SignerRefusedError):
            signer.CommandSigner.load(self.write(text=padded + b" "), "k")

    def test_the_key_never_shows_in_text_and_cannot_be_copied_out(self) -> None:
        loaded = support.command_signer()
        for text in (repr(loaded), str(loaded)):
            self.assertNotIn(support.SIGNING_KEY.hex(), text)
            self.assertNotIn(support.SEED.hex(), text)
            self.assertIn(ALG_COMPOSITE, text)
        with self.assertRaises(TypeError):
            pickle.dumps(loaded)


if __name__ == "__main__":
    unittest.main()
