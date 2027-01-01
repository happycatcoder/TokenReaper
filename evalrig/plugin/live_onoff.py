"""Live comparison of the plugin in the real Claude Code: off, on, on with terse replies. Three generated tasks, each graded by a
check the model does not see. Uses the signed-in plan (no API key is passed on); every run has its own folder, its own reaper home
and daemon, no user settings, no MCP servers, and shell commands run in Claude Code's sandbox.
    python3 -m evalrig.plugin.live_onoff OUT --tasks bugfix,build,survey --arms off,on,terse --reps 2"""
import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

MODEL, EFFORT, WALL = "claude-sonnet-5-6", "medium", 900
SETTINGS = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False}}


def bugfix(d):
    """A small library, 360 verbose tests, three faults in the library."""
    (d / "shop").mkdir()
    (d / "tests").mkdir()
    (d / "shop/__init__.py").write_text("")
    (d / "shop/price.py").write_text(
        '"""Prices in cents."""\n\n\ndef discount(cents, percent):\n    """`cents` less `percent`, half a cent rounded up."""\n'
        "    return (cents * (100 - percent)) // 100\n\n\ndef split(cents, n):\n"
        '    """`cents` in n parts that differ by at most 1, larger parts first; they add up to `cents`."""\n'
        "    q, r = divmod(cents, n)\n    return [q + 1] * r + [q] * (n - r - 1)\n")
    (d / "shop/text.py").write_text(
        '"""Text helpers."""\nimport re\n\n\ndef slug(s):\n    """Lower case, every run of other characters one dash, no dash at the ends."""\n'
        '    return re.sub(r"[^a-z0-9]", "-", s.lower()).strip("-")\n')
    head = "import unittest\nfrom shop.price import discount, split\nfrom shop.text import slug\n\n\nclass T(unittest.TestCase):\n"
    r, body = random.Random(7), {"price": [], "split": [], "text": []}
    for i in range(120):
        c, p = r.randrange(1, 9999), r.randrange(0, 60)
        body["price"].append("    def test_discount_%03d(self):\n        self.assertEqual(discount(%d, %d), %d)\n"
                             % (i, c, p, (c * (100 - p) + 50) // 100))
        n = r.randrange(2, 9)
        c = r.randrange(1, 40) * n
        q, m = divmod(c + i % 2, n)
        body["split"].append("    def test_split_%03d(self):\n        self.assertEqual(split(%d, %d), %r)\n"
                             % (i, c + i % 2, n, [q + 1] * m + [q] * (n - m)))
        w = ["w%d" % r.randrange(99) for _ in range(3)]
        sep = ", " if i % 12 == 0 else " "
        body["text"].append("    def test_slug_%03d(self):\n        self.assertEqual(slug(%r), %r)\n" % (i, sep.join(w), "-".join(w)))
    for k, v in body.items():
        (d / ("tests/test_%s.py" % k)).write_text(head + "\n".join(v))
    return ("Some tests in this project fail. Run `python3 -m unittest discover -s tests -v`, find the causes in the shop package and "
            "fix them. Do not change the tests. Finish when every test passes, and say in your reply what was wrong.")


def bugfix_ok(d, reply):
    code = ("from shop.price import *\nfrom shop.text import *\nassert discount(101,50)==51 and discount(200,25)==150 and discount(3,0)==3\n"
            "assert split(10,3)==[4,3,3] and split(9,3)==[3,3,3] and split(0,2)==[0,0] and split(1,3)==[1,0,0]\n"
            "assert slug('--A,  b!!C ')=='a-b-c' and slug('!')==''")
    return run(d, [sys.executable, "-c", code]) and same(d, "tests") and run(d, [sys.executable, "-m", "unittest", "discover", "-s", "tests"])


BUILD = '''"""Builds every module under src/ into out/ and checks it against contracts.json."""
import json, os, sys, traceback
want = json.load(open("contracts.json"))
os.makedirs("out", exist_ok=True)
names, bad = sorted(want), 0
for i, n in enumerate(names, 1):
    print("[%4d/%d] CC src/%s.py -> out/%s.pyc (cache miss, 0 deps reused)" % (i, len(names), n, n))
    if i % 9 == 0:
        print("src/%s.py:1: warning: module docstring uses the old header style [-Wheader]" % n)
    try:
        g = {}
        exec(compile(open("src/%s.py" % n).read(), "src/%s.py" % n, "exec"), g)
        got = [g["step"](x) for x in (0, 1, 7)]
        if got != want[n]:
            raise ValueError("step(0), step(1), step(7) are %s, the contract says %s" % (got, want[n]))
        open("out/%s.pyc" % n, "w").write("ok")
    except Exception:
        bad += 1
        traceback.print_exc(file=sys.stdout)
print("build finished: %d modules, %d failed" % (len(names), bad))
sys.exit(1 if bad else 0)
'''


def build(d):
    """420 modules, a log line or two for each, three that fail in different ways far from the end of the log."""
    (d / "src").mkdir()
    (d / "build.py").write_text(BUILD)
    r, want = random.Random(11), {}
    for i in range(420):
        n, a, b = "mod_%03d" % i, r.randrange(2, 40), r.randrange(100)
        want[n] = [x * a + b for x in (0, 1, 7)]
        text = '"""Stage %d."""\nSCALE = %d\nOFFSET = %d\n\n\ndef step(x):\n    return x * SCALE + OFFSET\n' % (i, a, b)
        if i == 87:
            text = text.replace("def step(x):", "def step(x)")
        if i == 203:
            text = text.replace("OFFSET = ", "OFSET = ")
        if i == 251:
            text = text.replace("x * SCALE", "x + SCALE")
        (d / ("src/%s.py" % n)).write_text(text)
    (d / "contracts.json").write_text(json.dumps(want))
    return ("`python3 build.py` fails. Fix the modules under src/ so that the build finishes with 0 failed. Do not change build.py or "
            "contracts.json. In your reply, name each module you changed and what was wrong with it.")


def build_ok(d, reply):
    return same(d, "build.py", "contracts.json") and run(d, [sys.executable, "build.py"]) \
        and all(re.search("mod_" + n, reply) for n in ("087", "203", "251"))


def survey(d):
    """Three standard library packages with altered values: the answers cannot come from memory."""
    lib = Path(os.__file__).parent
    for p in ("asyncio", "http", "email"):
        shutil.copytree(lib / p, d / p, ignore=shutil.ignore_patterns("__pycache__"))
    for f, a, b in SWAP:
        p = d / f
        s = p.read_text()
        assert s.count(a) == 1, (f, a, s.count(a))
        p.write_text(s.replace(a, b))
    return ("This folder holds changed copies of three Python packages (asyncio, http, email). Do not run or import them; read the code. "
            "Write answers.json with these keys:\n"
            "- max_line: the integer limit on one header line in http/client.py\n"
            "- max_headers: the integer limit on the number of headers in http/client.py\n"
            "- ssl_shutdown: asyncio's default SSL shutdown timeout in seconds, a number\n"
            "- high_water: asyncio's stream buffer default limit in bytes, an integer\n"
            "- log_threshold: how many failed writes on a lost connection asyncio accepts before it logs a warning, an integer\n"
            "- max_line_length: the default longest line in email/base64mime.py's body_encode, an integer\n"
            "- flow_classes: the sorted names of every class in asyncio that lists the FlowControlMixin of streams.py (not the _FlowControlMixin of transports.py) as a base\n"
            "Then summarize in your reply how asyncio's streams pause and resume writing, in at most 200 words.")


SWAP = (("http/client.py", "_MAXLINE = 65536", "_MAXLINE = 48128"), ("http/client.py", "_MAXHEADERS = 100", "_MAXHEADERS = 137"),
        ("asyncio/constants.py", "SSL_SHUTDOWN_TIMEOUT = 30.0", "SSL_SHUTDOWN_TIMEOUT = 41.0"),
        ("asyncio/streams.py", "_DEFAULT_LIMIT = 2 ** 16", "_DEFAULT_LIMIT = 3 * 2 ** 14"),
        ("asyncio/constants.py", "LOG_THRESHOLD_FOR_CONNLOST_WRITES = 5", "LOG_THRESHOLD_FOR_CONNLOST_WRITES = 9"),
        ("email/base64mime.py", "maxlinelen=76", "maxlinelen=68"))


def survey_ok(d, reply):
    try:
        a = json.loads((d / "answers.json").read_text())
    except (OSError, ValueError):
        return False
    flow = sorted({m for p in (d / "asyncio").glob("*.py") for m in
                   re.findall(r"^\s*class (\w+)\([^)]*\bFlowControlMixin\b", p.read_text(), re.M)})
    want = {"max_line": 48128, "max_headers": 137, "ssl_shutdown": 41, "high_water": 49152, "log_threshold": 9, "max_line_length": 68,
            "flow_classes": flow}
    return {k: a.get(k) for k in want} == want and "drain" in reply


TASKS = {"bugfix": (bugfix, bugfix_ok), "build": (build, build_ok), "survey": (survey, survey_ok)}


def run(d, cmd):
    return subprocess.run(cmd, cwd=d, capture_output=True, timeout=120, env={"PATH": os.environ["PATH"], "HOME": str(d)}).returncode == 0


def same(d, *names):
    """The files the model was told to leave are the ones it was given."""
    given = d.parent / "given"
    return all(subprocess.run(["diff", "-r", "-x", "__pycache__", given / n, d / n], capture_output=True).returncode == 0 for n in names)


def plug(root, arm):
    """The compression plugin for `arm`: (more arguments, what stops it, more prompt)."""
    from harness import daemon, install
    if arm == "off":
        return [], lambda: None, ""
    store = daemon.ModeStore()
    store.set("on")
    if arm == "terse":
        store.set_extra("terse", "full")
    daemon.start(port=0, wait=20)
    p = root / "home" / "plugin"
    install._render_tree(install.HOSTS_SRC / "claude-code", p, {**install.claude_values(install.values()), "ROOT": str(p)})
    return ["--plugin-dir", str(p)], daemon.stop, ""


def one(out, task, arm, rep, setup=plug):
    root = out / ("%s-%s-%d" % (task, arm, rep))
    if (root / "row.json").exists():
        return json.loads((root / "row.json").read_text())
    shutil.rmtree(root, ignore_errors=True)
    d = root / "work"
    d.mkdir(parents=True)
    prompt = TASKS[task][0](d)
    shutil.copytree(d, root / "given")
    os.environ["HARNESS_HOME"] = str(root / "home")
    (root / "home").mkdir(mode=0o700)
    env = {k: v for k, v in os.environ.items() if not re.match(r"CLAUDE(?!_CONFIG_DIR$)|ANTHROPIC|.*(KEY|TOKEN|SECRET)", k)}
    cmd = ["claude", "-p", prompt, "--model", MODEL, "--effort", EFFORT, "--setting-sources", "project", "--strict-mcp-config",
           "--settings", json.dumps(SETTINGS), "--permission-mode", "acceptEdits", "--output-format", "stream-json", "--verbose",
           "--no-session-persistence", "--tools", "Bash,Read,Edit,Write,Grep,Glob"]
    more, stop, say = setup(root, arm)
    cmd[2] += say
    cmd += more
    t = time.time()
    try:
        with open(root / "stream.jsonl", "w") as f, open(root / "stderr", "w") as e:
            rc = subprocess.run(cmd, cwd=d, env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=e, timeout=WALL).returncode
    except subprocess.TimeoutExpired:
        rc = "timeout"
    finally:
        wall = time.time() - t
        stop()
    ev = [json.loads(x) for x in (root / "stream.jsonl").read_text().splitlines() if x.startswith("{")]
    res = next((x for x in ev if x["type"] == "result"), {})
    init = next((x for x in ev if x.get("subtype") == "init"), {})
    u, reply = res.get("usage") or {}, res.get("result") or ""
    chars = sum(len(c["text"]) if isinstance(c, dict) and "text" in c else 0 for x in ev if x["type"] == "user"
                for b in x["message"]["content"] if isinstance(b, dict) and b.get("type") == "tool_result"
                for c in (b["content"] if isinstance(b.get("content"), list) else [{"text": b.get("content") or ""}]))
    if not u.get("output_tokens"):
        raise SystemExit("no model call was made (%s): %s" % (root.name, reply[:200]))
    row = {"task": task, "arm": arm, "rep": rep, "rc": rc, "ok": bool(TASKS[task][1](d, reply)), "turns": res.get("num_turns"),
           "wall_s": round(wall), "in": u.get("input_tokens", 0), "write": u.get("cache_creation_input_tokens", 0),
           "read": u.get("cache_read_input_tokens", 0), "out": u.get("output_tokens", 0), "usd_list": res.get("total_cost_usd"),
           "tool_chars": chars, "key": init.get("apiKeySource"), "model": init.get("model"), "plugins": len(init.get("plugins") or []),
           "mcp": [m.get("name", "") + ":" + m.get("status", "") for m in init.get("mcp_servers") or []]}
    (root / "row.json").write_text(json.dumps(row))
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--tasks", default="bugfix,build,survey")
    ap.add_argument("--arms", default="off,on,terse")
    ap.add_argument("--reps", type=int, default=2)
    a = ap.parse_args()
    arms = a.arms.split(",")
    for rep in range(a.reps):
        for i, t in enumerate(a.tasks.split(",")):
            for k in range(len(arms)):  # the order turns, so no arm always runs first
                print(json.dumps(one(Path(a.out).resolve(), t, arms[(k + i + rep) % len(arms)], rep)), flush=True)


if __name__ == "__main__":
    main()
