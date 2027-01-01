"""`read_long`: long text judged section by section by cheap Codex readers. The `codex` here is a fake; no model, no network."""
import json
import os
import signal
import threading
import time
import tomllib
import unittest
import unittest.mock as um
from pathlib import Path

from test_reaper_team import Base, alive, until

from conductor import mcp, reader, run, state
from harness import daemon, install

# marks the sections that hold FIT; what else it does is in $FAKE_DO
READER = r'''
import json, os, re, sys, time
if sys.argv[1] != "exec":  # an older Codex: each reader is a process of its own
    sys.exit(2)
text = sys.stdin.read(); do = os.environ.get("FAKE_DO", "")
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid(), "cwd": os.getcwd(), "n": len(re.findall(r"(?m)^\[\d+\] \w+$", text))}) + "\n")
if do == "sleep":
    time.sleep(90)
if do == "late":  # the fifth call hangs
    try:
        os.close(os.open(os.environ["FAKE_LOG"] + ".hung", os.O_CREAT | os.O_EXCL)) if sum(1 for _ in open(os.environ["FAKE_LOG"])) >= 5 else None
        hang = os.path.exists(os.environ["FAKE_LOG"] + ".hung")
    except FileExistsError:
        hang = False
    time.sleep(90 if hang else 0)
if do == "limit":
    print(json.dumps({"type": "error", "message": "You've hit your usage limit. Try again in 2 hours."})); sys.exit(1)
if do == "die":
    sys.exit(3)
out = []
for n, body in re.findall(r"(?ms)^\[(\d+)\] \w+\n(.*?)(?=\n\n\[\d+\] \w+\n|\Z)", text):
    if "MUTE" in body:
        continue
    said = re.search(r"FIT[^.\n]*", body)
    if "LIE" in body:
        out.append("[%s] + words that are not in there at all" % n)
    elif said:
        out.append("[%s] %s \"%s\"" % (n, "?" if "MAYBE" in body else "+", said[0]))
    else:
        out.append("[%s] -" % n)
for e in ({"type": "item.completed", "item": {"type": "agent_message", "text": "\n".join(out)}},
          {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 9}}):
    print(json.dumps(e))
'''


