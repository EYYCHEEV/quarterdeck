import contextlib
import copy
import io
import itertools
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[2] / "mail"))
sys.path.insert(0, str(ROOT.parent / "door"))

import copier
import copies
import door_policy
import qd_jmap


DOMAIN = "example.test"
COPIER = f"qd-copier@{DOMAIN}"
READER = f"bot-c@{DOMAIN}"
FIRST = f"bot-a@{DOMAIN}"
SECOND = f"bot-b@{DOMAIN}"
CAPTAIN = f"captain@{DOMAIN}"
BLOCK = {
    "mail_domain": DOMAIN,
    "first_bot": "bot-a",
    "second_bot": "bot-b",
    "captain": "captain",
    "reader": "bot-c",
    "copier": "qd-copier",
}
CHAT_ID = qd_jmap.message_id("captain", "chat-1", DOMAIN)
SESSION = "https://mail.example.test/.well-known/jmap"
KEY = b"API_placeholder_copier_key_000000000000"
NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
MARKER = "marker-7f3a"
JOURNAL_LINE = re.compile(r"class=copy-[a-z-]+ count=[0-9]+")
SANDBOX = (
    "NoNewPrivileges=yes",
    "ProtectSystem=strict",
    "ProtectHome=yes",
    "PrivateTmp=yes",
    "PrivateDevices=yes",
    "CapabilityBoundingSet=",
    "SystemCallFilter=@system-service",
    "MemoryDenyWriteExecute=yes",
    "UMask=0077",
    "StandardOutput=journal",
    "StandardError=null",
)


class Crash(Exception):
    pass


