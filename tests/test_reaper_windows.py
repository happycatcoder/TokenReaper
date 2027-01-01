"""The Codex side on native Windows. On Windows the whole path runs for real but for Codex; elsewhere Windows is played: osdep.WINDOWS is set, a process is
started the usual way, and what Python lacks there is taken away. `Real` needs an installed Codex and REAPER_REAL_CODEX=1, no login."""
import ctypes
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock as um
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from conductor import lean, pool, run, state  # noqa: E402
from harness import osdep, reaper  # noqa: E402

REAL = os.name == "nt"
# Codex by name; its sandbox lets everything through but the probe's write, and `PROBE_OPEN` that too
CODEX = r'''
import json, os, subprocess, sys
a = sys.argv[1:]
open(os.environ["FAKE_LOG"], "a").write(json.dumps(a) + "\n")
if a[:2] == ["debug", "models"]:
    print(json.dumps({"models": [{"slug": "gpt-6-luna", "base_instructions": "long"}]}))
elif a[:2] == ["features", "list"]:
    print("shell_tool  stable  true")
elif a[0] == "sandbox":
    a = a[a.index("--") + 1:]
    if "probe-" in a[-1] and "PROBE_OPEN" not in os.environ:
        sys.exit(print("held"))
    sys.exit(subprocess.run(a).returncode)
else:
    open(os.environ["FAKE_LOG"] + ".in", "a").write(sys.stdin.read())
    n = open(os.environ["FAKE_LOG"]).read().count('"exec"')
    print(json.dumps({"type": "thread.started", "thread_id": "t1"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.loads(os.environ["SAYS"])[n - 1]}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 9, "output_tokens": 2}}))
'''
# a Python without what Windows lacks. The standard library loads first: it picks its own way by what is there
BARE = r'''
import sys, os, subprocess, tempfile, http.server, socketserver, concurrent.futures, multiprocessing, logging, asyncio, shutil, signal, platform, urllib.request, ssl, unittest.mock
GONE = {"fcntl", "pwd", "grp", "resource", "termios", "pty", "tty", "syslog", "readline"}
for m in GONE:
    sys.modules.pop(m, None)
class No:
    def find_spec(self, name, path=None, target=None):
        if name in GONE:
            raise ImportError("not on Windows: " + name)
sys.meta_path.insert(0, No())
for n in ("killpg", "getpgid", "setsid", "getuid", "geteuid", "getgid", "fork", "sysconf", "uname", "pread", "pwrite", "mkfifo", "O_NOFOLLOW", "O_NONBLOCK", "O_DIRECTORY", "O_CLOEXEC"):
    if hasattr(os, n):
        delattr(os, n)
for n in ("SIGKILL", "SIGHUP", "SIGALRM", "SIGCHLD"):
    if hasattr(signal, n):
        delattr(signal, n)
from harness import osdep
osdep.WINDOWS = True
from harness import reaper
from conductor import lean, run, state, pool, reader
import io
for argv, rc in ((["help"], 0), (["status"], 0), (["saved"], 0), (["bill"], 0), (["bill", "codex"], 0), (["do"], 2), (["on"], 1), (["team", "on"], 1)):
    out = io.StringIO()
    got = reaper.main(argv, out=out, env={}, tty=False)
    assert got == rc, (argv, got, out.getvalue())
    if rc == 1:
        assert out.getvalue() == osdep.ONLY + "\n", out.getvalue()
assert run.digest(__import__("harness").__file__)
state.rest = None
print("ok")
'''


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(ignore_cleanup_errors=REAL)
        self.addCleanup(t.cleanup)
        self.top = Path(t.name).resolve()
        self.work = self.top / "it's a project"
        self.work.mkdir()
        env = um.patch.dict(os.environ, {"HARNESS_HOME": str(self.top / "hh"), "CODEX_HOME": str(self.top / "codex"), "FAKE_LOG": str(self.top / "log")})
        env.start()
        self.addCleanup(env.stop)
        self.play(osdep, "WINDOWS", True)
        if not REAL:
            self.play(osdep, "spawn", self.usual)
            self.play(osdep, "end", self.finish)
            self.play(osdep, "which", __import__("shutil").which)
            self.play(osdep, "lock", lambda f: None)

    def play(self, *a):
        p = um.patch.object(*a)
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def usual(argv, **kw):
        return subprocess.Popen(argv, **kw)

    @staticmethod
    def finish(proc):
        proc.kill()
        proc.wait()


