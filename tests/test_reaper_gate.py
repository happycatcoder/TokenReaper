"""The completion gate in the daemon (harness/hostgate.py over harness/gate.py). On Stop / SubagentStop the
daemon runs the session's check itself (in the session's cwd, with a timeout, through sandbox.run)
and blocks with facts, never commands; at most 3 blocks per session; `stop_hook_active` honoured; any error is no
decision. Modes: off = no gate, lite = gate + defect notes, on = everything. Fakes only: no model, no network; the check
is a real pytest run over a tiny project."""
import contextlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import time
import tempfile
import threading
import unittest
import unittest.mock as um
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from harness import adapters, daemon, hookfwd, hostgate, install, sandbox  # noqa: E402
sys.path.insert(0, str(REPO / "tests"))
from test_reaper_budget import SLOW  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "reaper_gate"
CHECK = "python3 -m pytest -q"
# different sizes: a .pyc is checked by source mtime and size, and a same-size rewrite in the same second would reuse it
BROKEN = "def add(a, b):\n    return a - b  # wrong\n"
FIXED = "def add(a, b):\n    return a + b\n"
TESTS = "from calc import add\n\n\ndef test_a():\n    assert add(1, 2) == 3\n\n\ndef test_b():\n    assert add(2, 2) == 4\n\n\n" \
        "def test_c():\n    assert add(0, 0) == 0\n"
REASON = "[tokenReaper] check `%s` failed: 2 tests (test_a, test_b); the same on a second run (checked by tokenReaper%s)" % (
    CHECK, " in a sandbox" if sandbox.available() else "")


def verdict(host):
    """What a Stop with the failing check answers. Without a sandbox of ours nothing Codex ran is repeated."""
    return {} if host == "codex" and not sandbox.available() else {"decision": "block", "reason": REASON + adapters.WHOLE}


def recorded(host, cwd):
    """The host's recorded session (start, prompt, an edit, its result, Stop), with `cwd` filled in."""
    return json.loads((FIX / (host + ".json")).read_text().replace("{{CWD}}", str(cwd)))["events"]


def session(host, cwd):
    """The recorded session with the model's own run of the check after the prompt: the daemon runs nothing else."""
    evs = recorded(host, cwd)
    pre = {**evs[-1], "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": CHECK},
           "tool_use_id": "t0", "call_id": "t0"}
    post = {**pre, "hook_event_name": "PostToolUse", "tool_response": "3 passed in 0.01s" if host == "codex" else
            {"stdout": "3 passed in 0.01s", "stderr": "", "interrupted": False}}
    return evs[:2] + [pre, post] + evs[2:]


class Counting(hostgate.Exec):
    """The real executor (sandbox.run), counting its runs of the check (the gate's own file probes are not counted)."""

    def __init__(self):
        self.runs = []

    def run(self, cmd, cwd, timeout):
        if cmd == CHECK:
            self.runs.append((cmd, cwd, timeout))
        return super().run(cmd, cwd, timeout)


class Base(unittest.TestCase):
    # without a sandbox of ours nothing Codex ran is repeated: `verdict` and test_reaper_checks hold that
    HOSTS = ("claude-code", "codex") if sandbox.available() else ("claude-code",)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rg-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = um.patch.dict(os.environ, {"HARNESS_HOME": str(self.tmp / "hh")})
        env.start()
        self.addCleanup(env.stop)
        self.ex = Counting()
        real = hostgate.HostGate.__init__

        def init(g, cwd=None, ex=None, timeout=hostgate.CHECK_TIMEOUT):
            real(g, cwd, ex or self.ex, timeout)
        p = um.patch.object(hostgate.HostGate, "__init__", init)
        p.start()
        self.addCleanup(p.stop)

    def project(self, name, src=BROKEN):
        d = self.tmp / name
        d.mkdir()
        (d / "calc.py").write_text(src)
        (d / "test_calc.py").write_text(TESTS)
        return d

    def replay(self, d, host, cwd, upto=None):
        """Every recorded payload but the last (Stop); returns the Stop payload."""
        evs = session(host, cwd)
        for p in evs[:-1]:
            d.hook(host, p)
        return evs[-1]

    def stop(self, d, host, stop, active=False):
        return d.hook(host, {**stop, "stop_hook_active": active})


