"""nlpplus convert: analyzers to dot notation, checked with the real engine."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nlpplus_command import convert
from nlpplus_command.__main__ import main

CASES = json.loads(
    (Path(__file__).parent / "data" / "dot-variables.json").read_text("utf-8"))

SEQ = "tokenize\tnil\t# tok\nnlp\tmain\t# main\n"
MAIN = b"""@CODE\r
G("n") = 2; # caf\xe9\r
G("two words") = G("n") + 1;\r
"out.txt" << "n=" << G("n") << " " << G("two words") << "\\n";\r
@@CODE\r
"""
CONVERTED = b"""@CODE\r
G.n = 2; # caf\xe9\r
G."two words" = G.n + 1;\r
"out.txt" << "n=" << G.n << " " << G."two words" << "\\n";\r
@@CODE\r
"""


class SourceTest(unittest.TestCase):
    """The cases shared with VisualText/vscode-nlp."""

    def test_code(self):
        for name, before, after in CASES["code"]:
            with self.subTest(name):
                done = convert.convert_source(f"@CODE\n{before}\n@@CODE\n")
                self.assertEqual(done.text, f"@CODE\n{after}\n@@CODE\n")

    def test_files(self):
        for name, before, after in CASES["files"]:
            with self.subTest(name):
                self.assertEqual(convert.convert_source(before).text, after)

    def test_skipped(self):
        for text, skipped in CASES["skipped"]:
            self.assertEqual(convert.convert_source(text).skipped,
                             [tuple(skipped)])

    def test_old_pins(self):
        for name, text, old in CASES["oldPins"]:
            with self.subTest(text):
                self.assertEqual(len(convert.old_pins_in(name, text)), old)


class ConvertTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test-convert-")
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name) / "work"
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.main = self.make("one", MAIN)
        self.asked = []

    def make(self, name, main):
        folder = self.work / name
        (folder / "spec").mkdir(parents=True)
        (folder / "kb" / "user").mkdir(parents=True)
        (folder / "input").mkdir()
        (folder / "input" / "t.txt").write_text("hello")
        (folder / "spec" / "analyzer.seq").write_text(SEQ)
        file = folder / "spec" / "main.nlp"
        file.write_bytes(main)
        return file

    def run_it(self, *args, answer=None):
        """The exit code and what it said. Without an answer, nobody is there."""
        def reply(question):
            self.asked.append(question)
            return answer

        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said), \
                mock.patch.object(convert, "_somebody_is_there",
                                  lambda: answer is not None), \
                mock.patch("builtins.input", reply), \
                mock.patch.object(Path, "home", lambda: self.home):
            code = main(["convert", *map(str, args)])
        return code, said.getvalue()

    def backups(self):
        folder = self.home / "nlpplus-backups"
        return sorted(folder.iterdir()) if folder.exists() else []

    def test_yes(self):
        code, said = self.run_it(self.work, answer="y")
        self.assertEqual(code, 0, said)
        self.assertIn("1 is ready to convert. It gives the same results", said)
        self.assertEqual(self.asked, ["Convert it now? (y/n) "])
        self.assertEqual(self.main.read_bytes(), CONVERTED)
        backup, = self.backups()
        self.assertIn(f"The originals are in {backup}", said)
        self.assertEqual((backup / "one" / "spec" / "main.nlp").read_bytes(), MAIN)
        # The analyzer's folder has nothing new in it.
        self.assertEqual(sorted(p.name for p in (self.work / "one").iterdir()),
                         ["input", "kb", "spec"])
        code, said = self.run_it(self.work, answer="y")
        self.assertEqual(code, 0)
        self.assertIn("There is nothing to convert", said)

    def test_no(self):
        for answer in ("n", "", "what?"):
            code, said = self.run_it(self.work, "--no-check", answer=answer)
            self.assertEqual(code, 0)
            self.assertIn("Nothing was changed.", said)
        self.assertEqual(self.main.read_bytes(), MAIN)
        self.assertEqual(self.backups(), [])

    def test_nobody_to_ask(self):
        code, said = self.run_it(self.work, "--no-check")
        self.assertEqual(code, 0)
        self.assertIn("To convert, add --yes.", said)
        self.assertEqual(self.main.read_bytes(), MAIN)

    def test_an_analyzer_that_fails_is_left_alone(self):
        broken = MAIN.replace(b"= 2;", b"= ;")
        other = self.make("broken", broken)
        code, said = self.run_it(self.work, "--yes")
        self.assertEqual(code, 1, said)
        self.assertRegex(said, r"1 will be left alone:\s+broken: it already has a "
                               r"problem, before converting \(.*Syntax error")
        self.assertEqual(self.main.read_bytes(), CONVERTED)
        self.assertEqual(other.read_bytes(), broken)

    def check_with(self, find, replacement):
        """Check a conversion that has a mistake in it."""
        analyzer, = convert.find_analyzers(self.work)
        change, = analyzer.changes
        self.assertIn(find, change.after)
        analyzer.changes = [
            change._replace(after=change.after.replace(find, replacement))]
        convert.check(analyzer)
        return analyzer.problem

    def test_mistakes_are_caught(self):
        self.assertIn("would not do the same", self.check_with("G.n = 2", "G.m = 2"))
        self.assertIn("doesn't load", self.check_with("G.n = 2", "G .n.x = 2"))
        self.assertEqual("", self.check_with("G.n = 2", "G.n  =  2"))

    def test_another_result_is_caught(self):
        """The runs are compared as well, not only the generated code."""
        with mock.patch.object(convert, "_CODE", "(result)"), \
                mock.patch.object(convert, "_observe", side_effect=[
                    {"error": "", "ran": {"(result)": {}, name: {"out.txt": say}}}
                    for name, say in [(os.path.join("input", "t.txt"), s)
                                      for s in ("a", "b", "a")]]):
            analyzer, = convert.find_analyzers(self.work)
            convert.check(analyzer)
        self.assertIn("gives another result", analyzer.problem)

    def test_old_pin(self):
        (self.work / ".git").mkdir()
        (self.work / "requirements.txt").write_text("requests\nNLPPlus==2.2.23\n")
        code, said = self.run_it(self.work / "one", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("requirements.txt, line 2: NLPPlus==2.2.23  "
                      "(needs NLPPlus 2.2.109 or later)", said)
        self.assertEqual(self.main.read_bytes(), MAIN)
        code, said = self.run_it(self.work / "one", "--yes", "--no-check",
                                 "--ignore-pins")
        self.assertEqual(code, 0, said)
        self.assertEqual(self.main.read_bytes(), CONVERTED)

    def test_no_backup_no_change(self):
        self.home = self.main  # A file: no folder can be made in it.
        code, said = self.run_it(self.work, "--yes", "--no-check")
        self.assertEqual(code, 1)
        self.assertIn("Could not save the originals", said)
        self.assertEqual(self.main.read_bytes(), MAIN)

    def test_wrong_folders(self):
        self.assertEqual(self.run_it(self.work / "nowhere")[0], 2)
        self.assertEqual(self.run_it(self.work / "one" / "input")[0], 1)

    def test_says_nothing_of_the_engine(self):
        """The real command, with none of the engine's own messages."""
        done = subprocess.run(
            [sys.executable, "-m", "nlpplus_command", "convert", str(self.work)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue(done.stdout.startswith(b"Found 1 analyzer."), done.stdout)
        self.assertNotIn(b"[", done.stdout)


if __name__ == "__main__":
    unittest.main()
