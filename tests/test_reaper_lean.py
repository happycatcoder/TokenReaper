"""`reaper codex` and `reaper do`: the cheap model first, the next one when it does not finish. Codex is a program that answers by its model's name."""
import io
import json
import os
import subprocess
import sys
import time
import unittest
import unittest.mock

from test_reaper_team import Base

from conductor import lean, mcp, run, state
from harness import bill, reaper

CODEX = r'''
import json, os, sys
a = sys.argv[1:]
if a[:2] == ["debug", "models"]:
    if os.environ.get("OLD_CODEX"):
        sys.exit(2)
    print(json.dumps({"models": [{"slug": "gpt-6.1-terra", "base_instructions": "long", "model_messages": {"x": 1}, "tool_mode": "code_mode_only"}]}))
elif a[0] == "sandbox":
    a = a[a.index("--") + 1:]
    os.execvp(a[0], a)
elif a[:2] == ["features", "list"]:
    print("apps  stable  true\nplugins  stable  true\nshell_tool  stable  true\ngoals  stable  false")
else:
    if "exec" not in a:
        print(json.dumps(a))
        sys.exit()
    model = a[a.index("-m") + 1]
    open(os.environ["FAKE_LOG"], "a").write(json.dumps({"argv": a, "stdin": sys.stdin.read()}) + "\n")
    if "ONCE" in os.environ:
        n = len(open(os.environ["FAKE_LOG"]).readlines())
        print(json.dumps({"type": "thread.started", "thread_id": "t1"}))
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.loads(os.environ["ONCE"])[n - 1]}}))
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 9 * n, "cached_input_tokens": 4 * (n - 1), "output_tokens": 2 * n}}))
        sys.exit()
    said, code = json.loads(os.environ["SAYS"])[model]
    if said == "BREAK":
        sys.exit("it broke")
    for e in ({"type": "item.completed", "item": {"type": "command_execution", "command": "python3 t.py", "exit_code": code, "aggregated_output": ""}},
              {"type": "item.completed", "item": {"type": "agent_message", "text": said}},
              {"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": 4, "output_tokens": 2}}):
        print(json.dumps(e))
'''
LUNA, TERRA, SOL = lean.SMALL[0], lean.MIDDLE[0], lean.STRONG[0]


class Agent(Base):
    def setUp(self):
        super().setUp()
        os.environ["PATH"] += ":/usr/bin:/bin:/usr/sbin"  # git, ps, lsof
        state.set_enabled(True)
        self.fake("codex", CODEX)
        subprocess.run(["git", "init", "-q"], cwd=self.work, check=True)
        (self.work / "a.py").write_text("x = 1\n")
        self.first = unittest.mock.patch.object(lean.Ladder, "once", lambda *a: None)  # the agent alone; Once below has the first request
        self.first.start()
        self.addCleanup(self.first.stop)

    def go(self, says, **files):
        os.environ["SAYS"] = json.dumps({m: s for m, s in zip((LUNA, TERRA, SOL), says)})
        for name, text in files.items():
            (self.work / name.replace("_", ".")).write_text(text)
        job = lean.Ladder("Fix it", str(self.work), 60)
        job.run()
        log = [json.loads(x) for x in open(os.environ["FAKE_LOG"])]
        return job.report, log, [x["argv"][x["argv"].index("-m") + 1] for x in log]


