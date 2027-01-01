"""Host adapters (Claude Code, Codex), the daemon's hook endpoint, the forwarder, fail open,
mode switch, env never logged or forwarded, the stop-gate seam, budgets (hook p50 <= 5 ms, daemon idle <= 80 MB RSS),
and fail-first mutants for mode switch and fail open. Fakes only: no model, no network."""
import contextlib
import http.client
import io
import json
import os
import statistics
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
from harness import adapters, daemon, hookfwd  # noqa: E402
from harness.adapters import claude_code, codex  # noqa: E402

SECRET = "ZEBRA-7731-account-id"
BIG = "\n".join("tests/test_%d.py::test_x PASSED" % i for i in range(300)) + \
    "\nFAILED tests/test_9.py::test_y - assert 1 == 2\n1 failed, 299 passed in 3.2s"


def post_tool(cmd="pytest -q", out=BIG, host="claude-code", **kw):
    resp = {"stdout": out, "stderr": "", "interrupted": False, "isImage": False} if host == "claude-code" else out
    return {"session_id": "s1", "hook_event_name": "PostToolUse", "cwd": "/tmp", "tool_name": "Bash",
            "tool_use_id": "t1", "tool_input": {"command": cmd}, "tool_response": resp, "transcript_path": "/nope",
            "env": {"AWS_SECRET": SECRET}, **kw}


class Adapters(unittest.TestCase):
    def test_scrub_drops_env_everywhere(self):
        p = adapters.scrub({"env": {"A": SECRET}, "tool_input": {"command": "x", "env": {"B": SECRET}}, "k": 1})
        self.assertNotIn(SECRET, json.dumps(p))
        self.assertEqual(p["k"], 1)

    def test_an_output_claude_code_already_previews_is_left_alone(self):  # the model sees about 2,200 of its characters
        p = post_tool()
        self.assertIsNotNone(claude_code.HOST.shrink(p))
        p["tool_response"].update(persistedOutputPath="/tmp/x.txt", persistedOutputSize=len(BIG))
        self.assertIsNone(claude_code.HOST.shrink(p))

    def test_normalize(self):
        self.assertEqual(adapters.normalize({"hook_event_name": "SessionStart", "cwd": "/w"})[0]["type"], "start")
        e = adapters.normalize({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_use_id": "u",
                                "tool_input": {"command": "ls"}})[0]
        self.assertEqual((e["type"], e["name"], e["id"], e["arguments"]), ("tool_call", "shell", "u", {"command": "ls"}))
        e = adapters.normalize(post_tool())[0]
        self.assertEqual((e["type"], e["id"]), ("tool_result", "t1"))
        self.assertIn("FAILED", e["content"])
        self.assertEqual(adapters.normalize({"hook_event_name": "Stop", "stop_hook_active": True})[0]["type"], "stop")
        self.assertEqual(adapters.normalize({"hook_event_name": "SessionEnd"})[0]["type"], "end")
        self.assertEqual(adapters.normalize({"hook_event_name": "Unknown"}), [])
        # Codex: no tool_use_id, argv command: a stable id from turn + input
        a = {"hook_event_name": "PreToolUse", "turn_id": "7", "tool_name": "Bash", "tool_input": {"command": ["ls"]}}
        self.assertEqual(adapters.normalize(a)[0]["id"], adapters.normalize(dict(a))[0]["id"])

    def test_claude_code_keeps_the_output_shape(self):
        out = claude_code.HOST.answer(adapters.scrub(post_tool()), "on")
        new = out["hookSpecificOutput"]["updatedToolOutput"]
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertEqual(set(new), {"stdout", "stderr", "interrupted", "isImage"})
        self.assertTrue(new["stdout"].startswith("[tokenReaper] 302 lines condensed"))
        self.assertIn("FAILED tests/test_9.py::test_y", new["stdout"])
        self.assertIn("omitted", new["stdout"])
        self.assertLess(len(new["stdout"]), len(BIG) / 4)

    def test_codex_rewrites_through_block_reason(self):
        p = adapters.scrub(post_tool(host="codex", tool_input={"command": ["bash", "-lc", "pytest -q"]}))
        out = codex.HOST.answer(p, "on")
        self.assertEqual(out["decision"], "block")
        self.assertTrue(out["reason"].startswith("[tokenReaper] "))
        self.assertIn("FAILED tests/test_9.py::test_y", out["reason"])
        self.assertNotIn("updatedToolOutput", json.dumps(out))  # ignored by Codex 0.174

    def test_skips(self):
        for p in (post_tool(cmd="rtk pytest -q"), post_tool(cmd="cd x && rtk git log"), post_tool(out="short"),
                  {**post_tool(), "tool_name": "Read"}, post_tool(out="[tokenReaper] already\n" + BIG)):
            self.assertIsNone(adapters.shrink(adapters.scrub(p)), p["tool_input"])
            self.assertEqual(claude_code.HOST.answer(adapters.scrub(p), "on"), {})

    def test_view_commands_keep_head_and_tail(self):
        text = "\n".join("line %05d %s" % (i, "x" * 40) for i in range(2000))
        new = adapters.shrink(adapters.scrub(post_tool(cmd="cat big.log", out=text)))[0]
        self.assertIn("line 00000", new)
        self.assertIn("line 01999", new)

    def test_off_answers_nothing_lite_still_condenses(self):
        p = adapters.scrub(post_tool())
        self.assertEqual(claude_code.HOST.answer(p, "off", notes=[{"kind": "gate", "text": "x"}]), {})
        self.assertIn("updatedToolOutput", claude_code.HOST.answer(p, "lite")["hookSpecificOutput"])

    def test_notes_as_labelled_context(self):
        out = claude_code.HOST.answer({"hook_event_name": "PostToolUse", "tool_name": "Read"}, "on",
                                      notes=[{"kind": "memory", "text": "same error as call 3"}])
        self.assertEqual(out["hookSpecificOutput"]["additionalContext"], "[tokenReaper] same error as call 3")


