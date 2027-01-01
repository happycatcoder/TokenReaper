"""The `reaper` CLI (golden output: TTY, non-TTY, NO_COLOR, --json) and the installer
(`reaper on` installs into every detected CLI; `reaper off` restores each CLI's settings byte-identical)."""
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import unittest
import unittest.mock as um
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from harness import daemon, install, reaper  # noqa: E402

STATUS = {"mode": "on", "daemon": {"running": True, "pid": 4242, "port": 8789}, "live": {"codex": 1, "claude-code": 2},
          "installed": ["claude-code", "codex"],
          "saved_today": {"date": "2026-12-07", "saved_tokens": 12345, "rewrites": 37, "hosts": {}}}
FIXTURES = Path(__file__).resolve().parent / "fixtures"
ANSI = re.compile(r"\x1b\[([0-9;?]*)([A-Za-z])")


class Home(unittest.TestCase):
    """A private HOME and HARNESS_HOME per test; CLAUDE_CONFIG_DIR/CODEX_HOME unset; PATH without claude/codex."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.home, self.hh = t / "home", t / "hh"
        self.home.mkdir()
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "NO_COLOR", "TETHERD_PORT",
                                                                "OPENCODE_CONFIG_DIR", "XDG_CONFIG_HOME")}
        env.update(HOME=str(self.home), HARNESS_HOME=str(self.hh), PATH=str(t / "nobin"))
        self.env = um.patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.cwd = os.getcwd()
        os.chdir(self.home)

    def tearDown(self):
        os.chdir(self.cwd)
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv, tty=False, env=None):
        out = io.StringIO()
        rc = reaper.main(list(argv), out=out, env=env if env is not None else {}, tty=tty)
        return rc, out.getvalue()


class GoldenStatus(Home):
    def status(self, **kw):
        with um.patch.object(reaper, "status_data", return_value=json.loads(json.dumps(STATUS))):
            return self.run_cli(**kw)

    def test_plain_when_not_a_tty(self):
        rc, out = self.status(tty=False)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "reaper  on\n"
                              "daemon  running · pid 4242 · 127.0.0.1:8789\n"
                              "live    claude-code 2 · codex 1\n"
                              "saved   12.3k tokens today · 37 rewrites\n")

    def test_tty_colours(self):
        rc, out = self.status(tty=True, env={"TERM": "xterm-256color"})
        D, Z = "\x1b[2m", "\x1b[0m"
        self.assertEqual(out, f"{D}reaper  {Z}\x1b[32mon{Z}\n"
                              f"{D}daemon  {Z}running · pid 4242 · 127.0.0.1:8789\n"
                              f"{D}live    {Z}claude-code 2 · codex 1\n"
                              f"{D}saved   {Z}12.3k tokens today · 37 rewrites\n")

    def test_no_color_on_a_tty_is_plain(self):
        _, plain = self.status(tty=False)
        _, nc = self.status(tty=True, env={"NO_COLOR": "", "TERM": "xterm"})
        self.assertEqual(nc, plain)
        _, dumb = self.status(tty=True, env={"TERM": "dumb"})
        self.assertEqual(dumb, plain)

    def test_json(self):
        with um.patch.object(reaper, "status_data", return_value=STATUS):
            rc, out = self.run_cli("--json", tty=True, env={"TERM": "xterm"})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), STATUS)
        self.assertNotIn("\x1b", out)
        self.assertEqual(out.count("\n"), 1)

    def test_stopped_daemon_and_nothing_installed(self):
        d = {**STATUS, "daemon": {"running": False, "pid": None, "port": None}, "installed": [], "live": {},
             "saved_today": {**STATUS["saved_today"], "saved_tokens": 0, "rewrites": 1}}
        with um.patch.object(reaper, "status_data", return_value=d):
            _, out = self.run_cli()
        self.assertEqual(out, "TokenReaper is installed, but not turned on.\n\n  reaper auto    turn it on\n  reaper help    all commands\n")

    def test_help_and_a_mistyped_command(self):
        self.assertIn("reaper help all", self.run_cli("help")[1])
        _, out = self.run_cli("help", "all")
        for verb in set(reaper.VERBS) - {"status", "saved", "bill", "dash", "auto", "do", "off", "help"}:
            self.assertIn(verb, out)
        rc, out = self.run_cli("savd")
        self.assertEqual((rc, out), (2, "unknown argument: savd  (did you mean `reaper saved`?)\n"))

    def test_real_status_reads_files_without_a_daemon(self):
        rc, out = self.run_cli("--json")
        d = json.loads(out)
        self.assertEqual((rc, d["mode"], d["daemon"]["running"], d["installed"]), (0, "on", False, []))


class Killed(Home):
    """An update that is killed after a CLI's old entries are out and before the new ones are in: the next one finishes it."""

    def codex_only(self):
        for d in (".codex", ".gemini"):
            (self.home / d).mkdir()
        (self.home / ".gemini/settings.json").write_text('{"theme": "Dark"}')
        with um.patch.object(reaper, "start_daemon", return_value={"started": True, "pid": 7, "port": 8789}):
            self.assertEqual(self.run_cli("on", "codex")[0], 0)
        self.assertEqual(install.installed(), ["codex"])

    def killed(self, *argv):
        code = ("import os, signal\nfrom harness import install, reaper\n"
                "reaper.start_daemon = lambda *a: {'started': True, 'pid': 7, 'port': 8789}\n"
                "install.INSTALL['codex'] = lambda v: os.kill(os.getpid(), signal.SIGKILL)\n"
                "install._rendered_from = lambda h: 'a newer version'\nreaper.main(%r)\n" % (list(argv),))
        env = {**os.environ, "PYTHONPATH": str(REPO)}
        self.assertEqual(subprocess.run([sys.executable, "-c", code], env=env, capture_output=True).returncode, -signal.SIGKILL)

    def test_the_users_choice_outlives_the_kill(self):
        self.codex_only()
        self.killed("on", "--update")
        self.assertEqual((install.installed(), install.wanted()), ([], ["codex"]))
        with um.patch.object(reaper, "start_daemon", return_value={"started": True, "pid": 7, "port": 8789}):
            self.assertEqual(self.run_cli("on", "--update")[0], 0)
        self.assertEqual((install.installed(), install.wanted()), (["codex"], []))
        self.assertEqual((self.home / ".gemini/settings.json").read_text(), '{"theme": "Dark"}')

    def test_off_ends_the_wish(self):
        self.codex_only()
        self.killed("on", "--update")
        left = self.home / ".codex/hooks.json.reaper.tmp"  # the kill may also come while a file is written
        left.write_text("{")
        with um.patch.object(reaper, "stop_daemon", return_value={"stopped": True, "pid": 7}):
            self.run_cli("off")
        self.assertEqual((install.installed(), install.wanted(), left.exists()), ([], [], False))


