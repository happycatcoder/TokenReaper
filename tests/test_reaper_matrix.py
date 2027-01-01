"""The integration rows every host shares, on fakes: daemon restart, no double-apply after a
reconnect, ordering of concurrent events, version drift, and the first-party no-tether guarantee. Each host's own dialect
(condense, gate, notes, install) is in its own test module."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock as um
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from harness import daemon, hookfwd, hostgate, install, netguard, reaper  # noqa: E402
from harness.adapters import FEATURES, claude_code, codex, gemini, opencode, registry  # noqa: E402

HOSTS = ("claude-code", "codex", "gemini", "opencode")
FIRST_PARTY = ("claude-code", "codex", "gemini")
VERSION = {"claude-code": claude_code.FLOOR, "codex": codex.FLOOR, "gemini": gemini.VERIFIED[0], "opencode": opencode.VERIFIED[0]}
NOISY = "\n".join("tests/test_a.py::test_%d PASSED" % i for i in range(400)) + "\n400 passed in 1.00s"
FACTS = {"facts": ["check `pytest -q` exited 1"]}


class Talk:
    """One host's raw payloads for a session, as that host sends them (each call is a new event unless `again`)."""

    def __init__(self, host, sid, cwd, version=None):
        self.host, self.sid, self.cwd, self.version, self.n = host, sid, str(cwd), version or VERSION[host], 0

    def _base(self, name, **kw):
        self.n += 1
        if self.host == "opencode":
            return {"event": name, "sessionID": self.sid, "version": self.version, "features": ["tool", "context", "gate"],
                    "cwd": self.cwd, **kw}
        extra = {"timestamp": "2026-12-24T00:00:00.%06dZ" % self.n} if self.host == "gemini" else {}
        return {"hook_event_name": name, "session_id": self.sid, "cwd": self.cwd, **extra, **kw}

    def start(self):
        if self.host == "opencode":
            return self._base("start")
        return self._base("SessionStart", source="startup", host_version=self.version)

    def _tool(self, after, command, cid, out=None):
        if self.host == "opencode":
            kw = dict(tool="shell", id=cid, input={"command": command})
            return self._base("tool_after", status="completed", text=out, **kw) if after else self._base("tool_before", **kw)
        if self.host == "gemini":
            kw = dict(tool_name="run_shell_command", tool_input={"command": command})
            wrapped = "<untrusted_context>\nOutput: %s\nProcess Group PGID: 1\n</untrusted_context>" % out
            return self._base("AfterTool", tool_response={"llmContent": wrapped, "returnDisplay": out}, **kw) if after \
                else self._base("BeforeTool", **kw)
        kw = dict(tool_name="Bash", tool_use_id=cid, tool_input={"command": command})
        resp = {"stdout": out, "stderr": "", "interrupted": False} if self.host == "claude-code" else out
        return self._base("PostToolUse", tool_response=resp, **kw) if after else self._base("PreToolUse", **kw)

    def before(self, command, cid="c1"):
        return self._tool(False, command, cid)

    def after(self, command, out, cid="c1"):
        return self._tool(True, command, cid, out)

    def stop(self, eid="e1"):
        if self.host == "opencode":
            return self._base("stop", id=eid)
        return self._base("AfterAgent" if self.host == "gemini" else "Stop", stop_hook_active=False)

    def end(self):
        return self._base("end" if self.host == "opencode" else "SessionEnd", reason="exit")


def rewritten(host, ans):
    """The text a host's answer puts in place of the output, or None."""
    if host == "opencode":
        return ans.get("result")
    if host == "claude-code":
        return ans.get("hookSpecificOutput", {}).get("updatedToolOutput", {}).get("stdout")
    return ans.get("reason")


def blocked(host, ans):
    return bool(ans.get("synthetic") if host == "opencode" else ans.get("decision") in ("block", "deny"))