class Seat:
    stop_blocks = 0


class StopGateSeam(unittest.TestCase):
    STOP = {"hook_event_name": "Stop", "stop_hook_active": False}
    FACTS = {"facts": ["check `pytest -q` failed: 2 tests (test_a, test_b)"]}

    def test_block_with_facts_capped_at_three(self):
        for host in (claude_code.HOST, codex.HOST):
            s = Seat()
            outs = [host.answer(self.STOP, "on", decision=self.FACTS, session=s) for _ in range(5)]
            self.assertEqual([o.get("decision") for o in outs], ["block"] * 3 + [None] * 2)
            self.assertEqual(outs[0]["reason"], "[tokenReaper] check `pytest -q` failed: 2 tests (test_a, test_b)" + adapters.WHOLE)

    def test_stop_hook_active_honoured(self):
        s = Seat()
        out = codex.HOST.answer({**self.STOP, "stop_hook_active": True}, "on", decision=self.FACTS, session=s)
        self.assertEqual((out, s.stop_blocks), ({}, 0))

    def test_commands_are_not_facts(self):
        for f in ("Run pytest -q again", "please fix the test", "You must rerun the check", "execute make"):
            self.assertIsNone(adapters.facts_text([f]), f)
            self.assertEqual(claude_code.HOST.answer(self.STOP, "on", decision={"facts": [f]}, session=Seat()), {})

    def test_off_and_no_decision(self):
        self.assertEqual(claude_code.HOST.answer(self.STOP, "off", decision=self.FACTS, session=Seat()), {})
        self.assertEqual(claude_code.HOST.answer(self.STOP, "on", decision=None, session=Seat()), {})


