from support import seed_ledger, seed_queue, unit_parser, verifier_forward
import configparser
import sqlite3
from types import SimpleNamespace

from broker.ledger import Ledger
from broker.service import Broker
from common import Refused
from deployment import render
from intake.service import Handler
from verify.service import Verifier as Intake
from support import KEY, NOW, SafeTest
from test_integration import HttpWire
from test_policy_acceptance import SystemdStandin


class FixOneContract(SafeTest):
    def fixture_path(self):
        sequence = getattr(self, "sequence", 0) + 1
        self.sequence = sequence
        return self.directory / str(sequence)

    def bot_attempts(self, count):
        return [{"bot": "bot-a", "budget": "grok", "at": NOW - 121 - index * 20} for index in range(count)]

    def account_attempts(self, count):
        return [{"bot": "grok-" + str(index % 6), "budget": "grok", "at": NOW - 121 - index * 10} for index in range(count)]

    def assert_admission(self, engine, attempts, admitted):
        self.assertTrue(all(entry["at"] <= NOW - 121 for entry in attempts if entry["bot"] == "bot-a"))
        folder = self.fixture_path()
        if engine == "broker":
            ledger = Ledger(seed_ledger(folder / "ledger"), clock=self.clock)
            ledger.write({"version": 1, "blocked_until": 0, "attempts": attempts})
            dials = []
            broker = Broker({"bot-a": {"host": "wake.example.invalid", "budget": "grok"}}, ledger, lambda host: ["8.8.8.8"], lambda address: dials.append(address), identities={123: "bot-a"}, log=lambda line: None)
            if admitted:
                broker.connect(123, "wake.example.invalid:443")
                self.assertEqual(len(dials), 1)
            else:
                with self.assertRaises(Refused) as refused:
                    broker.connect(123, "wake.example.invalid:443")
                self.assertEqual(refused.exception.category, "refused-budget")
                self.assertEqual(dials, [])
        else:
            intake = Intake(seed_queue(folder / "queue.sqlite"), KEY, {"bot-a@example.invalid": "bot-a"}, clock=self.clock)
            self.assertEqual(intake.receive(*self.signed([self.event()])), 204)
            with sqlite3.connect(intake.path) as state:
                state.executemany("INSERT INTO attempts(bot,at,budget) VALUES (?,?,?)", [(entry["bot"], entry["at"], entry["budget"]) for entry in attempts])
            self.assertEqual(intake.take() is not None, admitted)

    def test_intake_refuses_31st_by_bot_cap_with_spacing_already_satisfied(self):
        self.assert_admission("intake", self.bot_attempts(29), True)
        self.assert_admission("intake", self.bot_attempts(30), False)

    def test_broker_refuses_31st_by_bot_cap_with_spacing_already_satisfied(self):
        self.assert_admission("broker", self.bot_attempts(29), True)
        self.assert_admission("broker", self.bot_attempts(30), False)

    def test_intake_grok_account_cap_is_independent_of_bot_caps(self):
        self.assert_admission("intake", self.account_attempts(149), True)
        self.assert_admission("intake", self.account_attempts(150), False)

    def test_broker_grok_account_cap_is_independent_of_bot_caps(self):
        self.assert_admission("broker", self.account_attempts(149), True)
        self.assert_admission("broker", self.account_attempts(150), False)

    def test_rolling_lower_edge_is_exclusive_for_both_caps_and_engines(self):
        for engine in ("intake", "broker"):
            for budget in ("bot", "account"):
                for offset, admitted in ((-3601, True), (-3600, True), (-3599, False)):
                    with self.subTest(engine=engine, budget=budget, offset=offset):
                        attempts = self.bot_attempts(29) if budget == "bot" else self.account_attempts(149)
                        attempts.append({"bot": "bot-a" if budget == "bot" else "grok-edge", "budget": "grok", "at": NOW + offset})
                        self.assert_admission(engine, attempts, admitted)

    def test_account_window_includes_now_and_conservatively_counts_future_state(self):
        for engine in ("intake", "broker"):
            for offset in (0, 1):
                with self.subTest(engine=engine, offset=offset):
                    attempts = self.account_attempts(149)
                    attempts.append({"bot": "grok-edge", "budget": "grok", "at": NOW + offset})
                    self.assert_admission(engine, attempts, False)

    def signed_window(self, http):
        for offset, bot in ((-901, "past-too-old"), (901, "future-too-new"), (-900, "past-edge"), (900, "future-edge")):
            with self.subTest(http=http, offset=offset):
                intake = Intake(seed_queue(self.fixture_path() / "queue.sqlite"), KEY, {bot + "@example.invalid": bot}, clock=self.clock)
                raw, signature = self.signed([self.event(bot=bot, offset=offset)])
                if http:
                    request = b"POST /wake HTTP/1.0\r\nContent-Length: " + str(len(raw)).encode() + b"\r\nX-Signature: " + signature.encode() + b"\r\n\r\n" + raw
                    wire = HttpWire(request)
                    Handler(wire, ("standin-client", 0), SimpleNamespace(forward=verifier_forward(intake)))
                    self.assertIn(b" 204 ", bytes(wire.output).split(b"\r\n", 1)[0])
                else:
                    self.assertEqual(intake.receive(raw, signature), 204)
                wake = intake.take()
                if abs(offset) == 900:
                    self.assertIsNotNone(wake)
                    self.assertEqual(wake.bot, bot)
                else:
                    self.assertIsNone(wake)
                self.assertIsNone(intake.take())

    def test_signed_window_function_isolated_bots_and_exact_edges(self):
        self.signed_window(http=False)

    def test_signed_window_http_isolated_bots_and_exact_edges(self):
        self.signed_window(http=True)

    def unit_files(self):
        return render({"mail_address": "192.0.2.2", "mail_subnet": "192.0.2.0/24", "resolver": "192.0.2.53", "broker_uid": 23456, "port": 8877})

    def expected_policy(self):
        return {
            "qd-wake-intake.service": ({"AF_UNIX", "AF_INET", "AF_INET6"}, "any", None, "qd-wake-intake", None),
            "qd-wake-sender@.service": ({"AF_UNIX"}, "any", "yes", "qdw-%i", "outbound:/etc/quarterdeck/secrets/wake-sender/%i"),
            "qd-wake-broker.service": ({"AF_UNIX", "AF_INET", "AF_INET6"}, None, None, "qd-wake-broker", "hosts:/etc/quarterdeck/wake/hosts\nsettings:/etc/quarterdeck/wake/broker.json"),
            "qd-wake-verify.service": ({"AF_UNIX"}, "any", "yes", "qd-wake-verify", "inbound:/etc/quarterdeck/secrets/wake-intake/inbound\nrecipients:/etc/quarterdeck/wake/recipients.json"),
            "qd-wake-verify.socket": (set(), None, None, None, None),
            "qd-wake-sender@.socket": (set(), None, None, None, None),
            "qd-wake-broker.socket": (set(), None, None, None, None),
            "qd-wake-keycheck.service": ({"AF_UNIX"}, None, "yes", None, None),
            "qd-wake-firewall.service": (set(), None, None, None, None),
        }

    def policy(self, service):
        return (set(service.get("RestrictAddressFamilies", "").split()), service.get("IPAddressDeny"), service.get("PrivateNetwork"), service.get("User"), service.get("LoadCredential"))

    def test_every_unit_has_exact_network_identity_and_credential_policy(self):
        files = self.unit_files()
        units = {name for name in files if name.endswith((".service", ".socket"))}
        self.assertEqual(units, set(self.expected_policy()))
        for name, expected in self.expected_policy().items():
            with self.subTest(unit=name):
                parsed = unit_parser(files[name])
                service = dict(parsed["Service"]) if parsed.has_section("Service") else {}
                self.assertEqual(self.policy(service), expected)

    def test_standin_model_requires_exact_sender_address_families_and_policy(self):
        manager = SystemdStandin(self.unit_files())
        for bot, template in (("verify", "qd-wake-verify.service"), ("intake", "qd-wake-intake.service"), ("broker", "qd-wake-broker.service"), ("bot-a", "qd-wake-sender@.service"), ("bot-b", "qd-wake-sender@.service")):
            with self.subTest(bot=bot):
                expected = self.expected_policy()[template]
                expected = tuple(item.replace("%i", bot) if isinstance(item, str) else item for item in expected)
                self.assertEqual(self.policy(manager.service(bot)), expected)
                if bot in {"bot-a", "bot-b"}:
                    self.assertEqual(set(manager.service(bot)["RestrictAddressFamilies"].split()), {"AF_UNIX"})
                    self.assertFalse(manager.can_internet(bot))