class Do(Base):
    def setUp(self):
        super().setUp()
        (self.top / "fake.py").write_text(CODEX)
        self.play(osdep, "codex", lambda: [sys.executable, str(self.top / "fake.py")])
        subprocess.run(["git", "init", "-q"], cwd=self.work, check=True)
        (self.work / "a.py").write_bytes(b"x = 1\r\n")

    def go(self, *says):
        os.environ["SAYS"] = json.dumps(says)
        job = lean.Ladder("Fix it", str(self.work), 60)
        job.run()
        return job.report, [json.loads(x) for x in (self.top / "log").read_text().splitlines()]

    def test_edits_and_a_check_from_the_first_request_to_the_report(self):
        check = "# two lines\n\"%s\" -c \"import a; print(a.x, '\u2192')\"\n\"%s\" -c \"print('second')\"" % (sys.executable, sys.executable)
        report, log = self.go("@@ a.py 1\nx = 2\n@@ new/b.py new\ny = 3\n@@ check\n%s\n@@ report\nTwo now.\nDONE" % check)
        self.assertTrue(report.split("\n")[0].endswith(": done"), report)
        self.assertNotIn("not finished", report)
        self.assertIn("Two now.", report)
        self.assertRegex(report, r"changed files \(\d\): .*a\.py")
        self.assertEqual((self.work / "a.py").read_bytes(), b"x = 2\r\n")
        self.assertEqual((self.work / "new" / "b.py").read_text(), "y = 3\n")
        for call in (x for x in log if x[0] in ("sandbox", "exec")):
            self.assertIn('windows.sandbox="unelevated"', call)
        self.assertEqual(sum(x[0] == "sandbox" for x in log), 3)  # the probe, the edits, the check

    def test_a_failed_line_ends_the_check_and_goes_back(self):
        fail = "@@ a.py 1\nx = 2\n@@ check\n\"%s\" -c \"import sys; print('broken'); sys.exit(3)\"\necho never\n@@ report\n-\nDONE" % sys.executable
        report, _ = self.go(fail, "@@ a.py 1\nx = 3\n@@ check\necho fine\n@@ report\nNow.\nDONE")
        said = (self.top / "log.in").read_text()
        self.assertIn("exit code 3 and said:\nbroken", said)
        self.assertNotIn("\nnever", said.split("said:\n")[1])
        self.assertTrue(report.split("\n")[0].endswith(": done"), report)

    def test_without_a_sandbox_that_holds_nothing_runs(self):
        with um.patch.dict(os.environ, {"PROBE_OPEN": "1"}):
            report, log = self.go("@@ a.py 1\nx = 2\n@@ check\necho 1\n@@ report\n-\nDONE")
        self.assertIn("nothing was run", report)
        self.assertTrue(report.split("\n")[0].endswith(": failed"))
        self.assertEqual([x[0] for x in log], ["sandbox"])
        self.assertEqual((self.work / "a.py").read_bytes(), b"x = 1\r\n")
        self.assertEqual(list(state.home().glob("probe-*")), [])

    def test_a_task_that_runs_over_its_time_is_ended(self):
        with um.patch.object(lean, "CHECK_FOR", 1):
            t0 = time.monotonic()
            job = lean.Ladder("x", str(self.work), 60)
            code, out = job.shell([sys.executable, "-c", "import time; time.sleep(60)"])
        self.assertEqual(code, 124)
        self.assertLess(time.monotonic() - t0, 20)