class Read(Base):
    def setUp(self):
        super().setUp()
        os.environ["PATH"] += ":/usr/bin:/bin:/usr/sbin"  # ps, lsof
        state.set_enabled(True)
        self.fake("codex", READER)

    def text(self, n=300, fit=(7, 150, 300), extra=None):
        extra = extra or {}
        (self.work / "notes.md").write_text("\n".join("## Note %03d\nIt was a plain day with nothing of note, %s and that is all there is to say.\n" % (
            i, extra.get(i, "FIT number %d" % i if i in fit else "nor any news")) for i in range(1, n + 1)))

    def read(self, files=("notes.md",), **kw):
        return self.server().call("read_long", {"files": list(files), "question": "Which fit?", "how": "It fits.", **kw}, 1)

    def jobs(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()]

    def test_every_section_is_judged_and_the_places_are_right(self):
        self.text()
        text, err = self.read()
        self.assertFalse(err, text)
        self.assertIn("300 sections; judged once: 300, and again: 300, never: 0", text)  # half of the 297 without a mark, and the 3 with one
        self.assertIn("opening them again only costs (3):\nnotes.md:20 [Note 007] | FIT number 7 and that is all there is to say\n", text)
        lines = (self.work / "notes.md").read_text().split("\n")
        for row in (x for x in text.split("\n") if x.startswith("notes.md:")):
            self.assertIn("FIT", lines[int(row.split(":")[1].split(" ")[0]) - 1])
        self.assertEqual(sum(j["n"] for j in self.jobs()), 603)

    def test_a_reader_has_no_tools_no_project_and_no_user_settings(self):
        self.text(20)
        self.read()
        j = self.jobs()[0]
        for flag in ("--ephemeral", "--ignore-user-config", "--skip-git-repo-check"):
            self.assertIn(flag, j["argv"])
        self.assertIn("--disable shell_tool", " ".join(j["argv"]))
        self.assertIn("-s read-only", " ".join(j["argv"]))
        self.assertIn("-m gpt-6-luna", " ".join(j["argv"]))
        self.assertNotIn(str(self.work), j["cwd"])
        self.assertNotIn("Which fit", " ".join(j["argv"]))  # text travels on stdin

    def test_a_late_reader_gets_a_second_beside_it(self):
        self.text(300)
        os.environ["FAKE_DO"] = "late"
        with um.patch.object(reader, "LATE", (0.5, 1.0)), um.patch.object(reader, "AT_ONCE", 4):
            t = time.monotonic()
            text, err = self.read()
        self.assertFalse(err, text)
        self.assertIn("never: 0", text)
        self.assertLess(time.monotonic() - t, 30)
        self.assertFalse([j for j in self.jobs() if alive(j["pid"])])

    def test_a_quote_that_is_not_there_and_a_doubt_are_said_to_be_that(self):
        self.text(40, fit=(), extra={5: "LIE", 9: "FIT for one, MAYBE"})
        text, _ = self.read()
        yes, still = text.split("open, decide these yourself (2)")
        self.assertIn("opening them again only costs (0):", yes)
        self.assertRegex(still, r"notes.md:13 \[Note 005\] \| \(marked, but the quote does not stand there\) ## Note 005 It was")
        self.assertRegex(still, r"\[Note 009\] \| .*It was a plain day with nothing of note, FIT for one")  # with what stands around it

    def test_what_each_reader_says_decides(self):
        sure, hint = '+ "FIT for one"', '? "FIT for one"'
        row = "\nnotes.md:14 [Note 005] | ## Note 005 It was"
        shown, likely, no = "open, decide these yourself (1):" + row, "clearly rules out (1):" + row, "1 more sections were marked by a reader and"
        for first, second, close, want in ((sure, sure, sure, "opening them again only costs (1):"), (sure, hint, sure, "opening them again only costs (1):"), (hint, hint, sure, likely), ("-", sure, sure, "opening them again only costs (1):"),
                                           (sure, sure, "-", shown), (hint, hint, hint, shown), (hint, "-", hint, no), (sure, "-", "-", no), (hint, hint, "-", no),
                                           (sure, None, sure, "opening them again only costs (1):"), (sure, None, "-", shown), (hint, None, hint, shown), (hint, None, "-", no),
                                           (sure, None, None, shown), ("-", "-", None, "open, decide these yourself (0):")):
            self.text(30, fit=(), extra={5: "FIT for one"})
            job = reader.Reading("q", "it is FIT", reader.load(["notes.md"], str(self.work), []), 60)
            asked = [[], [], []]

            def ask(idx, k, seat=None):
                asked[k] += idx
                if (first, second, close)[k] is None:
                    raise run.Failed("no")
                return "\n".join("[%d] %s" % (i + 1, (first, second, close)[k] if i == 4 else "-") for i in idx), None

            with um.patch.object(job, "ask", ask), um.patch.object(reader, "AT_ONCE", 1):
                job.run()
            self.assertIn(want, job.report, (first, second, close))
            self.assertEqual(asked[0], list(range(30)))
            self.assertEqual(set(asked[2]), {4} if (first, second) != ("-", "-") else set())
            if "more sections" in want:
                self.assertIn("FIT for one", Path(job.aside).read_text())

    def test_the_first_sign_is_the_verdict(self):
        secs = [reader.Section("a", 1, "- the lift was broken")] * 12
        for line, want in (("[12] + - the lift was broken", True), ("**[12]** + the lift was broken", True), ("[12]: + \"the lift\"", True), ("12. - + the lift", True),
                           ("[12] ? the lift", False), ("[12] + the stairs", False), ("[12] -", None), ("[12] - nothing", None), ("[12] \u2013", None)):
            marks, seen = reader.judge(line + "\n[" + "9" * 5000 + "] + x", {11}, secs)
            self.assertEqual((marks.get(11, [(None,)])[0][0], seen), (want, {11}), line)

    def test_what_a_pattern_leaves_out_is_named(self):
        for name, raw in (("a.txt", b"one"), ("b.txt", b"\0\1\2"), ("c.txt", "two".encode("utf-16")), ("d.txt", b"caf\xe9"), (".env.txt", b""), ("e.txt", b"\xef\xbb\xbf# three")):
            (self.work / name).write_bytes(raw)
        (self.work / "f.txt").symlink_to("a.txt")
        (self.work / "id_rsa").write_text("x")
        notes = []
        got = dict(reader.load(["*.txt", "a.txt", "id_*"], str(self.work), notes))
        self.assertEqual((got["a.txt"], got["c.txt"], got["e.txt"]), ("one", "two", "# three"))
        self.assertEqual(sorted(got), ["a.txt", "c.txt", "d.txt", "e.txt"])
        for said in ("b.txt (not text)", "d.txt (read, but", "f.txt (the same file as a.txt)", "id_rsa (may hold secrets)"):
            self.assertIn(said, " ".join(notes))
        with self.assertRaisesRegex(run.Failed, "nothing to read there; b.txt"):
            reader.load(["b*.txt"], str(self.work), [])

    def test_a_limit_after_the_first_pass_keeps_what_was_read(self):
        self.text(30, fit=(), extra={5: "FIT for one"})
        job = reader.Reading("q", "h", reader.load(["notes.md"], str(self.work), []), 60)

        def ask(idx, k, seat=None):
            if k:
                raise run.Limited("You've hit your usage limit")
            return "\n".join("[%d] %s" % (i + 1, "+ FIT for one" if i == 4 else "-") for i in idx), None

        with um.patch.object(job, "ask", ask):
            job.run()
        self.assertIn(": done\n", job.report)
        self.assertIn("open, decide these yourself (1)", job.report)
        self.assertIn("The usage limit was reached: 1 marked sections got no close look", job.report)
        self.assertNotIn("would find nothing new", job.report)
        self.assertTrue(state.resting("codex"))

    def test_a_section_nobody_judged_is_named_after_a_second_try(self):
        self.text(30, fit=(), extra={12: "MUTE"})
        text, err = self.read()
        self.assertFalse(err)
        self.assertIn("never: 1", text)
        self.assertIn("NOT READ, look yourself: notes.md:34", text)
        self.assertEqual(sorted(j["n"] for j in self.jobs())[-1], 30)

    def test_a_long_report_is_never_cut_in_silence(self):
        self.text(2000, fit=range(1, 2001))
        text, _ = self.read()
        self.assertLess(len(text), reader.SHOWN + 300)
        path = text.split("CUT HERE, the rest is in ")[1].split(": read it too")[0]
        self.assertEqual(Path(path).read_text().count("FIT number"), 2000)

    def test_files_outside_or_secret_are_refused_and_patterns_skip_them(self):
        self.text(10)
        (self.work / ".env").write_text("KEY=1\n")
        (self.work / "bin.md").write_bytes(b"\0\1")
        (self.tmp / "other.md").write_text("x")
        for bad in (["../other.md"], [".env"], [], ["none.md"], ["bin.md"], "notes.md", ["*.nothing"]):
            text, err = self.server().call("read_long", {"files": bad, "question": "q", "how": "h"}, 1)
            self.assertTrue(err, (bad, text))
        self.assertFalse(self.log.exists())
        text, err = self.read(["*"])
        self.assertFalse(err, text)
        self.assertIn("in 1 file,", text)

    def test_a_limit_rests_codex_and_a_dead_reader_fails(self):
        self.text(10)
        os.environ["FAKE_DO"] = "die"
        self.assertTrue(self.read()[1])
        os.environ["FAKE_DO"] = "limit"
        text, err = self.read()
        self.assertTrue(err)
        self.assertTrue(state.resting("codex"))
        self.assertIn("Do it yourself", self.read()[0])

    def test_a_cancel_and_the_end_of_the_session_leave_no_reader(self):
        self.text(2000)
        os.environ["FAKE_DO"] = "sleep"
        for closing in (False, True):
            self.log.unlink(missing_ok=True)
            job = reader.Reading("q", "h", reader.load(["notes.md"], str(self.work), []), 60)
            t = threading.Thread(target=job.run, daemon=True)
            t.start()
            self.assertTrue(until(lambda: self.log.exists() and len(self.jobs()) >= 6))
            job.end() if closing else job.cancelled.set()
            self.assertTrue(job.done.wait(20))
            pids = [j["pid"] for j in self.jobs()]
            self.addCleanup(lambda p=pids: [os.kill(x, signal.SIGKILL) for x in p if alive(x)])
            self.assertTrue(until(lambda: not any(map(alive, pids))), closing)
            self.assertFalse(list(self.tmp.glob("conductor-*")))

    def test_codex_as_the_lead_waits_in_one_call_and_hands_no_work_to_itself(self):
        with um.patch.dict(os.environ, {"TOKENREAPER_LEAD": "codex"}):
            self.assertEqual([t["name"] for t in mcp.tools()], ["read_long", "read_records", "status"])
            self.assertEqual(mcp.Server(None, None, str(self.work)).wait, mcp.WAIT_CODEX)
        self.assertEqual([t["name"] for t in mcp.tools()], ["dispatch", "read_long", "read_records", "status"])


