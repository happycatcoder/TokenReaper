"""Every advisor speaks in a plugin session, from events shaped as the hosts send them (replayed through
Daemon.hook, the path a real hook takes), and stays quiet when its condition is not met."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from harness import advise, daemon, lessons, toolkit

sys.path.insert(0, str(Path(__file__).parent))
from test_reaper_budget import SLOW  # noqa: E402

ERR = "Traceback (most recent call last):\nValueError: widths do not add up\n"


class Base(unittest.TestCase):
    host = "codex"

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        old = os.environ.get("HARNESS_HOME")
        os.environ["HARNESS_HOME"] = str(self.root / "hh")
        self.addCleanup(lambda: os.environ.pop("HARNESS_HOME") if old is None else os.environ.update(HARNESS_HOME=old))
        self.work = self.root / "work"
        self.work.mkdir()
        self.d, self.n, self.sid = daemon.Daemon(decide=daemon.no_decision), 0, "s1"
        self.hook("SessionStart", model="test-model")

    def hook(self, name, **kw):
        return self.d.hook(self.host, {"session_id": self.sid, "cwd": str(self.work), "hook_event_name": name, **kw})

    def said(self, out):
        return (out.get("hookSpecificOutput") or {}).get("additionalContext", "")

    def call(self, tool, args, result="", event="PostToolUse", **kw):
        """One call and its result, as the host's two hooks; the note text of the answers."""
        self.n += 1
        c = {"tool_name": tool, "tool_use_id": "call_%d" % self.n, "tool_input": args}
        pre = self.said(self.hook("PreToolUse", **c))
        if event == "PostToolUse":
            kw["tool_response"] = result
        return pre + self.said(self.hook(event, **c, **kw))

    def shell(self, command, result="", **kw):
        return self.call("Bash", {"command": command}, result, **kw)

    def session(self):
        return self.d.sessions[(self.host, self.sid)]

    def log(self):
        return daemon.sessions_dir() / self.host / self.sid / "events.jsonl"


class Derived(Base):
    def test_a_repeated_error_names_the_request_it_was_seen_at(self):
        self.shell("python3 build.py", "ok\n")
        self.assertEqual(self.shell("python3 run.py", ERR), "")
        self.assertIn("same error at r2: ValueError: widths do not add up", self.shell("python3 run.py --again", ERR))

    def test_an_error_line_in_a_search_result_is_not_an_error(self):
        line = "a.py:3: raise ValueError('x')\nValueError: x\n"
        self.shell("rg -n ValueError .", line)
        self.assertEqual(self.shell("rg -n raise .", line), "")

    def test_edits_and_writing_commands_are_changes(self):
        patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-x\n+y\n*** Add File: b/c.py\n+z\n*** End Patch\n"
        self.call("apply_patch", {"command": patch}, "Exit code: 0\nOutput:\nSuccess")
        self.shell("sed -i 's/a/b/' d.py && python3 gen.py > out.csv")
        self.shell("rg -n 'x > y.py' . > /tmp/log.txt")  # a pattern, and a scratch file
        e = [x for x in daemon._tail(self.log()) if x["type"] == "tool_result"]
        self.assertEqual(len(e), 3)
        s = self.session()
        self.assertEqual(sorted(s.wrote), sorted(str(self.work / p) for p in ("a.py", "b/c.py", "d.py", "out.csv")))
        self.assertGreaterEqual(s.verifier.epoch, 2)

    def test_a_failed_edit_changes_nothing(self):
        patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-x\n+y\n*** End Patch\n"
        self.call("apply_patch", {"command": patch}, "Exit code: 1\nOutput:\nhunk not found")
        self.assertEqual(self.session().wrote, set())

    def test_the_result_the_gate_reads_names_what_changed(self):
        seen = []
        self.d = daemon.Daemon(decide=lambda s, e: seen.append(e.get("changed")))
        self.call("apply_patch", {"command": "*** Begin Patch\n*** Add File: n.py\n+1\n*** End Patch"}, "Exit code: 0\n")
        self.assertIn([str(self.work / "n.py")], seen)

    def test_written(self):
        for cmd, want in (("echo 1 > a.txt", ["a.txt"]), ("printf x | tee b.py", ["b.py"]),
                          ("rg 'a->b.py' src", []), ("cp x.py y.py", ["y.py"]),
                          ("python3 - <<'EOF'\nopen('z.py', 'w').write('1')\nEOF", ["z.py"])):
            self.assertEqual(advise.written(cmd), want, cmd)