class Parts(Base):
    def test_no_name_leaves_the_project(self):
        for name in ("C:/x.py", "..\\x.py", "C:x.py", "a.py:stream", "\\\\host\\x"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "outside the project"):
                lean.edits("@@ %s new\nx" % name, {})
        with um.patch.object(osdep, "WINDOWS", False):
            self.assertEqual(lean.edits("@@ a:b.py new\nx", {})[0], [("a:b.py", None, "x\n")])

    def test_the_model_is_not_told_of_bash(self):
        for text in (lean.ONE, lean.FIX):
            self.assertIn("bash", text)
            self.assertNotIn("bash", lean.words(text))
            self.assertIn("cmd.exe", lean.words(text))
        with um.patch.object(osdep, "WINDOWS", False):
            self.assertIs(lean.words(lean.ONE), lean.ONE)

    def test_a_check_line_that_would_hide_a_failure_is_refused(self):
        for line, ok in (("echo a | more", False), ("echo a & echo b", False), ('echo "a | b & c"', True), ("echo a 2>&1", True), ("echo a && echo b", True)):
            argv, text = osdep.script(line, sys.executable)
            p = subprocess.run(argv, input=text.encode(), capture_output=True)
            self.assertEqual(p.returncode == 0, ok, line)

    def test_npms_batch_file_is_passed_by(self):
        bin_ = self.top / "bin"
        js = bin_ / "node_modules/@openai/codex/bin/codex.js"
        js.parent.mkdir(parents=True)
        cmd = bin_ / "codex.cmd"
        which = lambda n: str(cmd) if n == "codex" else "NODE"  # noqa: E731
        cmd.write_text('@ECHO off\r\n"%_prog%"  "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n')
        with um.patch.object(osdep, "which", which):
            with self.assertRaises(OSError):
                osdep.codex()
            js.write_text("")
            self.assertEqual(osdep.codex(), ["NODE", str(js)])
            cmd.write_text('@"%~dp0\\node.exe"  "%~dp0\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n')  # pnpm's
            self.assertEqual(osdep.codex(), ["NODE", str(js)])
            cmd.write_text("@echo other\r\n")
            out = io.StringIO()
            self.assertEqual(reaper.main(["do", "x"], out=out, env={}, tty=False), 1)
            self.assertIn("install Codex again", out.getvalue())

    def test_the_users_own_sandbox_choice_stands(self):
        home = self.top / "codex"
        home.mkdir()
        for text, want in (('[windows]\nsandbox = "elevated"\n', "elevated"), ('[windows]\nsandbox = "x\\"y"\n', "unelevated"), ("damaged", "unelevated"), ("windows = 1", "unelevated")):
            (home / "config.toml").write_text(text)
            self.assertEqual(osdep.sandbox_options(), ["-c", 'windows.sandbox="%s"' % want])
        with um.patch.object(osdep, "WINDOWS", False):
            self.assertEqual((osdep.sandbox_options(), osdep.script("x", "py")), ([], (["bash", "-eo", "pipefail", "-c", "x"], "")))

    def test_powershells_command_is_the_check(self):
        for shell in ("'C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe' -Command", "pwsh -NoProfile -Command"):
            self.assertEqual(run.unwrap(shell + " 'pytest -q'"), "pytest -q")

    def test_the_job_objects_record_has_the_size_windows_asks_for(self):
        self.assertEqual(ctypes.sizeof(osdep._limits()), 144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112)

    def test_reaper_codex_waits_for_codex_and_passes_its_exit_code(self):
        with um.patch.object(osdep, "codex", lambda: [sys.executable, "-c", "import sys; sys.exit(7)"]), um.patch.object(lean, "options", lambda **k: []), \
                um.patch.object(lean.signal, "signal"), self.assertRaises(SystemExit) as e:
            lean.codex(["x"])
        self.assertEqual(e.exception.code, 7)

    def test_the_codex_side_loads_and_answers_without_what_windows_lacks(self):
        (self.top / "bare.py").write_text(BARE)
        p = subprocess.run([sys.executable, str(self.top / "bare.py")], capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(ROOT)})
        self.assertEqual((p.returncode, p.stdout), (0, "ok\n"), p.stderr[-2000:])