class Cut(unittest.TestCase):
    def test_no_text_is_dropped_and_lines_stay_right(self):
        prose = "\n\n".join("Para %d. %s" % (i, "word " * (i % 200)) for i in range(120)) + "\n"
        log = "".join("2026-12-01 line %d %s\n" % (i, "x" * (i % 90)) for i in range(900))
        for text in (prose, log, "x" * 10_000, "# a\nb\n## c\n\n## d\ne\n## f\ng", "\n\n\n lone", ""):
            secs = reader.sections("f", text)
            self.assertEqual("".join("".join(s.text for s in secs).split()), "".join(text.split()))
            for s in secs:
                self.assertLessEqual(len(s.text), reader.LARGE + reader.SMALL)
                self.assertTrue(text.split("\n")[s.line - 1].startswith(s.text.split("\n")[0][:20]), (s.line, s.text[:40]))

    def test_every_section_is_in_one_piece(self):
        secs = reader.sections("f", "\n".join("## s%d\n%s\n" % (i, "w " * 200) for i in range(200)))
        cut = reader.pieces(secs, 20_000)
        self.assertEqual([i for p in cut for i in p], list(range(200)))
        self.assertTrue(all(sum(len(secs[i].text) for i in p) <= 20_000 for p in cut))

    def test_a_quote_is_found_whatever_its_marks(self):
        self.assertEqual(reader.find('"It’s gone, all of it"', "Then: it’s  gone -\nall of it. Really"), (6, 28))
        self.assertIsNone(reader.find("gone all of them", "gone all of it"))
        self.assertIsNone(reader.find("...", "a"))


