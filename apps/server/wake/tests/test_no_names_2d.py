import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORDS = ("ne" + "il", "iv" + "es", "da" + "rt")
FOUND = re.compile(r"(?<![A-Za-z])(" + "|".join(WORDS) + r")(?![A-Za-z])", re.IGNORECASE)


def files():
    for path in sorted(ROOT.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            yield path


class NoPersonalNames(unittest.TestCase):
    def test_the_pattern_finds_each_word_in_every_spelling_and_skips_plain_words(self):
        for word in WORDS:
            for sample in (word, word.upper(), word.capitalize(), f"qdw-{word}", f"{word}@example.test", f"test_{word}_mail", f'"{word}"', f"../{word}"):
                with self.subTest(sample=sample):
                    self.assertIsNotNone(FOUND.search(sample))
        for sample in ("gives", "archives", "drives", "darts", "bot-a", "captain"):
            with self.subTest(sample=sample):
                self.assertIsNone(FOUND.search(sample))

    def test_no_file_name_or_line_holds_a_personal_or_fleet_name(self):
        hits = []
        for path in files():
            relative = path.relative_to(ROOT)
            if FOUND.search(str(relative)):
                hits.append(f"{relative}: file name")
            for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                if FOUND.search(line):
                    hits.append(f"{relative}:{number}")
        self.assertFalse(hits, f"{len(hits)} places hold a name, first: {hits[:3]}")

    def test_the_scan_reads_the_code_the_template_the_look_script_and_the_tests(self):
        names = {path.relative_to(ROOT).as_posix() for path in files()}
        for wanted in ("copies.py", "install/config.template.json", "look/wake_look_2d.sh", "tests/support.py", "tests/look_host.py", "tests/test_copies.py"):
            with self.subTest(wanted=wanted):
                self.assertIn(wanted, names)


if __name__ == "__main__":
    unittest.main()