class Decisions(Base):
    def test_recorded_stop_per_host_blocks_with_the_measured_facts(self):
        for host in ("claude-code", "codex"):
            with self.subTest(host=host):
                cwd, d = self.project(host), daemon.Daemon()
                self.ex.runs.clear()
                out = self.stop(d, host, self.replay(d, host, cwd))
                self.assertEqual(out, verdict(host))
                # the check ran in the session's cwd with a timeout, twice (a failing shipped check is run again)
                self.assertEqual([(c, w) for c, w, _ in self.ex.runs], [(CHECK, str(cwd))] * (2 if out else 0))
                self.assertTrue(all(0 < t <= hostgate.CHECK_TIMEOUT for _, _, t in self.ex.runs))
                # the host's second Stop (stop_hook_active) is never blocked and runs nothing
                n = len(self.ex.runs)
                self.assertEqual(self.stop(d, host, recorded(host, cwd)[-1], active=True), {})
                self.assertEqual(len(self.ex.runs), n)

    def test_a_check_that_imports_the_project_from_its_folder(self):
        """`python3 -m unittest` puts the working folder on the path; our own run must too (in Codex a passing run
        was called failed)."""
        cwd = self.project("mod")
        (cwd / "tests").mkdir()
        (cwd / "tests/test_mod.py").write_text("import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
                                               "    def test_sum(self):\n        self.assertEqual(add(1, 2), 3)\n")
        g = hostgate.HostGate(str(cwd))
        cmd = "python3 -m unittest discover -s tests"
        self.assertIn("test_sum", str(g.crun(cmd, "declared")["out"]))
        (cwd / "calc.py").write_text(FIXED)
        self.assertEqual(g.crun(cmd, "declared")["exit"], 0)

    def test_a_check_the_session_saw_pass_is_not_run_again(self):
        """It has the user's environment, our run has not: only its own last run after the last edit counts."""
        for host in self.HOSTS:
            for said, blocked in (("3 passed in 0.01s", False), ("2 failed, 1 passed in 0.01s", True), ("Exit code 1", True)):
                name = "%s-%d" % (host, len(said))  # its own home: a session's log is read back, blocks and all
                with self.subTest(host=host, said=said), um.patch.dict(os.environ, {"HARNESS_HOME": str(self.tmp / ("h" + name))}):
                    cwd, d = self.project(name), daemon.Daemon()
                    stop, call = self.replay(d, host, cwd), {"command": CHECK}
                    pre = {**stop, "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": call,
                           "tool_use_id": "t9", "call_id": "t9"}
                    d.hook(host, pre)
                    d.hook(host, {**pre, "hook_event_name": "PostToolUse", "tool_response": said if host == "codex" else
                                  {"stdout": said, "stderr": "", "interrupted": False}})
                    self.ex.runs.clear()
                    self.assertEqual("decision" in self.stop(d, host, stop), blocked)
                    self.assertEqual(bool(self.ex.runs), blocked)
                    if not blocked:  # an edit after it: the check counts as not run
                        self.edit(d, host, cwd, BROKEN + "\n", 9)
                        self.assertIn("decision", self.stop(d, host, stop))

    def test_a_tool_our_run_cannot_find_is_no_failure(self):
        g = hostgate.HostGate(str(self.project("venv")))
        self.assertIsNone(g.crun("only-in-the-users-venv test", "declared")["v"])

    def test_a_check_only_the_prompt_names_is_not_run(self):
        for host in self.HOSTS:
            with self.subTest(host=host):
                cwd, d = self.project("named-" + host), daemon.Daemon()
                evs = recorded(host, cwd)
                for p in evs[:-1]:
                    d.hook(host, p)
                self.assertEqual(self.stop(d, host, evs[-1]), {})
                self.assertEqual(self.ex.runs, [])

    def test_subagent_stop_is_gated_too(self):
        cwd, d = self.project("sub"), daemon.Daemon()
        stop = self.replay(d, "claude-code", cwd)
        out = d.hook("claude-code", {**stop, "hook_event_name": "SubagentStop"})
        self.assertEqual(out, {"decision": "block", "reason": REASON + adapters.WHOLE})

    def test_a_passing_check_does_not_block(self):
        for host in self.HOSTS:
            with self.subTest(host=host):
                cwd, d = self.project(host + "-ok", FIXED), daemon.Daemon()
                self.assertEqual(self.stop(d, host, self.replay(d, host, cwd)), {})
                self.assertEqual(len(self.ex.runs), 1)  # an exit-0 run is not run again
                self.ex.runs.clear()

    def test_no_edit_or_no_check_runs_nothing(self):
        cwd, d = self.project("idle"), daemon.Daemon()
        evs = recorded("claude-code", cwd)
        d.hook("claude-code", evs[0])
        d.hook("claude-code", evs[1])  # a prompt, no edit
        self.assertEqual(d.hook("claude-code", evs[-1]), {})
        cwd2, d2 = self.project("nocheck"), daemon.Daemon()
        evs = recorded("codex", cwd2)
        d2.hook("codex", evs[0])
        d2.hook("codex", {**evs[1], "prompt": "make add correct"})  # no check named, none run
        d2.hook("codex", evs[2])
        d2.hook("codex", evs[3])
        self.assertEqual(d2.hook("codex", evs[-1]), {})
        self.assertEqual(self.ex.runs, [])

    def edit(self, d, host, cwd, src, n):
        """The model writes calc.py (`src`): the host's own edit payloads, and the file on disk."""
        (cwd / "calc.py").write_text(src)
        pre = recorded(host, cwd)[2]
        if host == "claude-code":
            pre = {**pre, "tool_use_id": "toolu_%02d" % n, "tool_input": {"file_path": str(cwd / "calc.py"), "content": src}}
            post = {**pre, "hook_event_name": "PostToolUse", "tool_response": {"type": "update", "filePath": str(cwd / "calc.py")}}
        else:
            pre = {**pre, "call_id": "call_%02d" % n}
            post = {**recorded(host, cwd)[3], "call_id": "call_%02d" % n}
        d.hook(host, pre)
        d.hook(host, post)

    def test_block_cap_is_three_per_session_and_nothing_runs_after_it(self):
        # the gate's own caps allow 3 rejections in a session (a shipped check failing: once, R-ASK; a check that passed
        # and broke again: twice): fixed and broken in turn, the session meets the adapter's cap of 3 exactly
        for host in self.HOSTS:
            with self.subTest(host=host):
                cwd, d = self.project("cap-" + host), daemon.Daemon()
                stop = self.replay(d, host, cwd)
                outs, runs = [], []
                for n, src in enumerate([None, FIXED, BROKEN, FIXED, BROKEN, FIXED, BROKEN]):
                    if src:
                        self.edit(d, host, cwd, src, n + 2)
                    k = len(self.ex.runs)
                    outs.append(self.stop(d, host, stop).get("decision"))
                    runs.append(len(self.ex.runs) - k)
                self.assertEqual(outs, ["block", None, "block", None, "block", None, None])
                self.assertEqual(runs, [2, 1, 2, 1, 2, 0, 0])  # past the cap the check is not even run
                self.assertEqual(d.sessions[(host, stop["session_id"])].stop_blocks, 3)
                self.ex.runs.clear()

    def test_the_block_clears_once_the_check_passes(self):
        cwd, d = self.project("fix"), daemon.Daemon()
        stop = self.replay(d, "claude-code", cwd)
        self.assertEqual(self.stop(d, "claude-code", stop)["decision"], "block")
        (cwd / "calc.py").write_text(FIXED)
        fix = {**recorded("claude-code", cwd)[2], "tool_use_id": "toolu_02",
               "tool_input": {"file_path": str(cwd / "calc.py"), "content": FIXED}}
        d.hook("claude-code", fix)
        d.hook("claude-code", {**fix, "hook_event_name": "PostToolUse", "tool_response": {"type": "update"}})
        self.assertEqual(self.stop(d, "claude-code", stop), {})


