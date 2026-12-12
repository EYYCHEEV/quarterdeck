import ast
import base64
import contextlib
import hashlib
import json
import pathlib
import ssl
import sys
import unittest
from collections.abc import Iterator
from typing import Any
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

from comp2_uplink_support import QD_WEB, Signer, hosted_signer

from qd_cli import command_verify
from qd_cli.command_verify import (
    ALG_COMPOSITE,
    ALG_ED25519,
    COMMAND_CONTEXT,
    MLDSA87_PUB_BYTES,
    MLDSA87_SIG_BYTES,
    P384_ORDER,
    KeyReuseError,
    OpenSSLRequiredError,
    PinnedKey,
)
from qd_cli.contracts import canonical_json, default_contracts_dir

SHARED = pathlib.Path(command_verify.__file__)
VECTORS = json.loads((HERE / "command_verify_vectors.json").read_text(encoding="utf-8"))
SIGNER_VECTORS = json.loads((QD_WEB / "tests" / "signer_vectors.json").read_text(encoding="utf-8"))
RFC_PUBLIC = base64.b64decode(command_verify.SELF_TEST_PUBLIC)
RFC_MESSAGE = command_verify.SELF_TEST_MESSAGE
RFC_CONTEXT = command_verify.SELF_TEST_CONTEXT
RFC_SIGNATURES = (
    (b"", base64.b64decode(command_verify.SELF_TEST_SIGNATURE)),
    (RFC_CONTEXT, base64.b64decode(command_verify.SELF_TEST_SIGNATURE_WITH_CONTEXT)),
)
OLD_OPENSSL = OpenSSLRequiredError("openssl_3_5_required")
FAKE_LIBCRYPTO = "/fake/libcrypto"
RFC_8032_PUBLIC = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
RFC_8032_SIGNATURE = bytes.fromhex(
    "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46b"
    "d25bf5f0595bbe24655141438e7a100b"
)


def decoded(text: str) -> bytes:
    return base64.b64decode(text)


def flipped(data: bytes, index: int) -> bytes:
    return data[:index] + bytes([data[index] ^ 1]) + data[index + 1 :]


