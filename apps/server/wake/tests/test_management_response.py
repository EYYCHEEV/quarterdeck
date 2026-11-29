import base64
import contextlib
import io
import json
from unittest.mock import patch

from common import Refused
from runner.operations import Management
from management_support import CANARY, ManagementFixture

SECRET = b'placeholder-"quoted\\-wake-fix1-only'


def unicode_string(value):
    return '"' + ''.join(f"\\u{ord(character):04x}" for character in value) + '"'


class ResponseTests(ManagementFixture):
    def setUp(self):
        guard = patch("management_support.CANARY", SECRET)
        guard.start()
        self.addCleanup(guard.stop)
        super().setUp()
        self.outputs = []

    def execute(self, arguments, **options):
        result = super().execute(arguments, **options)
        self.outputs.append((result.stdout, result.stderr))
        return result

    def refuse_response(self, raw):
        self.payload = raw
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            with self.assertRaises(Refused) as failure:
                Management(command=self.execute).request("POST", "/jmap/", {})
        self.assertEqual(str(failure.exception), "4xx")
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(self.outputs[-1], (b'{"class":"4xx"}', b""))
        for arguments, options in self.calls:
            self.assertNotIn(SECRET.decode(), repr(arguments))
            self.assertNotIn(SECRET.decode(), repr(options["env"]))
            self.assertNotIn(SECRET, options["input"])
        for stdout, stderr in self.outputs:
            self.assertNotIn(SECRET, stdout)
            self.assertNotIn(SECRET, stderr)
            self.assertNotIn(base64.b64encode(b"captain:" + SECRET), stdout + stderr)

    def test_json_escaped_nested_values_and_keys_are_refused(self):
        secret = SECRET.decode()
        for value in ({"nested": [0, {"value": "before" + secret + "after"}]}, {"nested": [{"before" + secret + "after": "clean"}]}):
            with self.subTest(location="value" if "value" in repr(value) else "key"):
                raw = json.dumps(value).encode()
                self.assertNotIn(SECRET, raw)
                self.refuse_response(raw)

    def test_unicode_escaped_nested_values_and_keys_are_refused(self):
        escaped = unicode_string("before" + SECRET.decode() + "after").encode()
        for raw in (b'{"nested":[{"value":' + escaped + b'}]}', b'{"nested":[{' + escaped + b':"clean"}]}'):
            with self.subTest(location="value" if b'"value"' in raw else "key"):
                self.assertNotIn(SECRET, raw)
                self.assertIn(b"\\u0022", raw)
                self.assertIn(b"\\u005c", raw)
                self.refuse_response(raw)

    def test_unicode_escaped_basic_header_and_base64_are_refused(self):
        encoded = base64.b64encode(b"captain:" + SECRET).decode()
        for value in (encoded, "Basic " + encoded):
            for raw in (b'{"nested":[' + unicode_string(value).encode() + b']}', b'{' + unicode_string(value).encode() + b':{}}'):
                with self.subTest(kind="header" if value.startswith("Basic ") else "base64"):
                    self.refuse_response(raw)

    def test_split_fragments_do_not_hide_another_whole_decoded_string(self):
        secret = SECRET.decode()
        value = {"fragments": [secret[:12], secret[12:]], "nested": [{"value": secret}]}
        self.refuse_response(json.dumps(value).encode())

    def test_clean_values_and_separate_fragments_pass(self):
        secret = SECRET.decode()
        value = {"nested": [{"clean": [True, 7, None]}], "fragments": [secret[:12], secret[12:]]}
        self.payload = json.dumps(value).encode()
        self.assertEqual(Management(command=self.execute).request("POST", "/jmap/", {}), value)
        self.assertTrue(all(item["auth_ok"] for item in self.observed))

    def test_raw_scan_spans_http_chunk_boundaries(self):
        self.credential.write_bytes(CANARY)
        raw = json.dumps({"value": CANARY.decode()}).encode()
        split = raw.index(CANARY) + 9
        self.chunks = [raw[:split], raw[split:]]
        self.refuse_response(raw)

    def test_invalid_duplicate_and_nonfinite_json_stop_inside_helper(self):
        for raw in (b"invalid", b'{"same":1,"same":2}', b'{"value":NaN}', b'{"nested":[{"same":1,"same":2}]}'):
            with self.subTest(kind="invalid-json"):
                self.refuse_response(raw)