class Served(unittest.TestCase):
    decide = staticmethod(daemon.no_decision)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name).resolve()
        self.home, self.work = self.t / "hh", self.t / "work"
        self.work.mkdir()
        self.env = um.patch.dict(os.environ, {"HARNESS_HOME": str(self.home)})
        self.env.start()
        self.srv = None
        self.up()

    def up(self, port=0):
        self.srv = daemon.make_server(port, root=self.tmp.name, runs=self.t / "runs", decide=self.decide)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def down(self):
        self.srv.shutdown()
        self.srv.server_close()

    def restart(self):
        self.down()
        self.up(self.port)

    def tearDown(self):
        self.down()
        self.env.stop()
        self.tmp.cleanup()

    def hook(self, host, payload, timeout=20):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        c.request("POST", "/api/hook/" + host, json.dumps(payload),
                  {"Content-Type": "application/json", daemon.TOKEN_HEADER: daemon.ensure_hook_token()})
        r = c.getresponse()
        body = r.read()
        c.close()
        self.assertEqual(r.status, 200, body)
        return json.loads(body)

    def log(self, host, sid):
        return [json.loads(x) for x in (self.home / "sessions" / host / sid / "events.jsonl").read_text().splitlines()]

    def each(self):
        for h in HOSTS:
            with self.subTest(host=h):
                t = Talk(h, "s-" + h, self.work)
                self.hook(h, t.start())
                yield h, t


