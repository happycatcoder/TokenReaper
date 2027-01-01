"""The budgets, against a real daemon process on loopback: hook round trip per host,
idle memory, memory per session. (Fail open within 2 s is in test_reaper_gemini, test_reaper_hooks and test_reaper_gate.)"""
import http.client
import json
import os
import re
import sys
import tempfile
import time
import unittest
import unittest.mock as um
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))
from harness import daemon, hostgate, netguard  # noqa: E402
from test_reaper_matrix import HOSTS, NOISY, Talk  # noqa: E402

SLOW = 10 if os.environ.get("REAPER_SLOW_MACHINE") == "1" else 1  # widens the millisecond limits, for a loaded machine


class Budgets(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = um.patch.dict(os.environ, {"HARNESS_HOME": self.tmp.name + "/hh"})
        self.env.start()
        d = daemon.start(port=0, wait=20)
        self.port, self.pid, self.tok = d["port"], d["pid"], daemon.ensure_hook_token()

    def tearDown(self):
        daemon.stop()
        self.env.stop()
        self.tmp.cleanup()

    def rss(self):
        """The daemon's resident memory in MB."""
        status = Path("/proc/%d/status" % self.pid)  # Linux: an image may have no `ps`
        if status.exists():
            return int(re.search(r"VmRSS:\s*(\d+)", status.read_text())[1]) / 1024
        with os.popen("ps -o rss= -p %d" % self.pid) as p:
            return int(p.read()) / 1024

    def post(self, host, payload):
        t = time.perf_counter()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request("POST", "/api/hook/" + host, json.dumps(payload),
                  {"Content-Type": "application/json", daemon.TOKEN_HEADER: self.tok})
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 200)
        return time.perf_counter() - t

    def test_round_trip_and_idle_memory(self):
        self.assertLessEqual(self.rss(), 80)
        for h in HOSTS:
            t, times = Talk(h, "b-" + h, self.tmp.name), []
            self.post(h, t.start())
            for i in range(100):
                times += [self.post(h, t.before("ls %d" % i, "c%d" % i)), self.post(h, t.after("ls %d" % i, "a.py\n", "c%d" % i)),
                          self.post(h, t.after("pytest -v", NOISY, "d%d" % i))]
            times.sort()
            self.assertLessEqual((times[150] * 1000, times[297] * 1000), (5 * SLOW, 25 * SLOW), h)
            self.assertLessEqual(times[297] * 1000, 25 * SLOW, h)

    def test_memory_per_session(self):
        t = Talk("codex", "warm", self.tmp.name)
        self.post("codex", t.start())
        self.post("codex", t.after("pytest -v", NOISY))
        before, n = self.rss(), 8
        for k in range(n):  # long sessions whose every output is a table of numbers: the most the advisors keep
            t = Talk("codex", "m%d" % k, self.tmp.name)
            self.post("codex", t.start())
            for i in range(110):
                c, out = "python3 work_%d.py --x %d" % (i % 40, i), "".join("step %d value %d.%d of run %d\n" % (j, i, j, k) for j in range(200))
                self.post("codex", t.before(c, "i%d" % i))
                self.post("codex", t.after(c, out, "i%d" % i))
        self.assertLessEqual((self.rss() - before) / n, 5)

    def test_what_a_session_keeps_is_bounded(self):
        s = daemon.Session("codex", "x")
        self.assertEqual(s.memory.families, daemon.FAMILIES)
        s.memory.families = 50
        for i in range(300):
            s.event({"type": "tool_call", "id": str(i), "name": "shell", "arguments": json.dumps({"command": "./w%d --a" % i})})
            s.event({"type": "tool_result", "id": str(i), "name": "shell", "content": "n%d 1.5\nm%d 2.5\nscore %d.5" % (i, i, i)})
        o = s.observer
        self.assertLessEqual(max(len(o.recs), len(o.runs)), daemon.OBSERVED[0])
        self.assertLessEqual(len(o.series), 4 * daemon.OBSERVED[0])
        self.assertLessEqual(len(s.memory.res), daemon.RESULTS)
        self.assertEqual(len(s.memory.fams), 50)
        ex = um.Mock(run=lambda *a: (1, "x" * 20000, ""))
        g = hostgate.HostGate(self.tmp.name, ex)
        for _ in range(9):
            g.crun("pytest", "declared")
        self.assertEqual([len(r["out"]) for r in g.cruns["pytest"]], [0] * 7 + [20000] * 2)


class Idle(unittest.TestCase):
    def test_a_session_idle_for_long_is_dropped_and_read_back(self):
        with tempfile.TemporaryDirectory() as d, um.patch.dict(os.environ, {"HARNESS_HOME": d}):
            D, t = daemon.Daemon(daemon.no_decision), Talk("gemini", "old", d)
            D.hook("gemini", t.start())
            D.sessions[("gemini", "old")].seen -= daemon.LIVE_FOR + 1
            D.hook("codex", Talk("codex", "new", d).start())
            self.assertEqual(list(D.sessions), [("codex", "new")])
            self.assertEqual(D.hook("gemini", t.after("pytest -v", NOISY))["decision"], "deny")  # its version is known again


def tearDownModule():
    netguard.uninstall()


if __name__ == "__main__":
    unittest.main()
