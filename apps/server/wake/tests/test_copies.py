import hashlib
import importlib
import json
import re
import unittest
import warnings
from pathlib import Path

DOOR_POLICY = Path(__file__).resolve().parents[2] / "door" / "door-policy.json"
HEADER_ALLOWANCE = 2048
SENT = "2026-11-29T11:00:00Z"
HEX_A = "0123456789abcdef0123456789abcdef"
HEX_B = "fedcba9876543210fedcba9876543210"
HEX_C = "aaaaaaaabbbbbbbbccccccccdddddddd"
QD_ID = f"qd.{HEX_A}.bot-a@example.test"
BARE_ID = f"{HEX_B}@example.test"
CLIENT_ID = "client-7f3a9c1e"
QUOTE_ID = f"qd.{HEX_C}.bot-c@example.test"
NOTICE = "[{count} parts not copied: not plain text]"
BOUNDED_RUN = re.compile(r"(?<![^\W_])[0-9a-fA-F]{32}(?![^\W_])")


def load():
    return importlib.import_module("copies")


def email(sender="bot-a", recipient="bot-b", subject="Plan", text="hello", received=SENT, **more):
    message = {
        "from": [{"email": f"{sender}@example.test"}],
        "to": [{"email": f"{recipient}@example.test"}],
        "subject": subject,
        "receivedAt": received,
        "textBody": [{"partId": "1", "type": "text/plain"}],
        "bodyValues": {"1": {"value": text}},
    }
    message.update(more)
    return message


def chat(text, quote=None, client=CLIENT_ID, fresh=True, bot="bot-a"):
    document = {"qd": "chat/1", "bot": bot, "text": text, "clientId": client, "fresh": fresh}
    if quote is not None:
        document["quote"] = quote
    return json.dumps(document, separators=(",", ":"), ensure_ascii=False)


def policy_message_size():
    found = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "maxMessageSize" and isinstance(value, int):
                    found.append(value)
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(json.loads(DOOR_POLICY.read_text()))
    if len(found) != 1:
        raise AssertionError("the door policy must name one message size")
    return found[0]


def size_of(result):
    return len(result["subject"].encode()) + len(result["body"].encode())


def setUpModule():
    warnings.filterwarnings("ignore", message="unclosed database", category=ResourceWarning)