class Golden(Home):
    """Every verb: at most 8 lines, at most four ANSI colours (+ reset), no alt-screen, no cursor moves, no \\r."""

    def fake_hosts(self):
        files = {"claude-code": [str(self.home / ".claude/settings.json")],
                 "codex": [str(self.home / ".codex/hooks.json"), str(self.home / ".codex/config.toml")]}
        return [um.patch.object(install, "detect", return_value=["claude-code", "codex"]),
                um.patch.object(install, "install", side_effect=lambda h: {"host": h, "files": files[h], "state": "installed"}),
                um.patch.object(install, "installed", return_value=["claude-code", "codex"]),
                um.patch.object(install, "uninstall", side_effect=lambda h: {"host": h, "state": "uninstalled", "files": [
                    {"path": p, "how": "restored"} for p in files[h]]}),
                um.patch.object(reaper, "start_daemon", return_value={"started": True, "pid": 7, "port": 8789}),
                um.patch.object(reaper, "stop_daemon", return_value={"stopped": True, "pid": 7})]

    def with_fakes(self, *argv, **kw):
        ps = self.fake_hosts()
        for p in ps:
            p.start()
        try:
            return self.run_cli(*argv, **kw)
        finally:
            for p in ps:
                p.stop()

    def test_on_golden(self):
        rc, out = self.with_fakes("on")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "reaper  on\n"
                              "claude-code  installed · ~/.claude/settings.json\n"
                              "codex        installed · ~/.codex/hooks.json, ~/.codex/config.toml\n"
                              "daemon  127.0.0.1:8789\n"
                              "Codex runs new or changed hooks only once you trust them: choose \"Trust all and continue\" when it asks, or say yes in /hooks\n"
                              "reaper off restores every CLI's settings\n")
        self.assertEqual(daemon.ModeStore().load()["mode"], "on")

    def test_off_golden(self):
        rc, out = self.with_fakes("off")
        self.assertEqual(out, "reaper  off\n"
                              "claude-code  restored ~/.claude/settings.json\n"
                              "codex        restored ~/.codex/hooks.json, restored ~/.codex/config.toml\n"
                              "session logs deleted; session memory stays in %s\n" % reaper._short(self.hh / "memory"))
        self.assertEqual(daemon.ModeStore().load()["mode"], "off")

    def test_lite_and_project(self):
        _, out = self.with_fakes("lite", "--project")
        self.assertEqual(out.splitlines()[0], "reaper  lite · this project")
        m = daemon.ModeStore()
        self.assertEqual((m.load()["mode"], m.mode_for(str(self.home))), ("on", "lite"))

    def test_on_with_no_cli_found(self):
        with um.patch.object(reaper, "start_daemon", return_value={"error": "x"}):
            _, out = self.run_cli("on")
        self.assertIn("no agent CLI found", out)
        self.assertIn("daemon  not started", out)

    def test_every_verb_fades_into_the_terminal(self):
        os.makedirs(self.home / ".claude")
        (self.home / ".claude" / "CLAUDE.md").write_text("x" * 9000)
        for argv in (["on"], ["lite"], ["off"], [], ["slim"], ["dash"], ["help"], ["nope"]):
            for tty in (True, False):
                with um.patch.object(reaper, "find_app", return_value=None):
                    rc, out = self.with_fakes(*argv, tty=tty, env={"TERM": "xterm"})
                lines = out.splitlines()
                self.assertLessEqual(len(lines), 16 if argv == ["help"] else 8, (argv, out))
                self.assertNotIn("\r", out)
                codes = {m.group(1) + m.group(2) for m in ANSI.finditer(out)}
                self.assertLessEqual(codes, {"32m", "33m", "31m", "2m", "0m"}, argv)
                if not tty:
                    self.assertEqual(codes, set(), argv)
                if argv != ["nope"]:
                    _, js = self.with_fakes(*argv, "--json", tty=tty)
                    json.loads(js)  # --json on every verb
        self.assertEqual(self.run_cli("nope")[0], 2)

    def test_slim_names_big_context_and_unused_servers(self):
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "CLAUDE.md").write_text("y" * 8000)
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"mcpServers": {"jira": {}, "fs": {}}}))
        for i in range(3):
            d = self.hh / "sessions" / "claude-code" / f"s{i}"
            d.mkdir(parents=True)
            (d / "events.jsonl").write_text(json.dumps({"type": "tool_call", "name": "mcp__fs__read"}) + "\n")
        _, out = self.run_cli("slim", "--json")
        d = json.loads(out)
        self.assertEqual(d["context_tokens"], 2000)
        self.assertIn("MCP server 'jira' unused in the last 3 sessions", d["cuts"])
        self.assertFalse(any("'fs'" in c for c in d["cuts"]))
        self.assertFalse(d["applies"])

    def test_dash_opens_the_app_or_prints_the_url(self):
        with um.patch.object(reaper, "find_app", return_value=["open", "-a", "x"]), \
                um.patch.object(reaper, "open_app") as op:
            _, out = self.run_cli("dash")
        op.assert_called_once()
        self.assertEqual(out, "dash    opened the tokenReaper app\n")
        with um.patch.object(reaper, "find_app", return_value=None):
            _, out = self.run_cli("dash", "--json")
        d = json.loads(out)
        self.assertEqual((d["app"], d["url"]), (False, "http://127.0.0.1:8789/"))
        self.assertNotIn(daemon.ensure_token(), out)  # the token itself is never printed


