"""Faults found before the first release, one repro each."""
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock as um
from pathlib import Path

from harness import daemon, hookfwd, install, policy, reaper
import test_reaper_cli as cli
from test_reaper_cli import Home

REPO = Path(__file__).resolve().parent.parent


class Fake(Home):
    """test_reaper_cli's fake CLIs, without its tests."""
    bindir = property(lambda self: Path(os.environ["PATH"]))
    fake_claude, make = cli.Install.fake_claude, cli.Install.make
    SETTINGS, TOML, HOOKS = cli.Install.SETTINGS, cli.Install.TOML, cli.Install.HOOKS


def fakes():
    return (um.patch.object(reaper, "start_daemon", return_value={"port": 8789}), um.patch.object(reaper, "stop_daemon", return_value={}))


class Uninstall(Fake):
    """Only what tokenReaper made goes."""

    def others(self):
        plug = self.home / ".claude" / "plugins"
        made = {"store/other-plugin_mine.json": '{"count": 41}', "cache/mine/notes/1.0.0/.claude-plugin/plugin.json": '{"name": "notes"}',
                "store/cc-plugin-agents-md_builtin-1.json": "{}"}
        for rel, text in made.items():
            (plug / rel).parent.mkdir(parents=True, exist_ok=True)
            (plug / rel).write_text(text)
        (plug / "data" / "mine").mkdir(parents=True)
        return [plug / r for r in made] + [plug / "data" / "mine"]

    def test_off_and_an_update_leave_other_plugins_files(self):
        (self.home / ".claude").mkdir()
        self.fake_claude()
        install.install("claude-code")
        kept = self.others()
        with um.patch.object(install.daemon, "configured_port", return_value=1234):
            self.assertEqual(install.install("claude-code")["state"], "installed")  # an update uninstalls first
        self.assertEqual([p for p in kept if not p.exists()], [])
        install.uninstall("claude-code")
        self.assertEqual([p for p in kept if not p.exists()], [])
        self.assertFalse((self.home / ".claude" / "settings.json").exists())
        self.assertEqual(list((self.home / ".claude").rglob("*tokenreaper*")), [])


    def test_off_after_a_record_without_what_the_install_made(self):
        (self.home / ".claude").mkdir()
        self.fake_claude()
        install.install("claude-code")
        rec = json.loads(install.record_path().read_text())
        for k in ("held", "made_dirs", "had_plugins"):
            del rec["claude-code"]["claude"][k]  # as an earlier build wrote it
        install.record_path().write_text(json.dumps(rec))
        install.uninstall("claude-code")
        self.assertEqual(list((self.home / ".claude").iterdir()), [])


class CodexRestart(Home):

    def test_session_start_starts_a_dead_daemon_even_with_a_stale_port_file(self):
        hooks = json.loads((install.HOSTS_SRC / "codex" / "hooks.json").read_text())["hooks"]
        self.assertTrue(hooks["SessionStart"][0]["hooks"][0]["command"].endswith("--start"))
        daemon.ensure_token()
        daemon.ensure_hook_token()
        (self.hh / "tetherd.port").write_text("1\n")  # left by a daemon that was killed
        with um.patch.object(daemon, "start", side_effect=RuntimeError("no")) as start:
            hookfwd.main(["codex", "--start"], stdin=io.StringIO('{"hook_event_name": "SessionStart", "session_id": "s"}'),
                         stdout=io.StringIO())
        start.assert_called_once()

    def test_on_says_codex_must_trust_again_and_status_says_stopped(self):
        (self.home / ".codex").mkdir()
        with socket.create_server(("127.0.0.1", 0)) as s:
            os.environ["TETHERD_PORT"] = str(s.getsockname()[1])  # free once closed: this machine may run a real one
        a, b = fakes()
        with a, b:
            _, out = self.run_cli("on")
        self.assertIn("/hooks", out)
        _, out = self.run_cli()
        self.assertIn("stopped: the mode is on but nothing runs", out)