class Lean(Agent):
    def test_a_look_shows_what_changed_with_its_new_numbers(self):
        old = "".join("line %d\n" % i for i in range(1, 61))
        new = old.replace("line 30\n", "line 30\nnew\n")
        got = lean.since(old, new)
        self.assertIn("31|new\n32|line 31", got)
        self.assertIn("(lines 1-22 are as shown before, there as lines 1-22)", got)
        self.assertIn("(lines 40-61 are as shown before, there as lines 39-60)", got)
        self.assertEqual(lean.since(None, new), lean.numbered(new))
        self.assertEqual(lean.since("a\nb\n", "a\nc\n"), "1|a\n2|c")

    def test_the_small_model_alone_when_it_finishes(self):
        report, log, models = self.go([("Fixed.\nDONE", 0)] * 3)
        self.assertEqual(models, [LUNA])
        self.assertIn("answer (its own words, to the end):\nFixed.\nmodel %s: 9 tokens read, 4 of them from the cache, 2 written" % LUNA, report)
        self.assertIn("workspace-write", log[0]["argv"])

    def test_open_a_failed_command_or_a_crash_moves_up_and_says_why(self):
        for first in (("Half of it.\nOPEN", 0), ("All good.\nDONE", 1), ("No word at the end", 0), ("BREAK", 0)):
            with self.subTest(first):
                open(os.environ["FAKE_LOG"], "w").close()
                report, log, models = self.go([first, ("Fixed.\nDONE", 0), ("-", 0)])
                self.assertEqual(models, [LUNA, TERRA])
                self.assertIn({"BREAK": "it broke"}.get(first[0], first[0].split("\n")[0]), log[1]["stdin"].split("They said:\n")[1])
                self.assertTrue(log[1]["stdin"].startswith("Fix it\n"))
                self.assertNotIn("not finished:", report)

    def test_documents_or_many_files_never_go_to_the_small_model(self):
        self.assertEqual(self.go([("DONE", 0)] * 3, README_md="Rules")[2], [TERRA])
        (self.work / "README.md").unlink()
        for n in "bcd":
            (self.work / (n + ".py")).write_text("")
        self.assertEqual([m for m, _ in lean.rungs(str(self.work))], [TERRA, SOL])

    def test_when_nobody_finishes_the_report_says_so(self):
        report, _, models = self.go([("Hm.\nOPEN", 0)] * 3)
        self.assertEqual(models, [LUNA, TERRA, SOL])
        self.assertIn("(not finished: ", report)

    def test_many_texts_bring_the_reading_tools(self):
        (self.work / "pages").mkdir()
        for i in range(20):
            (self.work / "pages" / ("%d.txt" % i)).write_text("x" * 6000)
        _, log, models = self.go([("DONE", 0)] * 3)
        self.assertNotIn("read_records", log[0]["stdin"])  # the task does not name them
        open(os.environ["FAKE_LOG"], "w").close()
        job = lean.Ladder("Facts from pages/ into a.json", str(self.work), 60)
        job.run()
        run1 = json.loads(open(os.environ["FAKE_LOG"]).readline())
        self.assertIn("read_records", run1["stdin"])
        self.assertIn('mcp_servers.reaper.env.TOKENREAPER_READS="1"', run1["argv"])
        with unittest.mock.patch.dict(os.environ, {lean.sandbox.TAG: "conductor-x", "TOKENREAPER_LEAD": "codex"}):
            self.assertEqual(mcp.tools(), [])
            with unittest.mock.patch.dict(os.environ, {"TOKENREAPER_READS": "1"}):
                self.assertEqual([t["name"] for t in mcp.tools()], ["read_long", "read_records", "status"])
                self.assertIn("does not hand work on", self.server().call("dispatch", {"cli": "codex", "task": "x"}, 1)[0])

    def test_text_beyond_the_readers_goes_straight_to_the_strong_model(self):
        (self.work / "calls.md").write_text("x " * 510_000)
        job = lean.Ladder("Find what fits in calls.md", str(self.work), 60)
        os.environ["SAYS"] = json.dumps({SOL: ("DONE", 0)})
        job.run()
        log = [json.loads(x) for x in open(os.environ["FAKE_LOG"])]
        self.assertEqual([x["argv"][x["argv"].index("-m") + 1] for x in log], [SOL])
        self.assertNotIn("read_long", log[0]["stdin"])
        self.assertNotIn("mcp_servers", " ".join(log[0]["argv"]))

    def test_outside_git_nothing_starts(self):
        __import__("shutil").rmtree(self.work / ".git")
        job = lean.Ladder("Fix it", str(self.work), 60)
        job.run()
        self.assertIn("git init", job.report)
        self.assertFalse(os.path.exists(os.environ["FAKE_LOG"]))

    def test_outside_git_do_tells_the_person_what_to_do(self):
        __import__("shutil").rmtree(self.work / ".git")
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.work)
        for path, want in ((os.environ["PATH"], "run `git init` and commit first"), (str(self.bin), "git is not installed")):
            with unittest.mock.patch.dict(os.environ, PATH=path):
                out = io.StringIO()
                self.assertEqual(reaper.main(["do", "Fix it"], out), 1)
            self.assertIn(want, out.getvalue())
            self.assertNotIn("read-only", out.getvalue())
            self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertFalse(os.path.exists(os.environ["FAKE_LOG"]))

    def test_options(self):
        alone, watched = lean.options(), lean.options(alone=False)
        self.assertIn("plugins", alone)
        self.assertNotIn("plugins", watched)  # the user's own stay when the user is there
        self.assertNotIn("--ignore-user-config", watched)
        self.assertNotIn("shell_tool", alone + watched)
        self.assertNotIn("goals", alone)  # off already
        m = json.loads((state.home() / "lean-alone.json").read_text())["models"][0]
        self.assertEqual((m["slug"], m["model_messages"], m["tool_mode"]), ("gpt-6.1-terra", None, None))
        self.assertIn("This machine: ", m["base_instructions"])
        os.environ["OLD_CODEX"] = "1"
        self.addCleanup(os.environ.pop, "OLD_CODEX")
        self.assertEqual(lean.options(), [])

    def test_the_commands(self):
        out = io.StringIO()
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.work)
        os.environ["SAYS"] = json.dumps({LUNA: ("Fixed.\nDONE", 0)})
        self.assertEqual(reaper.main(["do", "Fix", "--json", "it"], out), 0)
        self.assertIn("Fixed.", out.getvalue())
        self.assertIn("Fix --json it", open(os.environ["FAKE_LOG"]).read())
        self.assertEqual(reaper.main(["do"], out), 2)
        got = subprocess.run([__import__("sys").executable, "-m", "harness.reaper", "codex", "--help", "x"], cwd=lean.run.REPO, capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual(json.loads(got.stdout)[-2:], ["--help", "x"], got.stderr)

    def test_a_hand_off_that_writes_uses_it_unless_a_model_is_named(self):
        os.environ["SAYS"] = json.dumps({LUNA: ("Fixed.\nDONE", 0), "gpt-9": ("Mine.", 0)})
        s = self.server()
        self.assertIn("model %s: 9" % LUNA, s.call("dispatch", {"cli": "codex", "task": "Fix it", "write": True}, 1)[0])
        self.assertNotIn("\nmodel ", s.call("dispatch", {"cli": "codex", "task": "Fix it", "write": True, "model": "gpt-9"}, 2)[0])


class Once(Agent):
    def setUp(self):
        super().setUp()
        self.first.stop()
        self.addCleanup(os.environ.pop, "ONCE", None)

    def once(self, *answers):
        os.environ["ONCE"] = json.dumps(answers)
        return self.go([("DONE", 0)] * 3)

    def test_edits_and_check_from_one_answer(self):
        report, log, models = self.once("@@ a.py 1-1\nx = 2\n@@ new/b.py new\ny = 3\n@@ check\ngrep -q 'x = 2' a.py\n@@ report\nTwo now.\nDONE")
        self.assertEqual(models, [LUNA])
        self.assertEqual([(self.work / f).read_text() for f in ("a.py", "new/b.py")], ["x = 2\n", "y = 3\n"])
        self.assertIn("read-only", log[0]["argv"])
        self.assertIn("1|x = 1", log[0]["stdin"])
        self.assertIn("Two now.", report)
        self.assertTrue(report.split("\n")[0].endswith(": done"))

    def test_a_failed_check_goes_back_into_the_same_conversation(self):
        report, log, _ = self.once("@@ a.py 1\nx = 2\n@@ check\necho broken; false\n@@ report\n-\nDONE", "@@ a.py 1+\ny = 1\n@@ check\ntrue\n@@ report\nNow.\nDONE")
        self.assertEqual(log[1]["argv"][-3:], ["resume", "t1", "-"])
        self.assertIn("broken", log[1]["stdin"])
        self.assertIn("=== a.py now\n1|x = 2", log[1]["stdin"])
        self.assertEqual((self.work / "a.py").read_text(), "x = 2\ny = 1\n")
        self.assertIn("9 tokens read, 4 of them from the cache, 2 written", report.split("\n")[-2])  # the second request alone
        self.assertRegex(report.split("\n")[-1], r"^cost: \$0\.0000 at list price; the same tokens on gpt-6\.3-astra")

    def test_what_a_second_look_changes_is_looked_at_too_and_it_sees_what_the_check_printed(self):
        (self.work / "README.md").write_text("Rules")
        many = "@@ b.py new\n" + "x = 1\n" * 60 + "@@ check\necho seen\n@@ report\nWrote it.\nDONE"
        report, log, models = self.once(many, "@@ b.py 1\nx = 2\n@@ check\necho again\n@@ report\nFixed.\nDONE", "DONE")
        self.assertEqual(models, [TERRA] * 3)
        self.assertIn("It printed:\nseen", log[1]["stdin"])
        self.assertIn("It printed:\nagain", log[2]["stdin"])
        self.assertIn("Fixed.", report)

    def test_saved_adds_up_what_the_tasks_cost(self):
        path = state.home() / "conductor/do.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        now = lean.time.time()
        path.write_text("".join(json.dumps(x) + "\n" for x in (
            {"at": now, "used": [[LUNA, 1_000_000, 0, 0]]}, {"at": now, "used": [["unknown", 5, 0, 0]]}, {"at": 0, "used": [[SOL, 9, 0, 9]]})) + "cut sh")
        got = lean.bill.saved(path)
        self.assertEqual((got["tasks"], round(got["usd_list"], 3), round(got["usd_strong"], 3)), (1, .1, 8.0))

    def test_saved_with_tasks_that_used_nothing(self):
        log = self.work / "do.jsonl"
        log.write_text(json.dumps({"at": time.time(), "used": []}) + "\n")
        self.assertEqual(bill.saved(log)["tasks"], 0)

    def test_a_check_stopped_for_time_ends_the_job(self):
        with unittest.mock.patch.object(lean, "CHECK_FOR", 1):
            report, log, models = self.once("@@ a.py 1\nx = 2\n@@ check\nsleep 60\n@@ report\nTwo now.\nDONE", "@@ check\ntrue\n@@ report\nNow.\nDONE")
        self.assertEqual(models, [LUNA])  # nobody is asked again
        self.assertTrue(report.split("\n")[0].endswith(": failed"))
        for said in ("stopped after 1 s: it needs longer", "changed files (1): a.py", "check `sleep 60`: exit 124", "Two now."):
            self.assertIn(said, report)
        self.assertEqual((self.work / "a.py").read_text(), "x = 2\n")

    def test_a_check_that_ends_with_124_by_itself_is_a_failed_one(self):
        _, log, models = self.once("@@ a.py 1\nx = 2\n@@ check\nexit 124\n@@ report\n-\nDONE", "@@ check\ntrue\n@@ report\nNow.\nDONE")
        self.assertEqual(models, [LUNA, LUNA])

    def test_no_edits_moves_on_to_the_agent(self):
        os.environ["ONCE"] = json.dumps(["I would have to look first.\nOPEN"] + ["Fixed.\nOPEN"] * 9)
        _, log, models = self.go([("DONE", 0)] * 3)
        self.assertEqual(models, [LUNA, LUNA, TERRA, SOL])
        self.assertIn("Nothing was changed or checked.", log[2]["stdin"])
        self.assertIn("workspace-write", log[3]["argv"])

    def test_the_small_model_may_forget_the_last_word_the_middle_one_not(self):
        for doc, want in ((None, [LUNA]), ("Rules", [TERRA, TERRA])):
            with self.subTest(doc):
                (self.work / "a.py").write_text("x = 1\n")
                open(os.environ["FAKE_LOG"], "w").close()
                os.environ["ONCE"] = json.dumps(["@@ a.py 1\nx = 2\n@@ check\ntrue\n@@ report\nFixed it.", "@@ check\ntrue\n@@ report\nFixed it. DONE"])
                report, _, models = self.go([("DONE", 0)] * 3, **({"README_md": doc} if doc else {}))
                self.assertEqual(models, want)
                self.assertIn("Fixed it.", report)

    def test_the_small_model_cannot_change_what_a_test_expects(self):
        (self.work / "a.py").write_text("x = 1\nassert x == 2\n")
        os.environ["ONCE"] = json.dumps(["@@ a.py 2\nassert x == 1\n@@ check\ntrue\n@@ report\nFits now. DONE", "@@ a.py 1\nx = 2\n@@ check\ntrue\n@@ report\nFixed. DONE"])
        _, log, models = self.go([("DONE", 0)] * 3)
        self.assertIn("it changes what a test expects (assert x == 2)", log[1]["stdin"])
        self.assertEqual((self.work / "a.py").read_text(), "x = 2\nassert x == 2\n")
        self.assertEqual(models, [LUNA, LUNA])
        self.assertEqual(lean.unasked([("t.py", "  self.assertEqual(a, 1)\n", "    self.assertEqual(a, 1)\n"), ("b.js", "expect(a).toBe(1)\nx\n", None)]), ["expect(a).toBe(1)"])

    def test_the_check_of_a_refused_answer_is_not_lost(self):
        (self.work / "README.md").write_text("Rules")
        check = "@@ check\ngrep -q 'x = 4' a.py\n@@ report\nR\nDONE"
        report, log, _ = self.once("@@ a.py 1\nx = 2\n@@ check\ntrue\n@@ report\nhalf\nOPEN", "@@ a.py 9\nx = 3\n" + check, "@@ a.py 1\nx = 3\n@@ report\nR2\nDONE", *["@@ report\nHm.\nOPEN"] * 9)
        self.assertIn("exit code 1", log[3]["stdin"])
        self.assertNotIn("`true`: exit 0", report)

    def test_without_an_earlier_check_one_is_asked_for(self):
        _, log, _ = self.once("@@ a.py 9\nx = 3\n@@ report\nR\nDONE", "@@ a.py 1\nx = 2\n@@ check\ntrue\n@@ report\nR\nDONE")
        self.assertIn("Give the @@ check too.", log[1]["stdin"])
        self.assertNotIn("Leave out @@ check", log[1]["stdin"])

    def test_a_new_check_without_edits_is_run(self):
        (self.work / "README.md").write_text("Rules")
        new = "@@ b.py new\n" + "y = 1\n" * 60 + "@@ check\ntrue\n@@ report\nBuilt.\nDONE"
        _, log, _ = self.once(new, "@@ check\nfalse\n@@ report\nThe old one missed the point.\nDONE", *["@@ report\nHm.\nOPEN"] * 9)
        self.assertIn("exit code 1", log[2]["stdin"])

    def test_what_a_test_expects_however_it_is_written(self):
        for f, old, new, gone in (("a.py", "assert (\n  x ==\n  2\n)\n", "assert (\n  x ==\n  1\n)\n", 1), ("a.py", "assert f()\nx()\nassert f()\n", "assert f()\nx()\n", 1),
                                  ("t/test_a.py", "for a, want in [(1, 2)]:\n    pass\n", "for a, want in [(1, 3)]:\n    pass\n", 1), ("a.py", "assert x  ==  2\n", "assert x == 2\ny = 1\n", 0)):
            with self.subTest(old):
                self.assertEqual(len(lean.unasked([(f, old, new)])), gone)

    def test_what_python_leaves_behind_is_no_change_and_no_file_of_the_project(self):
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
            report, _, _ = self.once("@@ a.py 1\nx = 2\n@@ check\npython3 -c 'import a; assert a.x == 2'\n@@ report\nDONE")
        self.assertIn("changed files (1): a.py\n", report)
        self.assertFalse((self.work / "__pycache__").exists())
        (self.work / "__pycache__").mkdir()
        (self.work / "__pycache__/a.cpython-313.pyc").write_bytes(b"x\0")
        self.assertEqual(lean.names(str(self.work)), ["a.py"])
        self.assertEqual(lean.rungs(str(self.work))[0], lean.SMALL)
        job = lean.Ladder("x", str(self.work), 60)
        self.assertIn("changed files: none reported", job.compose("done", "", {"answer": "", "checks": [], "files": [str(self.work / "__pycache__/a.cpython-313.pyc")]}))

    def test_a_doctest_is_an_expectation(self):
        doc = 'def days(a, b):\n    """Both ends count.\n\n    >>> days(1, 3)\n    3\n    >>> days(1, 1)\n    1\n    """\n    return b - a\n'
        for new, gone in ((doc.replace("    3\n", "    2\n"), 1), (doc.replace("    >>> days(1, 1)\n    1\n", ""), 1), (doc.replace("days(1, 1)\n", "days(1, 1)  # doctest: +SKIP\n"), 1),
                          (doc.replace("b - a", "b - a + 1"), 0), (doc.replace("    1\n", "    1\n    >>> days(2, 9)\n    8\n"), 0), ("import os\n\n\n" + doc.replace("Both", "All"), 0)):
            with self.subTest(new):
                self.assertEqual(len(lean.unasked([("dates.py", doc, new)])), gone)
        self.assertEqual(lean.unasked([("dates.py", doc, doc.replace("    3\n", "    2\n"))]), [">>> days(1, 3) gives 3"])
        (self.work / "a.py").write_text(doc)
        _, log, _ = self.once("@@ a.py 5\n    2\n@@ check\ntrue\n@@ report\nDONE", "@@ a.py 9\n    return b - a + 1\n@@ check\ntrue\n@@ report\nDONE")
        self.assertIn("it changes what a test expects (>>> days(1, 3) gives 3)", log[1]["stdin"])
        self.assertEqual((self.work / "a.py").read_text(), doc.replace("b - a", "b - a + 1"))

    def test_a_test_that_is_skipped_or_ends_early_counts_as_changed(self):
        test = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(f(), 1)\n\n    def test_b(self):\n        self.assertEqual(f(), 2)\n"
        at = lambda line, before, text=test: text.replace(before, line + "\n" + before, 1)
        skipped = at('    @unittest.skip("later")', "    def test_a")
        for f, old, new, why in (("test_a.py", test, skipped, "skip"), ("a.py", test, at('@unittest.skip("later")', "class T"), "skip"),
                                 ("a.py", skipped, at("    @unittest.expectedFailure", "    def test_b", skipped), "skip"),  # one skip is there already
                                 ("test_a.py", test, at("        self.skipTest('x')", "        self.assertEqual(f(), 1)"), "skip"), ("a.py", test, at("raise SystemExit(0)", "class T"), "exit 0"),
                                 ("a.py", test, at("        return", "        self.assertEqual(f(), 2)"), "ends early"), ("a.py", test, at("        sys.exit()", "        self.assertEqual(f(), 1)"), "ends early"),
                                 ("t.test.js", "it('a', () => {\n  expect(f()).toBe(1)\n})\n", "it.skip('a', () => {\n  expect(f()).toBe(1)\n})\n", "skip"),
                                 ("t.test.js", "it('a', () => {\n  expect(f()).toBe(1)\n})\n", "it('a', () => {\n  return;\n  expect(f()).toBe(1)\n})\n", "ends early")):
            with self.subTest(new):
                self.assertIn(why, "\n".join(lean.unasked([(f, old, new)])))
        for f, old, new in (("a.py", "x = 1\n", "import sys\nsys.exit(0)\n"), ("a.py", test, test + "\n\ndef g(x):\n    if x:\n        return\n    raise SystemExit(0)\n"),
                            ("test_a.py", skipped, skipped + "\n    def test_c(self):\n        self.assertEqual(f(), 3)\n"), ("test_a.py", None, skipped)):
            with self.subTest(new):
                self.assertEqual(lean.unasked([(f, old, new)]), [])

    def test_a_deleted_file_does_not_make_a_small_project_large(self):
        (self.work / "b.py").write_text("y = 1\n")
        subprocess.run(["git", "add", "-A"], cwd=self.work, check=True)
        (self.work / "b.py").unlink()
        self.assertNotIn("b.py", lean.whole(str(self.work)))

    def test_not_done_is_not_done(self):
        self.assertFalse(lean.WORD.search("It is not DONE")[0].startswith("DONE"))
        self.assertTrue(lean.WORD.search("It is fixed. DONE")[0].startswith("DONE"))

    def test_a_check_that_checks_nothing_or_hides_a_failure(self):
        for check in ("# no tests here", "(echo FAILED; exit 1) | tail -5"):
            with self.subTest(check):
                (self.work / "a.py").write_text("x = 1\n")
                open(os.environ["FAKE_LOG"], "w").close()
                os.environ["ONCE"] = json.dumps(["@@ a.py 1\nx = 2\n@@ check\n%s\n@@ report\n-\nDONE" % check] + ["@@ report\nHm.\nOPEN"] * 9)
                report, log, _ = self.go([("DONE", 0)] * 3)
                self.assertGreater(len(log), 1)
                self.assertIn("(not finished: ", report)

    def test_a_file_that_does_not_compile_fails_the_check(self):
        report, log, _ = self.once("@@ a.py 1\nfor x in y:\n@@ check\ntrue\n@@ report\n-\nDONE", "@@ a.py 1\nx = 2\n@@ check\ntrue\n@@ report\nNow.\nDONE")
        self.assertIn("a.py does not compile", log[1]["stdin"])
        self.assertTrue(report.split("\n")[0].endswith(": done"))
        self.assertIsNone(lean.broken([("p.py", "print 1\n", "print 2\n"), ("a.txt", None, "for\n")]))  # another Python: not for this one to judge

    def test_much_new_code_is_gone_over_once_more(self):
        (self.work / "README.md").write_text("Rules")
        new = "@@ b.py new\n" + "y = 1\n" * 60 + "@@ check\ntrue\n@@ report\nBuilt.\nDONE"
        report, log, models = self.once(new, "@@ report\nDONE")
        self.assertEqual(models, [TERRA, TERRA])
        self.assertIn("sentence by sentence", log[1]["stdin"])
        self.assertIn("Built.", report)
        self.assertIn("check `true`: exit 0", report)
        self.assertTrue(report.split("\n")[0].endswith(": done"))

    def test_what_passed_before_does_not_cover_what_came_after(self):
        (self.work / "README.md").write_text("Rules")
        new = "@@ b.py new\n" + "y = 1\n" * 60 + "@@ check\ntrue\n@@ report\nBuilt.\nDONE"
        for answers in ((new, "@@ b.py 1\ny = (\n@@ check\nexit 1\n@@ report\n-\nDONE", "@@ report\nDONE"),
                        ("@@ a.py 1\ny = (\n@@ check\ntrue\n@@ report\n-\nDONE", "@@ check\ntrue\n@@ report\n-\nDONE")):
            with self.subTest(answers[0][:9]):
                open(os.environ["FAKE_LOG"], "w").close()
                (self.work / "b.py").unlink(missing_ok=True)
                (self.work / "a.py").write_text("x = 1\n")
                report, _, _ = self.once(*answers, *["@@ report\nHm.\nOPEN"] * 9)
                self.assertIn("(not finished: ", report)
        open(os.environ["FAKE_LOG"], "w").close()
        (self.work / "b.py").unlink(missing_ok=True)
        (self.work / "a.py").write_text("x = 1\n")
        report, log, _ = self.once(new, "DONE")  # nothing but the word
        self.assertEqual((len(log), report.split("\n")[0].endswith(": done")), (2, True))
        self.assertIsNone(lean.broken([("a.py", None, "-" * 200_000 + "1")]))

    def test_a_folder_of_a_repository_or_a_document_that_cannot_be_shown(self):
        (self.work / "sub").mkdir()
        (self.work / "sub" / "b.py").write_text("y = 1\n")
        self.assertIsNone(lean.whole(str(self.work / "sub")))
        self.assertEqual(lean.rungs(str(self.work / "sub")), [lean.STRONG])
        (self.work / "RULES.docx").write_bytes(b"PK\0")
        self.assertIsNone(lean.whole(str(self.work)))

    def test_secrets_and_binaries_are_not_sent(self):
        (self.work / ".env").write_text("PASS=hunter22")
        (self.work / "p.png").write_bytes(b"\x89PNG\0")
        t = lean.whole(str(self.work))
        self.assertEqual(t, {".env": None, "a.py": "x = 1\n", "p.png": None})
        with self.assertRaises(ValueError):
            lean.edits("@@ .env 1\nx", t)
        (self.work / "mixed.txt").write_bytes(b"1\r\n2\n")
        self.assertIsNone(lean.whole(str(self.work)))
        (self.work / "mixed.txt").unlink()
        (self.work / "big.txt").write_text("x" * 40_000)
        self.assertIsNone(lean.whole(str(self.work)))

    def write(self, *todo, before=""):
        return subprocess.run([sys.executable, "-I", "-c", before + lean.WRITE], input=json.dumps(todo), cwd=self.work, capture_output=True, text=True)

    def test_a_write_that_fails_or_is_killed_leaves_every_file_as_it_was(self):
        big = "mine\n" * 10_000
        for f in ("a.txt", "b.txt"):
            (self.work / f).write_text(big)
        os.chmod(self.work / "a.txt", 0o755)
        there = sorted(p.name for p in self.work.iterdir())
        todo = [["b.txt", big, None], ["a.txt", big, big + "more\n"], ["new/c.txt", None, "c"]]
        full = "import resource, signal\nsignal.signal(signal.SIGXFSZ, signal.SIG_IGN)\nresource.setrlimit(resource.RLIMIT_FSIZE, (8192, 8192))\n"
        second = "import os\nreal, n = os.replace, []\ndef fail(a, b):\n    n.append(1)\n    if len(n) == 2: raise OSError(5, 'no')\n    real(a, b)\nos.replace = fail\n"
        for before, what in ((full, todo), (second, todo), ("", [*todo[:2], ["d.txt", None, "\ud800"]])):
            r = self.write(*what, before=before)
            self.assertIn("no file was changed", r.stderr)
            self.assertEqual([(self.work / f).read_text() for f in ("a.txt", "b.txt")], [big, big])
            self.assertEqual(sorted(p.name for p in self.work.iterdir() if p.name != "new"), there)
        killed = self.write(*todo, before="import os, signal\nos.replace = lambda a, b: os.kill(os.getpid(), signal.SIGKILL)\n")
        self.assertEqual((killed.returncode, (self.work / "a.txt").read_text()), (-9, big))
        self.assertEqual(self.write(["a.txt", big, "x"], ["b.txt", None, "y"], ["n.txt", None, "z"]).returncode, 0)
        self.assertEqual((os.stat(self.work / "a.txt").st_mode & 0o777, (self.work / "n.txt").read_text()), (0o755, "z"))
        self.assertEqual(os.stat(self.work / "n.txt").st_mode & 0o777, 0o666 & ~self.umask())

    @staticmethod
    def umask():
        got = os.umask(0)
        os.umask(got)
        return got

    def test_what_sets_up_agents_or_git_is_not_changed(self):
        for f in (".claude/settings.json", "sub/.codex/config.toml", ".git/hooks/pre-commit", ".Git/config", ".mcp.json"):
            with self.subTest(f), self.assertRaisesRegex(ValueError, "agents or git"):
                lean.edits("@@ %s new\nx" % f, {})
        self.assertEqual(lean.edits("@@ b.txt 1\ny", {"b.txt": "\ufeffx\nz"})[0], [("b.txt", "\ufeffx\nz", "\ufeffy\nz")])

    def test_edits(self):
        t = {"a.py": "1\r\n2\r\n3\r\n"}
        self.assertEqual(lean.edits("@@ a.py 3-3\n@@ a.py 0+\nz\n@@ a.py 2-1\nb\n@@ a.py 9-2\n@@ a.py 1\ny", t)[0], [("a.py", t["a.py"], "z\r\ny\r\nb\r\n2\r\n")])
        self.assertEqual(lean.edits("@@ a.py 1+\nA\n@@ a.py 1+\nB", t)[0][0][2], "1\r\nA\r\nB\r\n2\r\n3\r\n")  # two at one place keep their order
        for bad in ("@@ ../x.py new\nx", "@@ /tmp/x new\nx", "@@ a.py gone\n@@ a.py 1\nx", "@@ d.md new\n# Format\n@@ check\nmore\n@@ check\ntrue", "@@ d.md new\n@@ check\nx\n@@ e.py new\ny",
                    "@@ x.diff new\n@@ -1 +1 @@ make new", "@@ a.py 1-2\nx\n@@ a.py 2-3\ny", "@@ a.py 9\nx", "@@ b.py 1\nx", "@@ a.py new\nx", "@@ a.py 3-1\nx"):
            with self.subTest(bad), self.assertRaises(ValueError):
                lean.edits(bad, t)


if __name__ == "__main__":
    unittest.main()