class Claude(Base):
    host = "claude-code"

    def ok(self, command, out):
        return self.shell(command, {"stdout": out, "stderr": "", "interrupted": False})

    def failed(self, command, code, out):
        return self.shell(command, event="PostToolUseFailure", error="Exit code %d\n%s" % (code, out))

    def setUp(self):
        super().setUp()
        self.hook("SessionStart", model="test-model", host_version="2.1.336")

    def test_a_failed_command_reaches_the_advisors_with_its_exit_code(self):
        self.failed("python3 run.py", 1, ERR)
        self.assertIn("same error at r1", self.failed("python3 run.py -v", 1, ERR))
        e = [x for x in daemon._tail(self.log()) if x["type"] == "tool_result"][0]
        self.assertEqual((e["exit"], e["failed"]), (1, True))

    def test_a_rerun_of_a_passing_check_with_nothing_changed_is_said(self):
        self.assertEqual(self.ok("pytest -q", "3 passed in 0.1s\n"), "")
        self.assertIn("exited 0 at r1; nothing changed since", self.ok("pytest -q", "3 passed in 0.1s\n"))

    def test_no_rerun_note_after_an_edit(self):
        self.ok("pytest -q", "3 passed\n")
        self.call("Edit", {"file_path": str(self.work / "a.py"), "old_string": "a", "new_string": "b"}, {"filePath": "a.py"})
        self.assertEqual(self.ok("pytest -q", "3 passed\n"), "")

    def test_the_same_number_after_several_edits_is_said(self):
        note = ""
        for i in range(3):
            self.call("Edit", {"file_path": str(self.work / "a.py"), "old_string": "a", "new_string": str(i)}, {})
            note = self.ok("python3 score.py", "accuracy 0.4213\n")
        self.assertIn("same line", note)

    def _failed_check(self):
        long = "python3 explore.py " + "--flag " * 60
        for i in range(4):
            self.ok(long + str(i), "x%d\n" % i)
        self.failed("pytest -q", 1, "1 failed\n")

    def test_rerunning_a_failed_check_with_nothing_done_is_said(self):
        self._failed_check()
        note = self.failed("pytest -q", 1, "1 failed\n")
        self.assertIn("After the failed check at request 5, the next command repeats an earlier kind of command.", note)

    def test_reading_or_editing_after_a_failed_check_is_quiet(self):
        self._failed_check()
        self.ok("ls", "a\n")
        self.failed("pytest -q", 1, "1 failed\n")
        self.call("Edit", {"file_path": str(self.work / "a.py"), "old_string": "a", "new_string": "b"}, {})
        self.assertEqual(self.session().guard.fired, 0)

    def test_no_nudge_without_a_decisive_moment(self):
        for i in range(6):
            self.assertEqual(self.ok("ls d%d" % i, "a\n"), "")
        self.assertEqual(self.session().guard.fired, 0)

    def test_a_sweep_that_ends_on_a_worse_row_is_said(self):
        cmd = "python3 sweep.py > out.txt; cat out.txt"
        rows = "".join("METRIC accuracy %s higher\n" % v for v in ("0.91", "0.72", "0.55"))
        note = self.ok(cmd, rows)
        self.assertIn("0.91", note)
        self.assertIn("0.55", note)
        self.assertIn(os.path.join(toolkit.HELPERS, "sweep.py"), note)  # obs:stuck: the variant-sweep method with it
        self.assertEqual(self.ok("cat notes.txt", rows), "")  # nothing written: no deliverable to be worse

    def test_a_missing_module_after_an_install_offers_the_method_once_and_is_counted(self):
        missing = "ModuleNotFoundError: No module named 'leftpad'\n"
        self.failed("python3 a.py", 1, missing)
        self.failed("pip install leftpad", 1, "error: externally managed\n")
        note = self.failed("python3 a.py", 1, missing)
        self.assertIn("pip install --target DIR", note)
        self.assertNotIn("--target DIR", self.failed("python3 a.py", 1, missing))
        self.ok("pip install --target /tmp/x leftpad", "done\n")
        self.hook("SessionEnd")
        c = lessons.Store(daemon.home(), model="test-model").counts()[("signal:fs:still_missing", "install-fallback-chain")]
        self.assertEqual((c["offered"], c["used"]), (1, 1))

    def test_a_third_read_of_one_data_file_offers_the_helper_by_its_path(self):
        notes = [self.ok("cat data.csv", "a,b\n1,2\n") for _ in range(3)]
        self.assertEqual(notes[:2], ["", ""])
        self.assertIn(os.path.join(toolkit.HELPERS, "peek.py"), notes[2])
        self.assertLessEqual(len(notes[2]), 500)

    def test_a_value_list_over_the_models_choice_gets_the_whole_domain(self):
        loop = "for c in aa bb cc dd; do ./probe --code $c; done"
        note = self.ok(loop, "aa 1\nbb 2\ncc 1\ndd 1\n")
        self.assertIn("4 values you listed", note)
        self.assertEqual(self.ok(loop, "aa 1\nbb 2\ncc 1\ndd 1\n").count("values you listed"), 0)  # once per cause

    def test_a_killed_run_offers_process_hygiene(self):
        self.assertIn("stop by pid", self.failed("python3 serve.py", 137, "Killed\n"))

    def test_lite_and_off_send_nothing_and_count_nothing(self):
        for mode in ("lite", "off"):
            self.sid = "s-" + mode
            self.hook("SessionStart", host_version="2.1.336")
            self.d.modes.set(mode)
            self.assertEqual(self.failed("python3 serve.py", 137, "Killed\n"), "", mode)
            self.hook("SessionEnd")
            self.d.modes.set("on")
        self.assertEqual(lessons.Store(daemon.home(), model="test-model").counts(), {})

    def test_a_restart_does_not_count_an_offer_twice(self):
        self.failed("python3 serve.py", 137, "Killed\n")
        self.d = daemon.Daemon(decide=daemon.no_decision)
        self.hook("SessionEnd")
        got = lessons.Store(daemon.home(), model="test-model").counts()
        self.assertEqual(got[("signal:exec:killed", "process-hygiene")]["offered"], 1)

    def test_a_hook_is_fast(self):
        t = []
        for i in range(40):
            s = time.perf_counter()
            self.ok("python3 run.py %d" % i, "row %d 0.5\n" % i * 50)
            t.append(time.perf_counter() - s)
        self.assertLess(sorted(t)[20], 0.02 * SLOW)  # two hooks


if __name__ == "__main__":
    unittest.main()