class Note(Base):
    """The daemon names the tool once, when long text is named and the team is on."""

    def setUp(self):
        super().setUp()
        (self.work / "big.md").write_text("word " * 70_000)
        (self.work / "huge.md").write_text("word " * 201_000)
        (self.work / "docs").mkdir()
        for i in range(4):
            (self.work / "docs" / ("%d.txt" % i)).write_text("word " * 16_000)
        (self.work / "big.py").write_text("x = 1\n" * 30_000)

    def say(self, d, name, sid="s", host="codex", **kw):
        out = d.hook(host, {"hook_event_name": name, "session_id": sid, "cwd": str(self.work), "host_version": {"codex": "0.174.0"}.get(host, "2.1.336"), **kw})
        return (out.get("hookSpecificOutput") or {}).get("additionalContext") or ""

    def test_when(self):
        d = daemon.Daemon(daemon.no_decision)
        self.assertNotIn("read_long", self.say(d, "UserPromptSubmit", "off", prompt="Sum up big.md", turn_id="1"))
        install.set_team(True)
        for i, (prompt, want) in enumerate((("Sum up big.md", True), ("Read all of docs/ and tell me", True), ("Fix big.py", False), ("Sum up huge.md", False), ("See docs/1.txt", False),
                                            ("Sum up ../big.md and /etc/hosts and missing.md", False), ("What is 2 + 2? ./ . /", False))):
            self.assertEqual("read_long" in self.say(d, "UserPromptSubmit", "s%d" % i, prompt=prompt, turn_id="1"), want, prompt)

    def test_once_and_by_a_command_too(self):
        install.set_team(True)
        d = daemon.Daemon(daemon.no_decision)
        call = {"tool_name": "Bash", "tool_input": {"command": "head -50 big.md"}, "tool_response": "word word", "turn_id": "1"}
        self.assertEqual(self.say(d, "UserPromptSubmit", prompt="What do they say?", turn_id="1"), "")
        got = self.say(d, "PostToolUse", tool_use_id="a", **call)
        self.assertIn("[tokenReaper] big.md: 350000 characters.", got)
        self.assertIn("tools.mcp__reaper__read_long", got)
        self.assertTrue(got.endswith("you decide."), got[-80:])
        self.assertNotIn("read_long", self.say(d, "PostToolUse", tool_use_id="b", **call))

    def test_many_texts_name_read_records(self):
        for name, n in (("pages", 15), ("few", 14)):
            (self.work / name).mkdir()
            for i in range(n):
                (self.work / name / ("%d.html" % i)).write_text("word " * 1600)
        install.set_team(True)
        d = daemon.Daemon(daemon.no_decision)
        for host, call in (("codex", "tools.mcp__reaper__read_records("), ("claude-code", "the team tool read_records(")):
            got = self.say(d, "UserPromptSubmit", "r" + host, host, prompt="Make a table of all courses in pages/", turn_id="1")
            self.assertIn("15 texts, 120000 characters", got)
            self.assertIn(call, got)
            self.assertTrue(got.endswith("do that."), got[-80:])
        for prompt in ("Read few/", "Sum up big.md"):  # there it saves money but no time
            self.assertEqual(self.say(d, "UserPromptSubmit", prompt, "claude-code", prompt=prompt, turn_id="1"), "")

    def test_codex_gets_the_tool_server_and_loses_it_again(self):
        cfg = self.home / ".codex/config.toml"
        cfg.parent.mkdir()
        for before in (b'model = "gpt-6.2-sol"\n\n[tui]\nx = 1\n', None):
            cfg.unlink(missing_ok=True)
            if before:
                cfg.write_bytes(before)
            install.install("codex")
            self.assertEqual(self.reaper("team", "on")[0], 0)
            got = tomllib.loads(cfg.read_text())
            self.assertEqual(got["mcp_servers"]["reaper"]["env"]["TOKENREAPER_LEAD"], "codex")
            self.assertEqual(got.get("model"), "gpt-6.2-sol" if before else None)
            install.install("codex")
            self.assertEqual(cfg.read_text().count("[mcp_servers.reaper]"), 1)
            self.assertEqual(self.reaper("team", "off")[0], 0)
            self.assertNotIn("mcp_servers", cfg.read_text() if cfg.exists() else "")
            self.reaper("team", "on")
            install.uninstall("codex")
            self.assertEqual(cfg.read_bytes() if cfg.exists() else None, before)
            install.set_team(False)


if __name__ == "__main__":
    unittest.main()
