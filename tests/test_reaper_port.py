"""One source decides the daemon's port: `reaper on` must start the daemon where the installed hooks post."""
import io
import json
import os
import re
import socket
import sys
import tempfile
import unittest
import unittest.mock as um
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from harness import daemon, netguard, reaper  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Port(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / "home" / ".codex").mkdir(parents=True)
        self.hooks = t / "home" / ".codex" / "hooks.json"
        self.port = free_port()
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "OPENCODE_CONFIG_DIR", "XDG_CONFIG_HOME")}
        env.update(HOME=str(t / "home"), HARNESS_HOME=str(t / "hh"), PATH=str(t / "nobin"), TETHERD_PORT=str(self.port))
        self.env = um.patch.dict(os.environ, env, clear=True)
        self.env.start()

    def tearDown(self):
        daemon.stop()  # only the daemon this test's HARNESS_HOME owns
        netguard.uninstall()
        self.env.stop()
        self.tmp.cleanup()

    def hook_ports(self):
        cmds = [h["command"] for es in json.loads(self.hooks.read_text())["hooks"].values() for e in es for h in e["hooks"]]
        return {int(m) for c in cmds for m in re.findall(r"hookfwd\.sh'? (\d+)|127\.0\.0\.1:(\d+)", c) for m in m if m}

    def test_the_server_starts_without_asking_for_this_machines_name(self):
        with um.patch.object(socket, "getfqdn", side_effect=AssertionError("asked")):
            srv = daemon.make_server(0, root=tempfile.gettempdir())
        srv.server_close()

    def test_on_starts_the_daemon_on_the_hooks_port(self):
        reaper.main(["on"], out=io.StringIO(), env={}, tty=False)
        self.assertEqual(self.hook_ports(), {self.port})
        self.assertEqual(daemon.status()["port"], self.port)
        # a hook's own lazy start (no TETHERD_PORT in the host's environment) uses the installed hooks' port
        daemon.stop()
        del os.environ["TETHERD_PORT"]
        self.assertEqual(daemon.start()["port"], self.port)

    def test_a_port_another_program_holds(self):
        reaper.main(["on"], out=io.StringIO(), env={}, tty=False)
        daemon.stop()
        (self.hooks.parent.parent / ".claude").mkdir()
        with socket.socket() as other:
            other.bind(("127.0.0.1", self.port))
            other.listen()
            out = io.StringIO()
            reaper.main(["on", "claude"], out=out, env={}, tty=False)  # one CLI named: the other one's hooks move too
        port = daemon.status()["port"]
        self.assertNotIn(port, (None, self.port))
        self.assertIn("127.0.0.1:%d" % port, out.getvalue())
        self.assertEqual(self.hook_ports(), {port})
        daemon.stop()
        del os.environ["TETHERD_PORT"]
        self.assertEqual(daemon.start()["port"], port)


if __name__ == "__main__":
    unittest.main()
