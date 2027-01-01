"""Memory: the note after a compaction or resume, records of earlier sessions, and live peers. Events are shaped
as the hosts send them and go through Daemon.hook, the path a real hook takes."""
import json
import os
import statistics
import time
import unittest
from unittest import mock

from harness import daemon, recall
from test_reaper_budget import SLOW  # noqa: E402
from test_reaper_advisors import Base

TASK = ("Faults in the exporter:\n- `export_rows` drops the last row of billing_table.\n"
        "- A header of 40 letters is refused.\nCorrect both.")
SECRET = "sk-ant-api03-" + "Q7x" * 30
FAIL = "Traceback (most recent call last):\nValueError: header too long for billing_table\n"


class Memory(Base):
    def prompt(self, text, **kw):
        return self.said(self.hook("UserPromptSubmit", prompt=text, **kw))

    def start(self, source, **kw):
        return self.said(self.hook("SessionStart", source=source, **kw))

    def patch(self, path):
        return self.call("apply_patch", {"command": "*** Begin Patch\n*** Update File: %s\n@@\n-a\n+b\n*** End Patch\n" % path},
                         "Exit code: 0\nOutput:\nSuccess")

    def new(self, sid, host="codex"):
        self.sid, self.host = sid, host
        self.start("startup")

    def work_session(self):
        self.prompt(TASK)
        self.shell("pytest -q tests", "F\nAssertionError: 3 != 4\n1 failed, 3 passed in 0.2s\n")
        self.patch("src/export_rows.py")
        self.shell("python3 check_header.py", FAIL)
        self.patch("src/header.py")
        self.shell("python3 check_header.py", "ok\n")


class Recap(Memory):
    def test_after_a_compaction_the_facts_come_back(self):
        self.work_session()
        self.assertNotIn("this session's log", self.start("resume"))  # the host still has the whole chat
        for source in ("compact",):
            note = self.start(source)
            for want in ("export_rows", "40 letters", "src/export_rows.py", "src/header.py", "1 failed",
                         "exit code not given"):
                self.assertIn(want, note)
            self.assertIn("after the compaction", note)
            self.assertNotIn("header too long", note)  # it ran clean since: not open
            self.assertLessEqual(len(note.replace(daemon.RULES_NOTE, "")), 900 + len("[tokenReaper] "))

    def test_an_error_still_open_is_named_and_a_compaction_after_a_restart_reads_the_log(self):
        self.prompt(TASK)
        self.shell("python3 check_header.py", FAIL)
        self.hook("SessionEnd")
        self.d = daemon.Daemon(decide=daemon.no_decision)  # another daemon: only the log is left
        note = self.start("compact")
        self.assertIn("Errors still open: ValueError: header too long", note)

    def test_claude_code_checks_carry_the_exit_code(self):
        self.new("c1", "claude-code")
        self.prompt(TASK)
        self.shell("pytest -q tests", {"stdout": "4 passed in 0.1s", "stderr": ""})
        self.assertIn("exit 0", self.start("compact"))

    def test_not_at_a_start_or_clear_nor_without_facts(self):
        self.assertNotIn("this session's log", self.start("compact"))
        self.work_session()
        for source in ("startup", "clear"):
            self.assertNotIn("this session's log", self.start(source))

    def test_secrets_stay_out(self):
        self.prompt("Use the key %s to sync billing_table" % SECRET)
        self.shell("python3 sync.py", "Error: bad key %s\n" % SECRET)
        self.patch("src/export_rows.py")
        self.assertNotIn(SECRET[:20], self.start("compact"))
        self.hook("SessionEnd")
        kept = list((self.root / "hh/memory").glob("*/*.json"))
        self.assertEqual(len(kept), 1)
        self.assertNotIn(SECRET[13:40], kept[0].read_text())

    def test_a_switch_and_lite_and_off_send_nothing(self):
        self.work_session()
        self.d.modes.set_extra("recap", False)
        self.assertNotIn("this session's log", self.start("compact"))
        self.d.modes.set_extra("recap", True)
        for mode in ("lite", "off"):
            self.d.modes.set(mode)
            self.assertNotIn("this session's log", self.start("compact"))

    def test_gemini_resume_and_opencode_compaction(self):
        self.d.hook("gemini", {"session_id": "g1", "cwd": str(self.work), "hook_event_name": "SessionStart",
                               "source": "startup", "host_version": "0.74.1"})
        g = {"session_id": "g1", "cwd": str(self.work)}
        self.d.hook("gemini", {**g, "hook_event_name": "BeforeAgent", "prompt": TASK, "timestamp": "1"})
        out = self.d.hook("gemini", {**g, "hook_event_name": "SessionStart", "source": "resume", "host_version": "0.74.1"})
        self.assertIn("40 letters", self.said(out))
        o = {"sessionID": "o1", "cwd": str(self.work), "version": "2.4.5", "features": ["tool", "context"]}
        tool = {**o, "tool": "bash", "input": {"command": "python3 check_header.py"}, "id": "t1"}
        self.d.hook("opencode", {**o, "event": "start"})
        self.d.hook("opencode", {**o, "event": "context", "prompt": TASK, "results": []})
        self.d.hook("opencode", {**o, "event": "compaction"})
        got = self.d.hook("opencode", {**tool, "event": "tool_after", "status": "completed", "text": "ok"})
        self.assertIn("after the compaction", got.get("note", ""))


