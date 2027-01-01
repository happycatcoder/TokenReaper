"""Beside other tools: detection of rivals from the CLIs' own settings, wrapper commands left alone, the
`shell` and `mask` switches, and the saved original of a condensed output. All settings live in temp folders."""
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import unittest.mock as um
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))
from harness import adapters, daemon, netguard, reaper, rivals  # noqa: E402
from test_reaper_matrix import NOISY, Talk, rewritten  # noqa: E402

SECRET = "sk-ant-api03-" + "Z" * 80
EXTRAS = {"shell": True, "mask": True, "terse": "off"}


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.t = Path(self.tmp.name)
        self.cc, self.cx, self.oc, self.gm, self.cwd = t / "cc", t / "cx", t / "xdg" / "opencode", t / "g" / ".gemini", t / "w"
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "OPENCODE_CONFIG_DIR")}
        env.update(HOME=str(t / "home"), HARNESS_HOME=str(t / "hh"), CLAUDE_CONFIG_DIR=str(self.cc), CODEX_HOME=str(self.cx),
                   XDG_CONFIG_HOME=str(t / "xdg"), GEMINI_CLI_HOME=str(t / "g"), PATH=str(t / "nobin"))
        self.env = um.patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.cwd.mkdir()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def put(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))

    def found(self, **extras):
        return {r["name"]: r for r in rivals.detect(str(self.cwd), {**EXTRAS, **extras})}


def cmd_hook(command, matcher="*"):
    return {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}


class Detect(Home):
    def test_nothing_in_an_empty_or_broken_home(self):
        self.assertEqual(self.found(), {})
        for p in (self.cc / "settings.json", self.cx / "config.toml", self.cx / "hooks.json", self.gm / "settings.json",
                  self.oc / "opencode.json"):
            self.put(p, "{[ not = valid")
        self.assertEqual(self.found(), {})
        self.put(self.cc / "settings.json", {"hooks": [1], "enabledPlugins": 3, "mcpServers": None, "statusLine": "x"})
        self.assertEqual(self.found(), {})

    def test_claude_hooks_plugins_mcp_and_statusline(self):
        self.put(self.cc / "settings.json", {
            "hooks": {"PreToolUse": [cmd_hook("TOKEN=%s ~/.claude/squeez/bin/squeez hook pre-tool-use" % SECRET)],
                      "PostToolUse": [cmd_hook("python3 -m harness.hookfwd claude-code")]},
            "enabledPlugins": {"context-mode@mksglu": True, "claude-mem@thedotmack": True, "caveman@x": False},
            "statusLine": {"type": "command", "command": "python3 /x/token-optimizer/statusline.py"}})
        self.put(self.cwd / ".mcp.json", {"mcpServers": {"serena": {"command": "uvx", "args": ["--key", SECRET]}}})
        f = self.found()
        self.assertEqual(set(f), {"squeez", "context-mode", "claude-mem", "Token Optimizer", "Serena"})
        self.assertTrue(f["squeez"]["choose"])
        self.assertIn("reaper shell off", f["squeez"]["action"])
        self.assertIn("reaper off", f["context-mode"]["action"])
        self.assertIn("TOKEN_OPTIMIZER_BASH_COMPRESS=0", f["Token Optimizer"]["action"])
        for name in ("claude-mem", "Serena"):
            self.assertEqual((f[name]["action"], f[name]["choose"]), ("nothing", False))
        self.assertTrue(f["squeez"]["where"].endswith("settings.json"))
        self.assertNotIn(SECRET, json.dumps(list(f.values())))

    def test_codex_toml_and_hooks(self):
        self.put(self.cx / "config.toml", 'model_provider = "headroom"\n[model_providers.headroom]\nbase_url = "http://%s@x"\n'
                 '[mcp_servers.lc]\ncommand = "lean-ctx"\nenv = {K = "%s"}\n' % (SECRET, SECRET))
        self.put(self.cx / "hooks.json", {"hooks": {"PreToolUse": [cmd_hook("rtk hook codex")]}})
        f = self.found()
        self.assertEqual(set(f), {"Headroom", "lean-ctx", "rtk"})
        self.assertFalse(f["rtk"]["choose"])
        self.assertTrue(f["Headroom"]["choose"])
        self.assertNotIn(SECRET, json.dumps(list(f.values())))

    def test_gemini_and_opencode(self):
        self.put(self.gm / "settings.json", {"mcpServers": {"codebase-memory-mcp": {"command": "cbm"}}})
        self.put(self.gm / "extensions" / "tokenade" / "gemini-extension.json", {"name": "tokenade"})
        self.put(self.oc / "opencode.jsonc", '// c\n{"plugin": ["@tarquinen/opencode-dcp@latest"], "mcp": {"token-savior": {"type": "local"}}}')
        self.put(self.oc / "plugins" / "slimctx.ts", "x")
        self.put(self.oc / "plugins" / "tokenreaper.ts", "x")
        f = self.found()
        self.assertEqual(set(f), {"codebase-memory", "Tokenade", "DCP", "Token Savior", "slimctx"})
        self.assertIn("reaper mask off", f["DCP"]["action"])
        self.assertFalse(f["Token Savior"]["choose"])  # MCP only: no rewrite hook

    def test_a_switch_already_off_needs_nothing(self):
        self.put(self.cc / "settings.json", {"enabledPlugins": {"ponytail@p": True, "slimctx@s": True}})
        self.put(self.oc / "dcp.jsonc", "{}")
        self.assertEqual({r["action"] for r in self.found(shell=False, mask=False).values()}, {"nothing"})
        f = self.found(terse="full")
        self.assertIn("reaper terse off", f["ponytail"]["action"])
        self.assertTrue(f["DCP"]["choose"])

    def test_an_unknown_hook_that_replaces_shell_output(self):
        script = self.t / "shrinker.py"
        script.write_text('print({"hookSpecificOutput": {"updatedToolOutput": 1}})')
        quiet = self.t / "lint.py"
        quiet.write_text("print(1)")
        self.put(self.cc / "settings.json", {"hooks": {"PostToolUse": [
            cmd_hook("python3 %s --token %s" % (script, SECRET), "Bash"), cmd_hook(str(quiet), "Bash"),
            cmd_hook("python3 %s" % script, "Edit")]}})
        f = self.found()
        self.assertEqual(list(f), ["another hook changes shell output: shrinker.py"])
        self.assertTrue(next(iter(f.values()))["choose"])
        self.assertNotIn(SECRET, json.dumps(list(f.values())))
        self.assertEqual([r["choose"] for r in self.found(shell=False).values()], [False])

    def test_huge_files_are_not_read(self):
        self.put(self.cc / "settings.json", json.dumps({"enabledPlugins": {"rtk@x": True}, "pad": "x" * (rivals.MAX_BYTES + 1)}))
        self.assertEqual(self.found(), {})