class DaemonRestart(Served):
    decide = staticmethod(lambda s, ev: FACTS if ev["type"] == "stop" else None)

    def test_a_session_goes_on_condensing_and_the_stop_cap_is_not_reset(self):
        for h, t in self.each():
            self.assertTrue(rewritten(h, self.hook(h, t.after("pytest -v", NOISY, "a"))).startswith("[tokenReaper]"))
            got = [blocked(h, self.hook(h, t.stop("e%d" % i))) for i in range(2)]
            self.restart()
            self.assertTrue(rewritten(h, self.hook(h, t.after("pytest -v", NOISY, "b"))).startswith("[tokenReaper]"))
            got += [blocked(h, self.hook(h, t.stop("f%d" % i))) for i in range(3)]
            self.assertEqual(got, [True, True, True, False, False])  # 3 per session, a restart included

    def test_what_the_advisors_knew_comes_back(self):
        fail = "Traceback (most recent call last):\n  File \"x.py\", line 3\nNameError: name foo is not defined"
        for h, t in self.each():
            self.hook(h, t.before("python3 x.py", "a"))
            self.hook(h, t.after("python3 x.py", fail, "a"))
            self.restart()
            self.hook(h, t.before("python3 x.py", "b"))
            self.assertIn("same error", json.dumps(self.hook(h, t.after("python3 x.py", fail, "b"))))

    def test_a_prompt_the_host_resends_on_every_request_is_fed_once(self):  # opencode's context hook
        t = Talk("opencode", "pr", self.work)
        self.hook("opencode", t.start())
        p = t._base("context", prompt="fix it", results=[])
        self.hook("opencode", p)
        self.restart()
        self.hook("opencode", p)
        self.assertEqual([e["type"] for e in self.log("opencode", "pr")], ["start", "prompt"])

    def test_a_long_log_is_read_back_within_the_hook_budget(self):
        t = Talk("codex", "long", self.work)
        self.hook("codex", t.start())
        line = json.dumps({"type": "tool_result", "id": "x", "content": NOISY, "ts": 1, "host": "codex", "session": "long"}) + "\n"
        with (self.home / "sessions" / "codex" / "long" / "events.jsonl").open("a") as f:
            f.write(line * (40_000_000 // len(line)))
        self.restart()
        t0 = time.perf_counter()
        self.assertTrue(rewritten("codex", self.hook("codex", t.after("pytest -v", NOISY, "z"))))
        self.assertLess(time.perf_counter() - t0, 1.0)


class NoDoubleApply(Served):
    decide = staticmethod(lambda s, ev: FACTS if ev["type"] == "stop" else None)

    def test_an_event_sent_twice_counts_once_also_across_a_restart(self):
        for h, t in self.each():
            start = daemon.Stats().today()["rewrites"]
            b, a = t.before("pytest -v", "a"), t.after("pytest -v", NOISY, "a")
            self.hook(h, b)
            first = self.hook(h, a)
            again = self.hook(h, a)  # the host never got the answer: it gets the same rewrite, counted once
            self.restart()
            self.hook(h, b)
            third = self.hook(h, a)
            self.assertEqual(rewritten(h, first), rewritten(h, again))
            self.assertEqual(rewritten(h, first), rewritten(h, third))
            self.assertEqual([e["type"] for e in self.log(h, t.sid)], ["start", "tool_call", "tool_result"])
            self.assertEqual(daemon.Stats().today()["rewrites"] - start, 1)

    def test_a_stop_sent_twice_blocks_once_where_the_host_names_its_events(self):
        for h in ("gemini", "opencode"):
            t = Talk(h, "st-" + h, self.work)
            self.hook(h, t.start())
            stop = t.stop()
            self.assertEqual([blocked(h, self.hook(h, stop)) for _ in range(2)], [True, False], h)

    def test_the_same_command_run_twice_is_two_events(self):
        for h, t in self.each():
            for cid in ("a", "b"):
                self.hook(h, t.before("pytest -v", cid))
                self.hook(h, t.after("pytest -v", NOISY, cid))
            self.assertEqual([e["type"] for e in self.log(h, t.sid)], ["start"] + ["tool_call", "tool_result"] * 2)


class GateFactOnce(unittest.TestCase):
    """The gate asks about one fact once; a restarted daemon still knows it asked."""

    def test_asked_facts_survive_a_restart(self):
        with tempfile.TemporaryDirectory() as d, um.patch.dict(os.environ, {"HARNESS_HOME": d + "/hh"}):
            w = Path(d, "w")
            w.mkdir()
            (w / "t.py").write_text("def test_a():\n    assert 0\n")
            t, answers = Talk("claude-code", "g", w), []
            D = daemon.Daemon()
            D.hook("claude-code", t.start())
            D.hook("claude-code", t._base("UserPromptSubmit", prompt="make `python3 -m pytest -q t.py` pass"))
            D.hook("claude-code", t.before("python3 -m pytest -q t.py", "r"))  # the daemon runs only what the model ran
            D.hook("claude-code", t.after("python3 -m pytest -q t.py", "1 passed", "r"))
            D.hook("claude-code", t._base("PreToolUse", tool_name="Write", tool_use_id="w", tool_input={"file_path": str(w / "x.py")}))
            for fresh in (False, False, True):
                D = daemon.Daemon() if fresh else D
                answers.append(blocked("claude-code", D.hook("claude-code", t.stop())))
            self.assertEqual(answers, [True, False, False])


class Ordering(Served):
    def test_concurrent_sessions_each_keep_their_order(self):
        seen, real = {}, daemon.Session.event

        def record(s, e):
            seen.setdefault((s.host, s.sid), []).append(e.get("id"))
            return real(s, e)

        def run(h, k):
            t = Talk(h, "o%d-%s" % (k, h), self.work)
            self.hook(h, t.start())
            for i in range(25):
                self.hook(h, t.before("ls %d" % i, "c%d" % i))
        with um.patch.object(daemon.Session, "event", record):
            ths = [threading.Thread(target=run, args=(h, k)) for h in HOSTS for k in range(3)]
            [t.start() for t in ths]
            [t.join() for t in ths]
        self.assertEqual(len(seen), 12)
        for (h, sid), ids in seen.items():
            log = [e.get("id") for e in self.log(h, sid)]
            self.assertEqual(len(ids), 26)
            self.assertEqual(ids, log)
            if h != "gemini":  # it names no tool call: its ids are digests
                self.assertEqual(ids[1:], ["c%d" % i for i in range(25)])

    def test_parallel_calls_of_one_session_are_fed_in_log_order(self):
        seen, real = [], daemon.Session.event
        t = Talk("codex", "par", self.work)
        self.hook("codex", t.start())

        def slow(s, e):
            seen.append(e["id"])
            time.sleep(0.002)
            return real(s, e)
        with um.patch.object(daemon.Session, "event", slow):
            ths = [threading.Thread(target=self.hook, args=("codex", t.before("ls", "p%d" % i))) for i in range(40)]
            [x.start() for x in ths]
            [x.join() for x in ths]
        self.assertEqual(seen, [e["id"] for e in self.log("codex", "par")[1:]])
        self.assertEqual(len(seen), 40)


class GateRunning(Served):
    """While a session's stop gate runs its check (up to 100 s), the session's other hooks (a subagent's tools) answer."""
    go = threading.Event()

    @staticmethod
    def decide(s, ev):
        if ev["type"] == "stop":
            GateRunning.go.wait(10)
            return FACTS
        return None

    def test_tool_hooks_are_not_held_and_nothing_is_lost(self):
        for h, t in self.each():
            GateRunning.go.clear()
            got = []
            th = threading.Thread(target=lambda: got.append(self.hook(h, t.stop("g"))))
            th.start()
            while not any(e["type"] == "stop" for e in self.log(h, t.sid)):
                time.sleep(0.01)
            t0 = time.perf_counter()
            self.assertTrue(rewritten(h, self.hook(h, t.after("pytest -v", NOISY, "during"))))
            self.assertLess(time.perf_counter() - t0, 1.0)
            GateRunning.go.set()
            th.join()
            self.assertTrue(blocked(h, got[0]))
            self.hook(h, t.before("ls", "later"))
            s = self.srv.daemon.sessions[(h, t.sid)]
            self.assertEqual(list(s.queue), [])  # the event that could not wait was fed afterwards


class VersionDrift(Served):
    def test_a_version_outside_what_was_checked_turns_the_host_off(self):
        old = {"claude-code": ("1.0.99", "3.0.0"), "codex": ("0.98.0", "1.0.0"), "gemini": ("0.73.0", "0.75.0"),
               "opencode": ("2.4.4", "3.0.0")}
        for h, versions in old.items():
            for v in versions:
                with self.subTest(host=h, version=v):
                    t = Talk(h, "d-%s-%s" % (h, v.replace(".", "_")), self.work, v)
                    self.hook(h, t.start())
                    self.assertEqual(self.hook(h, t.after("pytest -v", NOISY)), {})
                    self.restart()  # a restarted daemon has not forgotten it
                    self.assertEqual(self.hook(h, t.after("pytest -v", NOISY, "c2")), {})
        self.assertEqual(daemon.Stats().today()["rewrites"], 0)

    def test_newer_minor_versions_of_the_stable_hook_hosts_stay_on(self):
        for h, v in (("claude-code", "2.9.1"), ("codex", "0.201.0")):
            t = Talk(h, "n-" + h, self.work, v)
            self.hook(h, t.start())
            self.assertTrue(rewritten(h, self.hook(h, t.after("pytest -v", NOISY))))

    def test_an_output_shape_never_seen_is_not_rewritten(self):
        for h, resp in (("claude-code", NOISY), ("claude-code", {"output": NOISY}), ("claude-code", {"stdout": [NOISY]}),
                        ("codex", {"stdout": NOISY, "stderr": ""}), ("codex", [NOISY]), ("gemini", NOISY),
                        ("gemini", {"content": NOISY})):
            t = Talk(h, "shape-" + h, self.work)
            self.hook(h, t.start())
            self.assertEqual(self.hook(h, {**t.after("pytest -v", "x"), "tool_response": resp}), {}, (h, resp if len(resp) < 9 else type(resp)))

    def test_the_forwarder_reads_the_version_beside_the_command_without_running_it(self):
        bindir = self.t / "bin"
        bindir.mkdir()
        ran = self.t / "ran"

        def cmd(name, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("#!/bin/sh\ntouch '%s'\n" % ran)
            target.chmod(0o755)
            (bindir / name).symlink_to(target)
        for name, pkg, v in (("codex", "@openai/codex", "0.180.2"), ("gemini", "@google/gemini-cli", "0.74.1")):
            root = self.t / "lib" / "node_modules" / pkg
            cmd(name, root / "bin" / "x.js")
            (root / "package.json").write_text(json.dumps({"name": pkg, "version": v}))
        cmd("claude", self.t / "share" / "claude" / "versions" / "2.1.400")
        with um.patch.dict(os.environ, {"PATH": str(bindir)}):
            self.assertEqual([hookfwd.host_version(h) for h in FIRST_PARTY], ["2.1.400", "0.180.2", "0.74.1"])
        with um.patch.dict(os.environ, {"PATH": str(self.t)}):
            self.assertEqual([hookfwd.host_version(h) for h in FIRST_PARTY], [None] * 3)
        self.assertFalse(ran.exists())


class NoRoute(Served):
    """No request reaches or leaves a first-party CLI: nothing here starts one, no answer carries a route, and nothing but
    loopback is connected to."""

    def test_capability_lists_say_so_for_every_host(self):
        self.assertEqual(set(registry.HOSTS), set(HOSTS))
        for h, ad in registry.HOSTS.items():
            caps = ad.capabilities()
            self.assertEqual(set(caps), set(FEATURES), h)
            self.assertTrue(all(v is True or (isinstance(v, str) and v) for v in caps.values()), caps)
            for k in ("route_in", "route_out"):
                self.assertIsInstance(caps[k], str, (h, k))

    def test_no_hook_verb_or_route_starts_a_cli_or_leaves_loopback(self):
        bindir, calls = self.t / "bin", self.t / "calls"
        bindir.mkdir()
        for name in ("claude", "codex", "gemini", "opencode"):
            (bindir / name).write_text("#!/bin/sh\necho \"%s $*\" >> '%s'\n" % (name, calls))
            (bindir / name).chmod(0o755)
        connects, spawned, real = [], [], subprocess.Popen.__init__

        def popen(p, args, *a, **k):
            spawned.append(args if isinstance(args, str) else " ".join(map(str, args)))
            return real(p, args, *a, **k)
        user = self.t / "user"
        user.mkdir()
        env = {"PATH": "%s:/usr/bin:/bin" % bindir, "HOME": str(user), "TETHERD_PORT": str(self.port)}
        with um.patch.dict(os.environ, env), um.patch.object(subprocess.Popen, "__init__", popen):
            for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "OPENCODE_CONFIG_DIR", "XDG_CONFIG_HOME", "GEMINI_CLI_HOME"):
                os.environ.pop(k, None)

            def audit(event, args):
                if event == "socket.connect" and connects is not None:
                    connects.append(args[1])
            sys.addaudithook(audit)
            with um.patch.object(reaper, "start_daemon", return_value={}), um.patch.object(reaper, "stop_daemon", return_value={}):
                for verb in (["on"], [], ["slim"], ["lite"], ["on"]):
                    reaper.main(verb, out=open(os.devnull, "w"), env={}, tty=False)
                for h, t in self.each():
                    for p in (t.before("codex exec 'hi'; claude -p hi; gemini -p hi", "a"), t.after("pytest -v", NOISY, "a"),
                              t.stop(), t.end()):
                        ans = json.dumps(self.hook(h, p))
                        for word in ("delegate", "tailToolCallRequest", "llm_request", "llm_response", "dispatch", "model"):
                            self.assertNotIn(word, ans)
                hook_tok = daemon.ensure_hook_token()
                for path in ("/api/runs", "/api/runs/x/note", "/api/keys", "/api/projects", "/api/dispatch", "/api/route", "/api/delegate"):
                    c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                    c.request("POST", path, '{"task": "x", "cwd": "/tmp"}', {"Content-Type": "application/json",
                              "Origin": "http://127.0.0.1:%d" % self.port, daemon.TOKEN_HEADER: hook_tok})
                    self.assertEqual(c.getresponse().status, 403, path)  # a hook's token posts hook events, nothing else
                    c.close()
                reaper.main(["off"], out=open(os.devnull, "w"), env={}, tty=False)
        ran = calls.read_text().splitlines()
        self.assertTrue(ran)
        self.assertEqual([c for c in ran if not c.startswith("claude plugin ")], [])  # only its own plugin installer
        self.assertEqual([s for s in spawned if any(x in s for x in ("exec 'hi'", "-p hi", "serve"))], [])
        self.assertTrue(connects)
        self.assertEqual({a[0] for a in connects if isinstance(a, tuple)}, {"127.0.0.1"})


def tearDownModule():
    netguard.uninstall()


if __name__ == "__main__":
    unittest.main()
