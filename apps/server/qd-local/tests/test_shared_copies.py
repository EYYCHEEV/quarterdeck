import unittest

import support

SHARED = ("picture_clean.py", "media_rules.py")


class SharedCopyTest(unittest.TestCase):
    def test_the_shared_files_match_the_hosted_server_byte_for_byte(self) -> None:
        hosted = support.SOURCE.parent / "qd-web"
        for name in SHARED:
            mine = support.SOURCE / name
            self.assertTrue(mine.is_file(), name)
            theirs = hosted / name
            if not theirs.exists():
                continue
            with self.subTest(name=name):
                self.assertEqual(mine.read_bytes(), theirs.read_bytes())


if __name__ == "__main__":
    unittest.main()