class Install(Home):
    SETTINGS = b'{\n\t"theme": "dark",  "enabledPlugins": {"other@m": true},\n "x": "\xc3\xa9"}'  # odd spacing, no EOL
    TOML = b'model = "o4"\r\n[mcp_servers.fs]\r\ncommand = "fs"'  # CRLF, no final newline
    HOOKS = b'{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}\n'

    def setUp(self):
        super().setUp()
        self.bindir = Path(os.environ["PATH"])
        self.log = Path(self.tmp.name) / "claude.log"
        os.environ["FAKE_CLAUDE_LOG"] = str(self.log)

    def fake_claude(self):
        """Claude Code's `claude plugin` CLI faked on PATH (tests/fixtures/fake_claude/claude), run by this Python."""
        self.bindir.mkdir(exist_ok=True)
        src = (FIXTURES / "fake_claude" / "claude").read_text().split("\n", 1)[1]
        (self.bindir / "claude").write_text("#!%s\n%s" % (sys.executable, src))
        os.chmod(self.bindir / "claude", 0o755)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def make(self, settings=True, codex=True, claude=True):
        (self.home / ".claude").mkdir()
        (self.home / ".codex").mkdir()
        if claude:
            self.fake_claude()
        if settings:
            (self.home / ".claude" / "settings.json").write_bytes(self.SETTINGS)
            os.chmod(self.home / ".claude" / "settings.json", 0o640)
        if codex:
            (self.home / ".codex" / "config.toml").write_bytes(self.TOML)
            (self.home / ".codex" / "hooks.json").write_bytes(self.HOOKS)

    def snapshot(self):
        """The whole config dirs, files (bytes, mode) and folders, except backups/ and ~/.claude.json."""
        out = {}
        for d in (self.home / ".claude", self.home / ".codex"):
            for p in d.rglob("*") if d.is_dir() else []:
                rel = str(p.relative_to(self.home))
                if rel.startswith(".claude/backups"):
                    continue
                out[rel] = (p.read_bytes(), p.stat().st_mode & 0o7777) if p.is_file() else "dir"
        return out

    def test_detect(self):
        self.assertEqual(install.detect(), [])
        (self.home / ".codex").mkdir()
        self.assertEqual(install.detect(), ["codex"])
        bindir = Path(os.environ["PATH"])
        bindir.mkdir()
        (bindir / "claude").write_text("#!/bin/sh\n")
        os.chmod(bindir / "claude", 0o755)
        self.assertEqual(install.detect(), ["claude-code", "codex"])

    def test_round_trip_byte_identical(self):
        self.make()
        before = self.snapshot()
        for h in ("claude-code", "codex"):
            self.assertEqual(install.install(h)["state"], "installed")
        market = str(self.hh / "claude-market")
        self.assertEqual(self.calls(), ["plugin marketplace add " + market, "plugin install reaper@tokenreaper"])
        plug = self.home / ".claude" / "plugins"
        self.assertIn("reaper@tokenreaper", json.loads((plug / "installed_plugins.json").read_text())["plugins"])
        self.assertTrue((plug / "cache" / "tokenreaper" / "reaper").is_dir())
        s = json.loads((self.home / ".claude" / "settings.json").read_text())
        self.assertEqual(s["enabledPlugins"], {"other@m": True, "reaper@tokenreaper": True})
        hooks = json.loads((self.home / ".codex" / "hooks.json").read_text())["hooks"]
        self.assertEqual(hooks["Stop"][0]["hooks"][0]["command"], "mine")  # the user's own hook kept, ours after it
        self.assertIn("harness/hookfwd.sh", hooks["PostToolUse"][0]["hooks"][0]["command"])  # light: no Python start
        self.assertIn("harness.hookfwd codex", hooks["SessionStart"][0]["hooks"][0]["command"])
        for h in ("claude-code", "codex"):
            self.assertEqual(install.install(h)["state"], "kept")  # idempotent
        self.assertEqual(len(self.calls()), 2)
        self.assertNotEqual(self.snapshot(), before)
        for h in ("claude-code", "codex"):
            self.assertNotIn("errors", install.uninstall(h))
        self.assertEqual(self.calls()[2:], ["plugin uninstall reaper@tokenreaper", "plugin marketplace remove tokenreaper"])
        self.assertEqual(self.snapshot(), before)  # bytes, modes and folders: settings.json reordered back, leftovers gone
        self.assertEqual(install.installed(), [])
        self.assertFalse((self.hh / "claude-market").exists())
        self.assertTrue((self.home / ".claude.json").exists())  # Claude Code's own file: written by it, never by us

    def test_the_fake_leaves_what_claude_code_leaves(self):
        """Guards the fake against going soft: without the restore, `claude plugin uninstall` + `marketplace remove`
        alone leave the reordered settings.json, both bookkeeping files and the cache behind."""
        self.make()
        before = self.snapshot()
        install.install("claude-code")
        with um.patch.object(install, "_claude_restore", return_value=[]):
            install.uninstall("claude-code")
        left = set(self.snapshot()) - set(before)
        self.assertTrue({".claude/plugins/known_marketplaces.json", ".claude/plugins/installed_plugins.json",
                         ".claude/plugins/cache/tokenreaper"} <= left, left)
        self.assertNotEqual(self.snapshot()[".claude/settings.json"], before[".claude/settings.json"])

    def test_round_trip_from_nothing_removes_what_it_made(self):
        (self.home / ".claude").mkdir()
        (self.home / ".codex").mkdir()
        self.fake_claude()
        before = self.snapshot()
        install.install("claude-code")
        install.install("codex")
        r = install.uninstall("codex")
        self.assertEqual({f["how"] for f in r["files"]}, {"removed"})
        install.uninstall("claude-code")
        self.assertEqual(self.snapshot(), before)

    def test_other_plugins_installed_meanwhile_stay(self):
        """A plugin the user installs after `reaper on` keeps its bookkeeping and cache through `reaper off`."""
        self.make()
        install.install("claude-code")
        other = self.home / "othermarket"
        (other / ".claude-plugin").mkdir(parents=True)
        (other / ".claude-plugin" / "marketplace.json").write_text('{"name": "om"}')
        (other / "p").mkdir()
        (other / "p" / "x.md").write_text("x")
        env = dict(os.environ)
        for args in (["marketplace", "add", str(other)], ["install", "p@om"]):
            subprocess.run([str(self.bindir / "claude"), "plugin"] + args, env=env, check=True)
        install.uninstall("claude-code")
        plug = self.home / ".claude" / "plugins"
        self.assertEqual(list(json.loads((plug / "installed_plugins.json").read_text())["plugins"]), ["p@om"])
        self.assertEqual(list(json.loads((plug / "known_marketplaces.json").read_text())), ["om"])
        self.assertTrue((plug / "cache" / "om" / "p").is_dir())
        self.assertFalse((plug / "cache" / "tokenreaper").exists())
        self.assertEqual(json.loads((self.home / ".claude" / "settings.json").read_text())["enabledPlugins"],
                         {"other@m": True, "p@om": True})

    def test_a_plugin_updated_or_removed_meanwhile_stays_so(self):
        """`reaper off` brings back settings.json and the plugin lists, never a file inside somebody else's plugin."""
        self.make()
        plug = self.home / ".claude/plugins"
        files = [plug / "cache/om/p/1/plugin.json", plug / "marketplaces/om/marketplace.json", plug / "marketplaces/om/gone.json"]
        for f in files:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text('{"version": 1}')
        (plug / "known_marketplaces.json").write_text('{"om": {}}')
        install.install("claude-code")
        for f in files[:2]:
            f.write_text('{"version":2}')
        files[0].write_text('{ "version": 1 }')  # the same data in another form
        files[2].unlink()
        done = install.uninstall("claude-code")["files"]
        self.assertEqual([f.exists() and f.read_text() for f in files], ['{ "version": 1 }', '{"version":2}', False])
        self.assertFalse([f for f in done if "/om/" in f["path"]])
        self.assertEqual((plug / "known_marketplaces.json").read_text(), '{"om": {}}')
        self.assertEqual((self.home / ".claude/settings.json").read_bytes(), self.SETTINGS)

    def settings(self):
        return json.loads((self.home / ".claude" / "settings.json").read_text())

    def test_window_is_set_and_taken_back(self):
        self.make(codex=False)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "not installed"):
            install.set_window(200000)
        self.assertEqual(self.snapshot(), before)
        install.install("claude-code")
        plain = {k: v for k, v in self.settings().items() if k != "autoCompactWindow"}
        self.assertEqual(self.settings(), {**plain, "autoCompactWindow": 200000})  # on by default
        self.assertEqual(self.run_cli("window", "--json"), (0, '{"window": 200000}\n'))
        self.assertEqual(self.run_cli("window", "150000", "--json"), (0, '{"window": 150000}\n'))  # ours can be changed
        self.assertEqual(self.run_cli("window", "off", "--json"), (0, '{"window": null}\n'))
        self.assertEqual(self.settings(), plain)
        self.assertEqual(install.install("claude-code")["state"], "kept")
        install.uninstall("claude-code")
        install.install("claude-code")
        self.assertEqual(self.settings(), plain)  # turned off stays off
        install.set_window(200000)
        install.uninstall("claude-code")
        self.assertEqual(self.snapshot(), before)  # `reaper off` alone gives the bytes back

    def test_window_of_the_user_is_never_touched(self):
        self.make(codex=False)
        install.install("claude-code")
        p = self.home / ".claude" / "settings.json"
        p.write_text(json.dumps({**self.settings(), "autoCompactWindow": 300000}))
        install._want_window()
        with self.assertRaisesRegex(ValueError, "300000"):
            install.set_window(200000)
        self.assertEqual(self.settings()["autoCompactWindow"], 300000)
        p.write_text(json.dumps({k: v for k, v in self.settings().items() if k != "autoCompactWindow"}))
        install.set_window(200000)
        p.write_text(json.dumps({**self.settings(), "autoCompactWindow": 400000}))  # changed by the user after us
        self.assertIsNone(install.window())
        install.uninstall("claude-code")
        self.assertEqual(self.settings()["autoCompactWindow"], 400000)

    def test_window_outlives_a_reinstall(self):
        self.make(codex=False)
        install.install("claude-code")
        install.set_window(200000)
        with um.patch.object(install.daemon, "configured_port", return_value=1234):
            self.assertEqual(install.install("claude-code")["state"], "installed")
            self.assertEqual((install.window(), self.settings()["autoCompactWindow"]), (200000, 200000))

    def test_window_refuses_what_claude_code_does_not_take(self):
        for bad in ("99999", "99k", "0", "-1", "many", "1e9", "200kk"):
            self.assertEqual(self.run_cli("window", bad)[0], 2, bad)
        self.assertEqual(self.run_cli("window", "200k", "--project")[0], 2)
        rc, said = self.run_cli("window", "200k")
        self.assertEqual(rc, 1)
        self.assertIn("not installed", said)

    def test_reaper_on_off_round_trip(self):
        self.make()
        before = self.snapshot()
        with um.patch.object(reaper, "start_daemon", return_value={"port": 1}), \
                um.patch.object(reaper, "stop_daemon", return_value={}):
            self.run_cli("on")
            self.assertEqual(install.installed(), ["claude-code", "codex"])
            self.run_cli("lite")
            self.run_cli("off")
        self.assertEqual(self.snapshot(), before)

    def test_one_cli_at_a_time(self):  # each CLI gets the plugin separately
        self.make()
        before = self.snapshot()
        with um.patch.object(reaper, "start_daemon", return_value={"port": 1}), \
                um.patch.object(reaper, "stop_daemon", return_value={}) as stop:
            self.assertEqual(self.run_cli("on", "codex")[0], 0)
            self.assertEqual(install.installed(), ["codex"])
            self.assertEqual({k: v for k, v in self.snapshot().items() if k.startswith(".claude")},
                             {k: v for k, v in before.items() if k.startswith(".claude")})
            self.run_cli("lite", "claude")
            m = daemon.ModeStore()
            self.assertEqual(install.installed(), ["claude-code", "codex"])
            self.assertEqual([m.mode_for(None, h) for h in install.installed()], ["lite", "on"])
            self.run_cli("off", "codex")
            self.assertEqual((install.installed(), daemon.ModeStore().mode_for(None, "claude-code")), (["claude-code"], "lite"))
            stop.assert_not_called()  # Claude Code still needs it
            self.run_cli("off", "claude-code")
            stop.assert_called_once()  # the last one out
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(daemon.ModeStore().load(), {"mode": "off", "projects": {}, "hosts": {}})
        with um.patch.object(reaper, "start_daemon", return_value={"port": 1}):
            self.run_cli("on", "codex")  # from off: the status says on again
        self.assertEqual(daemon.ModeStore().load()["mode"], "on")

    def test_a_cli_that_is_not_there_or_not_allowed_changes_nothing(self):
        self.make()
        before = self.snapshot()
        for argv in (["on", "gemini"], ["on", "codex", "--project"], ["slim", "codex"], ["on", "nope"]):
            with um.patch.object(reaper, "start_daemon", side_effect=AssertionError(argv)):
                rc, out = self.run_cli(*argv)
            self.assertEqual((rc, install.installed(), self.snapshot()), (2, [], before), (argv, out))

    def test_without_the_claude_cli_nothing_changes(self):
        self.make(claude=False)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "`claude` is not on PATH"):
            install.install("claude-code")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(install.installed(), [])

    def test_a_failing_cli_install_is_undone(self):
        self.make()
        before = self.snapshot()
        real = install._cli

        def fail_install(*args):
            if args[0] == "install":
                real(*args)  # it wrote its files, then failed
                raise ValueError("claude plugin install: exit 1: boom")
            return real(*args)

        with um.patch.object(install, "_cli", side_effect=fail_install), self.assertRaisesRegex(ValueError, "boom"):
            install.install("claude-code")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(install.installed(), [])

    def test_edited_since_install_only_our_entries_leave(self):
        self.make()
        install.install("claude-code")
        p = self.home / ".claude" / "settings.json"
        d = json.loads(p.read_text())
        d["model"] = "opus"
        p.write_text(json.dumps(d))
        r = install.uninstall("claude-code")
        self.assertIn({"path": str(p), "how": "stripped"}, r["files"])
        d = json.loads(p.read_text())
        self.assertEqual(d["model"], "opus")
        self.assertEqual(d["enabledPlugins"], {"other@m": True})
        self.assertNotIn("extraKnownMarketplaces", d)

    def test_uninstall_after_claude_code_was_removed(self):
        """`claude` gone from PATH by `reaper off`: the CLI calls fail (reported), the files still go back."""
        self.make()
        before = self.snapshot()
        install.install("claude-code")
        (self.bindir / "claude").unlink()
        r = install.uninstall("claude-code")
        self.assertEqual(len(r["errors"]), 2)
        snap = self.snapshot()
        self.assertEqual({k for k in snap if "tokenreaper" in k}, set())  # our cache and entries are gone
        self.assertNotIn("tokenreaper", snap[".claude/settings.json"][0].decode())
        self.assertNotIn("tokenreaper", snap.get(".claude/plugins/installed_plugins.json", (b"",))[0].decode())
        self.assertEqual(snap, before)

    def test_rendered_plugin(self):
        self.make()
        install.install("claude-code")
        root = self.hh / "claude-market" / "reaper"
        for p in root.rglob("*"):
            if p.is_file():
                self.assertNotIn("{{", p.read_text(), p)
        hooks = json.loads((root / "hooks" / "hooks.json").read_text())["hooks"]
        self.assertEqual(set(hooks), {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SubagentStop",
                                      "SessionEnd", "PostToolUseFailure"})
        for ev, entries in hooks.items():
            h = entries[0]["hooks"][0]
            # the stop hooks wait for the daemon's own run of the check (hostgate.STOP_BUDGET 100 s); the rest stay light
            self.assertEqual(h["timeout"], 120, ev) if ev in ("Stop", "SubagentStop") else self.assertLessEqual(h["timeout"], 2, ev)
            if ev == "SessionStart":
                self.assertEqual(h["type"], "command")
                self.assertTrue(h["command"].endswith("-m harness.hookfwd claude-code --start"))
            else:
                # never type http: with Claude Code's sandbox on, those go through its proxy, which refuses 127.0.0.1 (403)
                self.assertEqual(h["type"], "command")
                self.assertIn("hookfwd.sh", h["command"])
                self.assertIn(" claude-code ", h["command"])
                self.assertIn(" 115 " if ev in ("Stop", "SubagentStop") else " 2 ", h["command"])
                self.assertNotIn(daemon.ensure_hook_token(), h["command"])
        self.assertTrue(json.loads((self.hh / "claude-market" / ".claude-plugin" / "marketplace.json").read_text())["plugins"])
        self.assertTrue(os.access(root / "bin" / "reaper", os.X_OK))
        self.assertIn(str(root / "bin" / "reaper"), (root / "skills" / "reaper" / "SKILL.md").read_text())
        self.assertFalse((root / "commands").exists())  # one `reaper` entry: the skill (a command too made two)
        self.assertFalse((root / ".mcp.json").exists())  # no tool server: a process and tool texts in every session, for nothing

    def test_bad_settings_left_untouched(self):
        (self.home / ".claude").mkdir()
        self.fake_claude()
        p = self.home / ".claude" / "settings.json"
        p.write_bytes(b"[1, 2]")
        with self.assertRaises(ValueError):
            install.install("claude-code")
        self.assertEqual(p.read_bytes(), b"[1, 2]")
        self.assertEqual(install.installed(), [])

    def test_credential_files_are_refused(self):
        with self.assertRaises(PermissionError):
            install.Change("codex", self.home / ".codex" / "auth.json")


def tearDownModule():
    from harness import netguard
    netguard.uninstall()  # main() installs the guard in-process; the rest of the suite runs unguarded


if __name__ == "__main__":
    unittest.main()