class Served(unittest.TestCase):
    decide = staticmethod(daemon.no_decision)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "hh"
        self.env = um.patch.dict(os.environ, {"HARNESS_HOME": str(self.home)})
        self.env.start()
        self.srv = daemon.make_server(0, root=self.tmp.name, runs=Path(self.tmp.name) / "runs", decide=self.decide)
        self.port = self.srv.server_address[1]
        (self.home / "tetherd.port").write_text("%d\n" % self.port)
        (self.home / "tetherd.pid").write_text("%d\n" % os.getpid())
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.env.stop()
        self.tmp.cleanup()

    def hook(self, payload, host="claude-code", token=True):
        h = {"Content-Type": "application/json"}
        if token:
            h[daemon.TOKEN_HEADER] = self.srv.token
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/api/hook/" + host, json.dumps(payload), h)
        r = c.getresponse()
        d = r.read()
        c.close()
        return r.status, json.loads(d) if d else None

    def start(self, sid="s1", host="claude-code"):
        return self.hook({"session_id": sid, "hook_event_name": "SessionStart", "cwd": self.tmp.name}, host)

    def stats(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/api/stats", headers={daemon.TOKEN_HEADER: self.srv.token})
        return json.loads(c.getresponse().read())


class HookEndpoint(Served):
    def test_needs_token(self):
        self.assertEqual(self.hook(post_tool(), token=False)[0], 403)

    def test_condense_round_trip_and_stats(self):
        self.start()
        s, d = self.hook(post_tool())
        self.assertEqual(s, 200)
        self.assertTrue(d["hookSpecificOutput"]["updatedToolOutput"]["stdout"].startswith("[tokenReaper]"))
        st = self.stats()
        self.assertEqual(st["today"]["rewrites"], 1)
        self.assertGreater(st["today"]["saved_tokens"], 1500)
        self.assertEqual(st["live"], {"claude-code": 1})
        self.start("c9", "codex")
        self.assertEqual(self.hook(post_tool(host="codex", session_id="c9"), "codex")[1]["decision"], "block")
        self.assertEqual(self.stats()["live"], {"claude-code": 1, "codex": 1})
        self.hook({"session_id": "s1", "hook_event_name": "SessionEnd"})
        self.assertEqual(self.stats()["live"], {"codex": 1})

    def test_env_never_logged_or_forwarded(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.start()
            self.hook({**post_tool(), "hook_event_name": "PreToolUse"})
            _, d = self.hook(post_tool())
            with um.patch.object(daemon.Daemon, "ingest", side_effect=RuntimeError(SECRET)):
                self.hook(post_tool())  # a failure's message may quote the event: never logged
        logs = "".join(p.read_text() for p in self.home.rglob("*") if p.is_file())
        for blob in (logs, json.dumps(d), err.getvalue()):
            self.assertNotIn(SECRET, blob)
        self.assertIn("hook failed", err.getvalue())

    def test_mode_switch_without_restart(self):
        self.start()
        daemon.ModeStore().set("off")
        self.assertEqual(self.hook(post_tool()), (200, {}))
        daemon.ModeStore().set("lite")
        self.assertIn("updatedToolOutput", self.hook(post_tool())[1]["hookSpecificOutput"])
        daemon.ModeStore().set("off", self.tmp.name)  # a project override wins
        self.assertEqual(self.hook(post_tool()), (200, {}))

    def test_fail_open(self):
        with um.patch.object(daemon.Daemon, "hook", side_effect=RuntimeError("boom")):
            self.assertEqual(self.hook(post_tool()), (200, {}))
        self.assertEqual(self.hook(post_tool(), host="nohost"), (200, {}))  # unknown host
        self.assertEqual(self.hook({**post_tool(), "session_id": "../x"}), (200, {}))  # bad id: nothing written
        self.assertEqual(self.hook([1, 2])[0], 400)
        self.assertFalse((self.home / "sessions" / "nohost").exists())

    def test_notes_wait_for_a_hook_that_carries_context(self):
        self.start()
        fail = "Traceback (most recent call last):\n  File \"x.py\", line 3\nNameError: name foo is not defined"
        got = []
        for i in range(2):
            self.hook({"session_id": "s1", "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_use_id": f"c{i}",
                       "tool_input": {"command": "python3 x.py"}})
            got.append(self.hook(post_tool(cmd="python3 x.py", out=fail, tool_use_id=f"c{i}"))[1])
        self.assertEqual(got[0], {})
        self.assertIn("[tokenReaper] ", got[1]["hookSpecificOutput"]["additionalContext"])

    def test_p50_round_trip_within_5ms(self):
        self.start()
        mid = "\n".join("collecting ... item %d" % i for i in range(60))  # a typical, mostly small, tool result
        bodies = [post_tool(cmd="ls -la", out=mid, tool_use_id="p%d" % i) for i in range(200)]
        for b in bodies[:20]:
            self.hook(b)  # warm
        ts = []
        for b in bodies[20:]:
            t = time.perf_counter()
            self.hook(b)  # a fresh connection each time, as a host hook makes
            ts.append((time.perf_counter() - t) * 1000)
        ts.sort()
        p50 = statistics.median(ts)
        self.assertLessEqual(p50, 5.0, "p50 %.2f ms, p99 %.2f ms" % (p50, ts[int(len(ts) * 0.99) - 1]))


class GateSeamServed(Served):
    decide = staticmethod(lambda s, ev: {"facts": ["check `pytest -q` exited 1"]} if ev["type"] == "stop" else None)

    def test_stop_blocks_through_the_daemon(self):
        self.start()
        outs = [self.hook({"session_id": "s1", "hook_event_name": "Stop", "stop_hook_active": False})[1] for _ in range(4)]
        self.assertEqual([o.get("decision") for o in outs], ["block", "block", "block", None])
        self.assertEqual(self.hook({"session_id": "s1", "hook_event_name": "SubagentStop", "stop_hook_active": True})[1], {})


class Forwarder(Served):
    def fwd(self, payload, *argv):
        out = io.StringIO()
        t = time.perf_counter()
        rc = hookfwd.main(list(argv) or ["claude-code"], stdin=io.StringIO(json.dumps(payload)), stdout=out)
        return rc, out.getvalue(), time.perf_counter() - t

    def test_forwards_and_prints_the_answer(self):
        self.fwd({"session_id": "c1", "hook_event_name": "SessionStart", "cwd": self.tmp.name}, "codex")
        rc, out, _ = self.fwd(post_tool(host="codex", session_id="c1"), "codex")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertNotIn(SECRET, "".join(p.read_text() for p in self.home.rglob("*.jsonl")))

    def test_daemon_down_fails_open_fast(self):
        (self.home / "tetherd.port").write_text("1\n")  # nothing listens there
        rc, out, dt = self.fwd(post_tool())
        self.assertEqual((rc, out), (0, ""))
        self.assertLess(dt, 2.0)
        (self.home / "tetherd.port").unlink()
        self.assertEqual(self.fwd(post_tool())[:2], (0, ""))
        self.assertEqual(hookfwd.main(["codex"], stdin=io.StringIO("{not json"), stdout=io.StringIO()), 0)

    def test_slow_daemon_times_out_open(self):
        with um.patch.object(hookfwd, "TIMEOUT", 0.2), \
                um.patch.object(daemon.Daemon, "hook", side_effect=lambda *a: time.sleep(0.6) or {"decision": "block"}):
            rc, out, dt = self.fwd(post_tool())
        self.assertEqual((rc, out), (0, ""))
        self.assertLess(dt, 0.6)

    def test_start_flag_starts_the_daemon_once(self):
        (self.home / "tetherd.port").unlink()
        with um.patch.object(daemon, "start", side_effect=RuntimeError("no")) as st:
            self.assertEqual(self.fwd({"session_id": "s", "hook_event_name": "SessionStart"}, "claude-code", "--start")[:2],
                             (0, ""))
        st.assert_called_once()


def run_case(case):
    r = unittest.TestResult()
    case.run(r)
    return r.wasSuccessful()


class Mutants(unittest.TestCase):
    """Fail-first: each guarding test must fail when the behaviour it guards is broken."""

    def test_guards_pass_unmutated(self):
        self.assertTrue(run_case(HookEndpoint("test_mode_switch_without_restart")))
        self.assertTrue(run_case(HookEndpoint("test_fail_open")))
        self.assertTrue(run_case(Forwarder("test_daemon_down_fails_open_fast")))

    def test_mode_switch_mutant_is_caught(self):
        with um.patch.object(daemon.ModeStore, "mode_for", lambda self, cwd=None, host=None: "on"):
            self.assertFalse(run_case(HookEndpoint("test_mode_switch_without_restart")))
        with um.patch.object(adapters.Host, "answer", lambda self, p, mode, *a, **k: {} if mode == "lite" else
                             claude_code.ClaudeCode.rewrite(self, p, "x")):
            self.assertFalse(run_case(HookEndpoint("test_mode_switch_without_restart")))

    def test_fail_open_mutant_is_caught(self):
        with um.patch.object(daemon, "safe_hook", lambda D, host, payload: D.hook(host, payload)):
            self.assertFalse(run_case(HookEndpoint("test_fail_open")))
        with um.patch.object(hookfwd, "safe", lambda fn: fn()):
            self.assertFalse(run_case(Forwarder("test_daemon_down_fails_open_fast")))


class IdleMemory(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
    def test_daemon_idle_rss_within_80mb(self):
        with tempfile.TemporaryDirectory() as t:
            env = {**os.environ, "HARNESS_HOME": t, "PYTHONPATH": str(REPO)}
            p = subprocess.Popen([sys.executable, "-m", "harness.daemon", "serve", "--port", "0"], cwd=str(REPO), env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                port = None
                for _ in range(250):
                    try:
                        port = int(Path(t, "tetherd.port").read_text())
                        break
                    except (OSError, ValueError):
                        time.sleep(0.02)
                self.assertIsNotNone(port, "daemon did not start")
                tok = Path(t, "tetherd.token").read_text().strip()
                for i in range(30):  # a few sessions' worth of hooks, then idle
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    c.request("POST", "/api/hook/claude-code", json.dumps(post_tool(session_id="m%d" % (i % 3))),
                              {daemon.TOKEN_HEADER: tok, "Content-Type": "application/json"})
                    self.assertEqual(c.getresponse().status, 200)
                    c.close()
                time.sleep(0.3)
                rss = next(int(l.split()[1]) for l in Path("/proc/%d/status" % p.pid).read_text().splitlines()
                           if l.startswith("VmRSS:"))
                self.assertLessEqual(rss / 1024, 80, "idle RSS %.1f MB" % (rss / 1024))
            finally:
                p.terminate()
                p.wait(5)


def tearDownModule():
    from harness import netguard
    netguard.uninstall()  # main() installs the guard in-process; the rest of the suite runs unguarded


if __name__ == "__main__":
    unittest.main()