def der_integer(value: int) -> bytes:
    body = value.to_bytes(value.bit_length() // 8 + 1, "big")
    return bytes([0x02, len(body)]) + body


def der_signature(r: int, s: int) -> bytes:
    body = der_integer(r) + der_integer(s)
    return bytes([0x30, len(body)]) + body


def uncompressed(qx: str, qy: str) -> bytes:
    return b"\x04" + bytes.fromhex(qx).rjust(48, b"\x00") + bytes.fromhex(qy).rjust(48, b"\x00")


def wycheproof(name: str) -> Iterator[tuple[bytes, dict[str, Any]]]:
    for group in VECTORS[name]:
        for case in group["tests"]:
            yield decoded(group["public"]), case


def composite_verify(message: bytes, signature: bytes, ctx: bytes, public: bytes = RFC_PUBLIC) -> bool:
    return command_verify.verify_signature(ALG_COMPOSITE, public, message, signature, ctx=ctx)


class SharedFileTest(unittest.TestCase):
    def test_the_server_copy_is_the_same_bytes(self) -> None:
        ours, theirs = SHARED.read_bytes(), (QD_WEB / "command_verify.py").read_bytes()
        self.assertEqual(hashlib.sha256(ours).hexdigest(), hashlib.sha256(theirs).hexdigest())
        self.assertEqual(ours, theirs)

    def test_the_file_keeps_to_python_3_9_and_the_standard_library(self) -> None:
        source = SHARED.read_text(encoding="utf-8")
        tree = ast.parse(source, feature_version=(3, 9))
        self.assertTrue(source.startswith("from __future__ import annotations\n"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        self.assertLessEqual(imported, sys.stdlib_module_names)
        called = {
            node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertNotIn("zip", called)
        self.assertNotIn("find_library", source)

    def test_the_constants_are_the_rfc_10073_sizes(self) -> None:
        self.assertEqual(command_verify.COMPOSITE_PUB_BYTES, MLDSA87_PUB_BYTES + command_verify.P384_PUB_BYTES)
        self.assertEqual((MLDSA87_PUB_BYTES, MLDSA87_SIG_BYTES, command_verify.P384_PUB_BYTES), (2592, 4627, 97))
        self.assertEqual(command_verify.COMPOSITE_SIG_MIN_BYTES, MLDSA87_SIG_BYTES + len(der_signature(1, 1)))
        largest = der_signature(P384_ORDER - 1, P384_ORDER - 1)
        self.assertEqual(command_verify.COMPOSITE_SIG_MAX_BYTES, MLDSA87_SIG_BYTES + len(largest))
        self.assertEqual(
            (command_verify.KEYS_FORMAT, command_verify.KEY_FILE_FORMAT, COMMAND_CONTEXT),
            ("command-keys/2", "command-key/2", b"quarterdeck-command/2"),
        )


class MessageTest(unittest.TestCase):
    def test_m_prime_is_prefix_label_context_length_context_and_sha512(self) -> None:
        digest = hashlib.sha512(b"header").digest()
        head = b"CompositeAlgorithmSignatures2025" + b"COMPSIG-MLDSA87-ECDSA-P384-SHA512"
        self.assertEqual(command_verify.rfc10073_m_prime(b"header"), head + b"\x15quarterdeck-command/2" + digest)
        self.assertEqual(command_verify.rfc10073_m_prime(b"header", b""), head + b"\x00" + digest)
        self.assertEqual(command_verify.rfc10073_m_prime(b"header", bytes(255))[65:321], b"\xff" + bytes(255))
        with self.assertRaises(ValueError):
            command_verify.rfc10073_m_prime(b"header", bytes(256))


class StrictDerTest(unittest.TestCase):
    def test_a_minimal_signature_gives_its_two_integers(self) -> None:
        for r, s in ((1, 1), (127, 128), (255, 256), (P384_ORDER - 1, 1), (1, P384_ORDER - 1), (2**383, 2**375)):
            with self.subTest(r=r, s=s):
                self.assertEqual(command_verify.parse_strict_ecdsa_der_sig(der_signature(r, s)), (r, s))

    def test_anything_but_one_minimal_sequence_of_two_integers_in_range_is_refused(self) -> None:
        good = der_signature(2**383, 2**375)
        one = der_integer(1)
        cases = {
            "empty": b"",
            "sequence alone": b"\x30\x00",
            "zero r": der_signature(0, 1),
            "zero s": der_signature(1, 0),
            "r at the order": der_signature(P384_ORDER, 1),
            "s at the order": der_signature(1, P384_ORDER),
            "s above the order": der_signature(1, P384_ORDER + 1),
            "trailing byte": good + b"\x00",
            "trailing byte inside": bytes([0x30, good[1] + 1]) + good[2:] + b"\x00",
            "truncated": good[:-1],
            "length too short": bytes([0x30, good[1] - 1]) + good[2:],
            "long form length": b"\x30\x81" + good[1:],
            "indefinite length": b"\x30\x80" + good[2:] + b"\x00\x00",
            "wrong outer tag": b"\x31" + good[1:],
            "first is not an integer": b"\x30\x06\x04\x01\x01" + one,
            "second is not an integer": b"\x30\x06" + one + b"\x04\x01\x01",
            "negative r": b"\x30\x06\x02\x01\x81" + one,
            "padded r": b"\x30\x07\x02\x02\x00\x01" + one,
            "empty r": b"\x30\x05\x02\x00" + one,
            "one integer": b"\x30\x03" + one,
            "three integers": b"\x30\x09" + one * 3,
            "integer length past the end": b"\x30\x06\x02\x05\x01" + one,
            "long form integer length": b"\x30\x07\x02\x81\x01\x01" + one,
        }
        for name, der in cases.items():
            with self.subTest(name):
                self.assertIsNone(command_verify.parse_strict_ecdsa_der_sig(der))


class CompositeTest(unittest.TestCase):
    def test_the_rfc_10073_signatures_verify_with_and_without_a_context(self) -> None:
        for ctx, signature in RFC_SIGNATURES:
            with self.subTest(ctx=ctx):
                self.assertTrue(composite_verify(RFC_MESSAGE, signature, ctx))
                self.assertTrue(command_verify.signature_hex_valid(ALG_COMPOSITE, signature.hex()))

    def test_a_corrupted_half_context_message_or_length_does_not_verify(self) -> None:
        for ctx, signature in RFC_SIGNATURES:
            other = RFC_CONTEXT if not ctx else b""
            cases = {
                "ML-DSA half flipped": (RFC_MESSAGE, flipped(signature, 100), ctx),
                "ECDSA half flipped": (RFC_MESSAGE, flipped(signature, len(signature) - 3), ctx),
                "wrong context": (RFC_MESSAGE, signature, other),
                "command context": (RFC_MESSAGE, signature, COMMAND_CONTEXT),
                "context too long": (RFC_MESSAGE, signature, bytes(256)),
                "wrong message": (RFC_MESSAGE + b"!", signature, ctx),
                "truncated": (RFC_MESSAGE, signature[:-1], ctx),
                "trailing byte": (RFC_MESSAGE, signature + b"\x00", ctx),
                "ML-DSA half alone": (RFC_MESSAGE, signature[:MLDSA87_SIG_BYTES], ctx),
                "ECDSA half alone": (RFC_MESSAGE, signature[MLDSA87_SIG_BYTES:], ctx),
                "empty": (RFC_MESSAGE, b"", ctx),
            }
            for name, (message, candidate, context) in cases.items():
                with self.subTest(name, ctx=ctx):
                    self.assertFalse(composite_verify(message, candidate, context))

    def test_both_halves_must_verify(self) -> None:
        ctx, signature = RFC_SIGNATURES[1]
        stranger = Signer(b"a stranger")
        forged = stranger.sign(RFC_MESSAGE)
        mixed_keys = (
            RFC_PUBLIC[:MLDSA87_PUB_BYTES] + stranger.public[MLDSA87_PUB_BYTES:],
            stranger.public[:MLDSA87_PUB_BYTES] + RFC_PUBLIC[MLDSA87_PUB_BYTES:],
        )
        for public in mixed_keys:
            with self.subTest(public=public[:4].hex()):
                self.assertTrue(command_verify.validate_public_key(ALG_COMPOSITE, public))
                self.assertFalse(composite_verify(RFC_MESSAGE, signature, ctx, public))
                self.assertFalse(composite_verify(RFC_MESSAGE, forged, COMMAND_CONTEXT, public))
        self.assertTrue(composite_verify(RFC_MESSAGE, forged, COMMAND_CONTEXT, stranger.public))
        self.assertFalse(composite_verify(RFC_MESSAGE, forged, COMMAND_CONTEXT))

    def test_a_public_key_must_be_an_ml_dsa_87_key_beside_an_uncompressed_p384_point(self) -> None:
        mldsa, point = RFC_PUBLIC[:MLDSA87_PUB_BYTES], RFC_PUBLIC[MLDSA87_PUB_BYTES:]
        compressed = bytes([2 + (point[-1] & 1)]) + point[1:49]
        cases = {
            "truncated": RFC_PUBLIC[:-1],
            "trailing byte": RFC_PUBLIC + b"\x00",
            "empty": b"",
            "off the curve": flipped(RFC_PUBLIC, len(RFC_PUBLIC) - 1),
            "hybrid point": mldsa + bytes([6 + (point[-1] & 1)]) + point[1:],
            "compressed point": mldsa + compressed,
            "padded compressed point": mldsa + compressed + bytes(48),
            "point at infinity": mldsa + bytes(97),
            "zero coordinates": mldsa + b"\x04" + bytes(96),
            "ed25519 key": RFC_8032_PUBLIC,
        }
        self.assertTrue(command_verify.validate_public_key(ALG_COMPOSITE, RFC_PUBLIC))
        for name, public in cases.items():
            with self.subTest(name):
                self.assertFalse(command_verify.validate_public_key(ALG_COMPOSITE, public))
                self.assertFalse(composite_verify(RFC_MESSAGE, RFC_SIGNATURES[0][1], b"", public))
        self.assertFalse(command_verify.validate_public_key("rsa", RFC_PUBLIC))
        self.assertFalse(command_verify.validate_public_key(ALG_ED25519, RFC_PUBLIC))

    def test_signature_hex_is_lowercase_and_inside_the_bounds_of_its_algorithm(self) -> None:
        shortest, longest = "00" * 4635, "00" * 4731
        accepted = ((ALG_COMPOSITE, shortest), (ALG_COMPOSITE, longest), (ALG_ED25519, "ab" * 64))
        refused = (
            (ALG_COMPOSITE, "00" * 4634),
            (ALG_COMPOSITE, "00" * 4732),
            (ALG_COMPOSITE, shortest[:-1]),
            (ALG_COMPOSITE, shortest[:-2] + "AB"),
            (ALG_COMPOSITE, shortest[:-2] + "0g"),
            (ALG_COMPOSITE, shortest + "\n"),
            (ALG_COMPOSITE, "ab" * 64),
            (ALG_ED25519, "ab" * 63),
            (ALG_ED25519, "ab" * 65),
            (ALG_ED25519, "AB" * 64),
            (ALG_ED25519, shortest),
            (ALG_ED25519, ""),
            ("rsa", "ab" * 64),
        )
        for alg, text in accepted:
            self.assertTrue(command_verify.signature_hex_valid(alg, text))
        for alg, text in refused:
            with self.subTest(alg=alg, length=len(text)):
                self.assertFalse(command_verify.signature_hex_valid(alg, text))

    def test_the_contract_signature_is_the_deterministic_signature_of_the_rfc_test_key(self) -> None:
        document = json.loads((default_contracts_dir() / "card-resolve-1.json").read_text(encoding="utf-8"))
        signed = document["signed"]
        message = canonical_json(signed["header"]).encode("utf-8")
        private_key = decoded(SIGNER_VECTORS["rfc10073_private"])
        signature = hosted_signer.sign(private_key, message, deterministic=True, deterministic_rfc6979=True)
        self.assertEqual(signed["signature_hex"], signature.hex())
        self.assertEqual(signed["public_key_hex"], hosted_signer.public_key(private_key).hex())
        self.assertEqual(signed["context"].encode("ascii"), COMMAND_CONTEXT)


class AcvpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.crypto = command_verify.load_libcrypto()

    def test_ecdsa_key_verification_accepts_only_points_on_p384(self) -> None:
        for case in VECTORS["acvp_ecdsa_keyver_p384"]:
            with self.subTest(tc=case["tc"]):
                public = uncompressed(case["qx"], case["qy"])
                self.assertEqual(
                    command_verify.key_loads(command_verify.p384_public(self.crypto.lib, public)), case["passed"]
                )
        self.assertEqual({case["passed"] for case in VECTORS["acvp_ecdsa_keyver_p384"]}, {True, False})

    def test_ecdsa_signature_verification_matches_the_published_answers(self) -> None:
        answers = set()
        for case in VECTORS["acvp_ecdsa_sigver_p384"]:
            with self.subTest(tc=case["tc"]):
                r, s = int(case["r"], 16), int(case["s"], 16)
                public = uncompressed(case["qx"], case["qy"])
                digest = case["digest"].encode("ascii")
                answers.add((case["digest"], case["passed"]))
                self.assertEqual(
                    command_verify.p384_verify(
                        self.crypto, public, decoded(case["message"]), der_signature(r, s), digest
                    ),
                    case["passed"],
                )
        self.assertEqual(answers, {("SHA256", True), ("SHA256", False), ("SHA512", True), ("SHA512", False)})

    def test_ml_dsa_signature_verification_matches_the_published_answers(self) -> None:
        for case in VECTORS["acvp_mldsa87_sigver"]:
            with self.subTest(tc=case["tc"]):
                verified = command_verify.mldsa87_verify(
                    self.crypto,
                    decoded(case["public"]),
                    decoded(case["message"]),
                    decoded(case["signature"]),
                    decoded(case["context"]),
                )
                self.assertEqual(verified, case["passed"])
        self.assertEqual({case["passed"] for case in VECTORS["acvp_mldsa87_sigver"]}, {True, False})


class WycheproofTest(unittest.TestCase):
    def setUp(self) -> None:
        self.crypto = command_verify.load_libcrypto()

    def test_ecdsa_p384_accepts_the_valid_and_refuses_every_invalid_encoding_and_range(self) -> None:
        seen = set()
        for public, case in wycheproof("wycheproof_ecdsa_p384_sha384"):
            with self.subTest(tc=case["tc"], flags=case["flags"]):
                seen |= {(case["result"], flag) for flag in case["flags"]}
                verified = command_verify.p384_verify(
                    self.crypto, public, decoded(case["message"]), decoded(case["signature"])
                )
                self.assertEqual(verified, case["result"] == "valid")
        wanted = {"BerEncodedSignature", "InvalidEncoding", "RangeCheck", "IntegerOverflow", "ModifiedInteger"}
        self.assertLessEqual({("invalid", flag) for flag in wanted}, seen)
        self.assertIn(("valid", "ValidSignature"), seen)

    def test_ml_dsa_87_refuses_bad_hints_norms_lengths_contexts_and_a_zero_key(self) -> None:
        seen = set()
        for public, case in wycheproof("wycheproof_mldsa87_verify"):
            with self.subTest(tc=case["tc"], note=case["note"]):
                seen |= {(case["result"], flag) for flag in case["flags"]}
                verified = command_verify.mldsa87_verify(
                    self.crypto, public, decoded(case["message"]), decoded(case["signature"]), decoded(case["context"])
                )
                self.assertEqual(verified, case["result"] == "valid")
        wanted = {
            ("invalid", "InvalidHintsEncoding"),
            ("invalid", "InfinityNormViolation"),
            ("invalid", "IncorrectSignatureLength"),
            ("invalid", "IncorrectPublicKeyLength"),
            ("invalid", "InvalidContext"),
            ("invalid", "ZeroPublicKey"),
            ("valid", "ZeroPublicKey"),
            ("valid", "ValidSignature"),
        }
        self.assertLessEqual(wanted, seen)

    def test_ed25519_refuses_small_order_keys_and_agrees_with_its_fallback(self) -> None:
        seen = set()
        for public, case in wycheproof("wycheproof_ed25519"):
            message, signature = decoded(case["message"]), decoded(case["signature"])
            with self.subTest(tc=case["tc"], flags=case["flags"]):
                seen |= set(case["flags"])
                verified = command_verify.verify_signature(ALG_ED25519, public, message, signature)
                with mock.patch.object(command_verify, "load_libcrypto", side_effect=OLD_OPENSSL):
                    fallback = command_verify.verify_signature(ALG_ED25519, public, message, signature)
                self.assertEqual(verified, fallback)
                if case["result"] != "acceptable":
                    self.assertEqual(verified, case["result"] == "valid")
                if "SmallOrderPublicKey" in case["flags"]:
                    self.assertFalse(verified)
                    self.assertFalse(command_verify.validate_public_key(ALG_ED25519, public))
        self.assertLessEqual({"SmallOrderPublicKey", "SignatureMalleability", "InvalidEncoding", "Valid"}, seen)

    def test_ed25519_refuses_a_small_order_commitment(self) -> None:
        small = bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a")
        for response in (0, 1, 8):
            signature = small + response.to_bytes(32, "little")
            with self.subTest(response=response):
                self.assertFalse(command_verify.verify_signature(ALG_ED25519, RFC_8032_PUBLIC, b"", signature))
                with mock.patch.object(command_verify, "load_libcrypto", side_effect=OLD_OPENSSL):
                    self.assertFalse(command_verify.verify_signature(ALG_ED25519, RFC_8032_PUBLIC, b"", signature))


class KeyRingRuleTest(unittest.TestCase):
    def ring(self, *publics: bytes, alg: str = ALG_COMPOSITE) -> dict[str, PinnedKey]:
        return {f"k{number}": PinnedKey(f"k{number}", alg, public) for number, public in enumerate(publics)}

    def test_distinct_keys_of_both_algorithms_may_share_a_ring(self) -> None:
        first, second = Signer(b"first").public, Signer(b"second").public
        old = Signer(b"old", ALG_ED25519).public
        ring = {**self.ring(first, second), "old": PinnedKey("old", ALG_ED25519, old)}
        command_verify.validate_key_ring(ring)
        command_verify.validate_key_ring({})

    def test_a_reused_key_or_component_key_is_refused(self) -> None:
        first, second = Signer(b"first").public, Signer(b"second").public
        old = Signer(b"old", ALG_ED25519).public
        shared_mldsa = first[:MLDSA87_PUB_BYTES] + second[MLDSA87_PUB_BYTES:]
        shared_ecdsa = second[:MLDSA87_PUB_BYTES] + first[MLDSA87_PUB_BYTES:]
        cases = {
            "same composite key": self.ring(first, first),
            "same ML-DSA-87 component": self.ring(first, shared_mldsa),
            "same P-384 component": self.ring(first, shared_ecdsa),
            "same component among three": self.ring(second, first, shared_ecdsa),
            "same ed25519 key": self.ring(old, old, alg=ALG_ED25519),
        }
        for name, ring in cases.items():
            with self.subTest(name), self.assertRaisesRegex(KeyReuseError, "^key_reuse$"):
                command_verify.validate_key_ring(ring)


class OldOpenSSLTest(unittest.TestCase):
    def fake_library(self, version: int) -> mock.MagicMock:
        library = mock.MagicMock()
        library.OpenSSL_version_num.return_value = version
        return library

    @contextlib.contextmanager
    def located_library(self, **opened: Any) -> Iterator[mock.MagicMock]:
        with (
            mock.patch.object(command_verify, "dyld_libcrypto", return_value=FAKE_LIBCRYPTO),
            mock.patch.object(command_verify, "mapped_libcrypto", return_value=FAKE_LIBCRYPTO),
            mock.patch.object(command_verify.ctypes, "CDLL", **opened) as cdll,
        ):
            yield cdll

    def test_without_openssl_3_5_the_composite_fails_closed_and_ed25519_falls_back(self) -> None:
        with mock.patch.object(command_verify, "load_libcrypto", side_effect=OLD_OPENSSL) as load:
            for call in (
                lambda: composite_verify(RFC_MESSAGE, RFC_SIGNATURES[0][1], b""),
                lambda: command_verify.validate_public_key(ALG_COMPOSITE, RFC_PUBLIC),
            ):
                with self.assertRaisesRegex(OpenSSLRequiredError, "^openssl_3_5_required$"):
                    call()
            self.assertFalse(command_verify.validate_public_key(ALG_COMPOSITE, RFC_PUBLIC[:-1]))
            self.assertTrue(command_verify.verify_signature(ALG_ED25519, RFC_8032_PUBLIC, b"", RFC_8032_SIGNATURE))
            self.assertFalse(command_verify.verify_signature(ALG_ED25519, RFC_8032_PUBLIC, b"x", RFC_8032_SIGNATURE))
            self.assertFalse(
                command_verify.verify_signature(ALG_ED25519, RFC_8032_PUBLIC, b"", flipped(RFC_8032_SIGNATURE, 40))
            )
            self.assertTrue(command_verify.validate_public_key(ALG_ED25519, RFC_8032_PUBLIC))
            self.assertTrue(load.called)

    def test_a_library_older_than_3_5_or_not_openssl_is_never_used(self) -> None:
        for version in (0x30000000, 0x300000D0, 0x30400020, 0x1010117F):
            with (
                self.subTest(version=hex(version)),
                self.located_library(return_value=self.fake_library(version)) as opened,
                self.assertRaisesRegex(OpenSSLRequiredError, "^openssl_3_5_required$"),
            ):
                command_verify.open_libcrypto()
            opened.assert_called_once_with(FAKE_LIBCRYPTO)
        for linked in ("LibreSSL 2.8.3", "OpenSSL 1.1.1w  11 Sep 2023", "BoringSSL"):
            with (
                self.subTest(linked=linked),
                mock.patch.object(ssl, "OPENSSL_VERSION", linked),
                self.located_library() as opened,
                self.assertRaisesRegex(OpenSSLRequiredError, "^openssl_3_5_required$"),
            ):
                command_verify.open_libcrypto()
            self.assertFalse(opened.called)

    def test_a_library_that_is_missing_or_lacks_ml_dsa_87_is_never_used(self) -> None:
        lacking = self.fake_library(0x30500000)
        lacking.EVP_SIGNATURE_fetch.return_value = None
        partial = mock.MagicMock(spec=["OpenSSL_version_num", "ERR_clear_error"])
        partial.OpenSSL_version_num.return_value = 0x30500000
        for name, opened in (("no ML-DSA-87", {"return_value": lacking}), ("no symbol", {"return_value": partial})):
            with (
                self.subTest(name),
                self.located_library(**opened),
                self.assertRaisesRegex(OpenSSLRequiredError, "^openssl_3_5_required$"),
            ):
                command_verify.open_libcrypto()
        with (
            self.located_library(side_effect=OSError("not found")),
            self.assertRaisesRegex(OpenSSLRequiredError, "^openssl_3_5_required$"),
        ):
            command_verify.open_libcrypto()

    def test_the_mac_loader_reads_the_loaded_images_and_never_guesses(self) -> None:
        def images(*paths: bytes | None) -> mock.MagicMock:
            loaded = mock.MagicMock()
            loaded._dyld_image_count.return_value = len(paths)
            loaded._dyld_get_image_name.side_effect = lambda index: paths[index]
            return loaded

        found = (
            (
                (b"/usr/lib/libSystem.B.dylib", None, b"/opt/open ssl/lib/libcrypto.3.dylib"),
                "/opt/open ssl/lib/libcrypto.3.dylib",
            ),
            ((b"/usr/lib/libssl.3.dylib", b"/opt/lib/libcrypto.3.6.3.dylib"), "/opt/lib/libcrypto.3.6.3.dylib"),
            ((b"/opt/lib/libcrypto.3.6.3.dylib", b"/usr/lib/libcrypto.3.dylib"), "/opt/lib/libcrypto.3.6.3.dylib"),
        )
        for paths, path in found:
            with (
                self.subTest(path=path),
                mock.patch.object(command_verify.ctypes, "CDLL", return_value=images(*paths)) as opened,
            ):
                self.assertEqual(command_verify.dyld_libcrypto(), path)
            opened.assert_called_once_with(None)
        absent = (
            (),
            (None, b""),
            (b"/usr/lib/libcrypto.44.dylib", b"/usr/lib/libcrypto.1.1.dylib", b"/usr/lib/libcrypto.35.dylib"),
            (
                b"/usr/lib/libcrypto.dylib",
                b"/usr/lib/xlibcrypto.3.dylib",
                b"/usr/lib/libcrypto.3.dylib.old",
                b"/usr/lib/libssl.3.dylib",
            ),
        )
        for paths in absent:
            with (
                self.subTest(paths=paths),
                mock.patch.object(command_verify.ctypes, "CDLL", return_value=images(*paths)),
                self.assertRaisesRegex(OpenSSLRequiredError, "^openssl_3_5_required$"),
            ):
                command_verify.dyld_libcrypto()

    def test_a_failed_self_test_fails_closed_and_the_answer_is_kept(self) -> None:
        with (
            mock.patch.object(command_verify, "LOADED", []),
            mock.patch.object(command_verify, "self_test", return_value=False) as tested,
        ):
            for _ in range(3):
                with self.assertRaisesRegex(OpenSSLRequiredError, "^openssl_self_test_failed$"):
                    command_verify.load_libcrypto()
                self.assertTrue(command_verify.verify_signature(ALG_ED25519, RFC_8032_PUBLIC, b"", RFC_8032_SIGNATURE))
            self.assertEqual(tested.call_count, 1)

    def test_the_self_test_notices_a_verifier_that_accepts_everything(self) -> None:
        loaded = command_verify.load_libcrypto()
        self.assertTrue(command_verify.self_test(loaded))
        with mock.patch.object(command_verify, "mldsa87_verify", return_value=True):
            self.assertFalse(command_verify.self_test(loaded))
        with mock.patch.object(command_verify, "p384_verify", return_value=True):
            self.assertFalse(command_verify.self_test(loaded))
        with mock.patch.object(command_verify, "mldsa87_verify", return_value=False):
            self.assertFalse(command_verify.self_test(loaded))

    def test_the_loader_reads_the_mapped_library_and_never_guesses(self) -> None:
        loaded = command_verify.load_libcrypto()
        self.assertIs(command_verify.load_libcrypto(), loaded)
        self.assertGreaterEqual(loaded.lib.OpenSSL_version_num(), 0x30500000)
        with mock.patch("builtins.open", side_effect=OSError("no proc")):
            self.assertEqual(command_verify.mapped_libcrypto(), "libcrypto.so.3")
        lines = [
            "7f00-7f01 r--p 00000000 08:01 1 /usr/lib/libssl.so.3\n",
            "7f02-7f03 r--p 00000000 08:01 2 /opt/py thon/lib/libcrypto.so.3.5.0\n",
            "7f04-7f05 r--p 00000000 08:01 3 /usr/lib/libcrypto.so.3\n",
        ]
        for skipped in ("libcrypto.so.1.1", "libcrypto.so.30", "libcrypto.so.3 (deleted)", "xlibcrypto.so.3"):
            listing = "".join([f"7f00-7f01 r--p 00000000 08:01 1 /usr/lib/{skipped}\n", *lines])
            with self.subTest(skipped=skipped), mock.patch("builtins.open", mock.mock_open(read_data=listing)):
                self.assertEqual(command_verify.mapped_libcrypto(), "/opt/py thon/lib/libcrypto.so.3.5.0")


if __name__ == "__main__":
    unittest.main()
