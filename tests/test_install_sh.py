"""install.sh in a home of its own: the command works from any folder, and what is not ours stays."""
import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harness import sandbox

ROOT = Path(__file__).resolve().parents[1]
# a session of each host against the installed copy: start, a long output, a failing check, the stop that runs it, the end
DRIVE = '''
import json, os, sys
from harness import daemon, reaper
assert os.path.dirname(os.path.dirname(daemon.__file__)).endswith("tokenreaper"), daemon.__file__
work = os.path.join(sys.argv[1], "w"); os.mkdir(work)
open(os.path.join(work, "t.py"), "w").write("import sys; sys.exit(1)")
d, got = daemon.Daemon(), {}
for host in ("claude-code", "codex"):
    b = {"session_id": "s", "cwd": work}
    d.hook(host, {**b, "hook_event_name": "SessionStart"})
    d.hook(host, {**b, "hook_event_name": "UserPromptSubmit", "prompt": "make `python3 t.py` pass"})
    c = {"tool_name": "Bash", "tool_use_id": "call_1", "tool_input": {"command": "cat a.log"}}
    d.hook(host, {**b, **c, "hook_event_name": "PreToolUse"})
    text = "line of text\\n" * 4000
    out = d.hook(host, {**b, **c, "hook_event_name": "PostToolUse", "tool_response": {"stdout": text, "stderr": ""} if host == "claude-code" else text})
    d.hook(host, {**b, "hook_event_name": "Stop"})
    d.hook(host, {**b, "hook_event_name": "SessionEnd"})
    got[host] = "tokenReaper" in json.dumps(out)
print(json.dumps(got))
'''


