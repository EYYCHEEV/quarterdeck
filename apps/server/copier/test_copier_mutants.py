import contextlib
import re
import types
import unittest
from datetime import timedelta
from unittest import mock

import test_copier as cases

import copier
import copies


REAL_SEND = copier.JmapCopierMail.send_to_reader
REAL_INIT = copier.JmapCopierMail.__init__
REAL_READ_UNIT = cases.read_unit
REAL_COPY_PAIRS = copier.copy_pairs
REAL_COPY_OF = copies.copy_of
OLD_ACCOUNT = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
OLD_MESSAGE_ID = re.compile(
    r"qd\.[0-9a-f]{32}\.[a-z0-9][a-z0-9-]{0,62}@" + copies.DOMAIN + r"|[0-9a-f]{32}@" + copies.DOMAIN + r"|(?<![^\W_])[0-9a-f]{32}(?![^\W_])",
    re.IGNORECASE,
)
RENAMED = types.SimpleNamespace(CopyConfig=copies.CopyConfig, Refused=copies.Refused, make_copy=copies.copy_of)
SWAPPED = types.SimpleNamespace(
    CopyConfig=copies.CopyConfig,
    Refused=copies.Refused,
    copy_of=lambda message, config: REAL_COPY_OF(config, message),
)


class EveryName(tuple):
    def __contains__(self, item):
        return True


def send_twice(self, made, original_id):
    REAL_SEND(self, made, original_id)
    REAL_SEND(self, made, original_id)


def reader_is_the_sender(self, jmap, reader):
    REAL_INIT(self, jmap, reader)
    self.reader = cases.FIRST


def raw_text_copier(rule):
    def make_copy(email):
        part = email["textBody"][0]["partId"]
        return copier.Copy(subject=email["subject"], text=email["bodyValues"][part]["value"])

    return make_copy


def refused_as_error(rule):
    def make_copy(email):
        try:
            made = copies.copy_of(email, rule)
        except copies.Refused:
            raise ValueError("stand-in") from None
        return None if made is None else copier.Copy(subject=made["subject"], text=made["body"])

    return make_copy


def copier_without_the_to_check(rule):
    def make_copy(email):
        try:
            made = copies.copy_of(email, rule)
        except copies.Refused as refused:
            raise copier.Refusal(refused.kind) from None
        return None if made is None else copier.Copy(subject=made["subject"], text=made["body"])

    return make_copy


def captain_pairs_always(block):
    return REAL_COPY_PAIRS({**block, "captain_side": True})


def shape_only_block(block):
    roles = {"mail_domain", *copier.COPY_ROLES}
    return isinstance(block, dict) and roles <= set(block) <= roles | {"captain_side"}


def unit_changed(name, old, new):
    def read(unit):
        text = REAL_READ_UNIT(unit)
        return text.replace(old, new) if unit == name else text

    return mock.patch.object(cases, "read_unit", read)