class Lookup(unittest.TestCase):
    def test_a_program_in_the_project_is_not_taken_for_codex(self):
        with tempfile.TemporaryDirectory() as t, um.patch.object(osdep, "WINDOWS", True):
            Path(t, "codex.exe").write_text("")
            here = os.getcwd()
            os.chdir(t)
            self.addCleanup(os.chdir, here)
            with um.patch.dict(os.environ, {"PATH": os.pathsep.join((".", ""))}):
                self.assertIsNone(osdep.which("codex"))
            with um.patch.dict(os.environ, {"PATH": os.path.realpath(t)}):
                self.assertEqual(osdep.which("codex"), os.path.join(os.path.realpath(t), "codex.exe"))
            os.chdir(here)

    def test_the_installer_lists_every_verb_and_file(self):
        text = (ROOT / "install.ps1").read_text()
        self.assertTrue(text.isascii())  # Windows PowerShell reads a file without a mark in the old code page
        self.assertIn("-X utf8 -P -m harness.reaper %*", text)
        listed = (ROOT / "install.files").read_text().split()
        self.assertIn("install.ps1", listed)
        self.assertEqual([f for f in listed if re.search(r'[<>:"|?*\\]', f)], [])


@unittest.skipUnless(REAL, "Windows")
class JobObject(unittest.TestCase):
    def test_all_a_process_started_ends_with_it(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
            beat = os.path.join(t, "beat")
            child = "import time\nwhile 1:\n open(%r, 'a').write('x'); time.sleep(.05)" % beat
            p = osdep.spawn([sys.executable, "-c", "import subprocess, sys; subprocess.Popen([sys.executable, '-c', %r])" % child])
            p.wait(20)
            end = time.monotonic() + 20
            while not os.path.exists(beat) and time.monotonic() < end:
                time.sleep(0.05)
            self.assertTrue(os.path.exists(beat))
            osdep.end(p)
            size = os.path.getsize(beat)
            time.sleep(0.5)
            self.assertEqual(os.path.getsize(beat), size)


@unittest.skipUnless(os.environ.get("REAPER_REAL_CODEX") == "1", "REAPER_REAL_CODEX=1 runs `codex sandbox`")
class Real(unittest.TestCase):
    def test_the_sandbox_holds_and_runs_edits_and_check(self):
        """The folders are under the home folder: Codex lets a command write to the temporary one."""
        with tempfile.TemporaryDirectory(dir=Path.home(), ignore_cleanup_errors=True) as t, um.patch.dict(os.environ, {"HARNESS_HOME": os.path.join(t, "hh")}):
            work = Path(t, "p")
            work.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=work, check=True)
            got = {}

            class Job(lean.Ladder):
                def work(self, res):
                    self.confined()
                    got["edit"] = self.shell([sys.executable, "-I", "-c", lean.WRITE], json.dumps([["a.py", None, "x = '\u2192'\n"]]))
                    got["check"] = self.shell(*osdep.script('"%s" -c "import a; print(a.x)"' % sys.executable, sys.executable))
                    got["fail"] = self.shell(*osdep.script('"%s" -c "import sys; sys.exit(3)"' % sys.executable, sys.executable))
            job = Job("x", str(work), 300)
            job.run()
            self.assertTrue(job.report.split("\n")[0].endswith(": done"), job.report)
            self.assertEqual((got["edit"][0], got["check"][0], got["fail"][0]), (0, 0, 3), got)
            self.assertIn("\u2192", got["check"][1])


if __name__ == "__main__":
    unittest.main()
