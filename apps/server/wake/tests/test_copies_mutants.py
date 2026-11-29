import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import test_copies

ROOT = Path(__file__).parents[1]
QUOTING = '\\n\\nQuoting: {screen(chat[1])}"'


class CopyMutants(unittest.TestCase):
    def killed(self, method, old, new):
        path = ROOT / "copies.py"
        raw = path.read_text()
        self.assertEqual(raw.count(old), 1, "snippet is not unique")
        module = types.ModuleType("copies")
        module.__file__ = str(path)
        result = unittest.TestResult()
        with patch.dict(sys.modules, {"copies": module}):
            exec(compile(raw.replace(old, new, 1), str(path), "exec"), module.__dict__)
            test_copies.CopyRules(method).run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(result.errors, [], "mutant failed by an execution error rather than an assertion")
        self.assertTrue(result.failures, "mutant survived")
        print(f"RED copy-mutant {method}: caught by {len(result.failures)} assertion(s), zero errors")

    def test_mutant_a_default_pair_returns(self):
        self.killed("test_a_config_with_a_missing_pair_or_name_is_refused_before_any_copy", "pairs: tuple = ()", 'pairs: tuple = (("bot-a", "bot-b"),)')

    def test_mutant_a_default_captain_name_returns(self):
        self.killed("test_a_config_with_a_missing_pair_or_name_is_refused_before_any_copy", 'captain: str = ""', 'captain: str = "captain"')

    def test_mutant_a_pair_of_any_length_is_accepted(self):
        self.killed("test_a_config_with_a_missing_pair_or_name_is_refused_before_any_copy", "len(pair) == 2", "len(pair) >= 1")

    def test_mutant_no_config_still_copies(self):
        self.killed("test_no_config_no_copy", "if not isinstance(config, CopyConfig):", "if not isinstance(config, CopyConfig):\n        return None\n    if False:")

    def test_mutant_captain_side_setting_ignored(self):
        self.killed("test_captain_side_off_stops_only_the_captains_own_messages", "if sender == config.captain and not config.captain_side:", "if False:")

    def test_mutant_pair_filter_removed(self):
        self.killed("test_mail_outside_the_pairs_is_not_copied", "if (sender, recipient) not in config.pairs:", "if False:")

    def test_mutant_domain_check_removed(self):
        self.killed("test_mail_from_a_foreign_domain_is_not_copied_when_a_domain_is_set", "if domain is not None and host != domain.lower():", "if False:")

    def test_mutant_second_sender_address_allowed(self):
        self.killed("test_sender_with_more_than_one_address_is_not_copied", "len(addresses) != 1", "len(addresses) < 1")

    def test_mutant_second_recipient_address_allowed(self):
        self.killed("test_recipient_list_with_more_than_one_address_is_not_copied", "len(addresses) != 1", "len(addresses) < 1")

    def test_mutant_address_case_matters(self):
        self.killed("test_addresses_match_without_regard_to_case", "address.lower().partition", "address.partition")

    def test_mutant_destination_mail_copied(self):
        self.killed("test_destination_mail_is_never_copied", "{sender, recipient} & {config.destination, config.copier}", "{sender, recipient} & {config.copier}")

    def test_mutant_copier_mail_copied(self):
        self.killed("test_copier_mail_is_never_copied", "{sender, recipient} & {config.destination, config.copier}", "{sender, recipient} & {config.destination}")

    def test_mutant_a_copy_fed_back_is_copied_again(self):
        self.killed("test_a_copy_fed_back_as_mail_is_never_copied_again", "{sender, recipient} & {config.destination, config.copier}", "set()")

    def test_mutant_chat_document_copied_whole(self):
        self.killed("test_chat_document_gives_only_text_and_the_quote_text", "return text, quoted if isinstance(quoted, str) else None", "return raw, None")

    def test_mutant_quote_text_dropped(self):
        self.killed("test_chat_document_gives_only_text_and_the_quote_text", 'text = screen(chat[0]) if chat[1] is None else f"{screen(chat[0])}' + QUOTING, "text = screen(chat[0])")

    def test_mutant_malformed_chat_text_copied(self):
        self.killed("test_malformed_chat_document_is_refused_not_copied_whole", 'raise Refused("bad-chat")', "return str(text), None")

    def test_mutant_other_bodies_changed(self):
        self.killed("test_other_bodies_are_copied_word_for_word", 'text = "\\n".join(screen(part) for part in parts)', 'text = "\\n".join(screen(part).replace("\\n\\n", "\\n") for part in parts)')

    def test_mutant_carriage_returns_kept(self):
        self.killed("test_carriage_returns_are_folded_like_the_mail_gateway", 'text.replace("\\r\\n", "\\n") if isinstance(text, str)', "text if isinstance(text, str)")

    def test_mutant_parts_out_of_order(self):
        self.killed("test_several_text_parts_join_in_order", "for part in parts:", "for part in reversed(parts):")

    def test_mutant_qd_shape_not_matched(self):
        self.killed("test_quarterdeck_message_ids_in_the_text_are_replaced", 'r"qd\\.[0-9a-f]{32}\\.[a-z0-9][a-z0-9.-]{0,63}@" + DOMAIN + r"|[0-9a-f]{32}@"', 'r"[0-9a-f]{32}@"')

    def test_mutant_bare_id_with_domain_not_matched(self):
        self.killed("test_quarterdeck_message_ids_in_the_text_are_replaced", '+ r"|[0-9a-f]{32}@" + DOMAIN +', "+ r\"|[0-9a-f]{32}@\" +")

    def test_mutant_bare_32_hex_run_not_matched(self):
        self.killed("test_a_bare_32_hex_run_is_removed_and_other_runs_stay", '+ r"|(?<![^\\W_])[0-9a-f]{32}(?![^\\W_])"', '+ r""')

    def test_mutant_bare_run_without_a_right_boundary(self):
        self.killed("test_a_bare_32_hex_run_is_removed_and_other_runs_stay", '{32}(?![^\\W_])"', '{32}"')

    def test_mutant_bare_run_without_a_left_boundary(self):
        self.killed("test_a_bare_32_hex_run_is_removed_and_other_runs_stay", '(?<![^\\W_])[0-9a-f]{32}', "[0-9a-f]{32}")

    def test_mutant_subject_not_screened(self):
        self.killed("test_an_id_in_the_subject_is_removed", 'screen(LINE_BREAKS.sub(" ", subject).strip())', 'LINE_BREAKS.sub(" ", subject).strip()')

    def test_mutant_subject_kept_on_many_lines(self):
        self.killed("test_the_subject_is_always_one_line", 'LINE_BREAKS.sub(" ", subject)', "subject")

    def test_mutant_text_parts_not_screened(self):
        self.killed("test_an_id_in_each_of_two_text_parts_is_removed", 'text = "\\n".join(screen(part) for part in parts)', 'text = "\\n".join(parts)')

    def test_mutant_parts_joined_without_a_break(self):
        self.killed("test_an_id_cannot_survive_by_splitting_across_two_parts", 'text = "\\n".join(screen(part) for part in parts)', 'text = "".join(screen(part) for part in parts)')

    def test_mutant_chat_text_not_screened(self):
        self.killed("test_ids_in_the_chat_text_and_in_the_quote_text_are_removed", 'f"{screen(chat[0])}' + QUOTING, 'f"{chat[0]}' + QUOTING)

    def test_mutant_quote_text_not_screened(self):
        self.killed("test_ids_in_the_chat_text_and_in_the_quote_text_are_removed", "Quoting: {screen(chat[1])}", "Quoting: {chat[1]}")

    def test_mutant_header_key_added(self):
        self.killed("test_output_has_no_header_keys_and_no_input_identifiers", 'return {"to": config.destination, "subject": subject, "body": body}', 'return {"to": config.destination, "subject": subject, "body": body, "messageId": message.get("messageId")}')

    def test_mutant_chat_like_body_copied(self):
        self.killed("test_a_body_that_looks_like_a_chat_document_but_is_not_one_is_refused", "elif chat_like(raw):", "elif False:")

    def test_mutant_client_id_word_allowed(self):
        self.killed("test_a_body_that_looks_like_a_chat_document_but_is_not_one_is_refused", ' or "clientId" in raw', "")

    def test_mutant_html_only_mail_says_nothing(self):
        self.killed("test_an_html_only_mail_gives_only_the_fixed_line", "if skipped:", "if False:")

    def test_mutant_attachments_not_counted(self):
        self.killed("test_only_plain_parts_are_copied_and_the_rest_are_counted", "skipped = len(attachments) if isinstance(attachments, list) else 0", "skipped = 0")

    def test_mutant_untyped_part_copied(self):
        self.killed("test_a_part_without_a_type_or_with_another_type_is_not_copied", 'if not isinstance(kind, str) or kind.lower() != "text/plain":', "if False:")

    def test_mutant_size_limit_raised(self):
        self.killed("test_the_size_limit_is_the_door_policy_message_size", "MAX_MESSAGE_BYTES = 262144", "MAX_MESSAGE_BYTES = 524288")

    def test_mutant_over_size_mail_copied(self):
        self.killed("test_body_over_the_server_limit_is_refused_not_cut", "> MAX_MESSAGE_BYTES - HEADER_ALLOWANCE_BYTES", "> MAX_MESSAGE_BYTES * 2")

    def test_mutant_size_counts_characters(self):
        self.killed("test_size_counts_bytes_not_characters", "len(subject.encode()) + len(body.encode())", "len(subject) + len(body)")

    def test_mutant_size_leaves_out_the_subject(self):
        self.killed("test_the_count_covers_the_subject_the_fixed_lines_and_the_added_line", "len(subject.encode()) + len(body.encode())", "len(body.encode())")

    def test_mutant_truncated_value_copied(self):
        self.killed("test_a_truncated_body_value_is_refused", 'if value.get("isTruncated") is True:', "if False:")

    def test_mutant_bad_sent_time_copied(self):
        self.killed("test_a_bad_sent_time_is_not_copied", "if not isinstance(sent, str) or not SENT_TIME.fullmatch(sent):", "if not isinstance(sent, str):")

    def test_mutant_account_grammar_reverted_to_old_rule(self):
        self.killed("test_dotted_and_64_character_chat_ids_and_accounts_round_trip", 'ACCOUNT = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")', 'ACCOUNT = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")')

    def test_mutant_chat_id_account_part_reverted_to_old_rule(self):
        self.killed("test_dotted_and_64_character_chat_ids_and_accounts_round_trip", 'r"qd\\.[0-9a-f]{32}\\.[a-z0-9][a-z0-9.-]{0,63}@"', 'r"qd\\.[0-9a-f]{32}\\.[a-z0-9][a-z0-9-]{0,62}@"')

    def test_mutant_account_grammar_admits_leading_dot_or_uppercase(self):
        self.killed("test_leading_dot_and_uppercase_names_are_refused", 'ACCOUNT = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")', 'ACCOUNT = re.compile(r"[A-Za-z0-9.-]{1,64}")')


if __name__ == "__main__":
    unittest.main()
