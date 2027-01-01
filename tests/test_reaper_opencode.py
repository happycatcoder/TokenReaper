"""opencode host: the rendered plugin (hosts/opencode/tokenreaper.ts, run by node inside a fake opencode 2.4.5
context) against a real daemon on loopback. One class per row of the compression-side integration matrix."""
import io
import json
import os
import shutil
import socket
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
from harness import daemon, install, netguard, reaper  # noqa: E402
from harness.adapters import opencode  # noqa: E402

NODE = shutil.which("node")
DRIVER = Path(__file__).resolve().parent / "fixtures" / "opencode" / "driver.mjs"
NOISY = "\n".join("tests/test_a.py::test_%d PASSED" % i for i in range(400)) + "\n400 passed in 1.00s\n"
FAILING = "import unittest\nclass T(unittest.TestCase):\n    def test_total(self):\n        self.assertEqual(1, 2)\n"
CHECK = "python3 -m unittest discover -p t.py"
SHIPPED = "make `%s` pass" % CHECK


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name).resolve()
        self.hh, self.cfg, self.work, self.user = t / "hh", t / "cfg", t / "work", t / "home"
        self.work.mkdir()
        self.user.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME", "TETHERD_PORT", "NO_COLOR")}
        env.update(HOME=str(self.user), HARNESS_HOME=str(self.hh), OPENCODE_CONFIG_DIR=str(self.cfg),
                   PATH=str(t / "nobin"))
        self.env = um.patch.dict(os.environ, env, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()


class Plugin(Home):
    """An in-process daemon, `reaper`'s own install of the plugin, and node running it."""

    def setUp(self):
        super().setUp()
        if not NODE:
            self.skipTest("node is needed to run the plugin")
        # the daemon runs the session's check, so it needs a real PATH
        os.environ["PATH"] = os.pathsep.join([os.path.dirname(sys.executable), "/usr/bin", "/bin"])
        self.srv = None
        self.serve(0)
        os.environ["TETHERD_PORT"] = str(self.port)
        install.install("opencode")
        self.js = Path(self.tmp.name) / "plugin.mjs"
        self.revived = Path(self.tmp.name) / "revived"
        fake = Path(self.tmp.name) / "fakepy"
        fake.write_text("#!/bin/sh\necho x >> '%s'\n" % self.revived)
        fake.chmod(0o755)
        self.render(str(fake))
        self.proc = None

    def render(self, py):
        """The installed file as .mjs (it has no type annotations), its `revive` pointed at `py`."""
        src = (self.cfg / "plugins" / "tokenreaper.ts").read_text()
        self.js.write_text(src.replace('const PY = %s' % json.dumps(sys.executable), 'const PY = %s' % json.dumps(py)))

    def serve(self, port):
        self.srv = daemon.make_server(port, root=self.tmp.name, runs=Path(self.tmp.name) / "runs")
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def down(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def tearDown(self):
        if self.proc:
            self.proc.stdin.close()
            self.proc.wait(10)
            self.proc.stdout.close()
        self.down()
        super().tearDown()

    def boot(self, version="2.4.5", without=""):
        env = {**os.environ, "HTTP_PROXY": "http://10.255.255.1:9", "http_proxy": "http://10.255.255.1:9"}
        self.proc = subprocess.Popen([NODE, str(DRIVER), str(self.js), str(self.work), version, without], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        return json.loads(self.proc.stdout.readline())

    def step(self, **kw):
        self.proc.stdin.write(json.dumps(kw) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def before(self, cid="c1", tool="shell", sid="ses_1", **inp):
        return self.step(hook="tool.execute.before", event={"sessionID": sid, "tool": tool, "id": cid, "input": inp})

    def after(self, text, cid="c1", tool="shell", sid="ses_1", status="completed", **inp):
        ev = {"sessionID": sid, "tool": tool, "id": cid, "input": inp, "status": status,
              "result": {"output": {"exitCode": 0, "output": text}, "content": [{"type": "text", "text": text}]}}
        return self.step(hook="tool.execute.after", event=ev)["event"]["result"]

    def context(self, results, prompt=None, sid="ses_1"):
        msgs = [{"role": "user", "content": [{"type": "text", "text": prompt}]}] if prompt else []
        msgs += [{"role": "tool", "content": [{"type": "tool-result", "id": i, "name": "shell",
                                              "result": {"type": "text", "value": v}}]} for i, v in results]
        r = self.step(hook="session.context", event={"sessionID": sid, "messages": msgs})
        return [c["result"]["value"] for m in r["event"]["messages"] for c in m["content"] if c["type"] == "tool-result"]

    def succeeded(self, eid="evt_1", sid="ses_1", wait=30000):
        return self.step(emit={"id": eid, "type": "session.execution.succeeded", "data": {"sessionID": sid}},
                         wait=wait)["synthetics"]

    def edit_and_run_check(self, n=1, broken=True):
        body = (FAILING if broken else FAILING.replace("1, 2", "1, 1")) + "#" * n + "\n"
        (self.work / "t.py").write_text(body)
        self.before("w%d" % n, "write", filePath=str(self.work / "t.py"), content=body)
        self.after("ok", "w%d" % n, "write", filePath=str(self.work / "t.py"))
        self.before("r%d" % n, command=CHECK)
        self.after("FAILED (failures=1)", "r%d" % n, command=CHECK)


class Condense(Plugin):
    def test_noisy_output_is_condensed_and_labelled(self):
        self.assertEqual(self.boot(), {"id": "tokenreaper", "hooks": ["session.compaction", "session.context", "tool.execute.after",
                                                                      "tool.execute.before"]})
        r = self.after(NOISY, command="pytest -v")
        text = r["content"][0]["text"]
        self.assertTrue(text.startswith("[tokenReaper] "), text[:80])
        self.assertLess(len(text), len(NOISY) // 4)
        self.assertEqual(r["output"], {"exitCode": 0, "output": text})
        self.assertEqual(daemon.Stats().today()["hosts"].keys(), {"opencode"})

    def test_small_and_non_shell_output_is_untouched(self):
        self.boot()
        self.assertEqual(self.after("ok", command="ls")["content"][0]["text"], "ok")
        self.assertEqual(self.after(NOISY, tool="read", filePath="a")["content"][0]["text"], NOISY)

    def test_env_never_leaves_the_plugin(self):
        got, hook = [], daemon.Daemon.hook
        with um.patch.object(daemon.Daemon, "hook", lambda d, host, p: (got.append(p), hook(d, host, p))[1]):
            self.boot()
            self.before(command="ls", env={"SECRET": "s3cr3t"})
            self.after("x", command="ls", env={"SECRET": "s3cr3t"})
        self.assertEqual([p["event"] for p in got if "input" in p], ["tool_before", "tool_after"])
        self.assertNotIn("s3cr3t", json.dumps(got))

    def test_env_never_reaches_the_daemon_log(self):
        self.boot()
        self.before(command="ls", env={"ACCOUNT": "SECRET-123"})
        self.after("ok", command="ls", env={"ACCOUNT": "SECRET-123"})
        logs = [p.read_text() for p in self.hh.rglob("*.jsonl")]
        self.assertTrue(logs)
        self.assertNotIn("SECRET-123", "".join(logs))


class Mask(Plugin):
    RESULTS = [("c%d" % i, "exit code %d\n" % i + "y" * 20000) for i in range(10)]

    def test_old_results_are_masked_newest_kept_and_stable(self):
        self.boot()
        got = self.context(self.RESULTS)
        self.assertTrue(got[0].startswith("[tokenReaper] [output omitted: "), got[0][:80])
        self.assertIn("exit code 0", got[0])
        self.assertEqual(got[-1], self.RESULTS[-1][1])
        self.assertLessEqual(sum(len(v) for v in got) // 4, 17000)
        grown = self.context(self.RESULTS + [("c10", "z" * 100)])
        self.assertEqual(grown[:3], got[:3])  # the prompt prefix stays byte-stable

    def test_lite_does_not_mask(self):
        daemon.ModeStore().set("lite")
        self.boot()
        self.assertEqual(self.context(self.RESULTS), [v for _, v in self.RESULTS])


class Gate(Plugin):
    def setUp(self):
        super().setUp()

    def test_a_failing_check_resumes_the_session_with_facts_capped_at_three(self):
        self.boot()
        self.context([], prompt=SHIPPED)
        self.edit_and_run_check()
        got = self.succeeded("evt_1")
        self.assertEqual(len(got), 1, got)
        m = got[0]
        self.assertEqual((m["sessionID"], m["resume"]), ("ses_1", True))
        self.assertTrue(m["id"].startswith("msg_tr_"), m["id"])
        self.assertTrue(m["text"].startswith("[tokenReaper] check `%s` failed: 1 test" % CHECK), m["text"])
        more = []  # fixed and broken in turn (the gate asks about one fact once): the session meets the cap of 3
        for i in range(2, 8):
            self.edit_and_run_check(i, broken=i % 2 == 1)
            expect = i in (3, 5)
            more.append(len(self.succeeded("evt_%d" % i, wait=30000 if expect else 3000)))
        self.assertEqual(more, [0, 1, 0, 1, 0, 0])

    def test_an_apply_patch_edit_counts_as_a_change(self):
        self.boot()
        self.context([], prompt=SHIPPED)
        self.before("r0", command=CHECK)  # the daemon runs only what the model ran
        self.after("OK", "r0", command=CHECK)
        (self.work / "t.py").write_text(FAILING)
        self.before("w1", "patch", patchText="*** Begin Patch\n*** Update File: t.py\n*** End Patch")
        self.after("ok", "w1", "patch")
        self.assertEqual(len(self.succeeded()), 1)

    def test_a_passing_check_and_an_unknown_session_add_nothing(self):
        self.boot()
        self.context([], prompt=SHIPPED)
        self.edit_and_run_check()
        (self.work / "t.py").write_text(FAILING.replace("1, 2", "1, 1") + "# passes now\n")
        self.assertEqual(self.succeeded(wait=4000), [])
        (self.work / "t.py").write_text(FAILING)
        self.assertEqual(self.succeeded("evt_2", sid="ses_elsewhere", wait=1500), [])


class Block(Plugin):
    LOOP = "until pytest -q --tb=short -q; do sleep 1; done"

    def test_a_retry_loop_is_not_run(self):
        self.boot()
        err = self.before(command=self.LOOP)["error"]
        self.assertTrue(err.startswith("[tokenReaper] not run: "), err)
        self.assertIn("do not retry", err)
        self.assertIsNone(self.before("c2", command="pytest -q").get("error"))

    def test_lite_does_not_block(self):
        daemon.ModeStore().set("lite")
        self.boot()
        self.assertIsNone(self.before(command=self.LOOP).get("error"))


class SteeringNote(Plugin):
    def test_a_repeated_error_adds_a_labelled_note(self):
        self.boot()
        fail = "Traceback (most recent call last):\n  File \"x.py\", line 3\nNameError: name foo is not defined"
        got = []
        for i in range(2):
            self.before("c%d" % i, command="python3 x.py")
            got.append(self.after(fail, "c%d" % i, command="python3 x.py")["content"])
        self.assertEqual(len(got[0]), 1)
        self.assertEqual(got[1][0]["text"], fail)
        self.assertTrue(got[1][1]["text"].startswith("[tokenReaper] "), got[1])


class VersionDrift(Plugin):
    def test_an_unverified_version_changes_nothing(self):
        self.boot(version="2.5.0")
        self.assertIsNone(self.before(command=Block.LOOP).get("error"))
        self.assertEqual(self.after(NOISY, command="pytest -v")["content"][0]["text"], NOISY)
        self.assertEqual(self.context(Mask.RESULTS, prompt=SHIPPED), [v for _, v in Mask.RESULTS])
        self.edit_and_run_check()
        self.assertEqual(self.succeeded(wait=1500), [])

    def test_the_daemon_refuses_a_feature_the_plugin_did_not_report(self):
        ev = {"event": "stop", "sessionID": "s", "version": "2.4.5", "features": ["tool", "context"]}
        self.assertIsNone(opencode.HOST.translate(ev))
        self.assertIsNotNone(opencode.HOST.translate({**ev, "features": ["gate"]}))

    def test_a_missing_api_turns_its_feature_off(self):
        self.boot(without="session.synthetic")
        self.context([], prompt=SHIPPED)
        self.edit_and_run_check()
        with um.patch("harness.hostgate.Exec.run", side_effect=AssertionError("the gate ran")) as run:
            self.assertEqual(self.succeeded(wait=1500), [])
        run.assert_not_called()
        self.assertTrue(self.after(NOISY, command="pytest -v")["content"][0]["text"].startswith("[tokenReaper]"))


class FailOpen(Plugin):
    def test_daemon_down_changes_nothing_and_asks_for_a_start(self):
        self.down()
        self.boot()
        self.assertIsNone(self.before(command=Block.LOOP).get("error"))
        self.assertEqual(self.after(NOISY, command="pytest -v")["content"][0]["text"], NOISY)
        for _ in range(100):
            if self.revived.exists():
                break
            time.sleep(0.02)
        self.assertEqual(self.revived.read_text(), "x\n")  # once, not once per hook

    def test_a_silent_daemon_times_out_within_two_seconds(self):
        self.down()
        with socket.socket() as s:  # accepts, never answers
            s.bind(("127.0.0.1", self.port))
            s.listen(8)
            self.boot()
            r = self.step(hook="tool.execute.before", event={"sessionID": "ses_1", "tool": "shell", "id": "a",
                                                            "input": {"command": "ls"}})
        self.assertIsNone(r.get("error"))
        self.assertLess(r["ms"], 4500)  # the session's start and the call, 2 s each at most


class DaemonRestart(Plugin):
    """A real daemon process: stopped mid-session, started again by the plugin itself."""

    def tearDown(self):
        daemon.stop()  # this test's HARNESS_HOME only
        super().tearDown()

    def test_the_plugin_restarts_it_and_the_session_continues(self):
        self.down()
        daemon.start()
        self.render(sys.executable)
        self.boot()
        self.context([])
        self.edit_and_run_check()
        daemon.stop()
        self.assertEqual(self.after(NOISY, "r2", command="pytest -v")["content"][0]["text"], NOISY)  # open, and revives
        for _ in range(250):
            if daemon.status()["port"] == self.port:
                break
            time.sleep(0.02)
        self.assertEqual(daemon.status()["port"], self.port)
        self.assertTrue(self.after(NOISY, "r3", command="pytest -v")["content"][0]["text"].startswith("[tokenReaper]"))
        (self.work / "t.py").write_text(FAILING)  # the new daemon never saw `start`: the gate still has the folder
        self.context([], prompt=SHIPPED)
        self.before("w2", "write", filePath=str(self.work / "t.py"))
        self.after("ok", "w2", "write", filePath=str(self.work / "t.py"))
        self.before("r4", command=CHECK)
        self.after("FAILED (failures=1)", "r4", command=CHECK)
        got = self.succeeded("evt_9")
        self.assertEqual(len(got), 1, got)
        log = (self.hh / "sessions" / "opencode" / "ses_1" / "events.jsonl").read_text()
        self.assertEqual(log.count('"type": "stop"'), 1)


class Install(Home):
    def snapshot(self):
        return {str(p.relative_to(Path(self.tmp.name).resolve())): (p.read_bytes(), p.stat().st_mode & 0o7777) if p.is_file() else "dir"
                for d in (self.cfg, self.user) for p in [d, *d.rglob("*")] if p.exists()}

    def test_round_trip_over_a_users_config(self):
        (self.cfg / "plugins").mkdir(parents=True)
        (self.cfg / "opencode.json").write_bytes(b'{ "model":"a/b" }')
        (self.cfg / "plugins" / "mine.ts").write_bytes(b"export default {}\n")
        before = self.snapshot()
        self.assertEqual(install.detect(), ["opencode"])
        self.assertEqual(install.install("opencode")["state"], "installed")
        f = self.cfg / "plugins" / "tokenreaper.ts"
        self.assertEqual(f.stat().st_mode & 0o7777, 0o600)
        self.assertNotIn("{{", f.read_text())
        self.assertIn("/api/hook/opencode", f.read_text())
        self.assertEqual(install.install("opencode")["state"], "kept")
        install.uninstall("opencode")
        self.assertEqual(self.snapshot(), before)

    def test_round_trip_from_nothing_and_after_an_edit(self):
        before = self.snapshot()
        install.install("opencode")
        with (self.cfg / "plugins" / "tokenreaper.ts").open("a") as f:
            f.write("// edited\n")
        install.uninstall("opencode")
        self.assertEqual(self.snapshot(), before)

    def test_a_file_already_at_our_path_comes_back_with_its_mode(self):
        (self.cfg / "plugins").mkdir(parents=True)
        f = self.cfg / "plugins" / "tokenreaper.ts"
        f.write_bytes(b"theirs")
        f.chmod(0o640)
        before = self.snapshot()
        install.install("opencode")
        install.uninstall("opencode")
        self.assertEqual(self.snapshot(), before)

    def test_on_and_off_through_the_cli(self):
        with um.patch.object(reaper, "start_daemon", return_value={}), um.patch.object(reaper, "stop_daemon"):
            for mode in ("on", "lite"):
                reaper.main([mode], out=io.StringIO(), env={}, tty=False)
                self.assertFalse((self.cfg / "plugins").exists(), "opencode not detected: nothing is made")
            self.cfg.mkdir()
            before = self.snapshot()
            reaper.main(["on"], out=io.StringIO(), env={}, tty=False)
            self.assertTrue((self.cfg / "plugins" / "tokenreaper.ts").is_file())
            reaper.main(["off"], out=io.StringIO(), env={}, tty=False)
            self.assertEqual(self.snapshot(), before)
        netguard.uninstall()


class Slim(Home):
    def test_opencode_start_up_load_is_measured(self):
        self.cfg.mkdir()
        (self.cfg / "AGENTS.md").write_text("y" * 8000)
        (self.cfg / "opencode.jsonc").write_text(
            '{\n // servers\n "mcp": {"servers": {"jira": {"type": "local", "url": "http://x//y"},},},\n'
            ' "plugins": ["a", "b"],\n}\n')
        before = (self.cfg / "opencode.jsonc").read_bytes()
        d = reaper.slim_data(str(self.work))
        self.assertEqual((d["context_tokens"], d["mcp_servers"], d["plugins_enabled"]), (2000, ["jira"], 2))
        self.assertTrue(any("AGENTS.md loads 2.0k" in c for c in d["cuts"]), d["cuts"])
        self.assertEqual((self.cfg / "opencode.jsonc").read_bytes(), before)


def tearDownModule():
    netguard.uninstall()


if __name__ == "__main__":
    unittest.main()