class Facts(Base):
    def test_the_texts_are_facts_never_commands(self):
        d, reasons = daemon.Daemon(), []
        for host in self.HOSTS:
            stop = self.replay(d, host, self.project("f-" + host))
            reasons.append(self.stop(d, host, stop)["reason"])
        for r in reasons:
            body = r[len(adapters.LABEL) + 1:]
            for fact in body.split("; "):
                self.assertIsNone(adapters.IMPERATIVE.match(fact), fact)
            self.assertNotRegex(r.lower(), r"\b(please|you (must|should|need)|run it|rerun|try again|fix (it|the))\b")
            self.assertTrue(body.startswith("check `"), r)

    def test_a_command_shaped_fact_never_reaches_the_host(self):
        with um.patch.object(hostgate.HostGate, "stop", lambda self: {"facts": ["Run `pytest -q` and fix test_a"]}):
            s = daemon.Daemon()
            cwd = self.project("cmd")
            stop = self.replay(s, "codex", cwd)
            self.assertEqual(self.stop(s, "codex", stop), {})

    def test_failing_tests_parsed(self):
        self.assertEqual(hostgate.failing_tests("FAILED t.py::test_a - x\nFAILED t.py::test_b\n2 failed, 1 passed"),
                         (2, ["test_a", "test_b"]))
        self.assertEqual(hostgate.failing_tests("FAIL: test_x (m.T)\nFAILED (failures=1)"), (1, ["test_x"]))
        self.assertEqual(hostgate.failing_tests("boom"), (None, []))


