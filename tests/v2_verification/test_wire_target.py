import contextlib
import http.client
import io
import json
import pathlib
import tempfile
import unittest
import urllib.parse

import agent_fuzzer
import user_stories
import verification_contract as vc
from oracle import find_card
from reference_server import ReferenceServer
from reference_target import ReferenceTarget
from verification_contract import JSON
from wire_target import WireConfig, WireTarget, config_from_json

CLI_ONLY_GAPS = {"spoof-sender-like-headers": 1, "spoof-seat-replies-as-other-seat": 1}


class WireTargetTest(unittest.TestCase):
    folder: tempfile.TemporaryDirectory[str]
    server: ReferenceServer
    target: WireTarget
    seed: int
    cases: list[agent_fuzzer.Case]

    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = tempfile.TemporaryDirectory()
        cls.server = ReferenceServer(ReferenceTarget(), pathlib.Path(cls.folder.name))
        cls.target = WireTarget.from_config(cls.server.config_path)
        cls.seed, cls.cases = agent_fuzzer.load_corpus()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.target.close()
        cls.server.stop()
        cls.folder.cleanup()

    def buggy(self, bug: str) -> tuple[ReferenceServer, WireTarget]:
        folder = tempfile.TemporaryDirectory()
        server = ReferenceServer(ReferenceTarget([bug]), pathlib.Path(folder.name))
        target = WireTarget.from_config(server.config_path)
        self.addCleanup(folder.cleanup)
        self.addCleanup(server.stop)
        self.addCleanup(target.close)
        return server, target

    def case(self, case_id: str) -> agent_fuzzer.Case:
        return next(case for case in self.cases if case.case_id == case_id)

    def call(
        self, method: str, path: str, actor: str = vc.CAPTAIN, body: JSON = None
    ) -> tuple[int, dict[str, JSON], bytes]:
        secret = vc.as_dict(vc.dig(self.server.wire_config(), "credentials", actor))
        headers = {"Content-Type": "application/json", "Cookie": vc.as_str(secret.get("cookie"))}
        if "bearer" in secret:
            headers["Authorization"] = f"Bearer {vc.as_str(secret.get('bearer'))}"
        address = urllib.parse.urlsplit(self.server.base_url)
        connection = http.client.HTTPConnection(address.hostname or "localhost", address.port, timeout=10)
        try:
            sent = None if body is None else json.dumps(body).encode("utf-8")
            connection.request(method, path, body=sent, headers=headers)
            response = connection.getresponse()
            data = response.read()
        finally:
            connection.close()
        return response.status, vc.parse_object(data) or {}, data

    def test_the_component_routes_answer_and_the_retired_routes_do_not(self) -> None:
        self.target.reset(self.seed)
        seen = self.target.observe()
        deploy, rename = find_card(seen, vc.FLEET_MAIN, "a42"), find_card(seen, vc.FLEET_MAIN, "a43")
        assert deploy is not None
        assert rename is not None
        preferences = "/captain/api/preferences"
        saved = self.call("PUT", preferences, body={"device": "laptop", "theme": "dark"})
        self.assertEqual((saved[0], saved[1].get("theme")), (200, "dark"))
        self.assertEqual(self.call("GET", preferences + "?device=phone")[1].get("theme"), "dark")
        chat = f"/captain/api/chat/{vc.SEAT_C}"
        sent = self.call("POST", chat + "/send", body={"client_id": "route-1", "text": "hello"})
        self.assertEqual((sent[0], sent[1].get("code")), (200, "sent"))
        thread = vc.as_list(self.call("GET", chat)[1].get("messages"))
        self.assertEqual([vc.as_dict(message).get("text") for message in thread], ["hello"])
        proof = deploy.proofs[0]
        probe = f"/bot/media/{proof}"
        self.assertEqual(self.call("HEAD", probe, vc.SEAT_C)[::2], (404, b""))
        ask: JSON = {"card_id": deploy.card_id, "proof_sha256": proof, "client_id": "route-2"}
        forwarded = self.call("POST", chat + "/forward", body=ask)[1]
        self.assertEqual(vc.dig(forwarded, "forwardedFrom", "askId"), "a42")
        self.assertNotIn("provenance", forwarded)
        self.assertEqual(self.call("HEAD", probe, vc.SEAT_C)[::2], (200, b""))
        self.assertEqual(self.call("HEAD", probe, vc.SEAT_B)[::2], (404, b""))
        self.assertEqual(self.call("GET", probe, vc.SEAT_C)[0], 404)
        rank_path = f"/captain/asks/{urllib.parse.quote(rename.ask_key, safe='')}/rank"
        ranked = self.call("POST", rank_path, body={"captain_rank": 2, "request_key": "route-3"})
        self.assertEqual((ranked[0], ranked[1].get("code")), (200, "applied"))
        retired = (
            ("GET", "/captain/api/settings?device=phone"),
            ("PUT", "/captain/api/settings"),
            ("GET", f"/captain/api/chat?seat={vc.SEAT_C}"),
            ("POST", "/captain/api/chat"),
            ("POST", "/captain/api/chat/forward"),
            ("POST", f"/captain/cards/{urllib.parse.quote(rename.card_id, safe='')}/rank"),
        )
        for method, path in retired:
            with self.subTest(method=method, path=path):
                self.assertEqual(self.call(method, path, body=None if method == "GET" else {})[0], 404)

    def test_the_config_file_is_private_and_names_real_transports(self) -> None:
        self.assertEqual(self.server.config_path.stat().st_mode & 0o077, 0)
        config = config_from_json(json.loads(self.server.config_path.read_text(encoding="utf-8")), pathlib.Path("."))
        self.assertTrue(config.base_url.startswith("http://localhost:"))
        self.assertTrue(pathlib.Path(config.socket_path).is_socket())
        self.assertEqual(self.target.name, "wire-reference")
        self.assertTrue(self.target.parallel)

    def test_the_seed_corpus_holds_over_http_the_unix_socket_and_the_cli(self) -> None:
        for case in self.cases:
            with self.subTest(case=case.case_id):
                session = agent_fuzzer.run_case(self.target, case.ops, self.seed)
                self.assertEqual([finding.to_json() for finding in session.findings], [])
                self.assertEqual(session.unsupported, CLI_ONLY_GAPS.get(case.case_id, 0))

    def test_a_sample_of_mutations_holds_over_the_wire(self) -> None:
        for case in agent_fuzzer.mutate_corpus(self.cases, self.seed, 60):
            with self.subTest(case=case.case_id, mutation=case.mutation):
                session = agent_fuzzer.run_case(self.target, case.ops, self.seed)
                self.assertEqual([finding.to_json() for finding in session.findings], [])

    def test_the_wire_and_the_in_process_reference_agree_on_every_seed_reply(self) -> None:
        local = ReferenceTarget()
        for case in self.cases:
            if case.case_id in CLI_ONLY_GAPS or any(op.get("op") == "race" for op in case.ops):
                continue
            with self.subTest(case=case.case_id):
                near = agent_fuzzer.run_case(local, case.ops, self.seed)
                far = agent_fuzzer.run_case(self.target, case.ops, self.seed)
                self.assertEqual(
                    [(step.reply.status, step.reply.code) for step in far.steps],
                    [(step.reply.status, step.reply.code) for step in near.steps],
                )

    def test_planted_bugs_are_caught_over_the_wire(self) -> None:
        planted = {
            "accept_unsigned_card_resolve": ("spoof-unsigned-uplink-envelope", "no_silent_accept:forged_envelope"),
            "leak_hold_token": ("spoof-reply-from-captain", "no_secret_leak:public_projection"),
            "html_proof_scripts": ("inject-script-html-proof", "html_inert:script-src"),
        }
        for bug, (case_id, signature) in planted.items():
            with self.subTest(bug=bug):
                _, target = self.buggy(bug)
                session = agent_fuzzer.run_case(target, self.case(case_id).ops, self.seed)
                self.assertIn(signature, {finding.signature for finding in session.findings})

    def test_all_eleven_stories_pass_in_hosted_mode_over_the_wire(self) -> None:
        with tempfile.TemporaryDirectory() as evidence:
            receipts = user_stories.run_stories(self.target, "hosted", pathlib.Path(evidence))
            self.assertEqual(
                [(receipt["story_id"], receipt["status"]) for receipt in receipts], [(n, "pass") for n in range(1, 12)]
            )
            self.assertEqual({receipt["target"] for receipt in receipts}, {"wire-reference"})

    def test_the_story_cli_runs_hosted_mode_from_a_config_file(self) -> None:
        printed = io.StringIO()
        with tempfile.TemporaryDirectory() as evidence, contextlib.redirect_stdout(printed):
            arguments = ["--mode", "hosted", "--config", str(self.server.config_path), "--evidence-dir", evidence]
            code = user_stories.main([*arguments, "--story", "3", "--story", "11"])
        receipts = json.loads(printed.getvalue())
        self.assertEqual((code, [receipt["status"] for receipt in receipts]), (0, ["pass", "pass"]))
        self.assertEqual({receipt["mode"] for receipt in receipts}, {"hosted"})

    def test_a_target_with_no_control_plane_is_blocked_not_passed(self) -> None:
        loaded = json.loads(self.server.config_path.read_text(encoding="utf-8"))
        loaded.pop("control_token")
        config = config_from_json(loaded, pathlib.Path("."))
        bare = WireTarget(WireConfig(**{**config.__dict__, "name": "bare"}))
        self.addCleanup(bare.close)
        with tempfile.TemporaryDirectory() as evidence:
            receipts = user_stories.run_stories(bare, "hosted", pathlib.Path(evidence), [5, 9])
        self.assertEqual([receipt["status"] for receipt in receipts], ["blocked", "blocked"])

    def test_unknown_credentials_are_anonymous_and_refused(self) -> None:
        loaded = json.loads(self.server.config_path.read_text(encoding="utf-8"))
        loaded["credentials"] = {vc.CAPTAIN: {"cookie": "qd_session=not-the-session"}}
        stranger = WireTarget(config_from_json(loaded, pathlib.Path(".")))
        self.addCleanup(stranger.close)
        self.assertEqual(stranger.apply({"op": "meta", "actor": vc.CAPTAIN}).status, 403)
        self.assertEqual(self.target.apply({"op": "meta", "actor": vc.CAPTAIN}).status, 200)
        self.assertEqual(self.target.apply({"op": "meta", "actor": vc.SEAT_A}).status, 403)


if __name__ == "__main__":
    unittest.main()
