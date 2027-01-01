"""`reaper terse`: on by default, reaches a session at its start. No model, no network."""
import io
import json
import os
import tempfile
import unittest
import unittest.mock as um

from harness import daemon, reaper, terse


class Terse(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        env = um.patch.dict(os.environ, {"HOME": t, "HARNESS_HOME": t + "/hh", "PATH": t})
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *argv):
        out = io.StringIO()
        return reaper.main(list(argv), out=out, env={}, tty=False), out.getvalue()

    def start(self, d, host, sid):
        return d.hook(host, {"session_id": sid, "hook_event_name": "SessionStart", "cwd": self.tmp.name,
                             "host_version": {"claude-code": "2.1.336", "codex": "0.174.0"}[host]})

    def test_notes_are_small_and_exempt_the_risky(self):
        for level in terse.TERSE:
            note = terse.terse_note(level)
            self.assertLess(len(note) // 4, 120)
            self.assertLessEqual(len(note), 400)  # notes_text cuts at 400
            for word in ("code", "files", "commit", "warnings", "risky", "detail"):
                self.assertIn(word, note)
        self.assertIsNone(terse.terse_note("off"))

    def test_off_by_default_and_told_at_session_start_when_on(self):
        d = daemon.Daemon()
        self.assertRegex(self.cli("status")[1], "terse off")
        for host in ("claude-code", "codex"):
            self.assertNotIn("Reply style", json.dumps(self.start(d, host, "a")))
        self.cli("terse", "full")
        for host in ("claude-code", "codex"):
            text = self.start(d, host, "b")["hookSpecificOutput"]["additionalContext"]
            want = [terse.terse_note("full"), *([] if host == "codex" else [daemon.BATCH_NOTE])]
            self.assertEqual(text, "[tokenReaper] " + " | ".join(want))  # whole: notes_text cuts a longer one
        d.modes.set("lite")  # a mode change keeps the level, and lite still sends it
        self.assertIn("additionalContext", json.dumps(self.start(d, "claude-code", "c")))
        d.modes.set("off")
        self.assertEqual(self.start(d, "claude-code", "d"), {})
        d.modes.set("on")
        self.assertEqual(json.loads(self.cli("terse", "--json")[1]), {"terse": "full"})
        self.cli("terse", "off")
        self.assertRegex(self.cli("status")[1], "terse off")
        d.modes.set("lite")
        self.assertEqual(self.start(d, "claude-code", "e"), {})

    def test_bad_arguments(self):
        for argv in (("terse", "loud"), ("terse", "full", "max"), ("terse", "full", "--project"), ("max",)):
            self.assertEqual(self.cli(*argv)[0], 2, argv)


if __name__ == "__main__":
    unittest.main()