class StopLoop(BaseException):
    pass


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class StandinStalwart:
    def __init__(self):
        self.mail = {}
        self.numbers = itertools.count(1)
        self.deliveries = []
        self.submitted_emails = {}
        self.refuse_submissions = 0
        self.crash_on = None
        self.identity_email = COPIER

    def receive(self, sender, recipient, subject, text, age=timedelta(seconds=5), parts=(), attachments=None):
        number = next(self.numbers)
        email_id = f"m{number}"
        kinds = [("text/plain", text), *parts]
        self.mail[email_id] = {
            "id": email_id,
            "n": number,
            "mailboxIds": {"inbox": True},
            "keywords": {},
            "from": [{"email": sender}],
            "to": [{"email": recipient}],
            "subject": subject,
            "receivedAt": stamp(NOW - age),
            "textBody": [{"partId": str(place), "type": kind} for place, (kind, _) in enumerate(kinds, 1)],
            "bodyValues": {str(place): {"value": value} for place, (_, value) in enumerate(kinds, 1)},
        }
        if attachments is not None:
            self.mail[email_id]["attachments"] = attachments
        return email_id

    def held(self, mailbox):
        return sorted(email_id for email_id, email in self.mail.items() if email["mailboxIds"].get(mailbox))

    def __call__(self, method, url, headers, body=None):
        if headers.get("Authorization") != b"Bearer " + KEY:
            return 401, b""
        if method == "GET":
            return 200, json.dumps({
                "apiUrl": "/jmap/",
                "primaryAccounts": {"urn:ietf:params:jmap:mail": "copier-account"},
            }).encode()
        request = json.loads(body)
        created = {}
        responses = []
        for name, args, call_id in request["methodCalls"]:
            if self.crash_on is not None and self.crash_on(name, args):
                raise Crash()
            if name == "Email/set" and sum(len(args.get(part) or ()) for part in ("create", "update", "destroy")) > 16:
                responses.append(["error", {"type": "requestTooLarge"}, call_id])
                continue
            handler = getattr(self, name.replace("/", "_"))
            responses.append([name, handler(args, created), call_id])
        return 200, json.dumps({"methodResponses": responses}).encode()

    def Identity_get(self, args, created):
        return {"list": [{"id": "identity-copier", "email": self.identity_email}]}

    def Mailbox_get(self, args, created):
        return {"list": [{"id": role, "role": role} for role in ("inbox", "drafts", "sent")]}

    @staticmethod
    def matches(email, condition):
        unknown = set(condition) - {"inMailbox", "before"}
        if unknown:
            raise AssertionError(f"the stand-in has no filter {sorted(unknown)}")
        if "inMailbox" in condition and not email["mailboxIds"].get(condition["inMailbox"]):
            return False
        return "before" not in condition or email["receivedAt"] < condition["before"]

    def Email_query(self, args, created):
        if args.get("limit", 0) > 256:
            raise AssertionError("the query asks for more than the server's 256")
        ordered = sorted(self.mail.values(), key=lambda email: (email["receivedAt"], email["n"]))
        ids = [email["id"] for email in ordered if self.matches(email, args["filter"])]
        start = args.get("position", 0)
        return {"ids": ids[start : start + args["limit"]]}

    def Email_get(self, args, created):
        found = []
        for email_id in args["ids"]:
            if email_id in self.mail:
                email = self.mail[email_id]
                found.append({name: copy.deepcopy(email[name]) for name in args["properties"] if name in email})
        return {"list": found}

    def Email_set(self, args, created):
        answer = {"created": {}, "updated": {}, "destroyed": [], "notUpdated": {}, "notDestroyed": {}}
        for key, value in (args.get("create") or {}).items():
            number = next(self.numbers)
            email_id = f"m{number}"
            self.mail[email_id] = {**copy.deepcopy(value), "id": email_id, "n": number, "receivedAt": stamp(NOW)}
            created[key] = email_id
            answer["created"][key] = {"id": email_id}
        for email_id, patch in (args.get("update") or {}).items():
            if email_id not in self.mail:
                answer["notUpdated"][email_id] = {"type": "notFound"}
                continue
            for path, value in patch.items():
                field, _, name = path.partition("/")
                if value is None:
                    self.mail[email_id][field].pop(name, None)
                else:
                    self.mail[email_id][field][name] = value
            answer["updated"][email_id] = None
        for email_id in args.get("destroy") or []:
            if self.mail.pop(email_id, None) is None:
                answer["notDestroyed"][email_id] = {"type": "notFound"}
            else:
                answer["destroyed"].append(email_id)
        return answer

    def EmailSubmission_set(self, args, created):
        answer = {"created": {}, "notCreated": {}}
        for key, submission in (args.get("create") or {}).items():
            reference = submission["emailId"]
            email_id = created.get(reference[1:]) if reference.startswith("#") else reference
            if self.refuse_submissions or email_id not in self.mail:
                self.refuse_submissions = max(0, self.refuse_submissions - 1)
                answer["notCreated"][key] = {"type": "forbiddenToSend"}
                continue
            email = copy.deepcopy(self.mail[email_id])
            self.deliveries.append({
                "mailFrom": submission["envelope"]["mailFrom"]["email"],
                "rcptTo": [recipient["email"] for recipient in submission["envelope"]["rcptTo"]],
                "identityId": submission["identityId"],
                "email": email,
            })
            submission_id = f"s{len(self.deliveries)}"
            self.submitted_emails[submission_id] = email_id
            created[key] = submission_id
            answer["created"][key] = {"id": submission_id, "undoStatus": "pending"}
        for reference in args.get("onSuccessDestroyEmail") or []:
            submission_id = created.get(reference[1:]) if reference.startswith("#") else reference
            if submission_id in self.submitted_emails:
                self.mail.pop(self.submitted_emails[submission_id], None)
        return answer


def mailbox(server):
    return copier.JmapCopierMail(qd_jmap.Jmap(SESSION, qd_jmap.Credential(bytearray(KEY)), server), "bot-c")


def copy_of(email):
    return copier.Copy(subject=f"COPY: {email['subject']}", text="copied words")


class Journal:
    def __init__(self):
        self.lines = []

    def __call__(self, name, count):
        self.lines.append(copier.journal_line(name, count))


def copy_round(server, make_copy=copy_of, now=NOW):
    journal = Journal()
    copier.copy_round(mailbox(server), make_copy, journal, now)
    return journal.lines


def rule_round(server, block=BLOCK):
    return copy_round(server, copier.rule_copier(copier.copy_rule(block)))


def delivered_text(delivery):
    email = delivery["email"]
    return email["bodyValues"][email["textBody"][0]["partId"]]["value"]


def door_pairs(block):
    script = door_policy.render_copy_script(block)["contents"]
    return tuple(re.findall(
        r'allof \(envelope :all :is "from" "([a-z0-9.-]+)@[^"]+", envelope :all :is "to" "([a-z0-9.-]+)@[^"]+"\)',
        script,
    ))