class NoStartHook(Home):
    """Codex skips a hook that changed until the user trusts it again, and runs the others (seen live)."""

    def say(self, d, name, **kw):
        got = d.hook("codex", {"hook_event_name": name, "session_id": "s1", "cwd": str(self.home), **kw})
        return got.get("hookSpecificOutput", {}).get("additionalContext", "")

    def test_a_short_task_is_told_nothing(self):
        """Told from the start, in five lines or in one, short tasks cost 4 to 8 % more and took 8 % longer."""
        d = daemon.Daemon(daemon.no_decision)
        said = [self.say(d, "SessionStart", source="startup"), self.say(d, "UserPromptSubmit", prompt="fix it", turn_id="1")]
        said += [self.command(d, "c%d" % i) for i in range(daemon.LONG - 1)]
        self.assertEqual(said, [""] * len(said))

    def test_a_command_of_a_slow_kind_brings_the_waiting_note_before_it_runs(self):
        for i, (command, want) in enumerate((("cargo build --release", True), ("cd app && npm ci", True), ("sudo apt-get -y install jq", True), ("sleep 30; cat log", True),
                              ("make", True), ("./gradlew test", True), ("cat Makefile", False), ("echo make", False), ("npm --version", False),
                              ("sleep 1", False), ("python3 -m pytest -q --tb=short -q", False), ("rg 'cargo build' docs", False),
                                               ("while true; do sleep 30; done", True), ("\n" * 200_000 + "ls", False))):
            d = daemon.Daemon(daemon.no_decision)
            self.say(d, "UserPromptSubmit", prompt="fix it", turn_id="1", session_id="k%d" % i)
            kw = {"tool_name": "Bash", "tool_input": {"command": command}, "turn_id": "1", "session_id": "k%d" % i}
            self.assertEqual(daemon.WAIT_NOTE in self.say(d, "PreToolUse", tool_use_id="a", **kw), want, command[:50])
            self.assertNotIn(daemon.WAIT_NOTE, self.say(d, "PostToolUse", tool_use_id="a", tool_response="ok", **kw))
            self.assertEqual(self.say(d, "PreToolUse", tool_use_id="b", **kw), "", command[:50])

    def command(self, d, call, seconds=0.0):
        kw = {"tool_name": "Bash", "tool_use_id": call, "tool_input": {"command": "echo " + call}, "turn_id": "1"}
        self.say(d, "PreToolUse", **kw)
        now = time.monotonic()
        with um.patch.object(daemon.time, "monotonic", lambda: now + seconds):
            return self.say(d, "PostToolUse", tool_response=call, **kw)

    def test_the_rule_comes_once_when_the_chat_is_long(self):
        d = daemon.Daemon(daemon.no_decision)
        self.say(d, "SessionStart", source="startup")
        self.say(d, "UserPromptSubmit", prompt="fix it", turn_id="1")
        said = [self.command(d, "c%d" % i) for i in range(daemon.LONG + 3)]
        self.assertEqual([i for i, x in enumerate(said) if daemon.RULES_NOTE in x], [daemon.LONG - 1])
        self.assertEqual(self.say(d, "UserPromptSubmit", prompt="more", turn_id="2"), "")
        self.say(d, "SessionEnd")
        d = daemon.Daemon(daemon.no_decision)  # a resumed chat still holds it; a compacted one may not
        self.assertNotIn(daemon.RULES_NOTE, self.say(d, "SessionStart", source="resume"))
        self.assertNotIn(daemon.RULES_NOTE, self.say(d, "UserPromptSubmit", prompt="and more", turn_id="3"))
        self.assertIn(daemon.RULES_NOTE, self.say(d, "SessionStart", source="compact"))

    def test_a_resumed_chat_is_not_read_back_from_its_log(self):
        d = daemon.Daemon(daemon.no_decision)
        for sid in ["s1"] + ["x%d" % i for i in range(daemon.ENDED - 1)]:
            self.say(d, "UserPromptSubmit", prompt="fix it", turn_id="1", session_id=sid)
            self.say(d, "SessionEnd", session_id=sid)
        self.assertEqual((len(d.sessions), len(d.ended)), (0, daemon.ENDED))
        with um.patch.object(daemon, "_tail", side_effect=AssertionError("read back")):
            self.say(d, "SessionStart", source="resume")
            self.assertIn(daemon.RULES_NOTE, self.say(d, "UserPromptSubmit", prompt="more", turn_id="2"))
        self.assertEqual((list(d.sessions), len(d.ended)), ([("codex", "s1")], daemon.ENDED - 1))

    def test_the_second_prompt_brings_it_and_a_small_model_never_gets_it(self):
        for model, want in (("gpt-6.2-sol", True), ("gpt-6-luna", False)):
            d = daemon.Daemon(daemon.no_decision)
            self.say(d, "UserPromptSubmit", prompt="fix it", turn_id="1", model=model, session_id="m%d" % want)
            got = self.say(d, "UserPromptSubmit", prompt="and this", turn_id="2", model=model, session_id="m%d" % want)
            self.assertEqual(daemon.RULES_NOTE in got, want, model)

    def test_only_a_slow_command_brings_the_waiting_note(self):
        d = daemon.Daemon(daemon.no_decision)
        self.assertEqual(self.command(d, "a", 9), "")
        self.assertIn(daemon.WAIT_NOTE, self.command(d, "b", 11))
        self.assertEqual(self.command(d, "c", 60), "")

    def test_a_refused_command_leaves_the_note_for_the_next(self):
        d = daemon.Daemon(daemon.no_decision)
        self.say(d, "UserPromptSubmit", prompt="fix it", turn_id="1")
        got = d.hook("codex", {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(self.home), "tool_name": "Bash", "tool_use_id": "a",
                               "tool_input": {"command": "until make test; do sleep 30; done"}, "turn_id": "1"})
        self.assertEqual(got["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(daemon.WAIT_NOTE, self.say(d, "PreToolUse", tool_name="Bash", tool_use_id="b", tool_input={"command": "ls"}, turn_id="1"))

    def test_status_names_the_missing_hook(self):
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "hooks.json").write_text("{}")
        self.assertEqual(reaper._codex_silent(), "all")
        d = daemon.Daemon(daemon.no_decision)
        self.say(d, "UserPromptSubmit", prompt="fix it")
        self.assertEqual(reaper._codex_silent(), "start")
        d.hook("codex", {"hook_event_name": "SessionStart", "session_id": "s2", "cwd": str(self.home), "source": "startup"})
        os.utime(daemon.sessions_dir() / "codex" / "s1" / "events.jsonl", (time.time() - 1, time.time() - 1))
        self.assertFalse(reaper._codex_silent())


class Hung(Home):
    """A daemon that takes connections and never answers, or another program on its port."""

    SLOW = 4 if os.environ.get("REAPER_SLOW_MACHINE") == "1" else 1  # still far from the 125 s this is about

    def setUp(self):
        super().setUp()
        daemon.ensure_token()
        self.tok = daemon.ensure_hook_token()
        self.srv = socket.create_server(("127.0.0.1", 0), backlog=64)  # never accepts
        self.addCleanup(self.srv.close)
        self.port = self.srv.getsockname()[1]
        (self.hh / "tetherd.port").write_text("%d\n" % self.port)
        (self.hh / "tetherd.pid").write_text("%d\n" % os.getpid())

    def hook(self, wait, port=None, said=b""):
        cmd = install.light_hook(port or self.port, self.tok, "false", wait, how="bash")
        t = time.monotonic()
        r = subprocess.run(["/bin/sh", "-c", cmd], input=b'{"hook_event_name": "x"}', capture_output=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout), (0, said))
        return time.monotonic() - t

    def test_a_session_pays_about_two_seconds_not_minutes(self):
        took = [self.hook(2) for _ in range(5)] + [self.hook(115)]
        self.assertLess(sum(took), 3.5 * self.SLOW, took)

    def test_a_stop_probes_before_the_long_wait(self):
        self.assertLess(self.hook(115), 3.5 * self.SLOW)
        self.assertTrue((self.hh / "tetherd.stalled").exists())
        self.assertLess(self.hook(2), 0.5 * self.SLOW)

    def test_a_foreign_program_that_answers(self):
        def answer():
            while True:
                try:
                    c = self.srv.accept()[0]
                except OSError:
                    return
                with c:
                    c.recv(65536)
                    c.sendall(b"HTTP/1.0 200 OK\r\n\r\n{}")
        threading.Thread(target=answer, daemon=True).start()
        self.assertLess(self.hook(115), 2.0)
        self.assertTrue((self.hh / "tetherd.stalled").exists())

    def test_a_daemon_that_hangs_up_while_we_write(self):
        def hang_up():
            while True:
                try:
                    c = self.srv.accept()[0]
                except OSError:
                    return
                c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # a reset, not a polite end
                c.close()
        threading.Thread(target=hang_up, daemon=True).start()
        for wait in (2, 2, 2, 115):  # 115: the probe before a Stop writes too
            cmd = install.light_hook(self.port, self.tok, "false", wait, how="bash")
            for kept in (True, False):  # a parent may have the signal ignored, and bash cannot undo that
                r = subprocess.run(["/bin/sh", "-c", cmd], input=b"x" * 900000, capture_output=True, timeout=30, restore_signals=kept)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, b"", b""))
                (self.hh / "tetherd.stalled").unlink(missing_ok=True)

    def test_hooks_come_back_after_the_pause(self):
        (self.hh / "tetherd.stalled").write_text("1\n")  # long over
        with um.patch.object(daemon, "home", return_value=self.hh):
            srv = daemon.make_server(0, root=self.tmp.name, runs=Path(self.tmp.name) / "runs", decide=daemon.no_decision)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.hook(2, srv.server_address[1], b"{}")
        self.assertFalse((self.hh / "tetherd.stalled").exists())

    def test_the_python_forwarder_at_session_start_and_status(self):
        t = time.monotonic()
        hookfwd.main(["codex", "--start"], stdin=io.StringIO('{"hook_event_name": "SessionStart", "session_id": "s"}'),
                     stdout=io.StringIO())
        hookfwd.main(["codex"], stdin=io.StringIO('{"hook_event_name": "Stop", "session_id": "s"}'), stdout=io.StringIO())
        self.assertLess(time.monotonic() - t, 3.0)
        with um.patch.object(daemon, "status", return_value={"running": True, "pid": 1, "port": self.port}):
            _, out = self.run_cli()
        self.assertIn("not answering", out)

    def test_nothing_is_sent_to_a_port_whose_daemon_is_gone(self):
        got = []

        def take():
            while True:
                try:
                    c = self.srv.accept()[0]
                except OSError:
                    return
                with c:
                    said = b""
                    while b"}" not in said and (more := c.recv(65536)):  # bash sends the request line by line
                        said += more
                    got.append(said)
                    c.sendall(b"HTTP/1.0 200 OK\r\n\r\n{}")
        threading.Thread(target=take, daemon=True).start()
        gone = subprocess.Popen(["/usr/bin/true"])
        gone.wait()
        for pid in ("%d\n" % gone.pid, "", "x\n"):
            (self.hh / "tetherd.pid").write_text(pid)
            self.hook(2)
            hookfwd.main(["codex"], stdin=io.StringIO('{"hook_event_name": "UserPromptSubmit"}'), stdout=io.StringIO())
        self.assertEqual(got, [])
        (self.hh / "tetherd.pid").write_text("%d\n" % os.getpid())  # its number belongs to another program now: one event, then none
        for _ in range(3):
            self.hook(2)
        self.assertEqual(len(got), 1)
        (self.hh / "tetherd.stalled").write_text("%d\n" % (time.time() + 90000))  # the clock was set back since
        self.hook(2)
        self.assertEqual(len(got), 2)


