"""A task in a project too large to send whole (conductor/large.py): what the model asks to see, what it may change, and when it counts as finished."""
import json
import os
import subprocess
import time
import unittest
from unittest import mock as um

from test_reaper_lean import Agent

from conductor import large, lean, run

EDIT = "@@ big/a.py 2\n    return x + 1\n@@ check\npython3 -c 'from big.a import up; assert up(1) == 2'\n@@ report\nIt adds one now.\nDONE"
OVER = "@@ report\nDONE"


class Large(Agent):
    def setUp(self):
        super().setUp()
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the fake answers within the second in which Python takes a changed file for the old one
        self.first.stop()
        self.addCleanup(self.first.start)
        (self.work / "big").mkdir()
        (self.work / "big/a.py").write_text("def up(x):\n    return x\n")
        (self.work / "big/long.py").write_text("".join("def f%d():\n    return %d\n\n\n" % (i, i) for i in range(2000)))
        (self.work / "AGENTS.md").write_text("Keep it short.\n")
        (self.work / ".env").write_text("KEY=hidden\n")
        self.commit()

    def commit(self):
        for a in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
            subprocess.run(["git", *a], cwd=self.work, check=True)

    def solve(self, *answers, task="`up(1)` gives 1, not 2"):
        open(os.environ["FAKE_LOG"], "w").close()
        os.environ["ONCE"] = json.dumps(answers)
        job = lean.Ladder(task, str(self.work), 300)  # a busy machine takes a second for each of up to 13 answers
        job.run()
        return job, [json.loads(x) for x in open(os.environ["FAKE_LOG"]).read().splitlines()]

    def test_it_looks_edits_checks_and_goes_over_it_once(self):
        job, log = self.solve("@@ look\nbig/a.py\nbig/long.py\nbig/long.py 5-6\nfind def f199\\d in big\n.env\nnope.py", EDIT, OVER)
        self.assertTrue(job.finished(), job.report)
        self.assertEqual((self.work / "big/a.py").read_text(), "def up(x):\n    return x + 1\n")
        first, looked, over = (x["stdin"] for x in log)
        for x in ("Keep it short.", "big/long.py 5", "where `up` stands"):
            self.assertIn(x, first)
        self.assertNotIn("return 1999", first)
        for x in ("2|    return x", "8000 lines, outline", "5|def f1():", "10 lines", "may hold secrets", "there is no such file"):
            self.assertIn(x, looked)
        self.assertNotIn("hidden", first + looked)
        self.assertIn("go over it once", over)
        self.assertTrue(all("read-only" in x["argv"] for x in log))
        self.assertIn("resume", log[1]["argv"])
        self.assertIn("It adds one now.", job.report)
        self.assertEqual({m for m, _ in job.tried}, {lean.LARGE[0]})

    def test_lines_it_never_saw_are_shown_before_they_can_be_changed(self):
        job, log = self.solve(EDIT, EDIT, OVER)
        self.assertIn("Nothing was applied", log[1]["stdin"])
        self.assertIn("2|    return x", log[1]["stdin"])
        self.assertTrue(job.finished())

    def test_rules_of_a_folder_come_with_its_files(self):
        (self.work / "big/AGENTS.md").write_text("Folder rule.\n")
        self.commit()
        _, log = self.solve("@@ look\nbig/a.py", EDIT, OVER)
        self.assertNotIn("Folder rule.", log[0]["stdin"])
        self.assertIn("Folder rule.", log[1]["stdin"])

    def test_rules_above_the_folder_hold_too(self):
        (self.work / "sub").mkdir()
        self.assertIn("Keep it short.", large.above(str(self.work / "sub")))
        self.assertEqual(large.above(str(self.work)), "")
        sub = self.work / "sub"
        self.write("sub/a.py", "x = 1\n")
        self.commit()
        self.assertTrue(large.fits(str(sub)))
        for text in ("x" * 30_000, None):
            (self.work / "AGENTS.md").unlink()
            if text:
                self.write("AGENTS.md", text)
            else:
                os.symlink(self.home / "private.txt", self.work / "AGENTS.md")
            self.assertFalse(large.fits(str(sub)))

    def test_many_rules_come_one_after_the_other(self):
        for f in ("r/AGENTS.md", "r/s/AGENTS.md", "r/s/s/AGENTS.md"):
            self.write(f, "Rule of %s.\n" % f + ("y" * 99 + "\n") * 170)
        self.write("r/s/s/z.py", "z = 1\n")
        self.commit()
        v = large.View(str(self.work))
        first, second = v.answer("r/s/s/z.py 1"), v.answer("r/s/s/z.py 1")
        self.assertIn("z = 1", first)
        for f in ("r/AGENTS.md", "r/s/AGENTS.md", "r/s/s/AGENTS.md"):
            self.assertIn("Rule of %s." % f, first + second)

    def test_a_failed_check_goes_back_and_numbers_move_with_the_edits(self):
        job, log = self.solve("@@ look\nbig/a.py", EDIT.replace("x + 1", "x + 2").replace("@@ big/a.py 2\n", "@@ big/a.py 0+\n# top\n@@ big/a.py 2\n"),
                              "@@ big/a.py 3\n    return x + 1\n@@ report\nRight now.\nDONE", OVER)
        self.assertIn("exit code 1", log[2]["stdin"])
        self.assertIn("3|    return x + 2", log[2]["stdin"])
        self.assertTrue(job.finished(), job.report)
        self.assertEqual((self.work / "big/a.py").read_text(), "# top\ndef up(x):\n    return x + 1\n")

    def test_a_check_stopped_for_time_ends_the_job(self):
        with um.patch.object(lean, "CHECK_FOR", 1):
            job, log = self.solve("@@ look\nbig/a.py", EDIT.replace("@@ check\n", "@@ check\nsleep 60\n"), OVER)
        self.assertEqual(len(log), 2)
        self.assertIn("it needs longer", job.report)
        self.assertIn("big/a.py", job.report)

    def test_what_it_cannot_finish_goes_to_the_agent(self):
        job, log = self.solve(*["@@ look\nbig/a.py"] * large.TURNS, "I cannot.\nOPEN")
        self.assertEqual(len(log), large.TURNS + 1)
        self.assertIn("workspace-write", log[-1]["argv"])
        self.assertFalse(job.finished())

    def test_it_says_nothing_is_to_do(self):
        job, log = self.solve("@@ check\ntrue\n@@ report\nIt is right.\nDONE", "I see nothing.\nDONE")
        self.assertIn("workspace-write", log[1]["argv"])

    def write(self, f, text):
        (self.work / f).parent.mkdir(parents=True, exist_ok=True)
        (self.work / f).write_text(text)

    def test_nothing_outside_the_project_and_no_secret_file_is_shown(self):
        out = self.home / "private.txt"
        for f, text in ((".gitignore", "local.cfg\n"), ("local.cfg", "magicWord=TOKEN\n"), ("cl\u00e9.env", "magicWord=TOKEN\n"), ('q"x.pem', "magicWord=TOKEN\n"), ("a:b.env", "magicWord=TOKEN\n"), ("conf.py", "magicWord='TOKEN'\nK='glpat-%s'\n" % ("a1" * 12)), (str(out), "magicWord=TOKEN\n")):
            self.write(f, text)
        self.commit()
        v = large.View(str(self.work))
        got = v.first("fix `magicWord`") + v.answer("\n".join(x for f in (str(out), os.path.relpath(out, self.work), "local.cfg", "conf.py", "cl\u00e9.env", 'q"x.pem', "a:b.env") for x in (f, f + " 1-5", f + " 1-5 ")) + "\nfind magicWord")
        self.assertNotIn("TOKEN", got)

    def test_a_file_somebody_changes_meanwhile_is_shown_again(self):
        self.write("m.py", "a = 1\nb = 2\nc = 3\n")
        self.commit()
        real, n = run.run_codex, []

        def between(job, res):
            n.append(1)
            if len(n) == 2:
                self.write("m.py", "USER = 0\na = 1\nb = 2\nc = 3\n")
            return real(job, res)
        end = "\n@@ check\ntrue\n@@ report\nb is 20.\nDONE"
        with um.patch.object(run, "run_codex", between):
            job, log = self.solve("@@ look\nm.py", "@@ m.py 2\nb = 20" + end, "@@ m.py 3\nb = 20" + end, OVER)
        self.assertIn("3|b = 2", log[2]["stdin"])
        self.assertTrue(job.finished(), job.report)
        self.assertEqual((self.work / "m.py").read_text(), "USER = 0\na = 1\nb = 20\nc = 3\n")

    def test_the_last_word_counts(self):
        look = "@@ look\nbig/a.py"
        for more in (["@@ report\nThe other half is missing.\nOPEN"] * large.TURNS, ["@@ check\nfalse\n@@ report\nChecked.\nDONE"] * large.TURNS):
            job, _ = self.solve(look, EDIT, *more)
            self.assertFalse(job.finished(), more[0])
            subprocess.run(["git", "checkout", "-q", "."], cwd=self.work, check=True)
        job, log = self.solve(look, EDIT, "@@ check\ntrue\n@@ report\nDONE")
        self.assertTrue(job.finished())
        self.assertEqual(len(log), 3)

    def test_searches(self):
        self.write("app/[id]/p q.py", "closeIt(3.5)\nimport x in y\n")
        self.commit()
        v = large.View(str(self.work))
        for q in (r"\bcloseIt\b", r"\<closeIt\>", r"close\w+", r"closeIt\([\d.]+\)", "(?=closeIt)", "closeIt in .", "closeIt in ./app", "closeIt in app big", "closeIt in *.py", "closeIt in app/[id]/p q.py", "closeIt in nowhere", "import x in y"):
            self.assertIn("app/[id]/p q.py:", v.find(q), q)
        for k in ("fullName", "column"):  # settings of the user's that change what git prints
            subprocess.run(["git", "config", "grep." + k, "true"], cwd=self.work, check=True)
        sub = large.View(str(self.work / "app"))
        self.assertIn("[id]/p q.py:1:closeIt", sub.find("closeIt"))
        self.assertEqual(sub.seen, {"[id]/p q.py": {1}})
        self.assertIn("searched everywhere", v.find("closeIt in nowhere"))
        self.assertIn("nothing", v.find("closeIt in big"))
        self.assertIn("does not know", v.find("((("))

    def test_what_had_no_room_was_not_seen(self):
        for f, text in (("zz/AGENTS.md", "A rule.\n"), ("zz/b.py", "y = 1\n"), ("pad.txt", ("p" * 99 + "\n") * 190), ("pad2.txt", ("p" * 99 + "\n") * 190), ("wide.js", "x" * 3_000_000)):
            self.write(f, text)
        self.commit()
        v = large.View(str(self.work))
        got = v.answer("pad.txt 1-190\npad2.txt 1-190\nzz/b.py 1-9" + "\nbig/long.py 1-300" * 3)
        self.assertEqual("A rule." in got, "zz/b.py" in v.seen)
        v = large.View(str(self.work))
        with um.patch.object(large, "ROOM", 100):
            self.assertNotIn("y = 1", v.answer("pad.txt 1-2\nzz/b.py"))
        self.assertIn("A rule.", v.unseen([("zz/b.py", 1, 1)]))
        self.assertLess(len(v.answer("wide.js 1")), 1000)
        self.assertIn("8000 lines", v.answer("big/long.py 9000-30000000"))

    def test_rules_that_cannot_be_shown_keep_it_away(self):
        at = str(self.work)
        self.assertTrue(large.fits(at))
        os.symlink("AGENTS.md", self.work / "CLAUDE.md")
        self.assertTrue(large.fits(at))
        (self.work / "AGENTS.md").rename(self.work / "R.md")
        os.symlink("R.md", self.work / "AGENTS.md")
        self.assertFalse(large.fits(at))
        (self.work / "AGENTS.md").unlink()
        self.write("AGENTS.md", "One more rule.\n" * 1000)
        self.assertTrue(large.fits(at))
        self.assertIn("1000|One more", large.View(at).first("x"))
        self.write("AGENTS.md", "One more rule.\n" * 3000)
        self.assertFalse(large.fits(at))
        (self.work / "AGENTS.md").write_bytes("R\u00e8gle\n".encode("latin-1"))
        self.assertFalse(large.fits(at))

    def test_long_files_of_lines_that_are_alike(self):
        old = "x = 1\n\n" * 10_000
        new = "top\n" + old + "end\n"
        t = time.monotonic()
        self.assertIn("20002|end", lean.since(old, new))
        self.assertLess(time.monotonic() - t, 10)
        a, b = old.split("\n"), new.split("\n")
        self.assertEqual([x for t_, _, _, j, k in lean.steps(a, b) for x in b[j:k]], b)

    def test_the_view(self):
        v = large.View(str(self.work))
        self.assertIsNone(v.text("../x"))
        os.symlink("/etc/hosts", self.work / "link")
        self.commit()
        self.assertIsNone(large.View(str(self.work)).text("link"))
        self.assertIn("2|    return 0", v.answer("long.py 1-2"))  # the only file of that name
        self.assertIn("big/long.py", v.answer("big"))
        self.assertLess(len(v.answer("\n".join("big/long.py %d-%d" % (i, i + 399) for i in range(1, 8000, 400)))), large.ROOM + 1000)
        self.assertEqual(run.git(str(self.work), "status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
