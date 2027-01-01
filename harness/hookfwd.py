"""Hook forwarder: a command hook that hands the host's hook JSON (stdin) to the daemon and prints its answer.

Used where Python start-up is acceptable: SessionStart of Claude Code, Codex and Gemini CLI (their other events use the
light `harness/hookfwd.sh`, or this when bash and curl are missing). With `--start` it starts the daemon lazily. No hook payload names the host's version,
so SessionStart gets it from the package the host's command belongs to (the command itself is never run).

    python3 -m harness.hookfwd <host> [--start]

Fail open, always: any error, a missing daemon or a slow one prints nothing and exits 0 within TIMEOUT, so the host runs
unchanged. `env` is dropped before sending; nothing is logged. Loopback only (netguard). An answer without the daemon's
proof header came from another process on its port and is dropped."""
import hashlib
import hmac
import http.client
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

TIMEOUT = 1.5  # seconds per request; the hooks themselves are registered with timeout 2
STOP_TIMEOUT = 115  # Stop / SubagentStop: the daemon runs the session's check (hostgate.STOP_BUDGET); hooks timeout 120
STOPS = ("Stop", "SubagentStop", "AfterAgent")
START_WAIT = 1.2
PROBE_TIMEOUT = 2.0  # before a Stop's long wait; START_PROBE at SessionStart, whose whole run is 1.8 s
START_PROBE = 0.8
STALL_FOR = 300  # seconds the hooks skip after one went unanswered (hookfwd.sh keeps the same mark)
TOKEN_HEADER = "X-TokenReaper-Token"
PROOF_HEADER = "X-Reaper-Answer"
PACKAGES = {"claude-code": ("claude", "@anthropic-ai/claude-code"), "codex": ("codex", "@openai/codex"),
            "gemini": ("gemini", "@google/gemini-cli")}


def _home():
    return Path(os.environ.get("HARNESS_HOME") or Path.home() / ".harness")


def _read(name):
    try:
        return (_home() / name).read_text().strip() or None
    except OSError:
        return None


def target():
    """(port, hook token) from the daemon's files, else None. None too when it is not alive: another program can have its port."""
    port, tok = _read("tetherd.port"), _read("tetherd.hook")
    try:
        os.kill(int(_read("tetherd.pid") or ""), 0)
        return (int(port), tok) if port and tok else None
    except (ValueError, OSError, OverflowError):
        return None


def host_version(host):
    """The version of the host whose command is on PATH: the native installer's `versions/X.Y.Z` in its real path, or the
    package.json of the npm package it is in. None when neither says. Runs nothing."""
    command, package = PACKAGES.get(host, (None, None))
    exe = command and shutil.which(command)
    if not exe:
        return None
    real = os.path.realpath(exe)
    if m := re.search(r"/versions/(\d+\.\d+\.\d+[\w.-]*)(?:/|$)", real):
        return m[1]
    d = os.path.dirname(real)
    for _ in range(5):
        try:
            with open(os.path.join(d, "package.json"), "rb") as f:
                got = json.loads(f.read(1_000_000))
            if got.get("name") == package:
                return got["version"] if isinstance(got.get("version"), str) else None
        except (OSError, ValueError, AttributeError, RecursionError):
            pass
        d = os.path.dirname(d)
    return None


def _proven(r):
    full = _read("tetherd.token")
    return bool(full) and hmac.compare_digest(hmac.new(full.encode(), b"answer", hashlib.sha256).hexdigest().encode(),
                                              (r.getheader(PROOF_HEADER) or "").encode())


def post(port, token, path, body, timeout=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT if timeout is None else timeout)
    try:
        c.request("POST", path, json.dumps(body), {TOKEN_HEADER: token, "Content-Type": "application/json"})
        r = c.getresponse()
        data = r.read()
        if r.status != 200 or not _proven(r):
            _stall(0 if r.status != 200 else STALL_FOR)
            return {}
        out = json.loads(data or b"{}")
        return out if isinstance(out, dict) else {}
    finally:
        c.close()


def probe(port, token, timeout):
    """"ok" when the daemon answers an empty event and proves itself, "refused" when nothing listens, else "bad"."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("POST", "/api/hook/codex", "{}", {TOKEN_HEADER: token, "Content-Type": "application/json"})
        r = c.getresponse()
        r.read()
        return "ok" if r.status == 200 and _proven(r) else "bad"
    except ConnectionRefusedError:
        return "refused"
    except (OSError, http.client.HTTPException):
        return "bad"
    finally:
        c.close()


def _stall(seconds=STALL_FOR):
    """Skip the hooks for `seconds`; 0: suspect, the next one sends an empty event first."""
    try:
        (_home() / "tetherd.stalled").write_text("%d\n" % (time.time() + seconds if seconds else 0))
    except OSError:
        pass


def _stalled():
    try:
        return 0 < float(_read("tetherd.stalled") or 0) - time.time() <= STALL_FOR  # more: the clock was set back
    except ValueError:
        return False


def _deadline(seconds):
    """This process is gone `seconds` from now whatever holds it (a daemon that sends one byte at a time resets a socket
    timeout for ever)."""
    t = threading.Timer(seconds, os._exit, (0,))
    t.daemon = True
    t.start()


def run(host, start, stdin, stdout, own=False):
    from . import netguard
    netguard.install()
    raw = stdin.read(2_000_000)
    payload = json.loads(raw) if raw.strip() else {}
    if not isinstance(payload, dict):
        return 0
    payload.pop("env", None)
    if own:
        _deadline(STOP_TIMEOUT if payload.get("hook_event_name") in STOPS else 1.8)
    name = payload.get("hook_event_name")
    first, stop = name == "SessionStart", name in STOPS
    if first:
        payload["host_version"] = host_version(host)
    elif _stalled():
        return 0
    t = target()
    if first or stop or _read("tetherd.stalled"):  # a hung daemon or another program on its port is found before anything waits on it
        got = probe(*t, PROBE_TIMEOUT if stop else START_PROBE) if t else "refused"
        if got == "refused" and start:  # none yet, or one that died and left its port file
            from . import daemon  # only on SessionStart: keep every other hook light
            try:
                daemon.start(wait=START_WAIT)
            except RuntimeError:
                return 0
            t = target()
        elif got != "ok":
            if got == "bad":
                _stall()
            return 0
        else:
            (_home() / "tetherd.stalled").unlink(missing_ok=True)
    if t is None:
        return 0
    try:
        out = post(t[0], t[1], "/api/hook/" + host, payload, STOP_TIMEOUT if stop else None)
    except TimeoutError:
        _stall(0)
        return 0
    if out:
        stdout.write(json.dumps(out))
        stdout.flush()
    return 0


def safe(fn):
    """Fail open: whatever goes wrong, exit 0 with no output."""
    try:
        return fn()
    except BaseException:  # noqa: BLE001 - a hook must never fail the host, not even on KeyboardInterrupt
        return 0


def main(argv=None, stdin=None, stdout=None, own=False):
    argv = sys.argv[1:] if argv is None else argv
    host = argv[0] if argv and not argv[0].startswith("-") else "claude-code"
    return safe(lambda: run(host, "--start" in argv, stdin or sys.stdin, stdout or sys.stdout, own))


if __name__ == "__main__":
    sys.exit(main(own=True))