class CopyRules(unittest.TestCase):
    def setUp(self):
        self.copies = load()
        self.config = self.copies.CopyConfig(
            destination="bot-d",
            copier="bot-e",
            pairs=(("bot-a", "bot-b"), ("bot-b", "bot-a"), ("bot-a", "captain"), ("captain", "bot-a")),
            captain="captain",
        )

    def copy(self, message, config=None):
        return self.copies.copy_of(message, config or self.config)

    def refused(self, message, kind):
        with self.assertRaises(self.copies.Refused) as caught:
            self.copy(message)
        self.assertEqual(caught.exception.kind, kind)

    def assert_clean(self, result):
        flat = json.dumps(result)
        for value in (HEX_A, HEX_B, HEX_C, QD_ID, BARE_ID, QUOTE_ID, CLIENT_ID, "clientId"):
            self.assertNotIn(value, flat)
            self.assertNotIn(value.upper(), flat)
        self.assertIsNone(BOUNDED_RUN.search(flat))

    def test_each_configured_pair_is_copied_with_fixed_subject_and_header_lines(self):
        pairs = (("bot-a", "captain"), ("bot-b", "captain"), ("captain", "bot-a"), ("captain", "bot-b"))
        config = self.copies.CopyConfig(destination="bot-d", copier="bot-e", captain="captain", pairs=pairs)
        for sender, recipient in pairs:
            with self.subTest(sender=sender, recipient=recipient):
                result = self.copy(email(sender, recipient, "Plan", "line one\nline two"), config)
                self.assertEqual(
                    result,
                    {
                        "to": "bot-d",
                        "subject": f"COPY: {sender} to {recipient}: Plan",
                        "body": f"From: {sender}\nTo: {recipient}\nSent: {SENT}\n\nline one\nline two",
                    },
                )

    def test_no_config_no_copy(self):
        for missing in (None, {}, "config", (), object()):
            with self.subTest(config=missing):
                with self.assertRaises(self.copies.Refused) as caught:
                    self.copies.copy_of(email(), missing)
                self.assertEqual(caught.exception.kind, "no-config")

    def test_a_config_with_a_missing_pair_or_name_is_refused_before_any_copy(self):
        whole = {"destination": "bot-d", "copier": "bot-e", "captain": "captain", "pairs": (("bot-a", "bot-b"),)}
        self.assertEqual(self.copies.CopyConfig(**whole).pairs, (("bot-a", "bot-b"),))
        for key in whole:
            with self.subTest(missing=key):
                with self.assertRaises(self.copies.Refused) as caught:
                    self.copies.CopyConfig(**{name: value for name, value in whole.items() if name != key})
                self.assertEqual(caught.exception.kind, "no-config")
        for key, value in (("destination", ""), ("copier", "Bad Name"), ("captain", 5), ("pairs", ()), ("pairs", (("bot-a",),)), ("pairs", (("bot-a", "BAD"),)), ("pairs", "bot-a"), ("pairs", (("bot-a", "bot-b", "bot-c"),))):
            with self.subTest(key=key, value=value):
                with self.assertRaises(self.copies.Refused) as caught:
                    self.copies.CopyConfig(**{**whole, key: value})
                self.assertEqual(caught.exception.kind, "no-config")

    def test_a_config_read_from_a_mapping_refuses_unknown_and_missing_keys(self):
        whole = {"destination": "bot-d", "copier": "bot-e", "captain": "captain", "pairs": [["bot-a", "bot-b"]]}
        self.assertEqual(self.copies.CopyConfig.from_mapping(whole).pairs, (("bot-a", "bot-b"),))
        for bad in ({}, {**whole, "extra": 1}, {"destination": "bot-d"}, "text", None, [whole]):
            with self.subTest(bad=bad):
                with self.assertRaises(self.copies.Refused) as caught:
                    self.copies.CopyConfig.from_mapping(bad)
                self.assertEqual(caught.exception.kind, "no-config")

    def test_the_module_holds_no_default_names_or_pairs(self):
        self.assertFalse(hasattr(self.copies, "DEFAULT_PAIRS"))
        fields = self.copies.CopyConfig.__dataclass_fields__
        for key in ("destination", "copier", "captain"):
            self.assertEqual(fields[key].default, "")
        self.assertEqual(fields["pairs"].default, ())

    def test_captain_side_off_stops_only_the_captains_own_messages(self):
        config = self.copies.CopyConfig(destination="bot-d", copier="bot-e", pairs=self.config.pairs, captain="captain", captain_side=False)
        self.assertIsNone(self.copy(email("captain", "bot-a"), config))
        self.assertIsNotNone(self.copy(email("bot-a", "captain"), config))
        self.assertIsNotNone(self.copy(email("bot-a", "bot-b"), config))
        self.assertIsNotNone(self.copy(email("captain", "bot-a"), self.config))

    def test_mail_outside_the_pairs_is_not_copied(self):
        for sender, recipient in (("bot-a", "bot-c"), ("bot-c", "bot-a"), ("bot-c", "captain"), ("captain", "bot-c"), ("bot-a", "bot-a")):
            with self.subTest(sender=sender, recipient=recipient):
                self.assertIsNone(self.copy(email(sender, recipient)))
        self.assertIsNotNone(self.copy(email("bot-a", "bot-b")))

    def test_mail_from_a_foreign_domain_is_not_copied_when_a_domain_is_set(self):
        config = self.copies.CopyConfig(destination="bot-d", copier="bot-e", captain="captain", pairs=self.config.pairs, domain="example.test")
        foreign = email()
        foreign["from"] = [{"email": "bot-a@example.com"}]
        self.assertIsNone(self.copy(foreign, config))
        self.assertIsNotNone(self.copy(email(), config))
        self.assertIsNotNone(self.copy(foreign))

    def test_sender_with_more_than_one_address_is_not_copied(self):
        two = email()
        two["from"] = [{"email": "bot-a@example.test"}, {"email": "bot-b@example.test"}]
        self.assertIsNone(self.copy(two))
        same_twice = email()
        same_twice["from"] = [{"email": "bot-a@example.test"}, {"email": "bot-a@example.test"}]
        self.assertIsNone(self.copy(same_twice))
        self.assertIsNotNone(self.copy(email()))

    def test_recipient_list_with_more_than_one_address_is_not_copied(self):
        two = email()
        two["to"] = [{"email": "bot-b@example.test"}, {"email": "bot-c@example.test"}]
        self.assertIsNone(self.copy(two))
        self.assertIsNotNone(self.copy(email()))

    def test_malformed_address_lists_are_not_copied(self):
        for field, value in (("from", []), ("from", None), ("from", "bot-a@example.test"), ("from", [{"name": "x"}]), ("from", [{"email": 5}]), ("from", [{"email": "no-at-sign"}]), ("to", []), ("to", [{"email": "@example.test"}])):
            with self.subTest(field=field, value=value):
                broken = email()
                broken[field] = value
                self.assertIsNone(self.copy(broken))

    def test_destination_mail_is_never_copied(self):
        config = self.copies.CopyConfig(destination="bot-d", copier="bot-e", captain="captain", pairs=self.config.pairs + (("bot-d", "bot-a"), ("bot-a", "bot-d"), ("bot-d", "captain")))
        self.assertIsNone(self.copy(email("bot-d", "bot-a"), config))
        self.assertIsNone(self.copy(email("bot-a", "bot-d"), config))
        self.assertIsNone(self.copy(email("bot-d", "captain"), config))
        self.assertIsNotNone(self.copy(email("bot-a", "bot-b"), config))

    def test_copier_mail_is_never_copied(self):
        config = self.copies.CopyConfig(destination="bot-d", copier="bot-e", captain="captain", pairs=self.config.pairs + (("bot-e", "bot-a"), ("bot-a", "bot-e"), ("bot-e", "bot-d")))
        self.assertIsNone(self.copy(email("bot-e", "bot-a"), config))
        self.assertIsNone(self.copy(email("bot-a", "bot-e"), config))
        self.assertIsNone(self.copy(email("bot-e", "bot-d"), config))
        self.assertIsNotNone(self.copy(email("bot-a", "bot-b"), config))

    def test_a_copy_fed_back_as_mail_is_never_copied_again(self):
        made = self.copy(email("bot-a", "bot-b", "Plan", "hello"))
        self.assertIsNotNone(made)
        config = self.copies.CopyConfig(destination="bot-d", copier="bot-e", captain="captain", pairs=self.config.pairs + (("bot-e", "bot-d"), ("bot-d", "bot-a")))
        delivered = email("bot-e", "bot-d", made["subject"], made["body"])
        self.assertIsNone(self.copy(delivered, config))
        reply = email("bot-d", "bot-a", "Re: " + made["subject"], "ok")
        self.assertIsNone(self.copy(reply, config))

    def test_chat_document_gives_only_text_and_the_quote_text(self):
        body = chat("Please send the plan", quote={"id": QUOTE_ID, "text": "the plan is due"})
        result = self.copy(email("captain", "bot-a", "CHAT: bot-a", body))
        self.assertEqual(result["body"], f"From: captain\nTo: bot-a\nSent: {SENT}\n\nPlease send the plan\n\nQuoting: the plan is due")
        for leaked in (CLIENT_ID, QUOTE_ID, "clientId", "fresh", "chat/1", '"bot"', '"qd"'):
            with self.subTest(leaked=leaked):
                self.assertNotIn(leaked, result["body"])
                self.assertNotIn(leaked, result["subject"])
        self.assert_clean(result)

    def test_chat_document_without_a_quote_or_with_a_card_quote_has_no_quoting_line(self):
        for quote in (None, {"cardId": "card-1", "version": 3}, "plain string", 7):
            with self.subTest(quote=quote):
                result = self.copy(email("captain", "bot-a", "CHAT: bot-a", chat("go ahead", quote=quote)))
                self.assertEqual(result["body"], f"From: captain\nTo: bot-a\nSent: {SENT}\n\ngo ahead")
                self.assertNotIn("card-1", result["body"])

    def test_chat_text_keeps_unicode_and_lines_exactly(self):
        result = self.copy(email("captain", "bot-a", "CHAT: bot-a", chat("caf\u00e9 \u2603\n\nsecond paragraph")))
        self.assertTrue(result["body"].endswith("\n\ncaf\u00e9 \u2603\n\nsecond paragraph"))

    def test_malformed_chat_document_is_refused_not_copied_whole(self):
        for text in (5, None, ["a"]):
            with self.subTest(text=text):
                body = json.dumps({"qd": "chat/1", "bot": "bot-a", "text": text, "clientId": CLIENT_ID, "fresh": False})
                self.refused(email("captain", "bot-a", "CHAT: bot-a", body), "bad-chat")
        missing = json.dumps({"qd": "chat/1", "bot": "bot-a", "clientId": CLIENT_ID})
        self.refused(email("captain", "bot-a", "CHAT: bot-a", missing), "bad-chat")

    def test_other_bodies_are_copied_word_for_word(self):
        for body in (
            "plain words\nsecond line\n\nthird after a blank",
            "caf\u00e9 \u2603 and <angle> & {braces}",
            '{"a":1,"text":"not a chat"}',
            '["chat/1"]',
            '{"qd":"other"}',
            "",
        ):
            with self.subTest(body=body):
                result = self.copy(email("bot-a", "bot-b", "Plan", body))
                self.assertEqual(result["body"], f"From: bot-a\nTo: bot-b\nSent: {SENT}\n\n{body}")

    def test_a_body_that_looks_like_a_chat_document_but_is_not_one_is_refused(self):
        for body in (
            '{"qd":"chat/1","text":"see ' + QD_ID + '"',
            '{"qd": "chat/1", "text": ["not closed"',
            '{"qd":"chat/2","text":"other version","clientId":"x"}',
            "the clientId is client-7f3a9c1e",
            '[{"qd":"chat/1","text":"wrapped","clientId":"x"}]',
            'prefix {"qd":"chat/1","text":"hi"}',
        ):
            with self.subTest(body=body):
                self.refused(email("bot-a", "bot-b", "Plan", body), "chat-like")

    def test_carriage_returns_are_folded_like_the_mail_gateway(self):
        result = self.copy(email("bot-a", "bot-b", "Plan", "one\r\ntwo\r\n"))
        self.assertEqual(result["body"], f"From: bot-a\nTo: bot-b\nSent: {SENT}\n\none\ntwo\n")

    def test_several_text_parts_join_in_order(self):
        message = email()
        message["textBody"] = [{"partId": "2", "type": "text/plain"}, {"partId": "1", "type": "text/plain"}, {"partId": "9", "type": "text/plain"}]
        message["bodyValues"] = {"1": {"value": "second"}, "2": {"value": "first"}}
        self.assertEqual(self.copy(message)["body"], f"From: bot-a\nTo: bot-b\nSent: {SENT}\n\nfirst\nsecond")

    def test_quarterdeck_message_ids_in_the_text_are_replaced(self):
        cases = (
            (f"see {QD_ID} for that", "see [id removed] for that"),
            (f"<{QD_ID}>", "<[id removed]>"),
            (f"ends a sentence {QD_ID}.", "ends a sentence [id removed]."),
            (f"bare {BARE_ID} too", "bare [id removed] too"),
            (f"both {QD_ID} and {BARE_ID} and {QD_ID}", "both [id removed] and [id removed] and [id removed]"),
            (QD_ID.upper(), "[id removed]"),
            (f"line\n{QD_ID}\nnext", "line\n[id removed]\nnext"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                result = self.copy(email(text=text))
                self.assertEqual(result["body"].split("\n\n", 1)[1], expected)
                self.assert_clean(result)

    def test_a_bare_32_hex_run_is_removed_and_other_runs_stay(self):
        cases = (
            (f"id {HEX_A} end", "id [id removed] end"),
            (HEX_A.upper(), "[id removed]"),
            (f"({HEX_A})", "([id removed])"),
            (f"ref_{HEX_A}_x", "ref_[id removed]_x"),
            (f"{HEX_A}.", "[id removed]."),
            (f"x{HEX_A}", f"x{HEX_A}"),
            (f"{HEX_A}x", f"{HEX_A}x"),
            (f"7{HEX_A}", f"7{HEX_A}"),
            (HEX_A + "0", HEX_A + "0"),
            (HEX_A[:31], HEX_A[:31]),
            (f"{HEX_A}\u00e9", f"{HEX_A}\u00e9"),
            (f"qd.{HEX_A}.bot-a", "qd.[id removed].bot-a"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.copy(email(text=text))["body"].split("\n\n", 1)[1], expected)

    def test_other_lookalikes_stay(self):
        text = f"qd.abc.bot-a@example.test {HEX_A[:31]}@example.test {HEX_A[:31]} and qd.{HEX_A[:31]}"
        self.assertEqual(self.copy(email(text=text))["body"].split("\n\n", 1)[1], text)

    def test_an_id_in_the_subject_is_removed(self):
        for subject, expected in ((f"Re: {QD_ID}", "Re: [id removed]"), (f"see {BARE_ID}", "see [id removed]"), (f"ref {HEX_C}", "ref [id removed]"), (f"line\n{HEX_A}\r\nend", "line [id removed] end")):
            with self.subTest(subject=subject):
                result = self.copy(email(subject=subject))
                self.assertEqual(result["subject"], f"COPY: bot-a to bot-b: {expected}")
                self.assert_clean(result)

    def test_an_id_in_each_of_two_text_parts_is_removed(self):
        message = email()
        message["textBody"] = [{"partId": "1", "type": "text/plain"}, {"partId": "2", "type": "text/plain"}]
        message["bodyValues"] = {"1": {"value": f"first {QD_ID}"}, "2": {"value": f"second {HEX_B}"}}
        result = self.copy(message)
        self.assertEqual(result["body"].split("\n\n", 1)[1], "first [id removed]\nsecond [id removed]")
        self.assert_clean(result)

    def test_an_id_cannot_survive_by_splitting_across_two_parts(self):
        message = email()
        message["textBody"] = [{"partId": "1", "type": "text/plain"}, {"partId": "2", "type": "text/plain"}]
        message["bodyValues"] = {"1": {"value": HEX_A[:16]}, "2": {"value": HEX_A[16:]}}
        self.assert_clean(self.copy(message))

    def test_ids_in_the_chat_text_and_in_the_quote_text_are_removed(self):
        body = chat(f"see {QD_ID} and {HEX_C}", quote={"id": QUOTE_ID, "text": f"was {BARE_ID} and {HEX_A}"})
        result = self.copy(email("captain", "bot-a", f"Re: {QD_ID}", body))
        self.assertEqual(result["subject"], "COPY: captain to bot-a: Re: [id removed]")
        self.assertTrue(result["body"].endswith("see [id removed] and [id removed]\n\nQuoting: was [id removed] and [id removed]"))
        self.assert_clean(result)

    def test_output_has_no_header_keys_and_no_input_identifiers(self):
        message = email(
            text="plain",
            id="email-id-4471",
            messageId=[f"<{QD_ID}>"],
            inReplyTo=["<reply-target-5523@example.test>"],
            references=["<older-thread-9918@example.test>"],
            threadId="thread-id-3360",
        )
        result = self.copy(message)
        self.assertEqual(sorted(result), ["body", "subject", "to"])
        flat = json.dumps(result)
        for value in ("email-id-4471", HEX_A, "reply-target-5523", "older-thread-9918", "thread-id-3360", "messageId", "inReplyTo", "references"):
            with self.subTest(value=value):
                self.assertNotIn(value, flat)

    def test_an_html_only_mail_gives_only_the_fixed_line(self):
        message = email()
        message["textBody"] = [{"partId": "1", "type": "text/html"}]
        message["bodyValues"] = {"1": {"value": f"<p>secret {QD_ID} markup</p>"}}
        result = self.copy(message)
        self.assertEqual(result["body"], f"From: bot-a\nTo: bot-b\nSent: {SENT}\n\n" + NOTICE.format(count=1))
        self.assertNotIn("secret", json.dumps(result))
        self.assert_clean(result)

    def test_only_plain_parts_are_copied_and_the_rest_are_counted(self):
        message = email()
        message["textBody"] = [{"partId": "1", "type": "text/plain"}, {"partId": "2", "type": "text/html"}, {"partId": "3", "type": "text/html"}]
        message["bodyValues"] = {"1": {"value": "hello"}, "2": {"value": "<b>one</b>"}, "3": {"value": "<i>two</i>"}}
        self.assertEqual(self.copy(message)["body"].split("\n\n", 1)[1], "hello\n\n" + NOTICE.format(count=2))
        message["attachments"] = [{"partId": "4", "type": "application/pdf"}]
        self.assertEqual(self.copy(message)["body"].split("\n\n", 1)[1], "hello\n\n" + NOTICE.format(count=3))
        self.assertNotIn("<b>", json.dumps(self.copy(message)))

    def test_a_part_without_a_type_or_with_another_type_is_not_copied(self):
        for part in ({"partId": "1"}, {"partId": "1", "type": ""}, {"partId": "1", "type": "text/calendar"}, {"partId": "1", "type": 7}):
            with self.subTest(part=part):
                message = email()
                message["textBody"] = [part]
                self.assertEqual(self.copy(message)["body"].split("\n\n", 1)[1], NOTICE.format(count=1))
        message = email()
        message["textBody"] = [{"partId": "1", "type": "TEXT/Plain"}]
        self.assertEqual(self.copy(message)["body"].split("\n\n", 1)[1], "hello")

    def test_the_size_limit_is_the_door_policy_message_size(self):
        self.assertEqual(self.copies.MAX_MESSAGE_BYTES, policy_message_size())

    def test_body_over_the_server_limit_is_refused_not_cut(self):
        limit = policy_message_size() - HEADER_ALLOWANCE
        fixed = len("COPY: bot-a to bot-b: S") + len(f"From: bot-a\nTo: bot-b\nSent: {SENT}\n\n")
        at_limit = self.copy(email(subject="S", text="x" * (limit - fixed)))
        self.assertEqual(size_of(at_limit), limit)
        self.refused(email(subject="S", text="x" * (limit - fixed + 1)), "too-large")

    def test_size_counts_bytes_not_characters(self):
        limit = policy_message_size() - HEADER_ALLOWANCE
        fixed = len("COPY: bot-a to bot-b: S") + len(f"From: bot-a\nTo: bot-b\nSent: {SENT}\n\n")
        characters = (limit - fixed) // 2 + 1
        self.refused(email(subject="S", text="\u00e9" * characters), "too-large")

    def test_the_count_covers_the_subject_the_fixed_lines_and_the_added_line(self):
        limit = policy_message_size() - HEADER_ALLOWANCE
        html = {"partId": "2", "type": "text/html"}

        def message(length, subject="S"):
            value = email(subject=subject, text="x" * length)
            value["textBody"].append(html)
            value["bodyValues"]["2"] = {"value": "<p>h</p>"}
            return value

        base = size_of(self.copy(message(1)))
        self.assertEqual(size_of(self.copy(message(1 + limit - base))), limit)
        self.refused(message(2 + limit - base), "too-large")
        longer = size_of(self.copy(message(1, subject="S" * 100)))
        self.assertEqual(size_of(self.copy(message(1 + limit - longer, subject="S" * 100))), limit)
        self.refused(message(2 + limit - longer, subject="S" * 100), "too-large")

    def test_a_truncated_body_value_is_refused(self):
        message = email()
        message["bodyValues"]["1"]["isTruncated"] = True
        self.refused(message, "too-large")
        message["bodyValues"]["1"]["isTruncated"] = False
        self.assertIsNotNone(self.copy(message))

    def test_a_bad_sent_time_is_not_copied(self):
        for received in (None, 5, "", "yesterday", f"{SENT}\nBcc: someone", "2026-11-29 11:00:00", "2026-11-29T11:00:00+00:00"):
            with self.subTest(received=received):
                broken = email()
                broken["receivedAt"] = received
                self.assertIsNone(self.copy(broken))
        fractional = self.copy(email(received="2026-11-29T11:00:00.250Z"))
        self.assertIn("Sent: 2026-11-29T11:00:00.250Z\n", fractional["body"])

    def test_the_subject_is_always_one_line(self):
        result = self.copy(email(subject="first\r\nsecond\nthird"))
        self.assertEqual(result["subject"], "COPY: bot-a to bot-b: first second third")
        self.assertNotIn("\n", result["subject"])
        self.assertNotIn("\r", result["subject"])

    def test_addresses_match_without_regard_to_case(self):
        message = email()
        message["from"] = [{"email": "Bot-A@Example.Test"}]
        message["to"] = [{"email": "BOT-B@example.test"}]
        result = self.copy(message)
        self.assertIsNotNone(result)
        self.assertEqual(result["subject"], "COPY: bot-a to bot-b: Plan")

    def test_dotted_and_64_character_chat_ids_and_accounts_round_trip(self):
        long_plain = "bot-" + "a" * 58 + "-z"
        long_dotted = "a." + "b" * 60 + ".z"
        self.assertEqual(len(long_plain), 64)
        self.assertEqual(len(long_dotted), 64)
        for sender in ("first.last", long_plain, long_dotted):
            with self.subTest(sender=sender):
                digest = hashlib.sha256(f"{sender}\0key-1".encode()).hexdigest()[:32]
                chat_id = f"qd.{digest}.{sender}@example.test"
                screened = self.copies.screen(f"see {chat_id} end")
                self.assertEqual(screened, "see [id removed] end")
                self.assertNotIn(digest, screened)
                self.assertNotIn(sender, screened)
                self.assertEqual(
                    self.copies.account_of([{"email": f"{sender}@example.test"}], "example.test"),
                    sender,
                )
                self.assertTrue(self.copies.valid_name(sender))

    def test_leading_dot_and_uppercase_names_are_refused(self):
        whole = {"destination": "bot-d", "copier": "bot-e", "captain": "captain", "pairs": (("bot-a", "bot-b"),)}
        for bad in (".first", "First", ".bot-a", "Bot-a"):
            with self.subTest(bad=bad):
                self.assertFalse(self.copies.valid_name(bad))
                for key in ("destination", "copier", "captain"):
                    with self.assertRaises(self.copies.Refused) as caught:
                        self.copies.CopyConfig(**{**whole, key: bad})
                    self.assertEqual(caught.exception.kind, "no-config")
                for pairs in (((bad, "bot-a"),), (("bot-a", bad),)):
                    with self.assertRaises(self.copies.Refused) as caught:
                        self.copies.CopyConfig(**{**whole, "pairs": pairs})
                    self.assertEqual(caught.exception.kind, "no-config")


if __name__ == "__main__":
    unittest.main()