class Service(Home):
    def start(self, busy=None):
        with um.patch.object(daemon._Server, "BUSY", busy or daemon._Server.BUSY):
            srv = daemon.make_server(0, root=self.tmp.name, runs=Path(self.tmp.name) / "runs", decide=daemon.no_decision)
        self.addCleanup(srv.server_close)
        return srv

    def test_idle_connections_are_bounded_and_it_answers_after(self):
        srv = self.start(5)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(srv.shutdown)
        idle = [socket.create_connection(srv.server_address) for _ in range(20)]
        time.sleep(0.5)
        self.assertLess(sum("process_request_thread" in t.name for t in threading.enumerate()), 6)
        for c in idle:
            c.close()
        time.sleep(0.5)
        self.assertEqual(hookfwd.probe(srv.server_address[1], srv.hook_token, 2), "ok")

    def test_it_ends_when_its_folder_was_deleted(self):
        srv = self.start()
        daemon.pid_path().write_text("1")
        with open(daemon.pid_path()) as f:
            srv.pidfile = f.fileno()
            srv.service_actions()
            daemon.pid_path().unlink()
            self.assertRaises(SystemExit, srv.service_actions)
            daemon.pid_path().write_text("2")  # the next daemon's
            self.assertRaises(SystemExit, srv.service_actions)
            srv.pidfile = None

    def test_a_linked_folder_is_not_pruned(self):
        old = self.home / "mine" / "old"
        old.mkdir(parents=True)
        (old / "f").write_text("x")
        os.utime(old / "f", (1, 1))
        daemon.sessions_dir().mkdir(parents=True)
        (daemon.sessions_dir() / "codex").symlink_to(self.home / "mine")
        daemon.prune_sessions()
        self.assertTrue((old / "f").exists())

    def test_a_folder_name_with_a_zero_byte_is_not_logged(self):
        d = daemon.Daemon(daemon.no_decision)
        self.assertEqual(d.hook("codex", {"session_id": "z", "hook_event_name": "SessionStart", "cwd": "/a\0b"}), {})
        self.assertFalse((daemon.sessions_dir() / "codex" / "z").exists())


