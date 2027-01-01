"""Gemini CLI host: `reaper`'s own install into a user settings.json, its hooks run by a fake of Gemini CLI
0.74.1's hook runner against a real daemon on loopback. One class per row of the compression-side integration matrix."""
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock as um
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests" / "fixtures" / "gemini"))
from fake_gemini import FakeGemini  # noqa: E402
from harness import daemon, install, jsonc, netguard, reaper  # noqa: E402
from harness.adapters import FEATURES, gemini, registry  # noqa: E402

NOISY = "\n".join("tests/test_a.py::test_%d PASSED" % i for i in range(400)) + "\n400 passed in 1.00s"
FAILING = "import unittest\nclass T(unittest.TestCase):\n    def test_total(self):\n        self.assertEqual(1, 2)\n"
CHECK = "python3 -m unittest discover -p t.py"
SHIPPED = "make `%s` pass" % CHECK
LOOP = "until pytest -q --tb=short -q; do sleep 1; done"
SETTINGS = b'{\n  // my theme\n  "ui": {"theme":"Default"}, /* keep */\n  "hooks": {"AfterTool": [{"hooks": [{"type": "command", "command": "true"}]}]}\n}'


def fake_package(root, version="0.74.1"):
    """An npm install of the CLI: bin/gemini -> the package's bundle, beside its package.json. Returns the bin folder."""
    pkg = root / "lib" / "node_modules" / "@google" / "gemini-cli"
    (pkg / "bundle").mkdir(parents=True, exist_ok=True)
    (pkg / "package.json").write_text(json.dumps({"name": "@google/gemini-cli", "version": version}))
    (pkg / "bundle" / "gemini.js").write_text("#!/bin/sh\nexit 1\n")
    (pkg / "bundle" / "gemini.js").chmod(0o755)
    (root / "bin").mkdir(exist_ok=True)
    if not (root / "bin" / "gemini").exists():
        (root / "bin" / "gemini").symlink_to(pkg / "bundle" / "gemini.js")
    return root / "bin"


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.t = Path(self.tmp.name).resolve()
        self.hh, self.user, self.work = t / "hh", t / "home", t / "work"
        self.user.mkdir()
        self.work.mkdir()
        self.settings = self.user / ".gemini" / "settings.json"
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME", "OPENCODE_CONFIG_DIR", "GEMINI_CLI_HOME",
                            "TETHERD_PORT", "NO_COLOR")}
        env.update(HOME=str(self.user), HARNESS_HOME=str(self.hh), PATH=str(t / "nobin"))
        self.env = um.patch.dict(os.environ, env, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def snapshot(self):
        return {str(p.relative_to(self.user)): (p.read_bytes(), p.stat().st_mode & 0o7777) if p.is_file() else "dir"
                for p in self.user.rglob("*")}


class Hooks(Home):
    """An in-process daemon, `reaper`'s install, and the fake CLI running what it installed."""
    version = "0.74.1"

    def setUp(self):
        super().setUp()
        self.bin = fake_package(self.t / "npm", self.version)
        os.environ["PATH"] = os.pathsep.join([str(self.bin), os.path.dirname(sys.executable), "/usr/bin", "/bin"])
        self.srv = None
        self.serve(0)
        os.environ["TETHERD_PORT"] = str(self.port)
        install.install("gemini")
        # HARNESS_HOME is not in the hook's environment: the CLI may filter it, so the commands must carry it
        env = {k: v for k, v in os.environ.items() if k not in ("HARNESS_HOME", "TETHERD_PORT")}
        self.cli = FakeGemini(self.settings, self.work, env)

    def serve(self, port):
        self.srv = daemon.make_server(port, root=self.tmp.name, runs=self.t / "runs")
        daemon.home().mkdir(parents=True, exist_ok=True)
        (daemon.home() / "tetherd.pid").write_text("%d\n" % os.getpid())  # the hooks send nothing without a live daemon
        self.port = self.srv.server_address[1]
        (self.hh / "tetherd.port").write_text("%d\n" % self.port)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def down(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def tearDown(self):
        self.down()
        self.assertEqual(self.cli.messages, [])  # nothing but JSON ever reaches the CLI
        super().tearDown()

    def start(self):
        return self.cli.fire("SessionStart", source="startup")

    def shell(self, command, out, code=0):
        return self.cli.tool("run_shell_command", {"command": command, "description": "d"}, self.cli.shell_result(out, code))

    def edit_and_run_check(self, n=1):
        (self.work / "t.py").write_text(FAILING + "#" * n)
        self.cli.tool("write_file", {"file_path": str(self.work / "t.py"), "content": "x"}, "ok")
        self.shell(CHECK, "FAILED (failures=1)", 1)


class Condense(Hooks):
    def test_noisy_output_is_condensed_labelled_and_still_marked_untrusted(self):
        self.start()
        kind, text = self.shell("pytest -v", NOISY)
        self.assertEqual(kind, "error")  # the CLI's only channel that replaces output; the text says so
        first, rest = text.split("\n", 1)
        self.assertTrue(first.startswith("[tokenReaper] 401 lines condensed to "), first)
        self.assertIn("the command exited 0", first)
        self.assertTrue(rest.startswith("<untrusted_context>\nOutput: "), rest[:80])
        self.assertTrue(rest.endswith("\nProcess Group PGID: 4242\n</untrusted_context>"), rest[-80:])
        self.assertIn("400 passed in 1.00s", rest)
        self.assertLess(len(text), len(NOISY) // 4)
        self.assertEqual(daemon.Stats().today()["hosts"].keys(), {"gemini"})

    def test_a_failure_keeps_its_exit_code_and_error_lines(self):
        self.start()
        _, text = self.shell("pytest -v", NOISY + "\nFAILED tests/test_a.py::test_9 - assert 1 == 2", 1)
        self.assertIn("the command exited 1", text.split("\n", 1)[0])
        self.assertIn("\nExit Code: 1\n", text)
        self.assertIn("FAILED tests/test_a.py::test_9", text)

    def test_what_is_left_alone(self):
        self.start()
        for name, args, res in (("run_shell_command", {"command": "ls"}, FakeGemini.shell_result("ok")),
                                ("read_file", {"file_path": "a"}, NOISY * 3),
                                ("run_shell_command", {"command": "pytest -v"}, "Command was cancelled by user before it "
                                 "could complete. Below is the output before it was cancelled:\n" + NOISY),
                                ("run_shell_command", {"command": "pytest -v"}, [{"text": NOISY}, {"inlineData": {}}])):
            self.assertEqual(self.cli.tool(name, args, res), ("output", res), args)

    def test_env_and_token_never_reach_the_logs(self):
        self.start()
        self.cli.tool("run_shell_command", {"command": "ls", "env": {"A": "ZEBRA-7731-account"}}, "x")
        logs = "".join(p.read_text() for p in (self.hh / "sessions").rglob("*.jsonl"))
        self.assertIn("tool_call", logs)
        self.assertNotIn("ZEBRA-7731", logs)
        self.assertNotIn(daemon.read_token(), logs)


class Gate(Hooks):
    def test_a_failing_check_sends_facts_back_and_stop_hook_active_is_honoured(self):
        self.start()
        self.cli.fire("BeforeAgent", prompt=SHIPPED)
        self.edit_and_run_check()
        self.assertEqual(self.cli.fire("AfterAgent", prompt=SHIPPED, prompt_response="done", stop_hook_active=True), {})
        a = self.cli.fire("AfterAgent", prompt=SHIPPED, prompt_response="done", stop_hook_active=False)
        self.assertEqual(a["decision"], "deny")
        self.assertTrue(a["reason"].startswith("[tokenReaper] check `%s` failed: 1 test" % CHECK), a)


class Deny(Hooks):
    def test_a_retry_loop_is_not_run_and_lite_lets_it(self):
        self.start()
        kind, text = self.shell(LOOP, "x")
        self.assertEqual(kind, "error")
        self.assertTrue(text.startswith("[tokenReaper] not run: "), text)
        daemon.ModeStore().set("lite")
        self.assertEqual(self.shell(LOOP, "x")[0], "output")


class SteeringNote(Hooks):
    FAIL = "Traceback (most recent call last):\n  File \"x.py\", line 3\nNameError: name foo is not defined"

    def test_a_repeated_error_adds_a_labelled_note(self):
        self.start()
        got = [self.shell("python3 x.py", self.FAIL, 1)[1] for _ in range(2)]
        self.assertNotIn("hook_context", got[0])
        self.assertIn("<hook_context>[tokenReaper] ", got[1])

    def test_a_note_beside_a_rewrite_is_in_the_rewrite(self):  # the CLI drops additionalContext when it blocks
        self.start()
        big = NOISY + "\n" + self.FAIL
        got = [self.shell("pytest -v x.py", big, 1)[1] for _ in range(2)]
        self.assertEqual(got[0].count("[tokenReaper]"), 1)
        self.assertEqual(got[1].count("[tokenReaper]"), 2, got[1][-300:])


class Off(Hooks):
    """What Gemini CLI has no documented hook for is named in the capability list and is off."""

    def test_capability_list(self):
        caps = registry.HOSTS["gemini"].capabilities()
        self.assertEqual(set(caps), set(FEATURES))
        self.assertEqual({k for k, v in caps.items() if v is True}, {"condense", "gate", "deny", "note", "slim"})
        self.assertIn("BeforeModel", caps["mask"])  # the reason names the hook that cannot do it

    def test_no_model_hook_is_installed_and_one_that_arrives_does_nothing(self):
        hooks = json.loads(self.settings.read_text())["hooks"]
        self.assertEqual(set(hooks), {"SessionStart", "BeforeAgent", "BeforeTool", "AfterTool", "AfterAgent", "SessionEnd"})
        self.start()
        for ev in ("BeforeModel", "AfterModel", "BeforeToolSelection", "PreCompress", "Notification"):
            p = {"session_id": self.cli.sid, "hook_event_name": ev, "cwd": str(self.work),
                 "llm_request": {"messages": [{"role": "user", "content": "y" * 90000}]}}
            self.assertEqual(self.srv.daemon.hook("gemini", p), {}, ev)


class VersionDrift(Hooks):
    version = "0.75.0"

    def test_an_unverified_version_changes_nothing(self):
        self.start()
        self.assertEqual(self.shell("pytest -v", NOISY)[0], "output")
        self.assertEqual(self.shell(LOOP, "x")[0], "output")
        self.cli.fire("BeforeAgent", prompt=SHIPPED)
        with um.patch("harness.hostgate.Exec.run", side_effect=AssertionError("the gate ran")) as run:
            self.edit_and_run_check()
            self.assertEqual(self.cli.fire("AfterAgent", prompt="", prompt_response="", stop_hook_active=False), {})
        run.assert_not_called()

    def test_an_unknown_version_changes_nothing(self):
        self.assertEqual(self.shell("pytest -v", NOISY)[0], "output")  # no SessionStart was seen
        (self.t / "npm/lib/node_modules/@google/gemini-cli/package.json").write_text("{}")
        self.start()
        self.assertEqual(self.shell("pytest -v", NOISY)[0], "output")


class FailOpen(Hooks):
    def test_daemon_down(self):
        self.start()
        self.down()
        self.assertEqual(self.shell("pytest -v", NOISY)[0], "output")
        self.assertLess(self.cli.slowest, 1.0)

    def test_a_silent_or_dripping_daemon_holds_the_cli_two_seconds_at_most(self):
        self.down()
        for drip in (False, True):
            with socket.socket() as s:
                s.bind(("127.0.0.1", self.port))
                s.listen(8)
                stop = threading.Event()

                def feed():
                    c, _ = s.accept()
                    with c:
                        for i in range(60):
                            if stop.wait(0.2):
                                return
                            if drip:
                                try:
                                    c.sendall(b"HTTP/1.0 200 OK\r\n" if i == 0 else b"X-A: b\r\n")
                                except OSError:
                                    return
                th = threading.Thread(target=feed, daemon=True)
                th.start()
                self.cli.slowest = 0
                self.assertEqual(self.cli.fire("BeforeTool", tool_name="run_shell_command", tool_input={"command": "ls"}), {})
                self.assertLess(self.cli.slowest, 2.4, "drip=%s" % drip)
                stop.set()
                th.join(3)


class DaemonRestart(Hooks):
    def test_the_session_goes_on_with_its_version_task_and_folder(self):
        self.start()
        self.cli.fire("BeforeAgent", prompt=SHIPPED)
        self.edit_and_run_check()
        port = self.port
        self.down()
        self.assertEqual(self.shell("pytest -v", NOISY)[0], "output")
        self.serve(port)
        self.assertEqual(self.shell("pytest -v", NOISY)[0], "error")
        a = self.cli.fire("AfterAgent", prompt=SHIPPED, prompt_response="done", stop_hook_active=False)
        self.assertEqual(a.get("decision"), "deny", a)


class Install(Home):
    def test_detect(self):
        self.assertEqual(install.detect(), [])
        (self.user / ".gemini").mkdir()  # other Google tools make this folder too
        self.assertEqual(install.detect(), [])
        self.settings.write_text("{}")
        self.assertEqual(install.detect(), ["gemini"])
        self.settings.unlink()
        os.environ["PATH"] = str(fake_package(self.t / "npm"))
        self.assertEqual(install.detect(), ["gemini"])

    def test_round_trip_keeps_comments_and_comes_back_byte_identical(self):
        self.settings.parent.mkdir()
        self.settings.write_bytes(SETTINGS)
        self.settings.chmod(0o640)
        before = self.snapshot()
        self.assertEqual(install.install("gemini")["state"], "installed")
        text = self.settings.read_text()
        self.assertIn("// my theme", text)
        self.assertIn('"ui": {"theme":"Default"}, /* keep */', text)
        d = jsonc.loads(text)
        self.assertEqual(len(d["hooks"]["AfterTool"]), 2)
        self.assertNotIn("mcpServers", d)
        self.assertNotIn("{{", text)
        self.assertNotIn(daemon.ensure_token(), text)
        self.assertEqual(self.settings.stat().st_mode & 0o7777, 0o640)
        self.assertEqual(install.install("gemini")["state"], "kept")
        install.uninstall("gemini")
        self.assertEqual(self.snapshot(), before)

    def test_round_trip_from_nothing(self):
        for made in (False, True):
            if made:
                self.settings.parent.mkdir()
            before = self.snapshot()
            install.install("gemini")
            install.uninstall("gemini")
            self.assertEqual(self.snapshot(), before)

    def test_edited_since_only_our_entries_leave_and_comments_stay(self):
        self.settings.parent.mkdir()
        self.settings.write_bytes(SETTINGS)
        install.install("gemini")
        self.settings.write_text(self.settings.read_text().replace('"Default"', '"Dracula"'))
        self.assertEqual(install.uninstall("gemini")["files"][0]["how"], "stripped")
        text = self.settings.read_text()
        self.assertIn("// my theme", text)
        self.assertEqual(jsonc.loads(text), {"ui": {"theme": "Dracula"}, "hooks": jsonc.loads(SETTINGS.decode())["hooks"]})

    def test_a_settings_file_that_cannot_be_read_is_left_untouched(self):
        self.settings.parent.mkdir()
        for bad in (b"[1]", b'{"hooks": 3}', b'{"hooks": {"AfterTool": {}}}', b"{nope", b"\xff\xfe{}"):
            self.settings.write_bytes(bad)
            with self.assertRaises(ValueError, msg=bad):
                install.install("gemini")
            self.assertEqual(self.settings.read_bytes(), bad)
            self.assertEqual(install.installed(), [])

    def test_credential_files_are_refused_and_the_config_home_is_honoured(self):
        for name in ("oauth_creds.json", "google_accounts.json", "gemini-credentials.json", "mcp-oauth-tokens.json",
                     "trustedFolders.json", ".env"):
            with self.assertRaises(PermissionError):
                install.Change("gemini", self.user / ".gemini" / name)
        os.environ["GEMINI_CLI_HOME"] = str(self.t / "other")
        self.assertEqual(install.gemini_dir(), self.t / "other" / ".gemini")


class Slim(Home):
    def test_gemini_start_up_load_is_measured(self):
        self.settings.parent.mkdir()
        (self.settings.parent / "GEMINI.md").write_text("y" * 8000)
        (self.work / "CTX.md").write_text("z" * 400)
        self.settings.write_text('{ // c\n "context": {"fileName": ["GEMINI.md", "CTX.md"]}, "mcpServers": {"jira": {}, "my_fs": {}}}')
        ext = self.settings.parent / "extensions" / "e"
        ext.mkdir(parents=True)
        (ext / "gemini-extension.json").write_text('{"name": "e", "mcpServers": {"exts": {}}}')
        for i in range(3):
            d = self.hh / "sessions" / "gemini" / ("s%d" % i)
            d.mkdir(parents=True)
            (d / "events.jsonl").write_text(json.dumps({"type": "tool_call", "name": "mcp_my_fs_read_it"}) + "\n")
        before = self.snapshot()
        d = reaper.slim_data(str(self.work))
        self.assertEqual((d["context_tokens"], d["mcp_servers"], d["plugins_enabled"]), (2100, ["exts", "jira", "my_fs"], 1))
        self.assertIn("MCP server 'jira' unused in the last 3 sessions", d["cuts"])
        self.assertFalse(any("my_fs" in c for c in d["cuts"]), d["cuts"])
        self.assertTrue(any("GEMINI.md loads 2.0k" in c for c in d["cuts"]), d["cuts"])
        self.assertEqual(self.snapshot(), before)


def tearDownModule():
    netguard.uninstall()


if __name__ == "__main__":
    unittest.main()
