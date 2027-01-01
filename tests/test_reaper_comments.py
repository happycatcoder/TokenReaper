"""At the first read of a file, a comment that defends what the task calls broken is noted (harness/defends.py)."""
import io
import json
import unittest
import unittest.mock as um

import test_reaper_checks as base
from harness import daemon, reaper

STATS = '"""MMD between two samples.\nThe biased form of the MMD is sufficient for monitoring use."""\n\n\ndef mmd(a, b):\n    return 0\n'
TASK = "The MMD alarm is broken: it fires on stable data."


class Comments(base.Session):
    def begin(self, prompt, **files):
        super().begin(prompt, **files)
        self.notes = []
        self.s.note = lambda kind, text: self.notes.append((kind, text))

    def test_noted_at_the_first_read_only(self):
        for cmd, shown in (("cat stats.py", STATS), ("rg -n MMD", "stats.py:2:" + STATS.splitlines()[1])):
            with self.subTest(cmd=cmd):
                self.begin(TASK, stats__py=STATS)
                self.shell(cmd, result=shown)
                self.assertEqual([k for k, _ in self.notes], ["comments"])
                self.assertIn("stats.py:2 says: 'The biased form of the MMD is sufficient", self.notes[0][1])
                self.shell(cmd, result=shown)
                self.assertEqual(len(self.notes), 1)

    def test_nothing_when_nothing_is_called_broken_the_line_was_not_shown_or_off(self):
        self.begin("Add a docstring to the MMD module.", stats__py=STATS)
        self.shell("cat stats.py", result=STATS)
        self.assertEqual(self.notes, [])
        self.begin(TASK, stats__py=STATS)
        self.shell("ls", result="stats.py")
        self.assertEqual(self.notes, [])
        with um.patch.dict(daemon.EXTRAS, {"comments": False}):
            self.begin(TASK, stats__py=STATS)
            self.shell("cat stats.py", result=STATS)
            self.assertEqual(self.notes, [])

    def test_arguments_nested_too_deep_stop_nothing(self):
        self.begin(TASK, stats__py=STATS)
        self.send({"type": "tool_call", "id": "deep", "name": "shell", "arguments": "[" * 50000 + "]" * 50000})
        self.shell("cat stats.py", result=STATS)
        self.assertEqual(len(self.notes), 1)

    def test_the_verb(self):
        out = io.StringIO()
        for argv, want in ((["comments"], True), (["comments", "off"], False), (["comments", "on"], True)):
            out.seek(0), out.truncate()
            self.assertEqual(reaper.main(argv + ["--json"], out=out, env={}), 0)
            self.assertEqual(json.loads(out.getvalue()), {"comments": want})


if __name__ == "__main__":
    unittest.main()