COPY = "CopierTests.test_a_copy_goes_to_the_reader_and_the_original_is_destroyed"
CRASH_AFTER = "CopierTests.test_a_crash_after_the_keyword_never_sends_again"
UNITS = "UnitTests.test_the_service_runs_as_qd_copier_with_the_sender_sandbox"
EXPIRY_UNITS = "UnitTests.test_the_expiry_unit_pair_uses_the_same_key_and_sandbox_every_two_minutes"
MUTANTS = [
    ("original kept after the send", COPY, lambda: [
        mock.patch.object(copier.JmapCopierMail, "destroy", lambda self, ids: []),
    ]),
    ("refusal and None keep the original", "CopierTests.test_a_refusal_or_none_destroys_the_original_with_no_send", lambda: [
        mock.patch.object(copier, "FINISHED", copier.FINISHED - {"copy-refused", "copy-skipped"}),
    ]),
    ("send failure destroys the original", "CopierTests.test_a_send_failure_keeps_the_original_for_the_next_round", lambda: [
        mock.patch.object(copier, "FINISHED", copier.FINISHED | {"copy-send-failed"}),
    ]),
    ("reconcile removed", CRASH_AFTER, lambda: [
        mock.patch.object(copier, "already_sent", lambda email: False),
    ]),
    ("sent keyword never set", CRASH_AFTER, lambda: [
        mock.patch.object(copier.JmapCopierMail, "mark_sent", lambda self, original_id: None),
    ]),
    ("send repeated in one round", "CopierTests.test_a_crash_before_the_keyword_sends_at_most_once_more", lambda: [
        mock.patch.object(copier.JmapCopierMail, "send_to_reader", send_twice),
    ]),
    ("expiry ignores the age", "CopierTests.test_the_expiry_run_destroys_old_originals_with_the_loop_stopped", lambda: [
        mock.patch.object(copier, "EXPIRE_AGE", timedelta(0)),
    ]),
    ("expiry destroys in one oversized set", "CopierTests.test_the_expiry_run_destroys_old_originals_with_the_loop_stopped", lambda: [
        mock.patch.object(copier, "SET_LIMIT", 256),
    ]),
    ("backlog never journaled", "CopierTests.test_the_loop_journals_a_backlog_of_originals_older_than_two_minutes", lambda: [
        mock.patch.object(copier, "BACKLOG_AGE", timedelta(days=1)),
    ]),
    ("journal takes any class", "CopierTests.test_the_journal_holds_only_fixed_classes_and_counts", lambda: [
        mock.patch.object(copier, "JOURNAL_CLASSES", EveryName(copier.JOURNAL_CLASSES)),
    ]),
    ("copy addressed to the sender", "CopierTests.test_no_code_path_mails_anyone_but_the_reader", lambda: [
        mock.patch.object(copier.JmapCopierMail, "__init__", reader_is_the_sender),
    ]),
    ("key read through a link", "ServiceTests.test_a_missing_or_linked_key_refuses_to_start", lambda: [
        mock.patch.object(copier.os, "O_NOFOLLOW", 0),
    ]),
    ("copies block not checked", "ServiceTests.test_a_missing_or_bad_copies_block_refuses_to_start", lambda: [
        mock.patch.object(copier, "valid_block", shape_only_block),
    ]),
    ("key identity not checked", "ServiceTests.test_a_key_whose_identity_is_not_the_blocks_copier_refuses_to_start", lambda: [
        mock.patch.object(copier, "is_the_copier", lambda mail, block: True),
    ]),
    ("raw text passed through, no copy rule", "SeamTests.test_a_pair_mail_with_a_captain_chat_id_is_copied_with_the_id_removed", lambda: [
        mock.patch.object(copier, "rule_copier", raw_text_copier),
    ]),
    ("rule refusal mapped to an error", "SeamTests.test_a_chat_like_body_that_does_not_parse_is_refused_and_destroyed", lambda: [
        mock.patch.object(copier, "rule_copier", refused_as_error),
    ]),
    ("too-large refusal mapped to an error", "SeamTests.test_a_too_large_mail_is_refused_and_destroyed", lambda: [
        mock.patch.object(copier, "rule_copier", refused_as_error),
    ]),
    ("attachments not fetched", "SeamTests.test_html_parts_and_attachments_are_counted_not_copied", lambda: [
        mock.patch.object(copier, "PROPERTIES", [name for name in copier.PROPERTIES if name != "attachments"]),
    ]),
    ("captain pairs kept with captain_side off", "SeamTests.test_one_copy_rule_is_built_from_the_block_with_the_door_script_pairs", lambda: [
        mock.patch.object(copier, "copy_pairs", captain_pairs_always),
    ]),
    ("recipient check removed", "SeamTests.test_a_rule_answer_for_another_recipient_or_shape_is_an_error_and_keeps_the_original", lambda: [
        mock.patch.object(copier, "rule_copier", copier_without_the_to_check),
    ]),
    ("renamed call into copies", "ServiceTests.test_the_service_entry_sends_one_pair_message_through_the_real_copy_rule", lambda: [
        mock.patch.object(copier, "copies", RENAMED),
    ]),
    ("swapped arguments into copies", "ServiceTests.test_the_service_entry_sends_one_pair_message_through_the_real_copy_rule", lambda: [
        mock.patch.object(copier, "copies", SWAPPED),
    ]),
    ("raw block passed as the rule", "ServiceTests.test_the_service_entry_sends_one_pair_message_through_the_real_copy_rule", lambda: [
        mock.patch.object(copier, "copy_rule", lambda block: block),
    ]),
    ("rounds never run", "ServiceTests.test_the_loop_runs_rounds_until_stopped", lambda: [
        mock.patch.object(copier, "copy_round", lambda mail, make_copy, record, now: None),
    ]),
    ("service runs as root", UNITS, lambda: [
        unit_changed("qd-copier.service", "User=qd-copier", "User=root"),
    ]),
    ("service drops a sandbox line", UNITS, lambda: [
        unit_changed("qd-copier.service", "MemoryDenyWriteExecute=yes\n", ""),
    ]),
    ("expiry service drops the key", EXPIRY_UNITS, lambda: [
        unit_changed("qd-copier-expire.service", "LoadCredential=", "Environment=KEY="),
    ]),
    ("expiry service drops a sandbox line", EXPIRY_UNITS, lambda: [
        unit_changed("qd-copier-expire.service", "NoNewPrivileges=yes\n", ""),
    ]),
    ("expiry timer runs every ten minutes", EXPIRY_UNITS, lambda: [
        unit_changed("qd-copier-expire.timer", "OnUnitActiveSec=2min", "OnUnitActiveSec=10min"),
    ]),
    ("copy rule account grammar reverted to old rule", "ServiceTests.test_a_door_valid_dotted_captain_block_copies_and_expires_end_to_end", lambda: [
        mock.patch.object(copies, "ACCOUNT", OLD_ACCOUNT),
    ]),
    ("copy rule chat-id account part reverted to old rule", "ServiceTests.test_a_door_valid_dotted_captain_block_copies_and_expires_end_to_end", lambda: [
        mock.patch.object(copies, "MESSAGE_ID", OLD_MESSAGE_ID),
    ]),
    ("copy rule account grammar differs from door policy", "SeamTests.test_account_name_grammar_matches_the_door_policy", lambda: [
        mock.patch.object(copies, "ACCOUNT", OLD_ACCOUNT),
    ]),
]


def outcome(test_name, patches):
    result = unittest.TestResult()
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        unittest.defaultTestLoader.loadTestsFromName(test_name, cases).run(result)
    return result


class CopierMutantTests(unittest.TestCase):
    def test_every_target_passes_without_a_mutant(self):
        for test_name in sorted({target for _, target, _ in MUTANTS}):
            with self.subTest(target=test_name):
                result = outcome(test_name, [])
                self.assertEqual(result.testsRun, 1)
                self.assertTrue(result.wasSuccessful())

    def test_each_mutant_fails_its_target_as_an_assertion(self):
        for label, test_name, patches in MUTANTS:
            with self.subTest(mutant=label):
                result = outcome(test_name, patches())
                self.assertEqual(result.testsRun, 1)
                self.assertEqual(result.errors, [])
                self.assertNotEqual(result.failures, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
