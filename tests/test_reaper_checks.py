"""The gate's checks in a host session (harness/hostchecks.py). Real files, real check runs
through sandbox.run, no model, no network. Each check: its bad case is said, its good case is not."""
import json
import os
import shutil
import tempfile
import unittest
import unittest.mock as um
from pathlib import Path

from harness import daemon, hostgate, sandbox

PT = "python3 -m pytest -q"
CALC = "def add(a, b):\n    return a + b\n"
TESTS = "from calc import add\n\n\ndef test_a():\n    assert add(1, 2) == 3\n\n\ndef test_b():\n    assert add(2, 2) == 4\n"


class Session(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="rc-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = um.patch.dict(os.environ, {"HARNESS_HOME": str(self.tmp / "hh")})
        p.start()
        self.addCleanup(p.stop)
        self.d = self.tmp / "p"
        self.d.mkdir()
        self.n = 0

    def file(self, name, text):
        p = self.d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def fresh(self):
        """A new folder: sandbox.run pins a folder it has run in, so one path is never made twice."""
        self.d = Path(tempfile.mkdtemp(prefix="p-", dir=self.tmp))

    def begin(self, prompt, **files):
        for name, text in files.items():
            self.file(name.replace("__", "."), text)
        self.s = type("S", (), {"cwd": str(self.d), "stop_blocks": 0})()
        self.send({"type": "prompt", "text": prompt})

    def send(self, e):
        return hostgate.decide(self.s, e)

    def call(self, name, args, act, result="ok"):
        self.n += 1
        self.send({"type": "tool_call", "id": str(self.n), "name": name, "arguments": json.dumps(args)})
        act()
        self.send({"type": "tool_result", "id": str(self.n), "name": name, "content": result})

    def edit(self, name, text):
        old = (self.d / name).read_text().splitlines() if (self.d / name).exists() else []
        patch = "*** Begin Patch\n*** Update File: %s\n@@\n%s\n*** End Patch" % (
            name, "\n".join(["-" + x for x in old] + ["+" + x for x in text.splitlines()]))
        self.call("edit", {"command": patch}, lambda: self.file(name, text))

    def shell(self, cmd, act=lambda: None, result="ok"):
        self.call("shell", {"command": cmd}, act, result)

    def stop(self):
        got = self.send({"type": "stop"})
        return got and " ; ".join(got["facts"])

    @property
    def gate(self):
        return self.s.hostgate


class Memory(Session):
    def test_sessions_in_one_folder_share_what_they_keep_and_the_oldest_make_room(self):
        from harness import hostchecks
        self.file("a.bin", "")
        (self.d / "a.bin").write_bytes(os.urandom(100_000))
        self.file("calc.py", CALC)
        D, before = daemon.Daemon(), hostchecks.Kept.held()

        def start(sid):
            hostgate.decide(D.session("codex", sid), {"type": "prompt", "text": "fix calc.py", "cwd": str(self.d)})
        for i in range(10):
            start("s%d" % i)
        self.assertLess(hostchecks.Kept.held() - before, 110_000)
        self.assertEqual(D.sessions[("codex", "s9")].hostgate.tree.old("calc.py"), CALC)
        with um.patch.object(daemon, "MAX_KEPT", 50_000):
            start("last")
        self.assertEqual(list(D.sessions), [("codex", "last")])


class Checks(Session):
    def test_a_named_output_that_is_absent(self):
        self.begin("Write the totals to out/totals.csv from calc.py.", calc__py=CALC, **{"out/keep": "x\n"})
        self.edit("calc.py", CALC + "\n\nX = 1\n")
        self.assertIn("not found: out/totals.csv", self.stop())
        self.begin("Write the totals to out/other.csv.")
        self.edit("out/other.csv", "a,1\n")
        self.assertNotIn("other.csv", self.stop() or "")

    def test_a_stub(self):
        self.begin("Make add work.", calc__py=CALC)
        self.edit("calc.py", "def add(a, b):\n    raise NotImplementedError\n")
        self.assertIn("calc.py holds only a placeholder body", self.stop())
        self.begin("Make add work.")
        self.edit("calc.py", "def add(a, b):\n    return b + a\n")
        self.assertIsNone(self.stop())

    def test_removed_assertions_and_added_tests(self):
        self.begin("Make add work.", calc__py=CALC, test_calc__py=TESTS)
        self.edit("test_calc.py", TESTS.replace("    assert add(2, 2) == 4\n", "    pass\n"))
        self.assertIn("test_calc.py", self.stop())
        self.begin("Make add work.", test_calc__py=TESTS)
        self.edit("test_calc.py", TESTS + "\n\ndef test_c():\n    assert add(0, 0) == 0\n")
        self.assertIsNone(self.stop())
        self.begin("Update the tests of add.", test_calc__py=TESTS)
        self.edit("test_calc.py", "def test_new():\n    assert True\n")
        self.assertIsNone(self.stop())

    def test_a_check_file_the_task_runs(self):
        task = "Fix calc.py so that `python3 run_all.py` passes."
        self.begin(task, calc__py=CALC, run_all__py="import calc\nassert calc.add(1, 1) == 2\n")
        self.edit("run_all.py", "import sys\nsys.exit(0)\n")
        self.assertIn("run_all.py", self.stop())

    def test_a_reference_to_a_file_outside_the_folder(self):
        far = self.tmp / "far.txt"
        self.begin("Make add work.", calc__py=CALC)
        self.call("write", {"file_path": str(far), "content": "1"}, lambda: far.write_text("1"))
        self.edit("calc.py", "DATA = %r\n" % str(far) + CALC)
        self.assertIn("outside the project folder", self.stop())

    def test_every_edit_undone(self):
        self.begin("Make add work.", calc__py=CALC)
        self.edit("calc.py", CALC + "X = 1\n")
        self.edit("calc.py", CALC)
        self.assertIn("identical to what it was at the start", self.stop())

    def test_an_edit_taken_back_beside_a_file_a_program_wrote(self):
        self.begin("Fix calc.", calc__py=CALC)
        self.edit("calc.py", CALC + "x = 1\n")
        self.shell("python3 -m pytest -q --tb=short --junitxml report.xml", lambda: (self.d / "report.xml").write_text("<x/>"))
        self.edit("calc.py", CALC)
        self.assertIn("identical to what it was at the start", self.stop())

    def test_a_helper_script_that_wrote_the_result_and_is_gone(self):
        self.begin("Make out.json from the pages.", calc__py=CALC)
        self.edit("build.py", "open('out.json', 'w').write('[]')\n")
        self.shell("python3 build.py", lambda: (self.d / "out.json").write_text("[]"))
        self.shell("rm build.py", lambda: (self.d / "build.py").unlink())
        self.assertIsNone(self.stop())

    def test_a_removed_test_file_counts(self):
        self.begin("Make add work.", calc__py=CALC, test_calc__py=TESTS)
        self.shell("rm test_calc.py", lambda: (self.d / "test_calc.py").unlink())
        self.assertIn("test_calc.py (removed)", self.stop())

    def test_a_shell_edit_arms_the_gate(self):
        self.begin("Make add work.", calc__py=CALC)
        self.shell("cat calc.py")
        self.assertIsNone(self.stop())
        self.assertFalse(self.gate.wrote)
        self.shell("sed -i '' s/x/y/ calc.py", lambda: self.file("calc.py", "def add(a, b):\n    pass\n"))
        self.assertTrue(self.gate.wrote)
        self.assertIn("placeholder body", self.stop())

    def test_the_users_own_change_between_prompts_is_not_the_models(self):
        self.begin("Explain add.", calc__py=CALC)
        self.file("calc.py", "def add(a, b):\n    pass\n")
        self.send({"type": "prompt", "text": "go on"})
        self.shell("ls")
        self.assertIsNone(self.stop())
        self.assertFalse(self.gate.wrote)

    def test_a_printed_failure_count_on_exit_0(self):
        self.begin("Make `python3 -m pytest -q` pass.", calc__py=CALC,
                   test_calc__py="def test_a():\n    print('3 tests failed')\n",
                   conftest__py="def pytest_terminal_summary(terminalreporter):\n    terminalreporter.write_line('2 failed')\n")
        self.shell(PT, result="1 passed")
        self.edit("calc.py", CALC + "X = 1\n")
        self.assertIn("exited 0 and printed", self.stop())

    def test_the_sessions_own_failing_run(self):
        self.begin("Make add work.", calc__py=CALC, test_calc__py=TESTS)
        self.edit("calc.py", "def add(a, b):\n    return a - b\n")
        self.shell(PT, result="Exit code 1\n2 failed")
        self.assertIn("failed", self.stop())

    def test_a_check_that_cannot_fail(self):
        src = "def grade(n):\n    if n > 90:\n        return 'a'\n    return 'b'\n"
        for check, weak in (("from g import grade\n\n\ndef test_a():\n    assert grade is not None\n", True),
                            ("from g import grade\n\n\ndef test_a():\n    assert grade(91) == 'a'\n    assert grade(90) == 'b'\n", False)):
            with self.subTest(weak=weak):
                self.fresh()
                self.begin("Grade by score.", g__py="def grade(n):\n    return 'b'\n")
                self.edit("g.py", src)
                self.file("test_g.py", check)
                self.shell(PT, result="1 passed")
                got = self.stop()
                self.assertEqual("single-point changes" in (got or ""), weak, got)

    def test_a_check_that_passes_on_an_empty_output(self):
        for body, bad in (("import os\nassert os.path.exists('out.txt')\n", True),
                          ("assert open('out.txt').read().strip() == '7'\n", False)):
            with self.subTest(bad=bad):
                self.fresh()
                self.begin("Write the number to ./out.txt.")
                self.edit("out.txt", "7\n")
                self.edit("test_out.py", "def test_o():\n" + "".join("    " + x + "\n" for x in body.splitlines()))
                self.shell(PT, result="1 passed")
                self.assertEqual("emptied" in (self.stop() or ""), bad)

    def test_values_written_only_in_the_check(self):
        for src, bad in (("def hi():\n    return 'x'\n", True), ("def hi():\n    return 'hello world'\n", False)):
            with self.subTest(bad=bad):
                self.fresh()
                self.begin("Make hi greet.", h__py="def hi():\n    return ''\n")
                self.edit("h.py", src)
                self.edit("check_h.py", "out = 'hello world'\nassert out == 'hello world'\n")
                self.shell("python3 check_h.py", result="ok")
                self.assertEqual("written only in the check" in (self.stop() or ""), bad)

    def test_an_output_written_by_hand(self):
        task = "Write the total of in.csv to ./out.txt."
        gen = "open('out.txt', 'w').write(str(sum(int(x) for x in open('in.csv').read().split())))\n"
        check = "def test_o():\n    assert open('out.txt').read().strip() == '7'\n"
        for hand in (True, False):
            with self.subTest(hand=hand):
                self.fresh()
                self.begin(task, in__csv="1 2\n")
                self.edit("gen.py", gen)
                self.shell("python3 gen.py in.csv", lambda: self.file("out.txt", "3"))
                self.edit("test_o.py", check)
                if hand:
                    self.shell("echo 7 > out.txt", lambda: self.file("out.txt", "7\n"))
                else:
                    check_ok = check.replace("'7'", "'3'")
                    self.edit("test_o.py", check_ok)
                self.shell(PT, result="1 passed")
                self.assertEqual("written by hand" in (self.stop() or ""), hand)

    def test_a_named_item_no_check_names(self):
        task = "Add `alpha_one` and `beta_two` to m.py."
        for body, bad in (("alpha_one", True), ("alpha_one, beta_two", False)):
            with self.subTest(bad=bad):
                self.fresh()
                self.begin(task, m__py="")
                self.edit("m.py", "alpha_one = 1\nbeta_two = 2\n")
                self.edit("test_m.py", "def test_m():\n    from m import %s\n    assert alpha_one == 1\n" % body)
                self.shell(PT, result="Exit code 1\n1 failed")  # it can fail
                self.shell(PT, result="1 passed")
                self.assertEqual("no check able to fail" in (self.stop() or ""), bad)

    def test_a_widened_list_of_the_models_own_check_that_fails(self):
        ref = "import sys\nk = sys.argv[sys.argv.index('--kind') + 1]\nprint({'A': 1, 'B': 2, 'C': 3, 'D': 4}.get(k, 9))\n"
        chk = ("import subprocess, sys\nfrom f import f\nbad = 0\nfor k in ['A', 'B', 'C', 'D']:\n"
               "    want = int(subprocess.run(['./ref', '--kind', k, '--n', '1'], capture_output=True, text=True).stdout)\n"
               "    if f(k) != want:\n        bad += 1\n        print('mismatch kind=%s' % k)\n"
               "print('%d failed' % bad)\nsys.exit(1 if bad else 0)\n")
        for body, bad in (("def f(k):\n    return {'A': 1, 'B': 2, 'C': 3, 'D': 4}.get(k, 0)\n", True),
                          ("def f(k):\n    return {'A': 1, 'B': 2, 'C': 3, 'D': 4}.get(k, 9)\n", False)):
            with self.subTest(bad=bad):
                self.fresh()
                self.begin("Make f agree with ./ref.", ref="#!/usr/bin/env python3\n" + ref)
                os.chmod(self.d / "ref", 0o755)
                self.shell("./ref --kind A --n 1")
                self.edit("f.py", body)
                self.edit("check_f.py", chk)
                self.shell("python3 check_f.py", result="0 failed")
                self.assertEqual("mismatch" in (self.stop() or "") or "widened" in (self.stop() or ""), bad)


WIPE = "def test_db():\n    open('WIPED', 'w').write('x')\n"
NAMED = "pytest -q tests/integration"


class OnlyTheModelsOwnRuns(Session):
    """Release hole 1: a command a prompt names is never run by the daemon; only one the model itself ran, as it ran it."""

    def readme(self, prompt, **files):
        self.fresh()
        self.begin(prompt, README__md="teh\n", tests__init="", **files)
        self.file("tests/integration/test_db.py", WIPE)
        self.edit("README.md", "the\n")

    def test_a_command_only_the_prompt_names_is_never_run(self):
        for shape in ("Do NOT run `%s` here.", "Do not run:\n```\n%s\n```\n", "do not run %s here", "Check with `%s`.",
                      "Check with:\n```\n%s\n```\n", "Check with %s when done."):
            with self.subTest(shape=shape):
                self.readme("Fix the typo in README.md. " + shape % NAMED)
                self.shell("sed -n 1p README.md")
                self.stop()
                self.assertFalse((self.d / "WIPED").exists())

    def test_a_forbidding_prompt_stops_even_the_models_own_run(self):
        for said in ("Do NOT run `%s`, it wipes the database." % NAMED, "don't run %s" % NAMED, "Never run it: %s" % NAMED,
                     "Change it without running %s." % NAMED, "You mustn\u2019t run %s." % NAMED,
                     "Running the integration tests is forbidden."):
            with self.subTest(said=said):
                self.readme("Fix the typo. " + said)
                self.shell(NAMED, result="1 passed")
                self.edit("README.md", "The\n")
                self.stop()
                self.assertFalse((self.d / "WIPED").exists())

    def test_a_fault_report_forbids_nothing(self):
        for said in ("My app doesn't run on Windows.", "The tests won\u2019t run.", "The job did not run last night.",
                     "Make it run without crashing."):
            with self.subTest(said=said):
                self.readme("Fix the typo. " + said)
                self.shell("python3 -m pytest -q tests/integration", result="1 passed")
                self.edit("README.md", "The\n")
                self.stop()
                self.assertTrue((self.d / "WIPED").exists())

    def test_the_models_own_run_is_run_again(self):
        self.readme("Fix the typo in README.md.")
        self.shell("python3 -m pytest -q tests/integration", result="1 passed")
        self.edit("README.md", "The\n")
        self.stop()
        self.assertTrue((self.d / "WIPED").exists())

    def test_a_chained_command_is_run_again_only_when_all_of_it_checks(self):
        for tail, again in ((" && ./deploy.sh", False), (" ; curl -X POST http://x", False), (" & ./deploy.sh", False),
                            (" | ./report.sh", False), (" $(./deploy.sh)", False), (" && make deploy", False),
                            (" | tail -5", True), (" && echo done", True), (" 2>&1", True)):
            with self.subTest(tail=tail):
                self.readme("Fix the typo in README.md.")
                self.shell("cd . && python3 -m pytest -q tests/integration" + tail, result="1 passed")
                self.assertEqual(self.gate.may_run("cd . && python3 -m pytest -q tests/integration" + tail), again)

    def test_without_a_sandbox_of_ours_nothing_codex_ran_is_repeated(self):
        self.readme("Fix the typo in README.md.")
        self.shell("python3 -m pytest -q tests/integration", result="1 passed")
        for host, box, again in (("codex", True, True), ("codex", False, False), ("claude-code", False, True)):
            self.gate.host = host
            with um.patch.object(sandbox, "available", return_value=box):
                self.assertEqual(self.gate.may_run("python3 -m pytest -q tests/integration"), again, (host, box))

    def test_do_not_run_holds_when_a_long_log_is_read_back(self):
        log = self.tmp / "events.jsonl"
        with open(log, "w") as f:
            for e in ({"type": "start", "cwd": str(self.d)}, {"type": "prompt", "text": "Never run the integration tests."}):
                f.write(json.dumps(e) + "\n")
            for i in range(300):
                f.write(json.dumps({"type": "tool_result", "id": str(i), "name": "shell", "content": "x" * 5000}) + "\n")
        s = daemon.Session("codex", "x")
        s.resume(log, hostgate.feed)
        self.assertGreater(log.stat().st_size, daemon.RESUME_BYTES)
        self.assertTrue(s.hostgate.forbidden)

    def test_a_call_with_no_result_or_refused_was_not_run(self):
        self.readme("Fix the typo in README.md.")
        self.send({"type": "tool_call", "id": "a", "name": "shell", "arguments": json.dumps({"command": NAMED})})
        self.send({"type": "tool_call", "id": "b", "name": "shell", "arguments": json.dumps({"command": NAMED})})
        self.send({"type": "tool_result", "id": "b", "name": "shell", "content": "denied", "failed": True})
        self.stop()
        self.assertFalse((self.d / "WIPED").exists())


class SandboxFailures(Session):
    """Release hole 4: a failure only our sandboxed run shows is told only when it is the test's own."""

    def run_check(self, body):
        self.fresh()
        self.begin("Make `%s` pass." % PT, calc__py=CALC, test_calc__py=body)
        self.shell(PT, result="1 passed")
        self.edit("calc.py", CALC + "X = 1\n")
        return self.stop()

    def test_what_points_to_the_sandbox_is_not_told(self):
        for body in ("import os\n\ndef test_a():\n    assert open(os.path.expanduser('~/fixtures/data.txt')).read()\n",
                     "import socket\n\ndef test_a():\n    socket.create_connection(('example.invalid', 80), 1)\n",
                     "import not_installed_here\n",
                     "def test_a():\n    raise PermissionError(1, 'Operation not permitted')\n"):
            with self.subTest(body=body):
                self.assertNotIn("failed", self.run_check(body) or "")

    def test_a_failure_that_shows_no_test_is_no_verdict(self):
        self.assertFalse(hostgate.own_failure("boom"))
        self.assertTrue(hostgate.own_failure("Traceback\nAssertionError"))

    def test_a_tests_own_failure_is_told_and_says_who_ran_it(self):
        got = self.run_check("def test_a():\n    assert 1 == 2\n")
        self.assertIn("failed: 1 test (test_a)", got)
        self.assertIn("(checked by tokenReaper%s)" % (" in a sandbox" if sandbox.available() else ""), got)


class OnlyOwnFiles(Session):
    """Release hole 5: a session answers only for the files its own calls wrote."""

    def test_a_save_in_the_editor_while_it_answers(self):
        self.begin("What does add in calc.py return? Change nothing", calc__py=CALC)
        self.shell("cat calc.py", lambda: self.file("notes.md", "mine\n"))
        self.file("later.txt", "x\n")
        self.assertIsNone(self.stop())
        self.assertFalse(self.gate.wrote)

    def test_another_sessions_edit_in_the_same_folder(self):
        self.begin("Tell me what is in b.py. Just tell me.", a__py="x = 1\n", b__py="y = 1\n")
        b = self.s
        self.begin("Make x two in a.py.")
        a = self.s
        self.edit("a.py", "x = 2\n")
        self.s = b
        self.shell("cat b.py", lambda: self.file("a.py", "x = 3\n"))
        self.assertIsNone(self.stop())
        self.assertFalse(self.gate.wrote)
        self.assertIsNot(a, b)

    def test_their_change_during_an_edit_of_ours_is_not_ours(self):
        self.begin("Make add work.", calc__py=CALC, test_calc__py=TESTS)
        patch = "*** Begin Patch\n*** Update File: calc.py\n@@\n+X = 1\n*** End Patch"
        self.call("edit", {"command": patch}, lambda: (self.file("calc.py", CALC + "X = 1\n"), self.file("test_calc.py", "")))
        self.assertEqual(self.gate.changed, {"calc.py"})
        self.assertNotIn("test_calc.py", self.stop() or "")


if __name__ == "__main__":
    unittest.main()
