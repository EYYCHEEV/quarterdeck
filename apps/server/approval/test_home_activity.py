import unittest

import approval_security

LEDGER = "00000000-0000-4000-8000-000000000001"
HOME_WRITES = (
    "/captain/api/chat/bot-a/send",
    "/captain/api/chat/bot-a/forward",
    f"/captain/cards/fleet:{LEDGER}:3:card-a42-3/answer",
    f"/captain/asks/{LEDGER}:3:a42/rank",
    f"/captain/asks/{LEDGER}:3:a42/fetch-proof",
    "/captain/api/preferences",
    "/captain/api/machines/m-1/fence",
)
OTHER_POSTS = (
    "/captain/api/chat/read",
    "/captain/api/chat/Bot-A/send",
    "/captain/api/chat/bot-a/send/more",
    f"/captain/cards/fleet:{LEDGER}:3:card-a42-3/comments",
    f"/captain/asks/{LEDGER}:3:a42/other",
    "/captain/api/preferences/theme",
    "/captain/api/machines/m-1",
    "/captain/api/credentials",
    "/captain/fleets",
)


class HomeActivityTests(unittest.TestCase):
    def test_a_home_write_counts_as_use_of_the_session(self) -> None:
        for path in HOME_WRITES:
            with self.subTest(path=path):
                self.assertTrue(approval_security.activity_allowed("POST", path, {}))

    def test_a_read_of_the_same_path_does_not(self) -> None:
        for path in HOME_WRITES:
            with self.subTest(path=path):
                self.assertFalse(approval_security.activity_allowed("GET", path, {}))

    def test_a_post_outside_the_listed_writes_does_not(self) -> None:
        for path in OTHER_POSTS:
            with self.subTest(path=path):
                self.assertFalse(approval_security.activity_allowed("POST", path, {}))

    def test_the_older_writes_still_count(self) -> None:
        for path in ("/captain/api/chat", "/captain/cards/card-a/answer", "/captain/cards/card-a/comments"):
            with self.subTest(path=path):
                self.assertTrue(approval_security.activity_allowed("POST", path, {}))

    def test_a_home_write_does_not_take_the_freshness_rule_of_the_older_cards(self) -> None:
        for path in HOME_WRITES:
            with self.subTest(path=path):
                self.assertFalse(approval_security.requires_fresh("POST", path))


if __name__ == "__main__":
    unittest.main()