@contextlib.contextmanager
def no_module():
    """harness.hostgate cannot be imported (the daemon's gate_decision imports it lazily)."""
    import harness
    with um.patch.dict(sys.modules, {"harness.hostgate": None}):
        delattr(harness, "hostgate")
        try:
            yield
        finally:
            harness.hostgate = hostgate


class FailOpen(Base):
    def test_any_error_is_no_decision(self):
        for where in ("exec", "gate", "stop", "import"):
            with self.subTest(where=where):
                cwd, d = self.project("fo-" + where), daemon.Daemon()
                stop = self.replay(d, "claude-code", cwd)
                fault = {"exec": um.patch.object(Counting, "run", side_effect=OSError("boom")),
                         "gate": um.patch.object(hostgate.gatemod, "gate", side_effect=KeyError("boom")),
                         "stop": um.patch.object(hostgate.HostGate, "stop", side_effect=RuntimeError("boom")),
                         "import": no_module()}[where]
                err = io.StringIO()
                with fault, contextlib.redirect_stderr(err):
                    self.assertEqual(self.stop(d, "claude-code", stop), {})
                # the session goes on: the next hook is answered as usual
                self.assertEqual(d.hook("claude-code", recorded("claude-code", cwd)[1]), {})

    def test_mutant_without_the_guard_is_caught(self):
        """Fail-first: a decide() that lets an error through reaches the daemon's own guard; with that guard removed too,
        the hook raises, which this test sees."""
        cwd, d = self.project("mut"), daemon.Daemon()
        stop = self.replay(d, "claude-code", cwd)

        def bare(session, event):  # hostgate.decide without its try
            g = session.hostgate
            g.event(event)
            return g.stop() if event.get("type") == "stop" else None
        with um.patch.object(hostgate.HostGate, "stop", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stderr(io.StringIO()):
            d.decide = bare
            self.assertEqual(self.stop(d, "claude-code", stop), {})  # the daemon's guard still fails open
            src = Path(daemon.__file__).read_text()
            guarded = "            try:\n                decision = self.decide(s, ev)\n"
            self.assertIn(guarded, src)
            ns = {"__file__": daemon.__file__, "__name__": "harness._daemon_mutant", "__package__": "harness"}
            mutant = src.replace(guarded, "            if True:\n                decision = self.decide(s, ev)\n").replace(
                "            except Exception as exc:\n                _log(\"decision hook failed", "            if False:\n"
                "                _log(\"decision hook failed")
            exec(compile(mutant, daemon.__file__, "exec"), ns)
            m = ns["Daemon"](bare)
            m.sessions = d.sessions
            with self.assertRaises(RuntimeError):
                m.hook("claude-code", {**stop, "stop_hook_active": False})


class Modes(Base):
    def daemon_in(self, mode):
        d = daemon.Daemon()
        d.modes.set(mode)
        return d

    def test_off_runs_no_gate(self):
        cwd, d = self.project("off"), self.daemon_in("off")
        self.assertEqual(self.stop(d, "codex", self.replay(d, "codex", cwd)), {})
        self.assertEqual(self.ex.runs, [])

    def test_lite_gates_and_keeps_only_gate_and_defect_notes(self):
        cwd, d = self.project("lite"), self.daemon_in("lite")
        stop = self.replay(d, "claude-code", cwd)
        self.assertEqual(self.stop(d, "claude-code", stop), {"decision": "block", "reason": REASON + adapters.WHOLE})
        s = d.sessions[("claude-code", "cc-0001")]
        s.note("think", "underthinking")
        s.note("defect", "a defect")
        out = d.ingest("claude-code", "cc-0001", {"type": "prompt", "text": "x"})
        self.assertEqual([n["kind"] for n in out.get("notes", [])], ["defect"])

    def test_on_gates(self):
        cwd, d = self.project("on"), self.daemon_in("on")
        self.assertEqual(self.stop(d, "codex", self.replay(d, "codex", cwd)), verdict("codex"))


class EndToEnd(Base):
    """One fake session per host through the real served daemon: Claude Code's http hooks, Codex's command hooks
    (harness.hookfwd reading the payload on stdin and printing the answer)."""

    def setUp(self):
        super().setUp()
        self.srv = daemon.make_server(0, root=str(self.tmp), runs=self.tmp / "runs")
        self.port = self.srv.server_address[1]
        (self.tmp / "hh" / "tetherd.port").write_text("%d\n" % self.port)
        (self.tmp / "hh" / "tetherd.pid").write_text("%d\n" % os.getpid())  # the hooks send nothing without a live daemon
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def http(self, payload):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=hostgate.STOP_BUDGET + 10)
        c.request("POST", "/api/hook/claude-code", json.dumps(payload),
                  {daemon.TOKEN_HEADER: self.srv.token, "Content-Type": "application/json"})
        r = c.getresponse()
        d = r.read()
        c.close()
        self.assertEqual(r.status, 200)
        return json.loads(d) if d else {}

    def command(self, payload):
        out = io.StringIO()
        self.assertEqual(hookfwd.run("codex", False, io.StringIO(json.dumps(payload)), out), 0)
        return json.loads(out.getvalue()) if out.getvalue() else {}

    def test_claude_code_session(self):
        cwd = self.project("e2e-cc")
        evs = session("claude-code", cwd)
        for p in evs[:-1]:
            self.http(p)
        self.assertEqual(self.http(evs[-1]), {"decision": "block", "reason": REASON + adapters.WHOLE})
        self.assertEqual(self.http({**evs[-1], "stop_hook_active": True}), {})
        (cwd / "calc.py").write_text(FIXED)
        self.http(evs[4])
        self.http(evs[5])
        self.assertEqual(self.http(evs[-1]), {})
        self.http({**evs[0], "hook_event_name": "SessionEnd", "reason": "exit"})

    def test_codex_session(self):
        cwd = self.project("e2e-cx")
        evs = session("codex", cwd)
        with um.patch.object(hookfwd, "STOP_TIMEOUT", hostgate.STOP_BUDGET + 10):
            for p in evs[:-1]:
                self.command(p)
            self.assertEqual(self.command(evs[-1]), verdict("codex"))
            self.assertEqual(self.command({**evs[-1], "stop_hook_active": True}), {})
        log = (self.tmp / "hh").rglob("events.jsonl")
        self.assertTrue(any('"type": "stop"' in p.read_text() for p in log))

    def light(self, how, wait=2, port=None):
        return install.light_hook(port or self.port, self.srv.token, "false", wait, how=how)

    def shell(self, cmd, payload, timeout=None):
        """The hook command as Codex runs it: `sh -c`, the payload on stdin."""
        r = subprocess.run(["sh", "-c", cmd], input=json.dumps(payload).encode(), capture_output=True,
                           timeout=timeout or hostgate.STOP_BUDGET + 10)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def test_codex_session_through_each_light_forwarder(self):
        """The rendered command hooks (no Python per hook): bash /dev/tcp and curl, each a whole session to a block."""
        self.assertTrue(install._bash_tcp(), "bash with /dev/tcp expected here")
        for how in ("bash", "curl") if shutil.which("curl") else ("bash",):  # curl is not on every Linux
            with self.subTest(how=how):
                cwd = self.project("light-" + how)
                evs = [{**p, "session_id": p["session_id"] + "-" + how} for p in session("codex", cwd)]
                for p in evs[:-1]:
                    self.shell(self.light(how), p)
                self.assertEqual(self.shell(self.light(how, 115), evs[-1]), verdict("codex"))
                self.assertEqual(self.shell(self.light(how, 115), {**evs[-1], "stop_hook_active": True}), {})
                hdr = self.tmp / "hh" / "hook.headers"
                self.assertEqual(hdr.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(self.srv.token, self.light(how))  # the token is never on a command line

    def test_light_forwarders_fail_open(self):
        """No daemon on the port, a wrong token, a non-JSON stdin: exit 0, nothing printed, well inside the hook's
        own 2 s timeout."""
        free = daemon.make_server(0)
        dead = free.server_address[1]
        free.server_close()
        ev = recorded("codex", self.project("fo"))[0]
        for how in ("bash", "curl"):
            for name, cmd, payload in (("no daemon", self.light(how, port=dead), ev),
                                       ("not json", self.light(how), "{nope"),
                                       ("wrong token", None, ev)):
                with self.subTest(how=how, case=name):
                    if cmd is None:
                        cmd = self.light(how).replace(str(self.tmp / "hh" / "hook.headers"), str(self.tmp / "bad.h"))
                        (self.tmp / "bad.h").write_text("%s: wrong\n" % daemon.TOKEN_HEADER)
                    t0 = time.monotonic()
                    r = subprocess.run(["sh", "-c", cmd], input=payload if isinstance(payload, bytes) else
                                       (payload if isinstance(payload, str) else json.dumps(payload)).encode(),
                                       capture_output=True, timeout=10)
                    self.assertEqual((r.returncode, r.stdout, r.stderr), (0, b"", b""))
                    self.assertLess(time.monotonic() - t0, 1.5)

    def forward(self, answer, before_close=None):
        """What hookfwd.sh prints for the raw `answer` of a stand-in daemon; before_close(pid) runs with the answer sent."""
        hdr = self.tmp / "stand-in.headers"
        hdr.write_text("X-T: x\nX-Proof: p\n")
        (self.tmp / "tetherd.pid").write_text("%d\n" % os.getpid())  # the forwarder sends nothing without a live daemon
        (self.tmp / "tetherd.stalled").unlink(missing_ok=True)  # of the case before
        with socket.create_server(("127.0.0.1", 0)) as srv:
            srv.settimeout(10)
            p = subprocess.Popen(["/bin/bash", str(install.REPO / "harness" / "hookfwd.sh"), str(srv.getsockname()[1]), "5", str(hdr)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            p.stdin.write(b"{}")
            p.stdin.close()
            p.stdin = None
            conn = srv.accept()[0]
            with conn:
                got = b""
                while not got.endswith(b"\r\n\r\n{}"):  # the whole request: closing on unread bytes would reset the connection
                    got += conn.recv(65536)
                conn.sendall(answer)
                if before_close:
                    before_close(p.pid)
            out, _ = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 0)
        return out

    def test_bash_forwarder_prints_the_proven_answer_whole_and_no_other(self):
        body = json.dumps({"a": "x\\y\r\n\r\nz \u00e9 ", "b": "\t"}, ensure_ascii=False).encode() + b"\r\n\r\n tail \\n \n\n"
        ok, proof = b"HTTP/1.0 200 OK\r\n", b"X-Proof: p\r\n"
        for name, answer, want in (
                ("proven", ok + b"A: b\r\n" + proof + b"C: d\r\n\r\n" + body, body),
                ("proof last", ok + proof + b"\r\n{}", b"{}"),
                ("empty body", ok + proof + b"\r\n", b""),
                ("no proof", ok + b"A: b\r\n\r\n" + body, b""),
                ("proof only in the body", ok + b"A: b\r\n\r\n" + proof + b"\r\n{}", b""),
                ("a longer proof", ok + b"X-Proof: pp\r\n\r\n{}", b""),
                ("not 200", b"HTTP/1.0 403 no\r\n" + proof + b"\r\n{}", b""),
                ("200 only later", b"HTTP/1.0 500 x\r\nA: 200 \r\n" + proof + b"\r\n{}", b""),
                ("cut in the headers", ok + proof, b""),
                ("nothing", b"", b"")):
            with self.subTest(case=name):
                self.assertEqual(self.forward(answer), want)

    @unittest.skipUnless(os.path.exists("/proc/self/io") and subprocess.run(
        ["/bin/bash", "-c", "[ ${BASH_VERSINFO[0]} -ge 5 ]"]).returncode == 0, "needs Linux's read counter and bash 5 (3.2 has no read -N)")
    def test_bash_forwarder_reads_the_answer_in_blocks(self):  # work counted, never timed: one read per byte cost ~1 ms a hook
        body, reads = b"{" + b"x" * 20000 + b"}", []

        def count(pid):
            last = -1
            while not reads or reads[-1] != last:  # until it has read all there is and waits for the end
                last = reads[-1] if reads else -1
                time.sleep(0.3)
                reads.append(int(re.search(r"syscr: (\d+)", Path("/proc/%d/io" % pid).read_text())[1]))
        self.assertEqual(self.forward(b"HTTP/1.0 200 OK\r\nX-Proof: p\r\n\r\n" + body, count), body)
        self.assertLess(reads[-1], 1000)

    def test_light_forwarder_costs_under_5ms_over_the_spawn_floor(self):
        """The Codex hook budget is 5 ms p50. Measured interleaved against `sh -c :` (the shell Codex starts for any
        command hook, so the part the forwarder adds): the bash forwarder must add at most 5 ms at p50, and be cheaper
        than the Python forwarder it replaces."""
        cmd = self.light("bash")
        py = "PYTHONPATH=%s %s -m harness.hookfwd codex" % (install.REPO, sys.executable)
        ev = json.dumps({**recorded("codex", self.project("t"))[2], "session_id": "timing"}).encode()

        def once(c):
            t0 = time.perf_counter()
            subprocess.run(["sh", "-c", c], input=ev, capture_output=True, timeout=10)
            return time.perf_counter() - t0

        hook, floor, pyf = [], [], []
        for i in range(41):
            hook.append(once(cmd))
            floor.append(once(":"))
            if i % 4 == 0:
                pyf.append(once(py))
        added = (statistics.median(hook) - statistics.median(floor)) * 1000
        self.assertLessEqual(added, 5.0 * SLOW, "bash forwarder adds %.1f ms at p50" % added)
        self.assertLess(statistics.median(hook), statistics.median(pyf))


if __name__ == "__main__":
    unittest.main()