SECRETS = ["hunter2-the-pass", "s3cr3tPg", "eyJhbGciOiJIUzI1NiJ9.payload.sig", "plainTypedPw9", "tok_abcdef123456", "envpw-77aa"]
PROMPT = "the login password is plainTypedPw9, fix `pytest -q`"
CODE = "password = input('Password: ')\ntoken = os.environ['TOKEN']\nmax_tokens: 4096\nif secret == expected:\n    pass"


@unittest.skipUnless(shutil.which("node"), "needs node")
class HungOpencode(unittest.TestCase):
    def test_one_unanswered_request_then_nothing_waits(self):
        src = (REPO / "hosts" / "opencode" / "tokenreaper.ts").read_text()
        with socket.create_server(("127.0.0.1", 0)) as srv, tempfile.TemporaryDirectory() as t:
            p = Path(t) / "p.mjs"
            url = "http://127.0.0.1:%d/api/hook/opencode" % srv.getsockname()[1]
            body = src.replace("{{URL}}", url).replace("export default {", "const plugin = {") + """
const hooks = {}
revived = Date.now()  // no daemon is started by this test
await plugin.setup({ tool: { hook: async (n, f) => { hooks[n] = f } }, location: { directory: "/" } })
const t = Date.now()
for (let i = 0; i < 4; i++) await hooks["execute.before"]({ sessionID: "s", tool: "bash", id: "c" + i, input: {} })
console.log(Date.now() - t)
process.exit(0)
"""
            p.write_text(body)
            r = subprocess.run([shutil.which("node"), str(p)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(int(r.stdout), 3000)


class Stored(Home):

    def test_records_hold_no_secret_and_code_stays(self):
        d = daemon.Daemon(daemon.no_decision)
        base = {"session_id": "s", "cwd": str(self.home)}
        d.hook("claude-code", {**base, "hook_event_name": "SessionStart"})
        d.hook("claude-code", {**base, "hook_event_name": "UserPromptSubmit", "prompt": PROMPT})
        cmd = "curl -H 'Authorization: Bearer %s' https://x.test; export API_TOKEN=%s" % (SECRETS[2], SECRETS[4])
        c = {"tool_name": "Bash", "tool_use_id": "u", "tool_input": {"command": cmd}}
        d.hook("claude-code", {**base, **c, "hook_event_name": "PreToolUse"})
        out = 'DB_PASSWORD="%s"\nurl=postgres://me:%s@db/x\n{"client_secret": "%s"}' % (SECRETS[0], SECRETS[1], SECRETS[5])
        d.hook("claude-code", {**base, **c, "hook_event_name": "PostToolUse", "tool_response": {"stdout": out, "stderr": ""}})
        d.hook("claude-code", {**base, "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_use_id": "e",
                               "tool_input": {"file_path": str(self.home / "a.py"), "old_string": "a", "new_string": CODE}})
        d.hook("claude-code", {**base, "hook_event_name": "PostToolUse", "tool_name": "Edit", "tool_use_id": "e",
                               "tool_input": {"file_path": str(self.home / "a.py")}, "tool_response": "ok"})
        d.hook("claude-code", {**base, "hook_event_name": "SessionEnd"})
        stored = "".join(p.read_text(errors="replace") for p in self.hh.rglob("*") if p.suffix in (".jsonl", ".json"))
        self.assertTrue(list((self.hh / "memory").rglob("*.json")))
        self.assertEqual([s for s in SECRETS if s in stored], [])
        self.assertEqual(policy.redact_stored(CODE), CODE)
        self.assertEqual(policy.redact(PROMPT), PROMPT)  # what the engine shows a model is unchanged

    def log(self, sid, days, size=10):
        p = self.hh / "sessions" / "codex" / sid / "events.jsonl"
        p.parent.mkdir(parents=True)
        p.write_bytes(b"x" * size)
        os.utime(p, (time.time() - days * 86400,) * 2)
        return p.parent

    def test_pruned_by_age_and_size_never_a_live_one(self):
        old, live_old, new = self.log("old", 15), self.log("live-old", 20), self.log("new", 0)
        daemon.prune_sessions({("codex", "live-old")})
        self.assertEqual([old.exists(), live_old.exists(), new.exists()], [False, True, True])
        big = [self.log("b%d" % i, i + 1, 100) for i in range(3)]
        with um.patch.object(daemon, "KEEP_BYTES", 250):
            daemon.prune_sessions()
        self.assertEqual([p.exists() for p in [new, *big]], [True, True, True, False])
        fresh = self.log("fresh", 0, 1000)  # written within the hour: a live one, however large
        with um.patch.object(daemon, "KEEP_BYTES", 250):
            daemon.prune_sessions()
        self.assertTrue(fresh.exists())

    def test_off_deletes_the_session_logs_and_says_so(self):
        self.log("s", 0)
        a, b = fakes()
        with a, b:
            _, out = self.run_cli("off")
        self.assertFalse((self.hh / "sessions").exists())
        self.assertIn("session logs deleted", out)


    def test_env_pass_names_and_curl_user_go_and_counts_stay(self):
        said = "DB_PASS=dbpw-123456\nSMTP_PASS='smtp-pw-77'\ncurl -sS -u admin:curlpw-31337 http://x\ncurl --user=bob:bobpw99 x"
        got = policy.redact_stored(said)
        for secret in ("dbpw-123456", "smtp-pw-77", "curlpw-31337", "bobpw99"):
            self.assertNotIn(secret, got)
        for kept in ("tests_pass: 1500", "n_pass=100", "docker run -u 1000:1000 img", "curl -u $USER:$PW x", "ALL_PASSED=true"):
            self.assertEqual(policy.redact_stored(kept), kept)


class FullDisk(Home):
    def test_a_failed_write_leaves_no_partial_file_and_the_file_stays(self):
        d = self.home / "d"
        d.mkdir()
        (d / "settings.json").write_text("mine")
        with um.patch("os.replace", side_effect=OSError(28, "No space left on device")):
            for write in (lambda: daemon._write_atomic(d / "settings.json", "new"), lambda: install._put(d / "settings.json", b"new")):
                self.assertRaises(OSError, write)
        self.assertEqual([(p.name, p.read_text()) for p in d.iterdir()], [("settings.json", "mine")])


class Unboxed(unittest.TestCase):
    def test_a_fact_names_a_sandbox_only_where_there_is_one(self):
        from harness import hostgate, sandbox
        for there, want in ((True, True), (False, False)):
            with um.patch.object(sandbox, "available", return_value=there):
                said = hostgate.ours("check `t` failed: 1 test")
                self.assertEqual(("sandbox" in said, "by tokenReaper" in said), (want, True))


class Update(Fake):

    def test_an_update_keeps_lite_and_off(self):
        self.make()
        a, b = fakes()
        with a, b:
            self.run_cli("lite")
            self.run_cli("off", "codex")
            self.assertEqual(self.run_cli("on", "--update")[0], 0)
            self.assertEqual((install.installed(), daemon.ModeStore().load()["mode"]), (["claude-code"], "lite"))
            self.run_cli("off")
            _, out = self.run_cli("on", "--update")
        self.assertEqual((install.installed(), daemon.ModeStore().load()["mode"]), ([], "off"))
        self.assertIn("reaper on", out)

    def test_a_first_update_is_an_install(self):
        (self.home / ".codex").mkdir()
        a, b = fakes()
        with a, b:
            self.run_cli("on", "--update")
        self.assertEqual(install.installed(), ["codex"])


class Small(Home):

    @unittest.skipIf(getattr(os, "geteuid", lambda: 1)() == 0, "root writes to a read-only folder")
    def test_a_read_only_home_is_one_line(self):
        self.hh.mkdir(mode=0o500)
        try:
            rc, out = self.run_cli("on")
        finally:
            self.hh.chmod(0o700)
        self.assertEqual((rc, out.count("\n")), (1, 1), out)
        self.assertIn(str(self.hh), out)

    def test_a_host_that_failed_is_an_exit_code(self):
        a, b = fakes()
        with a, b, um.patch.object(install, "detect", return_value=["claude-code"]):
            self.assertEqual(self.run_cli("on")[0], 1)

    def test_an_install_this_user_cannot_write_to_still_serves(self):
        ro = self.home / "opt"
        ro.mkdir(mode=0o555)
        srv = daemon.make_server(0, ro)
        srv.server_close()
        self.assertFalse((ro / "runs").exists() and os.getuid())
        self.assertEqual(srv.runs.listing(), [])

    def test_a_daemon_that_does_not_start_is_an_exit_code(self):
        a, b = fakes()
        with a, b, um.patch.object(reaper, "start_daemon", return_value={"error": "exited"}):
            self.assertEqual(self.run_cli("on")[0], 1)

    def test_a_taken_port_is_named(self):
        (self.home / ".codex").mkdir()
        a, b = fakes()
        with a, b:
            self.run_cli("on")
        with socket.create_server(("127.0.0.1", 0)) as srv, um.patch.dict(os.environ, TETHERD_PORT=str(srv.getsockname()[1])):
            _, out = self.run_cli()
        self.assertIn("another program", out)

    def test_the_guide_and_help_state_nothing_known_to_be_false(self):
        guide = (REPO / "docs" / "TOKENREAPER.md").read_text()
        for false in ("@@", "49 files", "keeps failing the same way", "a feature stays off"):
            self.assertNotIn(false, guide)
        self.assertNotIn("print the dashboard URL", reaper.HELP)


if __name__ == "__main__":
    unittest.main()