class CopierTests(unittest.TestCase):
    def assertOnlyTheReader(self, server):
        for delivery in server.deliveries:
            self.assertEqual(delivery["rcptTo"], [READER])
            self.assertEqual(delivery["mailFrom"], COPIER)
            self.assertEqual(delivery["email"]["to"], [{"email": READER}])
            self.assertEqual(delivery["email"]["from"], [{"email": COPIER}])
            self.assertFalse({"cc", "bcc", "replyTo", "sender"} & set(delivery["email"]))

    def test_a_copy_goes_to_the_reader_and_the_original_is_destroyed(self):
        server = StandinStalwart()
        server.receive(FIRST, CAPTAIN, "status", "the words")
        lines = copy_round(server)
        self.assertEqual(len(server.deliveries), 1)
        self.assertOnlyTheReader(server)
        sent = server.deliveries[0]["email"]
        self.assertEqual(sent["subject"], "COPY: status")
        self.assertEqual(sent["bodyValues"][sent["textBody"][0]["partId"]]["value"], "copied words")
        self.assertEqual(server.mail, {})
        self.assertEqual(lines, ["class=copy-sent count=1"])

    def test_a_refusal_or_none_destroys_the_original_with_no_send(self):
        server = StandinStalwart()
        refused = server.receive(FIRST, CAPTAIN, "refuse", "words")
        raised = server.receive(FIRST, CAPTAIN, "raise", "words")
        server.receive(FIRST, CAPTAIN, "skip", "words")

        def make_copy(email):
            if email["id"] == refused:
                return copier.Refusal()
            if email["id"] == raised:
                raise copier.Refusal()
            return None

        lines = copy_round(server, make_copy)
        self.assertEqual(server.deliveries, [])
        self.assertEqual(server.mail, {})
        self.assertEqual(lines, ["class=copy-skipped count=1", "class=copy-refused count=2"])

    def test_a_send_failure_keeps_the_original_for_the_next_round(self):
        server = StandinStalwart()
        original = server.receive(FIRST, CAPTAIN, "status", "words")
        server.refuse_submissions = 1
        self.assertEqual(copy_round(server), ["class=copy-send-failed count=1"])
        self.assertEqual(server.deliveries, [])
        self.assertEqual(server.held("inbox"), [original])
        self.assertEqual(server.mail[original]["keywords"], {})
        self.assertEqual(server.held("drafts"), [])
        self.assertEqual(copy_round(server), ["class=copy-sent count=1"])
        self.assertEqual(copy_round(server), [])
        self.assertEqual(len(server.deliveries), 1)
        self.assertOnlyTheReader(server)
        self.assertEqual(server.mail, {})

    def test_a_crash_after_the_keyword_never_sends_again(self):
        server = StandinStalwart()
        original = server.receive(FIRST, CAPTAIN, "status", "words")
        server.crash_on = lambda name, args: name == "Email/set" and original in (args.get("destroy") or [])
        with self.assertRaises(Crash):
            copy_round(server)
        self.assertEqual(len(server.deliveries), 1)
        self.assertEqual(server.mail[original]["keywords"], {copier.SENT: True})
        server.crash_on = None
        self.assertEqual(copy_round(server), ["class=copy-reconciled count=1"])
        self.assertEqual(copy_round(server), [])
        self.assertEqual(len(server.deliveries), 1)
        self.assertEqual(server.mail, {})

    def test_a_crash_before_the_keyword_sends_at_most_once_more(self):
        server = StandinStalwart()
        original = server.receive(FIRST, CAPTAIN, "status", "words")
        server.crash_on = lambda name, args: name == "Email/set" and original in (args.get("update") or {})
        with self.assertRaises(Crash):
            copy_round(server)
        self.assertEqual(len(server.deliveries), 1)
        self.assertEqual(server.mail[original]["keywords"], {})
        server.crash_on = None
        self.assertEqual(copy_round(server), ["class=copy-sent count=1"])
        self.assertEqual(copy_round(server), [])
        self.assertEqual(copy_round(server), [])
        self.assertEqual(len(server.deliveries), 2)
        first, second = (delivery["email"]["messageId"] for delivery in server.deliveries)
        self.assertEqual(first, second)
        self.assertOnlyTheReader(server)
        self.assertEqual(server.mail, {})

    def test_the_expiry_run_destroys_old_originals_with_the_loop_stopped(self):
        server = StandinStalwart()
        old = [server.receive(FIRST, CAPTAIN, "old", "words", timedelta(minutes=10, seconds=age)) for age in range(1, 21)]
        young = [
            server.receive(FIRST, CAPTAIN, "young", "words", timedelta(minutes=9, seconds=59)),
            server.receive(FIRST, CAPTAIN, "young", "words", timedelta(seconds=1)),
        ]
        journal = Journal()
        self.assertEqual(copier.expire_round(mailbox(server), journal, NOW), 0)
        self.assertEqual(journal.lines, [f"class=copy-expired count={len(old)}"])
        self.assertEqual(server.held("inbox"), sorted(young))
        self.assertEqual(server.deliveries, [])

    def test_the_loop_journals_a_backlog_of_originals_older_than_two_minutes(self):
        server = StandinStalwart()
        server.receive(FIRST, CAPTAIN, "late", "words", timedelta(minutes=3))
        server.receive(FIRST, CAPTAIN, "late", "words", timedelta(minutes=2, seconds=1))
        server.receive(FIRST, CAPTAIN, "fresh", "words", timedelta(minutes=1, seconds=59))

        def broken(email):
            raise ValueError(MARKER)

        self.assertEqual(
            copy_round(server, broken),
            ["class=copy-error count=3", "class=copy-backlog count=2"],
        )
        self.assertEqual(len(server.held("inbox")), 3)
        self.assertEqual(server.deliveries, [])

    def test_the_journal_holds_only_fixed_classes_and_counts(self):
        server = StandinStalwart()
        for number in range(4):
            server.receive(f"{MARKER}@{DOMAIN}", CAPTAIN, f"{MARKER} {number}", f"{MARKER} words", timedelta(minutes=number * 4))
        server.refuse_submissions = 1
        outcomes = iter([
            lambda email: copier.Copy(subject=f"COPY: {MARKER}", text=MARKER),
            lambda email: copier.Refusal(MARKER),
            lambda email: None,
            lambda email: (_ for _ in ()).throw(RuntimeError(MARKER)),
        ])
        lines = copy_round(server, lambda email: next(outcomes)(email))
        journal = Journal()
        copier.expire_round(mailbox(server), journal, NOW)
        lines += journal.lines
        self.assertTrue(lines)
        for line in lines:
            with self.subTest(line=line):
                self.assertRegex(line, f"^{JOURNAL_LINE.pattern}$")
                self.assertIn(line.split()[0].removeprefix("class="), copier.JOURNAL_CLASSES)
                self.assertNotIn(MARKER, line)
        for name in ("copy-subject", MARKER, "copy-sent count=1"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    copier.journal_line(name, 1)
        with self.assertRaises(ValueError):
            copier.journal_line("copy-sent", MARKER)

    def test_no_code_path_mails_anyone_but_the_reader(self):
        class WiderCopy(copier.Copy):
            pass

        server = StandinStalwart()
        server.receive(FIRST, CAPTAIN, "status", "words")
        server.receive(CAPTAIN, FIRST, "chat", "words")
        wider = WiderCopy(subject=f"COPY: to {FIRST}", text=f"cc: {CAPTAIN}")
        object.__setattr__(wider, "to", FIRST)
        copy_round(server, lambda email: wider)
        self.assertEqual(len(server.deliveries), 2)
        self.assertOnlyTheReader(server)
        self.assertEqual(
            [name for name in vars(copier.Copy).get("__dataclass_fields__", {})],
            ["subject", "text"],
        )


class SeamTests(unittest.TestCase):
    assertOnlyTheReader = CopierTests.assertOnlyTheReader

    def test_a_pair_mail_with_a_captain_chat_id_is_copied_with_the_id_removed(self):
        server = StandinStalwart()
        body = json.dumps({"qd": "chat/1", "bot": "bot-a", "text": f"answer to {CHAT_ID}"})
        original = server.receive(FIRST, CAPTAIN, f"Re: {CHAT_ID}", body)
        sent_at = server.mail[original]["receivedAt"]
        self.assertEqual(rule_round(server), ["class=copy-sent count=1"])
        self.assertEqual(len(server.deliveries), 1)
        self.assertOnlyTheReader(server)
        email = server.deliveries[0]["email"]
        self.assertEqual(email["subject"], "COPY: bot-a to captain: Re: [id removed]")
        self.assertEqual(
            delivered_text(server.deliveries[0]),
            f"From: bot-a\nTo: captain\nSent: {sent_at}\n\nanswer to [id removed]",
        )
        self.assertNotIn(CHAT_ID, json.dumps(email))
        self.assertEqual(server.mail, {})

    def test_a_chat_like_body_that_does_not_parse_is_refused_and_destroyed(self):
        server = StandinStalwart()
        server.receive(FIRST, CAPTAIN, "chat", '{"qd": "chat/1", "text": "cut off')
        self.assertEqual(rule_round(server), ["class=copy-refused count=1"])
        self.assertEqual(server.deliveries, [])
        self.assertEqual(server.mail, {})

    def test_html_parts_and_attachments_are_counted_not_copied(self):
        server = StandinStalwart()
        original = server.receive(
            FIRST,
            CAPTAIN,
            "status",
            "plain words",
            parts=[("text/html", "<b>bold words</b>")],
            attachments=[{"partId": "9", "type": "application/pdf", "name": "plan.pdf", "size": 10}],
        )
        sent_at = server.mail[original]["receivedAt"]
        self.assertEqual(rule_round(server), ["class=copy-sent count=1"])
        self.assertEqual(
            delivered_text(server.deliveries[0]),
            f"From: bot-a\nTo: captain\nSent: {sent_at}\n\nplain words\n\n[2 parts not copied: not plain text]",
        )
        self.assertNotIn("bold words", json.dumps(server.deliveries[0]["email"]))
        self.assertNotIn("plan.pdf", json.dumps(server.deliveries[0]["email"]))
        self.assertEqual(server.mail, {})

    def test_mail_outside_the_pairs_and_captain_sends_with_captain_side_off_are_skipped(self):
        server = StandinStalwart()
        server.receive(FIRST, SECOND, "between bots", "words")
        self.assertEqual(rule_round(server), ["class=copy-skipped count=1"])
        server.receive(CAPTAIN, FIRST, "from the captain", "words")
        self.assertEqual(rule_round(server, {**BLOCK, "captain_side": False}), ["class=copy-skipped count=1"])
        self.assertEqual(server.deliveries, [])
        self.assertEqual(server.mail, {})

    def test_a_too_large_mail_is_refused_and_destroyed(self):
        server = StandinStalwart()
        server.receive(FIRST, CAPTAIN, "long", "x" * copies.MAX_MESSAGE_BYTES)
        self.assertEqual(rule_round(server), ["class=copy-refused count=1"])
        self.assertEqual(server.deliveries, [])
        self.assertEqual(server.mail, {})

    def test_a_rule_answer_for_another_recipient_or_shape_is_an_error_and_keeps_the_original(self):
        server = StandinStalwart()
        original = server.receive(FIRST, CAPTAIN, "status", "words")
        answers = (
            {"to": "bot-a", "subject": "status", "body": "words"},
            {"to": "captain", "subject": "status", "body": "words"},
            {"to": "bot-c", "subject": None, "body": "words"},
            ["bot-c", "status", "words"],
        )
        for answer in answers:
            with self.subTest(answer=answer), mock.patch.object(copies, "copy_of", lambda email, rule, answer=answer: answer):
                self.assertEqual(rule_round(server), ["class=copy-error count=1"])
        self.assertEqual(server.deliveries, [])
        self.assertEqual(server.held("inbox"), [original])

    def test_one_copy_rule_is_built_from_the_block_with_the_door_script_pairs(self):
        self.assertEqual(
            copier.copy_rule(BLOCK),
            copies.CopyConfig(
                destination="bot-c",
                copier="qd-copier",
                captain="captain",
                pairs=(("bot-a", "captain"), ("bot-b", "captain"), ("captain", "bot-a"), ("captain", "bot-b")),
                captain_side=True,
                domain=DOMAIN,
            ),
        )
        for captain_side in (True, False):
            with self.subTest(captain_side=captain_side):
                block = {**BLOCK, "captain_side": captain_side}
                self.assertEqual(copier.copy_rule(block).pairs, door_pairs(block))
                self.assertEqual(copier.copy_rule(block).captain_side, captain_side)
        self.assertEqual(
            copier.copy_rule({**BLOCK, "captain_side": False}).pairs,
            (("bot-a", "captain"), ("bot-b", "captain")),
        )

    def test_account_name_grammar_matches_the_door_policy(self):
        names = (
            "bot-a",
            "first.last",
            "a" * 64,
            "a" * 65,
            ".first",
            "-first",
            "First",
            "first_last",
            "",
        )
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(
                    bool(door_policy.ACCOUNT_NAME.fullmatch(name)),
                    copies.valid_name(name),
                )


class ServiceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.config = self.folder / "copier.json"
        self.config.write_text(json.dumps({"format": 1, "session": SESSION, "copies": BLOCK}), encoding="utf-8")
        self.credentials = self.folder / "credentials"
        self.credentials.mkdir(mode=0o700)
        key = self.credentials / "qd-copier-key"
        key.write_bytes(KEY + b"\n")
        key.chmod(0o600)

    def run_main(self, argv, environ, server):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = copier.main(argv, environ=environ, transport=server)
        return code, output.getvalue().splitlines()

    def test_the_expiry_service_reads_the_key_once_from_the_credentials_directory(self):
        server = StandinStalwart()
        server.receive(FIRST, CAPTAIN, "old", "words", timedelta(minutes=11))
        code, lines = self.run_main(
            ["--config", str(self.config), "--expire"],
            {"CREDENTIALS_DIRECTORY": str(self.credentials)},
            server,
        )
        self.assertEqual((code, lines), (0, ["class=copy-expired count=1"]))
        self.assertEqual(server.mail, {})
        self.assertNotIn(KEY.decode(), "\n".join(lines))

    def test_a_missing_or_linked_key_refuses_to_start(self):
        server = StandinStalwart()
        for environ in ({}, {"CREDENTIALS_DIRECTORY": str(self.folder)}):
            with self.subTest(environ=sorted(environ)):
                code, lines = self.run_main(["--config", str(self.config), "--expire"], environ, server)
                self.assertEqual((code, lines), (2, ["class=copy-start-refused count=1"]))
        linked = self.folder / "linked"
        linked.mkdir()
        (linked / "qd-copier-key").symlink_to(self.credentials / "qd-copier-key")
        code, lines = self.run_main(
            ["--config", str(self.config), "--expire"],
            {"CREDENTIALS_DIRECTORY": str(linked)},
            server,
        )
        self.assertEqual((code, lines), (2, ["class=copy-start-refused count=1"]))

    def assert_the_block_and_identity_start(self):
        server = StandinStalwart()
        server.receive(FIRST, CAPTAIN, "old", "words", timedelta(minutes=11))
        code, lines = self.run_main(
            ["--config", str(self.config), "--expire"],
            {"CREDENTIALS_DIRECTORY": str(self.credentials)},
            server,
        )
        self.assertEqual((code, lines), (0, ["class=copy-expired count=1"]))

    def assert_start_refused_and_nothing_touched(self, server):
        old = server.receive(FIRST, CAPTAIN, "old", "words", timedelta(minutes=11))
        held = copy.deepcopy(server.mail)
        code, lines = self.run_main(
            ["--config", str(self.config), "--expire"],
            {"CREDENTIALS_DIRECTORY": str(self.credentials)},
            server,
        )
        self.assertEqual((code, lines), (2, ["class=copy-start-refused count=1"]))
        self.assertIn(old, server.mail)
        self.assertEqual(server.mail, held)
        self.assertEqual(server.deliveries, [])

    def test_a_missing_or_bad_copies_block_refuses_to_start(self):
        self.assert_the_block_and_identity_start()
        for config in (
            {"format": 1, "session": SESSION},
            {"format": 1, "session": SESSION, "reader": "bot-c"},
            {"format": 1, "session": SESSION, "copies": BLOCK, "to": "bot-a"},
            {"format": 1, "session": "http://mail.example.test/.well-known/jmap", "copies": BLOCK},
            {"format": 1, "session": SESSION, "copies": {**BLOCK, "reader": READER}},
            {"format": 1, "session": SESSION, "copies": {**BLOCK, "reader": "bot-a"}},
            {"format": 1, "session": SESSION, "copies": {key: value for key, value in BLOCK.items() if key != "copier"}},
            {"format": 1, "session": SESSION, "copies": {**BLOCK, "cc": "bot-a"}},
            {"format": 1, "session": SESSION, "copies": {**BLOCK, "captain_side": "yes"}},
            {"format": 1, "session": SESSION, "copies": {**BLOCK, "mail_domain": "example..test"}},
            {"format": 1, "session": SESSION, "copies": {**BLOCK, "first_bot": ".bot-a"}},
            {"format": 1, "session": SESSION, "copies": {**BLOCK, "first_bot": "Bot-a"}},
        ):
            with self.subTest(config=config):
                self.config.write_text(json.dumps(config), encoding="utf-8")
                self.assert_start_refused_and_nothing_touched(StandinStalwart())

    def test_a_key_whose_identity_is_not_the_blocks_copier_refuses_to_start(self):
        self.assert_the_block_and_identity_start()
        for identity in (FIRST, "qd-copier@other.test", "copier@example.test"):
            with self.subTest(identity=identity):
                server = StandinStalwart()
                server.identity_email = identity
                self.assert_start_refused_and_nothing_touched(server)

    def test_the_service_entry_sends_one_pair_message_through_the_real_copy_rule(self):
        start = [line for line in unit_lines("qd-copier.service") if line.startswith("ExecStart=")]
        self.assertEqual(len(start), 1)
        words = start[0].removeprefix("ExecStart=").split()
        self.assertEqual(words[:4], ["/usr/bin/python3", "-B", "-m", "copier"])
        argv = words[4:]
        self.assertEqual(argv, ["--config", "/etc/quarterdeck/copier/copier.json"])
        argv[1] = str(self.config)
        credential = [line for line in unit_lines("qd-copier.service") if line.startswith("LoadCredential=")]
        self.assertEqual([line.removeprefix("LoadCredential=").split(":")[0] for line in credential], [copier.KEY_FILE])
        server = StandinStalwart()
        original = server.receive(FIRST, CAPTAIN, "status", "plain words")
        sent_at = server.mail[original]["receivedAt"]

        def stop(seconds):
            raise StopLoop()

        output = io.StringIO()
        with mock.patch.object(copier.time, "sleep", stop), contextlib.redirect_stdout(output):
            with self.assertRaises(StopLoop):
                copier.main(argv, environ={"CREDENTIALS_DIRECTORY": str(self.credentials)}, transport=server)
        self.assertEqual(len(server.deliveries), 1)
        delivery = server.deliveries[0]
        self.assertEqual(delivery["rcptTo"], [READER])
        self.assertEqual(delivery["email"]["to"], [{"email": READER}])
        self.assertEqual(delivery["email"]["subject"], "COPY: bot-a to captain: status")
        self.assertEqual(delivered_text(delivery), f"From: bot-a\nTo: captain\nSent: {sent_at}\n\nplain words")
        self.assertEqual(server.mail, {})
        self.assertIn("class=copy-sent count=1", output.getvalue().splitlines())

    def test_a_door_valid_dotted_captain_block_copies_and_expires_end_to_end(self):
        dotted_captain = "first.last"
        dotted_address = f"{dotted_captain}@{DOMAIN}"
        block = {**BLOCK, "captain": dotted_captain}
        rendered = door_policy.render_copy_script(block)
        self.assertEqual(rendered["name"], door_policy.COPY_SCRIPT_NAME)
        self.config.write_text(json.dumps({"format": 1, "session": SESSION, "copies": block}), encoding="utf-8")
        start = [line for line in unit_lines("qd-copier.service") if line.startswith("ExecStart=")]
        self.assertEqual(len(start), 1)
        words = start[0].removeprefix("ExecStart=").split()
        self.assertEqual(words[:4], ["/usr/bin/python3", "-B", "-m", "copier"])
        argv = words[4:]
        self.assertEqual(argv, ["--config", "/etc/quarterdeck/copier/copier.json"])
        argv[1] = str(self.config)
        server = StandinStalwart()
        dotted_chat_id = qd_jmap.message_id(dotted_captain, "chat-dotted", DOMAIN)
        original = server.receive(FIRST, dotted_address, f"Re: {dotted_chat_id}", f"see {dotted_chat_id} now")
        sent_at = server.mail[original]["receivedAt"]

        def stop(seconds):
            raise StopLoop()

        output = io.StringIO()
        stopped = False
        code = None
        with mock.patch.object(copier.time, "sleep", stop), contextlib.redirect_stdout(output):
            try:
                code = copier.main(argv, environ={"CREDENTIALS_DIRECTORY": str(self.credentials)}, transport=server)
            except StopLoop:
                stopped = True
        self.assertTrue(stopped, f"copier.main exited {code}: {output.getvalue().splitlines()}")
        self.assertEqual(len(server.deliveries), 1)
        delivery = server.deliveries[0]
        self.assertEqual(delivery["rcptTo"], [READER])
        self.assertEqual(delivery["email"]["to"], [{"email": READER}])
        self.assertEqual(delivery["email"]["subject"], "COPY: bot-a to first.last: Re: [id removed]")
        self.assertEqual(
            delivered_text(delivery),
            f"From: bot-a\nTo: first.last\nSent: {sent_at}\n\nsee [id removed] now",
        )
        self.assertNotIn(dotted_chat_id, json.dumps(delivery["email"]))
        self.assertNotIn(dotted_captain, delivery["email"]["subject"].removeprefix("COPY: bot-a to first.last:"))
        self.assertEqual(server.mail, {})
        self.assertIn("class=copy-sent count=1", output.getvalue().splitlines())
        expire_start = [line for line in unit_lines("qd-copier-expire.service") if line.startswith("ExecStart=")]
        self.assertEqual(len(expire_start), 1)
        expire_words = expire_start[0].removeprefix("ExecStart=").split()
        self.assertEqual(expire_words[:4], ["/usr/bin/python3", "-B", "-m", "copier"])
        expire_argv = expire_words[4:]
        self.assertEqual(expire_argv, ["--config", "/etc/quarterdeck/copier/copier.json", "--expire"])
        expire_argv[1] = str(self.config)
        expire_server = StandinStalwart()
        old = expire_server.receive(FIRST, dotted_address, "old", "words", timedelta(minutes=11))
        expire_code, expire_lines = self.run_main(
            expire_argv,
            {"CREDENTIALS_DIRECTORY": str(self.credentials)},
            expire_server,
        )
        self.assertEqual((expire_code, expire_lines), (0, ["class=copy-expired count=1"]))
        self.assertNotIn(old, expire_server.mail)
        self.assertEqual(expire_server.mail, {})
        self.assertEqual(expire_server.deliveries, [])
        try:
            rule = copier.copy_rule(block)
        except copies.Refused as refused:
            self.fail(f"copy_rule refused a door-valid dotted block: {refused.kind}")
        self.assertEqual(rule.pairs, door_pairs(block))

    def test_the_loop_runs_rounds_until_stopped(self):
        server = StandinStalwart()
        server.receive(FIRST, CAPTAIN, "status", "words")
        journal = Journal()
        naps = []

        def nap(seconds):
            naps.append(seconds)
            if len(naps) == 2:
                raise Crash()
            server.receive(FIRST, CAPTAIN, "second", "words")

        with self.assertRaises(Crash):
            copier.serve(mailbox(server), copy_of, journal, lambda: NOW, nap)
        self.assertEqual(naps, [copier.ROUND_SECONDS, copier.ROUND_SECONDS])
        self.assertEqual(journal.lines, ["class=copy-sent count=1", "class=copy-sent count=1"])
        self.assertEqual(len(server.deliveries), 2)


def read_unit(name):
    return (ROOT / name).read_text(encoding="utf-8")


def unit_lines(name):
    return [line for line in read_unit(name).splitlines() if line]


class UnitTests(unittest.TestCase):
    def test_the_service_runs_as_qd_copier_with_the_sender_sandbox(self):
        lines = unit_lines("qd-copier.service")
        self.assertIn("User=qd-copier", lines)
        self.assertIn("Group=qd-copier", lines)
        self.assertFalse([line for line in lines if line.startswith(("User=root", "Group=root"))])
        self.assertIn("LoadCredential=qd-copier-key:/etc/quarterdeck/secrets/copier/qd-copier-key", lines)
        self.assertIn("Restart=on-failure", lines)
        for setting in SANDBOX:
            with self.subTest(setting=setting):
                self.assertIn(setting, lines)
        self.assertIn("ExecStart=/usr/bin/python3 -B -m copier --config /etc/quarterdeck/copier/copier.json", lines)

    def test_the_expiry_unit_pair_uses_the_same_key_and_sandbox_every_two_minutes(self):
        service = unit_lines("qd-copier-expire.service")
        timer = unit_lines("qd-copier-expire.timer")
        main = unit_lines("qd-copier.service")
        shared = [line for line in main if line.startswith(("User=", "Group=", "LoadCredential=", "WorkingDirectory="))]
        shared += [line for line in main if line in SANDBOX or line.startswith(("RestrictAddressFamilies=", "SocketBindDeny=", "InaccessiblePaths="))]
        for line in shared:
            with self.subTest(line=line):
                self.assertIn(line, service)
        self.assertIn("Type=oneshot", service)
        self.assertIn(
            "ExecStart=/usr/bin/python3 -B -m copier --config /etc/quarterdeck/copier/copier.json --expire",
            service,
        )
        self.assertIn("OnUnitActiveSec=2min", timer)
        self.assertIn("Unit=qd-copier-expire.service", timer)
        self.assertIn("WantedBy=timers.target", timer)


if __name__ == "__main__":
    unittest.main(verbosity=2)