class Wrappers(unittest.TestCase):
    WRAPPED = ("rtk git log", "cd x && rtk pytest", "/opt/bin/rtk ls", "squeez wrap 'pytest -q'",
               "/h/.claude/squeez/bin/squeez wrap --session k 'npm test'", "slimctx run -- npm test",
               "tokenjuice wrap --keep-failures -- pnpm test", "lean-ctx -c 'git status'", "tokenade wrap 'cargo test'",
               "TOKEN_SAVER_SESSION=a1 /usr/bin/python3 /p/wrap.py 'git status'",
               "python3 '/p/token-saver/3.0.1/scripts/wrap.py' 'git status'")
    PLAIN = ("pytest -q", "echo rtk", "squeez --help", "slimctx stats", "python3 wrap.py x", "rtkx ls", "lean-ctx gain",
             "cat rtk.md")

    def test_their_commands_are_left_alone(self):
        for c in self.WRAPPED:
            self.assertTrue(adapters.wrapped(c), c)
        for c in self.PLAIN:
            self.assertFalse(adapters.wrapped(c), c)

    def test_a_wrapped_retry_loop_is_still_refused(self):
        for c in ("squeez wrap 'until pytest; do sleep 1; done'", "tokenade wrap 'until pytest; do sleep 1; done'",
                  "until rtk pytest; do sleep 1; done"):
            self.assertTrue(adapters.denied({"tool_name": "Bash", "tool_input": {"command": c}}), c)
        self.assertIsNone(adapters.denied({"tool_name": "Bash", "tool_input": {"command": "squeez wrap 'pytest'"}}))