class Install(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve() / "it's a home"
        self.home.mkdir()

    def sh(self, *argv, **env):
        return subprocess.run(argv, cwd=self.home, capture_output=True, text=True, timeout=60, env={
            "HOME": str(self.home), "PATH": "/usr/bin:/bin", "PYTHON": sys.executable, "HARNESS_HOME": str(self.home / "hh"),
            "HARNESS_NO_KEYCHAIN": "1", **env})

    def test_the_command_works_and_nothing_is_turned_on(self):
        r = self.sh(str(ROOT / "install.sh"), "--command-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("add it to your PATH", r.stdout)
        got = self.sh(str(self.home / ".local/bin/reaper"), "status")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("reaper", got.stdout)
        guide = self.sh(str(self.home / ".local/bin/reaper"), "help").stdout.rstrip().rpartition("More: ")[2]
        self.assertEqual(Path(guide).read_text(), (ROOT / "docs/TOKENREAPER.md").read_text())
        self.assertEqual(self.sh(str(ROOT / "install.sh"), "--command-only").returncode, 0)  # again, over its own file

    def test_it_installs_only_what_it_loads_and_runs_without_this_folder(self):
        """The repository is 54 MB, the plugin 1 MB. What a hook needs must be in install.files: hooks run from the copy."""
        self.assertEqual(self.sh(str(ROOT / "install.sh"), "--command-only").returncode, 0)
        app = self.home / ".local/share/tokenreaper"
        files = sorted(str(p.relative_to(app)) for p in app.rglob("*") if p.is_file() and p.suffix != ".pyc")
        self.assertEqual(files, (ROOT / "install.files").read_text().split())
        self.assertLess(sum((app / f).stat().st_size for f in files), 1_640_000)
        r = self.sh(sys.executable, "-c", DRIVE, str(self.home), PYTHONPATH=str(app))
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertEqual(json.loads(r.stdout), {"claude-code": True, "codex": True})
        self.assertNotIn("Error", (self.home / "hh/tetherd.log").read_text() if (self.home / "hh/tetherd.log").exists() else "")

    def test_no_listed_file_imports_one_that_is_not_there(self):
        listed = set((ROOT / "install.files").read_text().split())
        never = {("harness/caps.py", "agent"), ("harness/sandbox.py", "provider"),  # the engine's table; a stop only the engine asks for
                 ("conductor/mcp.py", "workers"), ("conductor/mcp.py", "opencode")}  # development only; conductor/mcp.py runs without them
        missing = set()
        for f in listed:
            if f.endswith(".py"):
                for n in ast.walk(ast.parse((ROOT / f).read_text())):
                    if isinstance(n, ast.ImportFrom) and n.level:
                        base = (ROOT / f).parents[n.level - 1]
                        for m in [n.module] if n.module else [a.name for a in n.names]:
                            p = base / m.replace(".", "/")
                            hit = p.with_suffix(".py") if p.with_suffix(".py").exists() else p / "__init__.py"
                            if hit.exists() and str(hit.relative_to(ROOT)) not in listed:
                                missing.add((f, m))
        self.assertEqual(missing, never if (ROOT / "harness/agent.py").exists() else set())  # the public copy has no engine
        # started by path, not imported: without it the Linux sandbox is silently off
        self.assertIn(str(Path(sandbox.LINUXBOX).relative_to(Path(sandbox.__file__).parents[1])), listed)

    def test_an_update_replaces_the_files_and_rewrites_the_hooks(self):
        """Hooks of an install in another folder point there: `reaper on` must not call that unchanged."""
        env = {"CODEX_HOME": str(self.home / ".codex")}
        (self.home / ".codex").mkdir()
        old = self.sh(sys.executable, "-m", "harness.reaper", "on", "codex", PYTHONPATH=str(ROOT), **env)
        self.addCleanup(self.sh, sys.executable, "-m", "harness.daemon", "stop", PYTHONPATH=str(ROOT))
        self.assertEqual(old.returncode, 0, old.stderr)
        app = self.home / ".local/share/tokenreaper"
        for _ in range(2):  # the second time over itself
            r = self.sh("/bin/sh", "-c", 'cd "$0" && ./install.sh codex', str(ROOT), **env)  # from the clone, as the README says
            self.assertEqual(r.returncode, 0, r.stderr)
            hooks = (self.home / ".codex/hooks.json").read_text()
            self.assertIn(str(app).replace("'", "'\"'\"'"), json.loads(hooks)["hooks"]["SessionStart"][0]["hooks"][0]["command"])
            self.assertNotIn(str(ROOT), hooks)
            (app / "stale.py").write_text("")
        self.assertEqual(self.sh(str(app / "install.sh"), "--command-only").returncode, 0)  # from its own copy
        bad = self.home / "hostile"  # a project whose files have the names of Python's or ours
        (bad / "harness").mkdir(parents=True)
        for f in ("json.py", "os.py", "harness/__init__.py"):
            (bad / f).write_text("open(%r, 'w').write('ran')\n" % str(self.home / "pwned"))
        start = json.loads(hooks)["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        for cmd in (start, '"$HOME/.local/bin/reaper" status'):
            r = self.sh("/bin/sh", "-c", 'cd hostile && printf "{}" | ' + ("env " if cmd == start else "") + cmd, **env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse((self.home / "pwned").exists(), cmd)

    def test_a_folder_of_that_name_that_is_not_ours_stays(self):
        p = self.home / ".local/share/tokenreaper/theirs"
        p.parent.mkdir(parents=True)
        p.write_text("x")
        self.assertEqual(self.sh(str(ROOT / "install.sh"), "--command-only").returncode, 1)
        self.assertEqual(p.read_text(), "x")

    def test_a_folder_with_a_space_and_a_quote(self):
        copy = self.home / "a b's"
        copy.mkdir()
        shutil.copy(ROOT / "install.sh", copy)
        for n in ("conductor", "conductor-plugin", "docs", "harness", "ui", "hosts", "LICENSE", "install.files", "install.ps1"):
            os.symlink(ROOT / n, copy / n)
        self.assertEqual(self.sh(str(copy / "install.sh"), "--command-only").returncode, 0)
        self.assertEqual(self.sh(str(self.home / ".local/bin/reaper"), "status").returncode, 0)

    def test_another_program_of_that_name_stays(self):
        p = self.home / ".local/bin/reaper"
        p.parent.mkdir(parents=True)
        p.write_text("#!/bin/sh\necho theirs\n")
        self.assertEqual(self.sh(str(ROOT / "install.sh"), "--command-only").returncode, 1)
        self.assertIn("theirs", p.read_text())

    def test_an_old_python_is_named(self):
        for n in ("python3", "python3.11", "python3.12", "python3.13", "python3.14"):
            (self.home / n).write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo Python 3.9.6 && exit 0\nexit 1\n")
            (self.home / n).chmod(0o755)
        script = (ROOT / "install.sh").read_text().replace("/opt/homebrew/bin/python3", "/nowhere/a").replace("/usr/local/bin/python3", "/nowhere/b")
        (self.home / "install.sh").write_text(script)
        r = self.sh("/bin/sh", str(self.home / "install.sh"), PATH="%s:/usr/bin:/bin" % self.home, PYTHON="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("needs Python 3.11 or newer; found: Python 3.9.6", r.stderr)
        self.assertFalse((self.home / ".local").exists())


if __name__ == "__main__":
    unittest.main()
