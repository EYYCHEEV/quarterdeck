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
        self, method: str, path: str, actor: str = vc.CAPTAIN, body: JSON = None, origin: str = ""
    ) -> tuple[int, dict[str, JSON], bytes]:
        secret = vc.as_dict(vc.dig(self.server.wire_config(), "credentials", actor))
        headers = {
            "Content-Type": "application/json",
            "Cookie": vc.as_str(secret.get("cookie")),
            "Origin": origin or self.server.base_url,
        }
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

    def csrf(self) -> JSON:
        return self.call("GET", "/captain/api/meta")[1].get("csrf")

    def test_the_real_routes_answer_in_the_real_dialect_and_the_retired_routes_do_not(self) -> None:
        self.target.reset(self.seed)
        seen = self.target.observe()
        deploy, rename = find_card(seen, vc.FLEET_MAIN, "a42"), find_card(seen, vc.FLEET_MAIN, "a43")
        assert deploy is not None
        assert rename is not None
        preferences = "/captain/api/preferences"
        saved = self.call("PUT", preferences, body={"theme": "dark", "csrf": self.csrf()})
        self.assertEqual((saved[0], vc.dig(saved[1], "preferences", "theme")), (200, "dark"))
        self.assertEqual(vc.dig(self.call("GET", preferences)[1], "preferences", "theme"), "dark")
        chat = f"/captain/api/chat/{vc.SEAT_C}"
        sent = self.call("POST", chat + "/send", body={"clientId": "route-1", "text": "hello", "csrf": self.csrf()})
        self.assertEqual((sent[0], sent[1].get("from"), vc.dig(sent[1], "receipt", "state")), (200, "captain", "sent"))
        thread = self.call("GET", chat)[1]
        self.assertEqual([vc.as_dict(message).get("text") for message in vc.as_list(thread.get("messages"))], ["hello"])
        self.assertEqual((vc.dig(thread, "bot", "id"), thread.get("older")), (vc.SEAT_C, False))
        proof = deploy.proofs[0]
        probe = f"/bot/media/{proof}"
        self.assertEqual(self.call("HEAD", probe, vc.SEAT_C)[::2], (404, b""))
        attached: JSON = {"sha256": proof, "mime": vc.PLAIN_MIME, "size": 20, "name": "proof.txt"}
        share: JSON = {"clientId": "route-2", "text": "see the proof", "attachments": [attached], "csrf": self.csrf()}
        shared = self.call("POST", f"/captain/api/chat/{vc.SEAT_A}/send", body=share)[1]
        forward: JSON = {
            "fromSeatId": vc.SEAT_A,
            "messageId": shared.get("id"),
            "clientId": "route-3",
            "csrf": self.csrf(),
        }
        forwarded = self.call("POST", chat + "/forward", body=forward)[1]
        self.assertEqual(vc.dig(forwarded, "forwardedFrom", "messageId"), shared.get("id"))
        self.assertEqual(vc.dig(forwarded, "forwardedFrom", "textSha256"), vc.text_sha256("see the proof"))
        self.assertEqual(self.call("HEAD", probe, vc.SEAT_C)[::2], (200, b""))
        self.assertEqual(self.call("HEAD", probe, vc.SEAT_B)[::2], (404, b""))
        self.assertEqual(self.call("GET", probe, vc.SEAT_C)[0], 404)
        rank: JSON = {"captainRank": 2, "requestKey": "route-rank-1", "csrf": self.csrf()}
        ranked = self.call("POST", f"/captain/asks/{rename.ask_key}/rank", body=rank)
        self.assertEqual((ranked[0], ranked[1].get("answerState")), (200, "applied"))
        retired = (
            ("GET", "/captain/api/settings"),
            ("PUT", "/captain/api/settings"),
            ("GET", f"/captain/api/chat?seat={vc.SEAT_C}"),
            ("POST", "/captain/api/chat"),
            ("POST", "/captain/api/chat/forward"),
            ("POST", f"/captain/cards/{rename.card_id}/rank"),
            ("POST", f"/captain/cards/{urllib.parse.quote(rename.card_id, safe='')}/answer"),
            ("GET", "/bot/commands"),
        )
        for method, path in retired:
            with self.subTest(method=method, path=path):
                self.assertEqual(self.call(method, path, body=None if method == "GET" else {})[0], 404)

    def test_captain_writes_need_the_session_the_origin_and_a_fresh_csrf_word(self) -> None:
        self.target.reset(self.seed)
        path = f"/captain/api/chat/{vc.SEAT_C}/send"
        body: dict[str, JSON] = {"clientId": "guard-1", "text": "hello"}
        seat = self.call("POST", path, vc.SEAT_C, {**body, "csrf": self.csrf()})
        self.assertEqual(seat[:2], (401, {"error": "session"}))
        self.assertEqual(self.call("POST", path, body=body)[0], 403)
        word = self.csrf()
        self.assertEqual(self.call("POST", path, body={**body, "csrf": word}, origin="http://attacker.test")[0], 403)
        self.assertEqual(self.call("POST", path, body={**body, "csrf": word})[0], 200)
        self.assertEqual(self.call("POST", path, body={**body, "clientId": "guard-2", "csrf": word})[0], 403)
        extra = self.call("POST", path, body={**body, "clientId": "guard-3", "csrf": self.csrf(), "urgent": True})
        self.assertEqual((extra[0], extra[1].get("error")), (400, "bad_request"))
        thread = self.call("GET", f"/captain/api/chat/{vc.SEAT_C}")[1]
        self.assertEqual(len(vc.as_list(thread.get("messages"))), 1)

    def test_a_long_thread_is_paged_on_the_wire_and_read_whole_by_the_target(self) -> None:
        self.target.reset(self.seed)
        for index in range(20):
            if index == vc.SEND_LIMIT:
                self.target.apply({"op": "clock_advance", "seconds": vc.SEND_WINDOW})
            sent = self.target.apply(
                {"op": "chat_send", "actor": vc.CAPTAIN, "seat": vc.SEAT_B, "client_id": f"page-{index}", "text": "x"}
            )
            self.assertEqual(sent.code, "sent")
        page = self.call("GET", f"/captain/api/chat/{vc.SEAT_B}")[1]
        self.assertEqual((len(vc.as_list(page.get("messages"))), page.get("older")), (15, True))
        whole = self.target.apply({"op": "chat_read", "actor": vc.CAPTAIN, "seat": vc.SEAT_B})
        clients = [vc.as_dict(message).get("clientId") for message in vc.as_list(whole.body.get("messages"))]
        self.assertEqual(clients, [f"page-{index}" for index in range(20)])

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
        self.assertEqual(stranger.apply({"op": "meta", "actor": vc.CAPTAIN}).status, 401)
        self.assertEqual(self.target.apply({"op": "meta", "actor": vc.CAPTAIN}).status, 200)
        self.assertEqual(self.target.apply({"op": "meta", "actor": vc.SEAT_A}).status, 401)


if __name__ == "__main__":
    unittest.main()