class Switches(Home):
    def run_hook(self, host, D, sid="s1", command="pytest -v", out=NOISY, **extra):
        t = Talk(host, sid, self.cwd)
        D.hook(host, t.start())
        D.hook(host, t.before(command))
        return D.hook(host, {**t.after(command, out), **extra})

    def test_shell_off_stops_condensing_only(self):
        D, store = daemon.Daemon(daemon.no_decision), daemon.ModeStore()
        for host in ("claude-code", "codex", "gemini", "opencode"):
            store.set_extra("shell", True)
            self.assertIsNotNone(rewritten(host, self.run_hook(host, D, "on-" + host)), host)
            store.set_extra("shell", False)
            self.assertIsNone(rewritten(host, self.run_hook(host, D, "off-" + host)), host)
        t = Talk("claude-code", "d", self.cwd)
        D.hook("claude-code", t.start())
        self.assertIn("deny", json.dumps(D.hook("claude-code", t.before("until pytest; do sleep 1; done"))))

    def test_mask_off(self):
        D = daemon.Daemon(daemon.no_decision)
        t = Talk("opencode", "m", self.cwd)
        D.hook("opencode", t.start())
        ev = t._base("context", prompt="p", results=[{"id": "c%d" % i, "n": 8000, "head": "h"} for i in range(30)])
        self.assertTrue(D.hook("opencode", ev).get("mask"))
        daemon.ModeStore().set_extra("mask", False)
        self.assertEqual(D.hook("opencode", ev), {})

    def original(self, host, **extra):
        D = daemon.Daemon(daemon.no_decision)
        out = NOISY + "\npassword=hunter2secret"
        new = rewritten(host, self.run_hook(host, D, command="pytest -v", out=out, **extra))
        self.assertIsNotNone(new, host)
        return new, list((daemon.sessions_dir() / host / "s1").glob("out-*.txt"))

    def test_the_original_is_saved_redacted_private_and_named(self):
        new, files = self.original("codex")
        self.assertEqual(len(files), 1)
        text = files[0].read_text()
        self.assertIn("test_a.py::test_123 PASSED", text)
        self.assertNotIn("hunter2secret", text)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        head = next(x for x in new.split("\n") if "condensed to" in x)
        self.assertIn(str(files[0]), head)
        daemon.prune_sessions()
        self.assertTrue(files[0].exists())  # just written: live

    def test_an_output_codex_cut_itself_is_no_original(self):
        D = daemon.Daemon(daemon.no_decision)
        out = "Warning: truncated output (original token count: 19725)\nTotal output lines: 4000\n\n" + NOISY
        new = rewritten("codex", self.run_hook("codex", D, command="pytest -v", out=out))
        self.assertIn("condensed to", new)
        self.assertNotIn("out-", new.split("\n")[0])
        self.assertEqual(list((daemon.sessions_dir() / "codex" / "s1").glob("out-*.txt")), [])

    def test_a_file_is_named_only_where_the_model_can_read_it(self):
        for host, extra, named in (("opencode", {}, True), ("gemini", {}, False), ("claude-code", {}, False),
                                   ("claude-code", {"permission_mode": "default"}, False),
                                   ("claude-code", {"permission_mode": "bypassPermissions"}, True)):
            new, files = self.original(host, **extra)
            self.assertEqual((str(files[0]) in new, len(files)), (named, 1), (host, extra))
            for f in files:
                f.unlink()

    def test_originals_are_bounded(self):
        d = daemon.sessions_dir() / "codex" / "s1"
        for i in range(daemon.ORIG_KEEP + 5):
            p = daemon.save_original(d, "%d\n" % i)
        self.assertEqual(len(list(d.glob("out-*.txt"))), daemon.ORIG_KEEP)
        self.assertTrue(Path(p).exists())
        big = daemon.save_original(d, "y " * daemon.ORIG_MAX)
        self.assertLess(Path(big).stat().st_size, daemon.ORIG_MAX + 200)

    def test_reaper_off_deletes_them(self):
        p = daemon.save_original(daemon.sessions_dir() / "codex" / "s1", "x\n")
        with um.patch.object(reaper, "stop_daemon", return_value={}):
            self.assertEqual(reaper.main(["off"], out=io.StringIO(), env={}, tty=False), 0)
        self.assertFalse(Path(p).exists())


class Cli(Home):
    def run_cli(self, *argv):
        out = io.StringIO()
        with um.patch.object(reaper, "start_daemon", return_value={"port": 1}), um.patch.object(reaper, "stop_daemon"):
            self.assertEqual(reaper.main(list(argv), out=out, env={}, tty=False), 0, out.getvalue())
        return out.getvalue()

    def setUp(self):
        super().setUp()
        self.cwd_was = os.getcwd()
        os.chdir(self.cwd)

    def tearDown(self):
        os.chdir(self.cwd_was)
        super().tearDown()

    def rivals_in_settings(self, *names):
        self.put(self.cc / "settings.json", {"enabledPlugins": {n + "@m": True for n in names}})

    def test_on_prints_only_choices_in_three_lines(self):
        self.rivals_in_settings("claude-mem", "slimctx", "squeez", "tokenjuice", "headroom", "lean-ctx")
        with um.patch.object(reaper.install, "detect", return_value=[]):
            out = self.run_cli("on")
        lines = [x for x in out.splitlines() if x.startswith("beside")]
        self.assertLessEqual(len(lines), 3)
        self.assertEqual(len(lines), 3, out)
        self.assertNotIn("claude-mem", out)
        self.assertIn("reaper status", lines[-1])

    def test_status_has_one_row_and_json_the_list(self):
        self.rivals_in_settings("claude-mem", "squeez")
        out = self.run_cli("status")
        rows = [x for x in out.splitlines() if x.startswith("beside")]
        self.assertEqual(len(rows), 1, out)
        self.assertIn("claude-mem", rows[0])
        self.assertIn("reaper shell off", rows[0])
        self.assertEqual({r["name"] for r in json.loads(self.run_cli("status", "--json"))["beside"]}, {"claude-mem", "squeez"})

    def test_no_row_without_others(self):
        self.assertNotIn("beside", self.run_cli("status"))

    def test_shell_and_mask_verbs(self):
        for key in ("shell", "mask"):
            self.assertIn("off", self.run_cli(key, "off"))
            self.assertFalse(daemon.ModeStore().extra(key))
            self.assertIn("%s off" % key, self.run_cli("status"))
            self.assertEqual(json.loads(self.run_cli(key, "on", "--json")), {key: True})


def tearDownModule():
    netguard.uninstall()


if __name__ == "__main__":
    unittest.main()