class Recall(Memory):
    def setUp(self):
        super().setUp()
        self.work_session()
        self.hook("SessionEnd")

    def test_offered_to_a_prompt_about_the_same_files_once(self):
        self.new("s2")
        note = self.prompt("export_rows.py still skips a row, please look")
        self.assertIn("Earlier sessions in this project", note)
        self.assertIn("src/export_rows.py", note)
        self.assertIn("gone after changes to src/header.py", note)
        self.assertLessEqual(len(note), 500 + len("[tokenReaper] "))
        self.assertNotIn("Earlier sessions", self.prompt("and export_rows.py again"))

    def test_not_offered_to_an_unrelated_prompt_or_another_project_or_switched_off(self):
        self.new("s2")
        self.assertEqual(self.prompt("Please add a dark theme to the settings page and describe the change"), "")
        self.assertNotIn("Earlier sessions", self.prompt("read other_lib/export_rows.py for me"))  # that name in another folder
        self.new("s3")
        other = self.root / "other"
        other.mkdir()
        self.assertEqual(self.said(self.d.hook("codex", {"session_id": "s4", "cwd": str(other), "hook_event_name": "SessionStart"}))
                         .count("Earlier sessions"), 0)
        out = self.d.hook("codex", {"session_id": "s4", "cwd": str(other), "hook_event_name": "UserPromptSubmit",
                                    "prompt": "export_rows.py skips a row"})
        self.assertNotIn("Earlier sessions", self.said(out))
        self.d.modes.set_extra("recall", False)
        self.assertNotIn("Earlier sessions", self.prompt("export_rows.py skips a row"))

    def test_the_store_is_bounded_and_outside_the_folder(self):
        d = next((self.root / "hh/memory").iterdir())
        for i in range(30):
            (d / ("x%d.json" % i)).write_text("{}")
            os.utime(d / ("x%d.json" % i), (time.time() - 100 - i,) * 2)
        os.utime(d / "x0.json", (time.time() - 100 * 86400,) * 2)
        recall.prune(d.parent, d)
        self.assertEqual(len(list(d.glob("*.json"))), recall.KEEP)
        self.assertFalse((d / "x0.json").exists())
        self.assertEqual(list(self.work.iterdir()), [])


class Peers(Memory):
    def test_said_once_with_the_other_sessions_files(self):
        self.patch("src/header.py")
        self.new("s2", "claude-code")
        note = self.prompt("look at the logs")
        self.assertEqual(note, "")  # said at its start already
        self.new("s3")
        self.assertNotIn("Another live session", self.prompt("hello"))

    def test_said_at_the_start_and_not_again(self):
        self.patch("src/header.py")
        self.sid, self.host = "s2", "claude-code"
        note = self.start("startup")
        self.assertIn("a codex session changed src/header.py", note)
        self.assertNotIn("Another live session", self.shell("ls", {"stdout": "a", "stderr": ""}))

    def test_not_for_another_folder_an_ended_or_old_session_or_switched_off(self):
        self.patch("src/header.py")
        other = self.root / "other"
        other.mkdir()

        def start(sid, cwd):
            return self.said(self.d.hook("codex", {"session_id": sid, "cwd": str(cwd), "hook_event_name": "SessionStart"}))

        self.assertNotIn("Another live", start("a", other))
        self.d.modes.set_extra("peers", False)
        self.assertNotIn("Another live", start("b", self.work))
        self.d.modes.set_extra("peers", True)
        with mock.patch.object(recall, "PEER_FOR", -1):
            self.assertNotIn("Another live", start("c", self.work))
        self.hook("SessionEnd")
        self.assertNotIn("Another live", start("d", self.work))


class Speed(Memory):
    def test_a_hook_stays_fast_with_records_and_peers(self):
        self.work_session()
        rec = json.dumps({"at": time.time(), "goal": "g", "files": ["a.py"], "words": [], "long": []})
        self.hook("SessionEnd")
        d = next((self.root / "hh/memory").iterdir())
        for i in range(recall.KEEP):
            (d / ("p%d.json" % i)).write_text(rec)
        took = []
        for i in range(30):
            self.new("n%d" % i)
            t = time.perf_counter()
            self.prompt("export_rows.py skips a row")
            took.append(time.perf_counter() - t)
        self.assertLess(statistics.median(took), 0.010 * SLOW)


del Base  # its own tests run in test_reaper_advisors
if __name__ == "__main__":
    unittest.main()
