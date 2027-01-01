"""tetherd: the per-user tokenReaper daemon. Standard library only, 127.0.0.1 only.

On top of `harness/web.py` (request handler with the Origin/Host checks, run list, event stream):
- a per-user token file `$HARNESS_HOME/tetherd.token` (0600) that every API call sends as `X-TokenReaper-Token`;
  POSTs may come without an Origin (hooks do) but never from another origin;
- a second token `$HARNESS_HOME/tetherd.hook` (0600), the one written into the hosts' configs: it posts hook and ingest
  events and nothing else, and every hook answer carries a proof header only this daemon can make, so an answer from
  another process on its port is dropped by the forwarders;
- pidfile (`tetherd.pid`, held with an flock) and port file (`tetherd.port`) beside the token;
- `POST /api/ingest/{host}/{session}`: one normalized event (with `host` and `session`), appended to
  `$HARNESS_HOME/sessions/<host>/<session>/events.jsonl`, fed to the session's advisors; the answer is `{}` or
  `{"notes": [...], "decision": ...}`. Keys are redacted from the log. An event sent twice counts once; a session's
  events are fed in log order; after a restart the session is read back from the end of its log;
- mode store `$HARNESS_HOME/reaper.json` (`on|lite|off`, per-project override), `GET/POST /api/mode`;
- `GET /api/runs` lists host sessions beside the engine's runs (`host` field), `GET /api/sessions` only host sessions;
- `POST /api/hook/{host}`: a host's raw hook JSON (from the hosts' command hooks); the adapter
  (harness/adapters) normalizes it, the advisors see it, and the answer is that host's hook output (condensed tool
  output labelled `[tokenReaper]`, notes, a capped stop block of facts). `env` is dropped before anything sees it;
- `GET /api/hosts`, `POST /api/hosts {host, mode}`: the dashboard's host list, live sessions and savings; a host's mode;
- `GET /api/stats`: tokens saved today, rewrites, live sessions per host (`$HARNESS_HOME/reaper-stats.json`).

Fail open: an ingest whose handling raises answers `{}` (never a decision), logged without the event's text.

    python3 -m harness.daemon start|stop|status|serve [--port N]
"""
import argparse
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from collections import OrderedDict, deque
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.append(str(REPO))  # started by its path: the package itself
from harness import web as uis  # noqa: E402

try:
    import fcntl
except ImportError:  # Windows, where the daemon does not run (osdep.ONLY)
    fcntl = None
from harness import terse as terse_mod  # noqa: E402

ID_RE = uis.ID_RE
TOKEN_HEADER = "X-TokenReaper-Token"
PROOF_HEADER = "X-Reaper-Answer"
DEFAULT_PORT = 8789
MODES = ("on", "lite", "off")
LITE_KINDS = ("gate", "defect")  # the notes `lite` returns
MAX_INGEST = 1_000_000
ENDED = 8  # ended sessions kept for a resume
MAX_SESSIONS = 64  # live advisor states kept; the oldest is dropped and read back from its log when it speaks again
MAX_KEPT = 64_000_000  # bytes of file contents kept by all sessions; above it the oldest are dropped the same way
OBSERVED, RESULTS = (40, 100), 100  # per session: results (and rows of each) the observer keeps, results the memory keeps
FAMILIES = 1000  # result lines a session follows for repeats: at least its last 50 results (memory.SIG_LINES each)
BUSY_WAIT = 0.5  # seconds an event waits for its session's advisors (a stop's check may hold them for minutes)
DONE_MAX = 512  # ids of handled events kept per session
PROMPTS_TIME = 1.0  # seconds for finding the prompts in a session's whole log
RESUME_BYTES, RESUME_TIME = 1_000_000, 0.5  # what is read back of a session's log, and the time its advisors get for it


# ---------- files ----------

def home():
    return Path(os.environ.get("HARNESS_HOME") or Path.home() / ".harness")


def token_path():
    return home() / "tetherd.token"


def pid_path():
    return home() / "tetherd.pid"


def port_path():
    return home() / "tetherd.port"


def sessions_dir():
    return home() / "sessions"


def mode_path():
    return home() / "reaper.json"


def stats_path():
    return home() / "reaper-stats.json"


def hook_token_path():
    return home() / "tetherd.hook"


def _ensure(p):
    """The secret in `p`, made on first use (0600, created exclusively so two starts agree); a file readable by others is
    tightened."""
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if p.stat().st_mode & 0o077:
            os.chmod(p, 0o600)
        tok = p.read_text().strip()
        if tok:
            return tok
        fd = os.open(p, os.O_WRONLY | os.O_TRUNC)
    with os.fdopen(fd, "w") as f:
        tok = secrets.token_urlsafe(32)
        f.write(tok + "\n")
    return tok


def ensure_token():
    """The full token: the dashboard's and the shims'."""
    return _ensure(token_path())


def ensure_hook_token():
    """The token in the hosts' configs: it may post hook events, nothing else."""
    return _ensure(hook_token_path())


def proof(token):
    """The value of PROOF_HEADER: what only a process that reads the full token can answer with."""
    return hmac.new(token.encode(), b"answer", hashlib.sha256).hexdigest()


def read_token():
    try:
        return token_path().read_text().strip() or None
    except OSError:
        return None


def _write_atomic(path, text):
    """Replace `path` (0600: nothing this package writes is for other users)."""
    tmp = path.with_name(path.name + ".%d.%d.tmp" % (os.getpid(), threading.get_ident()))
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)  # a full disk: no partial file stays
        raise


def _append(path, obj):
    """One JSON line at the end of a 0600 log; a partial last line (a crash mid-write) is ended first."""
    with os.fdopen(os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600), "r+b", buffering=0) as f:
        end = f.seek(0, 2)
        cut = b"\n" if end and os.pread(f.fileno(), 1, end - 1) != b"\n" else b""
        f.write(cut + json.dumps(obj).encode() + b"\n")


def _private_dirs(d):
    """`$HARNESS_HOME/sessions/<host>/<session>`, each 0700 whatever the umask and the home folder's own mode."""
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    for x in (d.parent.parent, d.parent, d):
        x.mkdir(exist_ok=True, mode=0o700)


ORIG_MAX, ORIG_KEEP = 400_000, 50  # characters a saved output, files a session


def save_original(d, text):
    """The replaced output, redacted, 0600, in session folder `d`."""
    from . import policy
    text = policy.redact_stored(text)  # whole, before the cut: a shortened secret would no longer be seen as one
    if len(text) > ORIG_MAX:
        text = "%s\n[%d more characters not saved]\n" % (text[:ORIG_MAX], len(text) - ORIG_MAX)
    if not d.is_dir():
        _private_dirs(d)
    path = d / ("out-%s.txt" % hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:8])
    _write_atomic(path, text)
    old = sorted((p for p in d.glob("out-*.txt") if p != path), key=lambda p: p.stat().st_mtime_ns)
    for p in old[:max(0, len(old) - ORIG_KEEP + 1)]:
        p.unlink(missing_ok=True)
    return path


# ---------- mode store ----------

# the savings a user can turn off one by one; what reaper.json does not say is on
# terse: off, since 25 of 32 tasks were fixed with the note and 30 of 32 without
# window: Claude Code's compaction size, 0: its own. comments: a note beside a comment that defends what the task calls broken
# shell, mask: off beside another tool that condenses output or hides old results
EXTRAS = {"terse": "off", "cut": True, "window": 200_000, "recap": True, "recall": True, "peers": True, "comments": True,
          "shell": True, "mask": True}


def _extra_ok(key, v):
    if key == "terse":
        return v in ("off", *terse_mod.TERSE)
    return isinstance(v, bool) if key != "window" else type(v) is int and v >= 0


class ModeStore:
    """`reaper.json`: {"mode": on|lite|off, "projects": {real path: mode}, "hosts": {host: mode}}. Re-read only when the
    file changes."""

    def __init__(self):
        self.lock = threading.Lock()
        self._sig, self._d = None, {"mode": "on", "projects": {}, "hosts": {}}

    def load(self):
        p = mode_path()
        try:
            st = p.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return {"mode": "on", "projects": {}, "hosts": {}}
        if sig != self._sig:
            try:
                d = json.loads(p.read_text())
            except (OSError, ValueError, RecursionError):
                d = {}
            d = d if isinstance(d, dict) else {}
            pr, hs = (d.get(k) if isinstance(d.get(k), dict) else {} for k in ("projects", "hosts"))
            self._d = {**{k: d[k] for k in EXTRAS if k in d and _extra_ok(k, d[k])}, "mode": d.get("mode") if d.get("mode") in MODES else "on",
                       "projects": {k: v for k, v in pr.items() if isinstance(k, str) and v in MODES},
                       "hosts": {k: v for k, v in hs.items() if v in MODES}}
            self._sig = sig
        return self._d

    def mode_for(self, cwd=None, host=None):
        """The project's override (the nearest saved folder holding `cwd`), else the host's, else the global mode. A host
        that is off is off everywhere."""
        d = self.load()
        if d["hosts"].get(host) == "off":
            return "off"
        if cwd:
            real = os.path.realpath(cwd)
            best = max((k for k in d["projects"] if real == k or real.startswith(k.rstrip("/") + "/")), key=len, default=None)
            if best is not None:
                return d["projects"][best]
        return d["hosts"].get(host) or d["mode"]

    @staticmethod
    def team():
        """`reaper team` is on (install.team reads the same file; importing it here would load the installer into the daemon)."""
        try:
            d = json.loads((home() / "conductor.json").read_text())
        except (OSError, ValueError, RecursionError):
            return False
        return isinstance(d, dict) and d.get("team") is True and d.get("enabled") is True

    def extra(self, key):
        """The user's choice for one of EXTRAS, else its default."""
        return self.load().get(key, EXTRAS[key])

    def set_extra(self, key, value):
        if not _extra_ok(key, value):
            raise ValueError("bad value for " + key)
        with self.lock:
            self._write({**self.load(), key: value})

    def _write(self, d):
        home().mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_atomic(mode_path(), json.dumps(d, indent=1))
        self._sig = None

    def set(self, mode, project=None, host=None):
        """Global mode, or a project's or a host's override; `mode` None with either removes the override."""
        if mode is not None and mode not in MODES:
            raise ValueError("mode must be one of " + ", ".join(MODES))
        if project is not None and (not isinstance(project, str) or not os.path.isabs(project) or "\0" in project):
            raise ValueError("project must be an absolute folder path")
        if project is None and host is None and mode is None:
            raise ValueError("mode is required")
        with self.lock:
            d = json.loads(json.dumps(self.load()))
            if host is not None:
                d["hosts"].pop(host, None)
                if mode is not None:
                    d["hosts"][host] = mode
            elif project is None:
                d["mode"] = mode
            elif mode is None:
                d["projects"].pop(os.path.realpath(project), None)
            else:
                d["projects"][os.path.realpath(project)] = mode
            self._write(d)
        return self.load()


# Codex takes its first look at a command after 1 to 10 s and then spends a request, with the whole conversation, on each further look:
# 100 of 344 requests and 32 % of the input in nine Terminal-Bench runs, and 45 of the 53 plain looks found the command done (2026-12-25).
# Told at every start, Codex wrote a waiting loop around each quick command, twice the text: so only once a command was slow.
# Codex tells hooks of a command's end, never of the looks in between: after the end came eight looks too late. So also before a
# command of a kind that is usually slow; the note then stands in the chat when the first look returns.
SLOW = 10  # seconds
SLOW_KIND = re.compile(r"(?:^|[;&|(\n][ \t]*|\b(?:sudo|time|nohup|env|do|then|until|while)[ \t]+)(?:cargo\s+(?:\+\S+\s+)?(?:build|test|run|bench|clippy|install)|make\b|ninja\b|cmake\s+--build|"
                       r"(?:npm|pnpm|yarn)\s+(?:ci|i|install|add|test|run)\b|npx\s+playwright|pip3?\s+install|uv\s+(?:sync|pip|add)|docker\s+(?:build|compose|pull|run)|"
                       r"apt(?:-get)?\s+(?:-\S+\s+)*(?:install|update)|brew\s+install|go\s+(?:build|test)|mvn\b|\.?/?gradlew?\b|coqchk\b|sleep\s+[1-9]\d)")
WAIT_NOTE = ("Every request sends this whole conversation again, so spend none on waiting. For a command that may take longer than 10 s: "
             "yield_time_ms 30000 (it returns as soon as it is done); while its result has a session_id, call write_stdin with empty chars "
             "and yield_time_ms 60000 in the same script until exit_code is set. Start that script with "
             "// @exec: {\"yield_time_ms\": 600000}. Quick commands need none of this.")
# Characters of text for which `read_long` is named by itself: only where it was as right, cheaper and faster. With Codex at 480,000 a third of the cost and
# 90 against 165 s; at 197,000 it was not faster; at 1.3 million Codex left out a few more. Claude Code pays a quarter but waits longer at every size: no note.
READ_FROM, READ_TO = 300_000, 1_000_000
READ_NOTE = ("%s: %d characters. If the answer lies in what the text says and not in a word you can search for, neither read nor search it: "
             "%s. Cheap readers judge every section, what they mark is read again closely, and you get the passages that fit, each quote checked. Take `question` from the "
             "user word for word. `how`: what counts, as a test for one sentence, and at least eight indirect ways it can be worded without "
             "the obvious words; do not list what is out, name nothing the user did not rule out. What may fit comes back as doubtful and "
             "you decide.")
RECORDS_FROM = 15, 100_000  # texts, and characters in all
RECORDS_NOTE = ("%s: %d texts, %d characters. Do not read them all yourself. If the same facts are wanted from each of them, look at one or two, then %s: "
                "two cheap readers fill in a record per text, a third settles where they differ, and the records are written to a file in the form you ask for. `what` of a "
                "field is one sentence that says which value counts, with no word on how to calculate or format it; `file_as` names the field for the file name. If a word search or a script can pick it out, do that.")
TEXTS = (".md", ".markdown", ".txt", ".rst", ".html", ".htm", ".log", ".jsonl", ".csv", ".tsv")


def _texts(said, cwd):
    """{path: size} of the long-text files under `cwd` that `said` names, also through a folder it names."""
    root, out = os.path.realpath(cwd), {}
    for w in dict.fromkeys(re.findall(r"[\w./~-]*\w[\w./-]*", said)[:2000]):
        w = w.rstrip(".")
        if "/" not in w and "." not in w or w.startswith("-"):
            continue
        path = os.path.realpath(os.path.join(root, w))
        if path == root or not path.startswith(root + os.sep):
            continue
        if os.path.isdir(path):
            with os.scandir(path) as d:
                files = [e.path for _, e in zip(range(2000), d) if e.is_file()]
        else:
            files = [path]
        for f in files:
            if f.lower().endswith(TEXTS) and len(out) < 2000 and os.path.isfile(f):
                out[os.path.relpath(f, root)] = os.path.getsize(f)
    return out


def reading_note(found, size, many, codex):
    """What is said about the texts `found`: the tool for records when there are `many`, else the one for a question."""
    names = ", ".join(sorted(found)[:3]) + (" and %d more" % (len(found) - 3) if len(found) > 3 else "")
    if many:
        return RECORDS_NOTE % (names, len(found), size, "call tools.mcp__reaper__read_records({files, fields, file_as}), in one script that starts with "
                               '`// @exec: {"yield_time_ms": 900000}` and prints the result' if codex else
                               "call the team tool read_records(files, fields, file_as, out)")
    return READ_NOTE % (names, size, "call tools.mcp__reaper__read_long({files, question, how}) first, in one script that starts with "
                        '`// @exec: {"yield_time_ms": 900000}` and prints the result')


BATCH_NOTE = "Commands that do not depend on each other's output can be sent together in one reply."  # percall.PARDESC
# Codex, instead of BATCH_NOTE: 71 -> 40 requests and 30 % lower cost in a 12-part chat, 8 % on short hard tasks, all right.
# Its last sentence is there because with fewer requests Codex left out an edge check (an input exactly one block long). Asking for a test of
# every condition made short tasks 28 % dearer.
# Told from the start it made short tasks 4 % dearer and 9 % slower, so a chat gets it once it is long: at its second prompt or
# tenth command. At the fifth, ten short tasks were still 6 % dearer: they run 3 to 8 commands and were nearly done.
LONG = 10  # commands
RULES_NOTE = ("This chat is getting long, and each request sends all of it again. From here on do a whole step in one script: every command "
              "you already know you need, all pieces of a long file at once, an edit together with its check. Keep scripts plain: no loops, size "
              "checks or comments for what you already know. Send no request only to announce or to look again at something you already have. "
              "Save requests, never checks: where a limit or a size decides the result, test at it, one below and one above it.")


# ---------- advisors ----------

def _log(msg):
    """The daemon's own log (stderr, the log file when detached). Never the event's text: it may hold secrets."""
    try:
        sys.stderr.write("%s tetherd: %s\n" % (time.strftime("%H:%M:%S"), msg))
        sys.stderr.flush()
    except Exception:
        pass


def _where(exc):
    """Exception class and innermost frame only (the message can quote event text)."""
    tb = traceback.extract_tb(exc.__traceback__)
    f = tb[-1] if tb else None
    return "%s at %s:%s" % (type(exc).__name__, os.path.basename(f.filename) if f else "?", f.lineno if f else "?")


class Session:
    """One host session's advisors. Each is fed every event; an advisor that raises is switched off for the session
    (as the engine's `safe()` does) and the event still counts. Wired: verify.Verifier (state only: its defects come
    from verification points that run commands, loop-only), memory.RunMemory (repeat lines: same error, rerun),
    observe.Observer through observe.Feed (sweep note), think.Guard (underthinking nudge)."""

    def __init__(self, host, sid):
        from . import advise, memory, observe, recall, think, verify  # pure advisors; no agent import
        self.host, self.sid, self.lock = host, sid, threading.Lock()
        self.cwd, self.pending = None, []
        self.seen, self.stop_blocks = time.time(), 0
        self.prompts = set()  # digests of prompts already fed (a host that resends them on every request)
        self.version = None  # the host's version, as its SessionStart hook reported it
        # `order` (held briefly) makes the log and the queue one order; `lock` is held while advisors run
        self.order, self.queue, self.resumed = threading.Lock(), deque(), False
        self.told, self.asked, self.commands, self.since = set(), 0, 0, {}  # Codex: notes given, prompts, commands, call id -> its start
        self.long = set()  # texts `read_long` was named for
        self.begun = False  # the start's notes were given, or the session began before this daemon
        self.done, self.done_ids = deque(maxlen=DONE_MAX), set()
        self.verifier = verify.Verifier()
        self.memory = memory.RunMemory()
        self.memory.kept = RESULTS
        self.memory.families = FAMILIES
        self.observer = observe.Observer()
        self.observer.keep = OBSERVED
        self.feed = observe.Feed(self.observer)
        self.memory.same_result = True
        self.guard = think.Guard(measure="proxy", wording="host")  # hooks carry no thinking count
        self.guard.moments = []  # no plan moment: a plan reply cannot be told from a hook
        self.off = set()  # advisors switched off after an error
        self.toolkit = self._run("toolkit", advise.Toolkit)
        self.request, self.batch = 0, []  # the open request's calls: a request is the calls up to the first result
        self.shell, self.model, self.lite, self.replay = {}, None, False, False  # shell: call id -> command
        self.wrote, self.memory_call = set(), None  # files the session wrote; the command of the result being fed
        self.recall = recall.Log()

    def first(self, eid):
        """True the first time an event id is seen (always, without one)."""
        if not eid:
            return True
        if eid in self.done_ids:
            return False
        if len(self.done) == DONE_MAX:
            self.done_ids.discard(self.done[0])
        self.done.append(eid)
        self.done_ids.add(eid)
        return True

    def resume(self, log, gate=None):
        """Once per live state: read the session back from the first line and the last RESUME_BYTES of its log (a
        restarted daemon, or a state dropped for room). The facts come first, then the advisors get RESUME_TIME."""
        if self.resumed:
            return
        with self.order:
            if self.resumed:
                return
            self.resumed = True
            events = _tail(log)
            self.old_prompts = _prompts(log)
            self.begun = bool(self.old_prompts) or any(e.get("type") == "start" for e in events)
            for e in events:
                t = e.get("type")
                self.first(e.get("eid") if isinstance(e.get("eid"), str) else None)
                if t == "start":
                    self.cwd = e["cwd"] if isinstance(e.get("cwd"), str) else self.cwd
                    self.version = e.get("version")
                elif t == "stop_block" and isinstance(e.get("n"), int):
                    self.stop_blocks = e["n"]
                elif t == "told":
                    self.told.add(e.get("kind"))
                elif t == "prompt":
                    self.asked += 1
                    from .adapters import digest
                    self.prompts.add(digest(e.get("text")))
                elif t == "end":
                    self.stop_blocks = 0
            until = time.monotonic() + RESUME_TIME
            self.replay = True  # nothing is recorded twice
            for e in events:
                if time.monotonic() > until:
                    break
                if e.get("type") not in ("stop_block", "told"):
                    self.event(e)
                if gate:
                    gate(self, e)
            self.replay = False
            self.pending = []  # notes of events answered long ago

    def note(self, kind, text):
        if text:
            self.pending.append({"kind": kind, "text": str(text)})

    def _run(self, name, fn):
        if name in self.off:
            return None
        try:
            return fn()
        except Exception as exc:  # fail open: this advisor stops, the session goes on
            self.off.add(name)
            _log("advisor %s off for %s/%s: %s" % (name, self.host, self.sid, _where(exc)))
            return None

    def event(self, e):
        """One logged event. A `tool_result` gets `changed` (absolute paths the call wrote) for the gate."""
        from . import advise
        t = e.get("type")
        if t == "start":
            self.model = e.get("model") if isinstance(e.get("model"), str) else self.model
            if isinstance(e.get("cwd"), str):
                self.observer.root = self.observer.root or e["cwd"]
                self.cwd = self.cwd or e["cwd"]
        if t == "tool_call":
            e = self._run("think", lambda: self._call(e)) or e
        elif t == "tool_result":
            self._reply()
            self._run("observe", lambda: self._changes(e))
            e = self._run("observe", lambda: advise.result_view(e)) or e
            self._run("memory", lambda: self._repeat(e))  # judged before the result is fed (as the engine does)
        elif t in ("prompt", "stop", "end"):
            self.batch = []
        rec = self._all(e)
        self._run("recall", lambda: self.recall.feed(self, e))
        if t == "tool_result":
            self._run("think", lambda: self._failed(e))
            self._run("think", lambda: self.note("think", self.guard.take()))
            if rec:
                path = next(iter(rec.get("changed") or ()), "the deliverable")
                self._run("observe", lambda: self.note("observe", self.observer.sweep_note(rec, path)))
        if t == "end" and not self.replay and self.toolkit:
            self._run("lessons", self._record)

    def _all(self, e):
        """Feed one event to every advisor; the Observer's record of a shell result, else None."""
        self._run("memory", lambda: self.memory.feed(e))
        self._run("verify", lambda: self.verifier.event(e))
        rec = self._run("observe", lambda: self.feed.event(e))
        self._run("think", lambda: self.guard.event(e))
        if self.toolkit:
            self.toolkit.lite = self.lite
            if e.get("type") == "tool_result":
                for cause, text in self._run("toolkit", lambda: self.toolkit.attach(e, self.observer, rec)) or ():
                    self._offer(cause, text)
                    self._run("think", lambda: self.guard.event(
                        {"type": "toolkit", "step": "attach", "cause": cause, "text": text, "request": self.request}))
            self._run("toolkit", lambda: self.toolkit.signals.event(e))
            if e.get("type") == "tool_result":
                for cause, text in self._run("toolkit", lambda: self.toolkit.fire(self.observer, rec, home(), self.model)) or ():
                    self._offer(cause, text)
        return rec

    def _offer(self, cause, text):
        self.note("toolkit", text)

    def _record(self):
        self.toolkit.record(home(), str(sessions_dir() / self.host / self.sid), self.model)

    def _call(self, e):
        from . import advise
        if not self.batch:
            self.request += 1
            self._all({"type": "request", "request": self.request})
        if e.get("name") in ("write", "edit"):
            e = advise.edit_view(e)[0]
        elif e.get("name") == "shell":
            self.shell[e.get("id")] = advise.arguments(e).get("command")
        self.batch.append(e)
        return e

    def _reply(self):
        """The open batch is one reply of the model: judged by the underthinking guard."""
        calls, self.batch = self.batch, []
        if calls:
            self._run("think", lambda: self.guard.event({"type": "response", "message": {"content": "", "tool_calls": [
                {"function": {"name": c.get("name"), "arguments": c.get("arguments")}} for c in calls]}}))

    def _changes(self, e):
        """The `change` event an edit or a writing command stands for, fed before its result."""
        from . import advise
        c = self.memory.calls.get(e.get("id"))  # (name, arguments, request)
        if c is None:
            return
        name, a = c[0], c[1]
        if name in ("write", "edit"):
            m = advise.CODE.match(str(e.get("content") or ""))
            if e.get("failed") or m and m[1] != "0" or str(e.get("content") or "").startswith("error"):
                return
            paths, source = a.get("paths") or [a.get("path")], "tool"
        elif name == "shell":
            paths, source = advise.written(self.shell.pop(e.get("id"), None)), "shell"
        else:
            return
        paths = advise.changed([p for p in paths if isinstance(p, str)], self.cwd, scratch=source == "tool")
        if not paths:
            return
        e["changed"] = paths
        self.wrote.update(paths)
        self.feed.last_call = e.get("id")
        self.feed.event({"type": "accept", "need": sorted(self.wrote)})  # the deliverable: what the session wrote
        self._all({"type": "change", "cid": e.get("id"), "paths": paths, "source": source})

    def _failed(self, e):
        """A failed check is a decisive moment for the guard (only where the host gives an exit code)."""
        from . import memory
        c = self.memory_call
        if c and type(e.get("exit")) is int and e["exit"] != 0 and memory.parse_cmd(c)["check"]:
            self.guard.mark("check")

    def _repeat(self, e):
        from . import memory
        c = self.memory.calls.get(e.get("id"))
        self.memory_call = None
        if c is None:
            return
        cmd = self.memory_call = c[1].get("command") if c[0] == "shell" else None
        for x in self.memory.repeat(c[0], c[1], str(e.get("content", ""))):
            # an error line in a file or a search result is source text, not an error seen again
            if x.line and not (x.kind == "same_error" and memory.parse_cmd(str(cmd or ""))["viewish"]):
                self.note("memory", x.line)
                if x.kind == "same_result":
                    self.guard.event({"type": "memory_attach", "kind": [x.kind]})

    def drain(self):
        out, self.pending = self.pending, []
        return out


def _tail(log):
    """The events of a session log: its first line and those in its last RESUME_BYTES; [] without one."""
    try:
        with open(log, "rb") as f:
            head = f.readline(RESUME_BYTES)
            at = max(len(head), os.fstat(f.fileno()).st_size - RESUME_BYTES)
            f.seek(at)
            lines = f.read().split(b"\n")
    except OSError:
        return []
    out = []
    for x in [head] + (lines[1:] if at > len(head) else lines):
        try:
            e = json.loads(x)
        except (ValueError, RecursionError):
            continue
        if isinstance(e, dict) and isinstance(e.get("type"), str):
            out.append(e)
    return out


def _prompts(log):
    """The text of every prompt in a session log: "do not run" holds for the whole session. A log too long to read in
    PROMPTS_TIME counts as one that says it, since the part not read may."""
    out, until = [], time.monotonic() + PROMPTS_TIME
    try:
        with open(log, "rb") as f:
            for x in f:
                if time.monotonic() > until:
                    return out + ["Do not run anything."]
                if b'"type": "prompt"' in x:
                    try:
                        out.append(str(json.loads(x).get("text") or ""))
                    except (ValueError, AttributeError, RecursionError):
                        continue
    except OSError:
        pass
    return out


def no_decision(session, event):
    """A decision hook that never decides (tests, and a daemon built without the gate). Contract of a decision hook for
    a `stop` event: return {"facts": [str, ...]}, each a measured statement ("check `pytest -q` failed: 2 tests
    (test_a, test_b)"), never an order; the adapter drops imperative texts, caps the blocks at 3 per session and never
    blocks when the host says `stop_hook_active`."""
    return None


def gate_decision(session, event):
    """The default decision hook: the completion gate (harness/hostgate.py), loaded on first
    use. Fail open: any error, the import's included, is no decision."""
    try:
        from . import hostgate
    except Exception as exc:
        _log("gate unavailable: %s" % _where(exc))
        return None
    return hostgate.decide(session, event)


def gate_feed(session, event):
    """An event read back from the log, for the gate's state only: nothing is run."""
    try:
        from . import hostgate
        hostgate.feed(session, event)
    except Exception as exc:
        _log("gate state not read back: %s" % _where(exc))


LIVE_FOR = 1800  # a session with no hook for this long is not counted live
STATS_DAYS = 31


class Stats:
    """Tokens saved per day (chars / 4, the graph's estimate), rewrites, per host. Persisted on each rewrite."""

    def __init__(self):
        self.lock = threading.Lock()

    def _load(self):
        try:
            d = json.loads(stats_path().read_text())
        except (OSError, ValueError, RecursionError):
            d = {}
        return d if isinstance(d, dict) and isinstance(d.get("days"), dict) else {"days": {}}

    @staticmethod
    def of(host, sid):
        """One session's {saved_tokens, rewrites}, kept beside its log."""
        try:
            d = json.loads((sessions_dir() / host / sid / "saved.json").read_text())
            return {k: int(d[k]) for k in ("saved_tokens", "rewrites")}
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return {"saved_tokens": 0, "rewrites": 0}

    def add(self, host, saved_chars, sid=None):
        day = datetime.date.today().isoformat()
        with self.lock:
            d = self._load()
            t = d["days"].setdefault(day, {"saved_tokens": 0, "rewrites": 0, "hosts": {}})
            t["saved_tokens"] = int(t.get("saved_tokens", 0)) + max(0, saved_chars) // 4
            t["rewrites"] = int(t.get("rewrites", 0)) + 1
            h = t.setdefault("hosts", {})
            h[host] = int(h.get(host, 0)) + max(0, saved_chars) // 4
            for k in sorted(d["days"])[:-STATS_DAYS]:
                d["days"].pop(k, None)
            home().mkdir(parents=True, exist_ok=True, mode=0o700)
            _write_atomic(stats_path(), json.dumps(d))
            if sid is not None and (sessions_dir() / host / sid).is_dir():
                n = self.of(host, sid)
                _write_atomic(sessions_dir() / host / sid / "saved.json", json.dumps(
                    {"saved_tokens": n["saved_tokens"] + max(0, saved_chars) // 4, "rewrites": n["rewrites"] + 1}))

    def today(self):
        t = self._load()["days"].get(datetime.date.today().isoformat()) or {}
        return {"date": datetime.date.today().isoformat(), "saved_tokens": int(t.get("saved_tokens", 0)),
                "rewrites": int(t.get("rewrites", 0)), "hosts": dict(t.get("hosts") or {})}


class Daemon:
    def __init__(self, decide=gate_decision):
        self.modes = ModeStore()
        self.decide = decide
        self.sessions, self.ended = OrderedDict(), OrderedDict()  # (host, sid) -> Session
        self.lock = threading.Lock()
        self.cache = {}  # (host, sid) -> (sig, summarize_log result)
        self.stats = Stats()

    def session(self, host, sid):
        from . import hostchecks
        with self.lock:
            s = self.sessions.get((host, sid))
            if s is None:
                idle = time.time() - LIVE_FOR
                for k in [k for k, x in self.sessions.items() if x.seen < idle and not x.lock.locked()]:
                    del self.sessions[k]  # as MAX_SESSIONS: read back from its log if it goes on
                s = self.ended.pop((host, sid), None) or Session(host, sid)
                self.sessions[(host, sid)] = s
                while len(self.sessions) > MAX_SESSIONS or len(self.sessions) > 1 and hostchecks.Kept.held() > MAX_KEPT:
                    self.sessions.popitem(last=False)
            else:
                self.sessions.move_to_end((host, sid))
            s.seen = time.time()
        s.resume(sessions_dir() / host / sid / "events.jsonl", gate_feed if self.decide is gate_decision else None)
        return s

    def live(self):
        """Live sessions per host: seen within LIVE_FOR and not ended."""
        now, out = time.time(), {}
        with self.lock:
            for (host, _), s in self.sessions.items():
                if now - s.seen <= LIVE_FOR:
                    out[host] = out.get(host, 0) + 1
        return out

    def hosts(self):
        """The dashboard's view: each host with its mode and savings today, and the live sessions with theirs."""
        from . import install
        from .adapters import registry
        now, here, today, live = time.time(), install.installed(), self.stats.today()["hosts"], self.live()
        d = self.modes.load()
        with self.lock:
            on = [(k, s.cwd) for k, s in self.sessions.items() if now - s.seen <= LIVE_FOR]
        rows = {(r["host"], r["session"]): r for r in self.listing()}
        return {"running": True, "mode": d["mode"],
                "hosts": [{"host": h, "installed": h in here, "mode": self.modes.mode_for(None, h),
                           "own_mode": d["hosts"].get(h), "live": live.get(h, 0), "saved_today": today.get(h, 0)}
                          for h in sorted(registry.HOSTS)],
                "sessions": [{"host": k[0], "session": k[1], "mode": self.modes.mode_for(cwd, k[0]), "cwd": cwd,
                              "started": rows[k]["started"], **self.stats.of(*k)}
                             for k, cwd in reversed(on) if k in rows]}

    def set_host(self, host, mode):
        from .adapters import registry
        if host not in registry.HOSTS:
            raise ValueError("host must be one of " + ", ".join(sorted(registry.HOSTS)))
        self.modes.set(mode, host=host)
        return self.hosts()

    def hook(self, host, payload):
        """A host's raw hook JSON -> that host's hook output. `env` is dropped first; the events go through `ingest`
        (log, advisors, gate seam); PostToolUse output is condensed when the mode is not off. An event sent twice gets
        the same rewrite again but counts once; a host version that was not checked gets {}."""
        from .adapters import registry, scrub
        ad = registry.HOSTS.get(host)
        if ad is None:
            raise KeyError(host)
        p = ad.translate(scrub(payload))
        if p is None:  # a feature this host version is not verified for
            return {}
        sid, name = p.get("session_id"), p.get("hook_event_name")
        if not isinstance(sid, str) or not ID_RE.match(sid) or "\0" in str(p.get("cwd")):
            return {}
        notes, decision, new = [], None, True
        with self.lock:
            s = self.sessions.get((host, sid))
        if s is None and name != "SessionEnd" and (sessions_dir() / host / sid / "events.jsonl").is_file():
            s = self.session(host, sid)  # known before a restart: what it was already told decides what is an event
        events = ad.events(p, s)
        if events:
            s = self.session(host, sid)
            if name == "SessionStart":  # logged for every version: a restarted daemon must know it too
                s.version = p["host_version"] if isinstance(p.get("host_version"), str) else None
            elif not ad.verified(s.version):
                return {}
            if isinstance(p.get("cwd"), str):  # before the advisors: a restarted daemon may have no `start` to learn it from
                with s.order:
                    s.cwd = s.cwd or p["cwd"]
        eid = ad.event_id(p)
        for ev in events:
            ans = self.ingest(host, sid, {**ev, "eid": eid} if eid else ev)
            notes += ans.get("notes", [])
            decision = ans.get("decision", decision)
            new = not ans.get("again")
        with self.lock:
            s = self.sessions.get((host, sid))
        if s is None or not ad.verified(s.version):  # ended (SessionEnd), or never started here
            return {}
        mode = self.modes.mode_for(s.cwd, host)
        # a session whose start hook did not run (Codex skips a hook that changed until the user trusts it again, and says
        # nothing) gets the start's notes with its first prompt
        first = name == "SessionStart" or name == "UserPromptSubmit" and new and not s.begun
        s.begun = s.begun or first
        if first and mode != "off" and ad.carries_notes(name, p):
            terse = terse_mod.terse_note(self.modes.extra("terse"))
            if terse:
                notes.append({"kind": "terse", "text": terse})
            if mode == "on" and host != "codex":
                notes.append({"kind": "batch", "text": BATCH_NOTE})
        # gpt-6-luna got no more tasks right with these notes and cost twice as much
        if host == "codex" and mode == "on" and new and "luna" not in str(p.get("model")):
            notes += self._codex_notes(s, p)
        if mode == "on":
            notes += self._recalled(s, p, events)
        if notes and not ad.carries_notes(name, p):  # kept for the next hook that can carry context
            s.pending = notes + s.pending
            notes = []
        got = ad.shrink(p, self.modes.extra("cut")) if mode != "off" and name == "PostToolUse" and not p.get("failed") \
            and self.modes.extra("shell") else None
        if got:
            got = _with_original(ad, p, sessions_dir() / host / sid, got)
        if name in ("Stop", "SubagentStop"):  # two stops at once must not both read the same count
            with s.order:
                n = s.stop_blocks
                out = ad.answer(p, mode, notes, decision, s, shrunk=got)
                if s.stop_blocks != n:
                    asked = sorted(getattr(getattr(s, "hostgate", None), "asked", ()))
                    from . import policy
                    _append(sessions_dir() / host / sid / "events.jsonl", policy.redact_stored({"type": "stop_block",
                            "n": s.stop_blocks, "asked": asked, "ts": time.time(), "host": host, "session": sid}))
        else:
            out = ad.answer(p, mode, notes, decision, s, shrunk=got)
        if name == "Context" and not self.modes.extra("mask"):
            out = {}
        if got and new:
            self.stats.add(host, got[1], sid)
        return out

    def _codex_notes(self, s, p):
        """RULES_NOTE once the chat is long, WAIT_NOTE with the first slow command; all again after a compaction, never on a
        resume (they are still in the conversation)."""
        name, call = p.get("hook_event_name"), p.get("tool_use_id")
        with s.order:
            due = set(s.told) if name == "SessionStart" and p.get("source") == "compact" else set()
            if name == "UserPromptSubmit":
                s.asked += 1
            elif name == "PreToolUse" and p.get("tool_name") == "Bash" and isinstance(call, str):
                if len(s.since) > 200:  # calls that never ended
                    s.since.clear()
                s.since[call] = time.monotonic()
                args = p.get("tool_input")
                said = args.get("command") if isinstance(args, dict) else None
                if isinstance(said, str) and SLOW_KIND.search(said[:5000]):
                    due.add("wait")
            elif name == "PostToolUse" and p.get("tool_name") == "Bash":
                s.commands += 1
                t = s.since.pop(call, None) if isinstance(call, str) else None
                if t is not None and time.monotonic() - t >= SLOW:
                    due.add("wait")
            if name in ("UserPromptSubmit", "PostToolUse") and (s.asked > 1 or s.commands >= LONG):
                due.add("rules")
            if name != "SessionStart":
                due -= s.told
                s.told |= due
                for kind in sorted(due):
                    _append(sessions_dir() / s.host / s.sid / "events.jsonl", {"type": "told", "kind": kind, "ts": time.time(),
                                                                               "host": s.host, "session": s.sid})
        texts = {"rules": RULES_NOTE, "wait": WAIT_NOTE}
        return [{"kind": k, "text": texts[k], "max": 700} for k in sorted(due) if k in texts]

    def _long_read(self, s, p):
        """`reaper team` on: the prompt or a command names long texts, so say once that `read_long` exists. Codex lists added tools
        only when it searches for them, and in 4 of 4 runs it did not."""
        name, args = p.get("hook_event_name"), p.get("tool_input")
        said = p.get("prompt") if name == "UserPromptSubmit" else (args.get("command") or args.get("file_path")) \
            if name == "PostToolUse" and isinstance(args, dict) else None
        if not isinstance(said, str) or not s.cwd or not self.modes.team():
            return None
        found = _texts(said[:20_000], s.cwd)
        with s.order:
            size = sum(found.values()) if found.keys() - s.long else 0
            many = len(found) >= RECORDS_FROM[0] and size >= RECORDS_FROM[1]
            if not many and not (s.host == "codex" and READ_FROM <= size <= READ_TO) or len(s.long) > 50:
                return None
            s.long |= found.keys()
        return reading_note(found, size, many, s.host == "codex")

    def _recalled(self, s, p, events):
        """The notes of harness/recall.py that are due on this hook, each under its own switch."""
        from . import recall
        name, out = p.get("hook_event_name"), []

        def add(kind, make):
            if self.modes.extra(kind) and (text := s._run(kind, make)):
                out.append({"kind": kind, "text": text, "max": recall.RECAP_MAX})

        if name == "SessionStart" and p.get("source") in (("compact",) if s.host in ("codex", "claude-code") else ("compact", "resume")):
            add("recap", lambda: recall.recap(s, p["source"]))  # those two still hold the whole chat after a resume
        if len(s.recall.prompts) == 1 and any(e["type"] == "prompt" for e in events):
            add("recall", lambda: recall.offer(home(), s, s.recall.prompts[0]))
        if s.host in ("codex", "claude-code") and (text := s._run("reader", lambda: self._long_read(s, p))):
            out.append({"kind": "reader", "text": text, "max": 1100})
        if name in ("SessionStart", "UserPromptSubmit", "PostToolUse"):
            with self.lock:
                others = list(self.sessions.values())
            add("peers", lambda: recall.peers(s, others))
        return out

    def ingest(self, host, sid, ev):
        """Log the event, feed the advisors (not in `off`), answer {} or {"notes", "decision"} ({"again": True} for an id
        already handled). The log and the queue get the event together, so the advisors see the log's order whichever
        thread feeds them; an event that finds them busy for BUSY_WAIT is left to the thread that holds them. Raises
        only on a log that cannot be written; the handler turns any exception into {}."""
        from . import policy
        ev = dict(ev)
        if not isinstance(ev.get("type"), str):
            raise ValueError("event needs a string type")
        if isinstance(ev.get("arguments"), (dict, list)):  # the contract's arguments are a JSON string
            ev["arguments"] = json.dumps(ev["arguments"])
        ev.update(host=host, session=sid)
        ev.setdefault("ts", time.time())
        d = sessions_dir() / host / sid
        s, clean = self.session(host, sid), policy.redact_stored(ev)
        with s.order:
            if not s.first(ev["eid"] if isinstance(ev.get("eid"), str) else None):
                return {"again": True}
            if not d.is_dir():
                _private_dirs(d)
            _append(d / "events.jsonl", clean)
            if ev["type"] == "start" and isinstance(ev.get("cwd"), str):
                s.cwd = ev["cwd"]  # in every mode: a later switch must still find the project
            mode = self.modes.mode_for(s.cwd, host)
            s.lite = mode == "lite"
            if mode != "off":
                s.queue.append(ev)
        if mode == "off":
            if ev["type"] == "end":
                self.drop(host, sid)
            return {}
        notes, decision = [], None
        if s.lock.acquire(timeout=-1 if ev["type"] == "stop" else BUSY_WAIT):
            try:
                decision = self._feed(s, ev)
                notes = s.drain()
            finally:
                s.lock.release()
        if ev["type"] == "end":
            if self.modes.extra("recall"):
                from . import recall
                s._run("recall", lambda: recall.record(home(), s))
            self.drop(host, sid, keep=True)
        if mode == "lite":
            notes = [n for n in notes if n["kind"] in LITE_KINDS]
        out = {}
        if notes:
            out["notes"] = notes
        if decision is not None:
            out["decision"] = decision
        return out

    def _feed(self, s, mine):
        """Feed the session's queue in order (the caller holds `s.lock`) and return the decision on `mine`. Another
        thread's stop is left to that thread, which is waiting for the lock and has the answer to give."""
        answer = None
        while True:
            with s.order:
                if not s.queue or (s.queue[0]["type"] == "stop" and s.queue[0] is not mine):
                    return answer
                ev = s.queue.popleft()
            s.event(ev)
            decision = None
            try:
                decision = self.decide(s, ev)
            except Exception as exc:
                _log("decision hook failed for %s/%s: %s" % (s.host, s.sid, _where(exc)))
            if decision and decision.get("facts"):
                s._run("think", lambda: s.guard.mark("reject"))  # the reply after a blocked stop is a decisive one
            if ev is mine:
                answer = decision

    def drop(self, host, sid, keep=False):
        """`keep`: an ended session is often resumed (each `codex exec resume` ends one), and reading a long one back from its
        log took 0.6 s a prompt, so the last ENDED stay in memory."""
        with self.lock:
            s = self.sessions.pop((host, sid), None)
            if s and keep:
                s.stop_blocks, s.pending = 0, []  # as resume() leaves them
                self.ended[(host, sid)] = s
                while len(self.ended) > ENDED:
                    self.ended.popitem(last=False)

    def listing(self):
        """Host sessions as dashboard rows: id `<host>.<session>` (a dot never appears in a native run id)."""
        rows, seen, root = [], set(), sessions_dir()
        for hd in root.iterdir() if root.is_dir() else []:
            if not hd.is_dir() or not ID_RE.match(hd.name):
                continue
            for d in hd.iterdir():
                if not d.is_dir() or not ID_RE.match(d.name):
                    continue
                k = (hd.name, d.name)
                seen.add(k)
                log = d / "events.jsonl"
                try:
                    st = log.stat()
                    sig = (st.st_mtime_ns, st.st_size)
                except OSError:
                    continue
                hit = self.cache.get(k)
                info = hit[1] if hit and hit[0] == sig else uis.summarize_log(log)
                self.cache[k] = (sig, info)
                start = info["start"] or {}
                cwd = os.path.realpath(start["cwd"]) if isinstance(start.get("cwd"), str) else None
                rows.append({"id": "%s.%s" % k, "host": hd.name, "session": d.name,
                             "task": uis.own_text(start) or str(start.get("task") or "") or "%s session" % hd.name,
                             "status": info["end"] or "running", "started": uis._num(start.get("ts")) or st.st_mtime,
                             "summary": None, "mode": "code", "files": info["files"], "checks": info["checks"],
                             "check_runs": info["check_runs"], "cwd": cwd, "cwd_gone": bool(cwd) and not os.path.isdir(cwd),
                             "parent": None, "main": None, "links": [], "access": None, "shell_off": None})
        for k in set(self.cache) - seen:
            self.cache.pop(k, None)
        return sorted(rows, key=lambda r: r["started"], reverse=True)


def split_session_id(rid):
    """`<host>.<session>` -> (host, session), else None."""
    host, dot, sid = rid.partition(".")
    return (host, sid) if dot and ID_RE.match(host) and ID_RE.match(sid) else None


# ---------- HTTP ----------

class Handler(uis.Handler):
    server_version = "tetherd"

    def own_origin_ok(self):
        """No Origin (a hook, a shim) or our own; a browser on another origin always sends one."""
        o = self.headers.get("Origin")
        return o is None or o in self.own_origins()

    def hook_authed(self):
        """The full token or the hosts' hook token."""
        got = self.headers.get(TOKEN_HEADER)
        return self.authed() or (got is not None and hmac.compare_digest(got.encode(), self.server.hook_token.encode()))

    def send_answer(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header(PROOF_HEADER, self.server.proof)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.bad_host():
            return self.err(403, "bad host")
        p = self.parts()
        D = self.server.daemon
        stream = len(p) == 4 and p[:2] == ["api", "runs"] and p[-1] == "events"  # EventSource sends ?t=, not a header
        if p and p[0] == "api" and not self.authed(query=stream):
            return self.err(403, "missing or wrong token")
        try:
            if p == ["api", "health"]:
                return self.send_json({"ok": True, "pid": os.getpid(), "port": self.server.server_address[1]})
            if p == ["api", "mode"]:
                q = (parse_qs(urlparse(self.path).query).get("project") or [None])[0]
                d = D.modes.load()
                return self.send_json({"mode": D.modes.mode_for(q) if q else d["mode"], "global": d["mode"],
                                       "projects": d["projects"]})
            if p == ["api", "sessions"]:
                return self.send_json(D.listing())
            if p == ["api", "stats"]:
                return self.send_json({"today": D.stats.today(), "live": D.live()})
            if p == ["api", "hosts"]:
                return self.send_json(D.hosts())
            if p == ["api", "runs"]:
                native = [{**r, "host": "engine"} for r in self.server.runs.listing()]
                return self.send_json(sorted(native + D.listing(), key=lambda r: r["started"], reverse=True))
            if len(p) == 4 and p[:2] == ["api", "runs"] and p[3] in ("events", "notes") and (hs := split_session_id(p[2])):
                d = sessions_dir() / hs[0] / hs[1]
                if p[3] == "notes":
                    return self.send_json(uis.read_events(d / "inbox.jsonl"))
                if not (d / "events.jsonl").is_file():
                    return self.err(404, "no such session")
                return self.sse(d / "events.jsonl")
        except (BrokenPipeError, ConnectionResetError):
            return
        return super().do_GET()

    def _body(self, cap):
        if self.headers.get_content_type() != "application/json":
            raise _Refuse(415, "Content-Type must be application/json")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0:
            raise _Refuse(400, "bad Content-Length")
        if n > cap:
            raise _Refuse(413, "body too large")
        try:
            body = json.loads(self.rfile.read(n) if n else b"{}")
        except (ValueError, RecursionError):
            raise _Refuse(400, "bad json")
        if not isinstance(body, dict):
            raise _Refuse(400, "body must be a JSON object")
        return body

    def do_POST(self):
        p = self.parts()
        if p[:2] == ["api", "keys"]:  # the compression side never takes a provider key, whoever asks
            return self.err(*((404, "not found") if self.authed() and not self.bad_host() and self.own_origin_ok()
                              else (403, "missing or wrong token")))
        if p[:2] not in (["api", "ingest"], ["api", "mode"], ["api", "hook"], ["api", "hosts"]):
            return super().do_POST()  # Origin required
        if self.bad_host() or not self.own_origin_ok():
            return self.err(403, "cross-origin request refused")
        if not (self.hook_authed() if p[1] in ("hook", "ingest") else self.authed()):
            return self.err(403, "missing or wrong token")
        D = self.server.daemon
        try:
            if p == ["api", "mode"]:
                body = self._body(4096)
                try:
                    d = D.modes.set(body.get("mode"), body.get("project"))
                except ValueError as e:
                    return self.err(400, str(e))
                return self.send_json({"mode": d["mode"], "projects": d["projects"]})
            if p == ["api", "hosts"]:
                body = self._body(4096)
                try:
                    return self.send_json(D.set_host(body.get("host"), body.get("mode")))
                except (TypeError, ValueError) as e:
                    return self.err(400, str(e))
            if len(p) == 3 and p[1] == "hook":
                if not ID_RE.match(p[2]):
                    return self.err(400, "bad host")
                return self.send_answer(safe_hook(D, p[2], self._body(MAX_INGEST)))
            if len(p) == 4 and p[1] == "ingest":
                host, sid = p[2], p[3]
                if not ID_RE.match(host) or not ID_RE.match(sid):
                    return self.err(400, "bad host or session id")
                ev = self._body(MAX_INGEST)
                try:
                    out = D.ingest(host, sid, ev)
                except Exception as exc:  # fail open: no decision, no notes, answered at once
                    _log("ingest failed for %s/%s: %s" % (host, sid, _where(exc)))
                    out = {}
                return self.send_answer(out)
            return self.err(404, "not found")
        except _Refuse as r:
            return self.err(r.code, r.msg)
        except (BrokenPipeError, ConnectionResetError):
            pass


def safe_hook(D, host, payload):
    """Fail open: any error in a hook's handling answers {} (the host runs unchanged), logged without the payload."""
    try:
        return D.hook(host, payload)
    except Exception as exc:
        _log("hook failed for %s: %s" % (host, _where(exc)))
        return {}


class _Refuse(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


class _Server(uis._Server):
    """At most BUSY requests at a time, and an end when the pidfile is no longer ours (`serve` sets `pidfile`)."""
    BUSY = 100  # threads; a Stop can hold one for two minutes. Below macOS's 256 open files, past which accept() fails in a loop
    pidfile = None

    def __init__(self, *a):
        self.free = threading.BoundedSemaphore(self.BUSY)
        super().__init__(*a)

    def process_request(self, request, client_address):
        if not self.free.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.free.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.free.release()

    def service_actions(self):
        if self.pidfile is not None and not _ours(self.pidfile):
            raise SystemExit  # $HARNESS_HOME was deleted: nobody can find or stop this daemon, and it would keep the port


def _ours(fd):
    try:
        return os.path.samestat(os.fstat(fd), os.stat(pid_path()))
    except OSError:
        return False


def make_server(port=0, root=None, runs=None, decide=gate_decision):
    """The daemon's HTTP server on 127.0.0.1:port (0: any free port). Its token is the token file's."""
    srv = _Server(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    srv.token, srv.hook_token = ensure_token(), ensure_hook_token()
    srv.proof = proof(srv.token)
    if sessions_dir().is_dir():  # made by an earlier version with the umask's mode
        os.chmod(sessions_dir(), 0o700)
    root = Path(root or REPO)
    srv.runs = uis.Runs(root, Path(runs) if runs else root / "runs")
    try:
        srv.runs.dir.mkdir(parents=True, exist_ok=True)
    except OSError:  # an install this user cannot write to: the plugin starts no engine runs, so it needs no folder for them
        pass
    srv.daemon = Daemon(decide)
    return srv


def _with_original(ad, p, d, got):
    """`got` (shrink's result) with the output saved, and named where the model can read it; else `got` as it was."""
    from .adapters import response_text
    text = response_text(p.get("tool_response"))
    if text.startswith("Warning: truncated output (original"):  # Codex cut it before the hook: this is no original
        return got
    try:
        path = save_original(d, text)
    except OSError as exc:
        _log("original not saved: %s" % _where(exc))
        return got
    head, nl, body = got[0].partition("\n")
    extra = " from %s" % path
    if not ad.names_original(p) or got[1] <= len(extra):
        return got
    return head[:-1] + extra + nl + body, got[1] - len(extra), got[2]


# ---------- session logs ----------

KEEP_DAYS, KEEP_BYTES = 14, 200 * 1000 * 1000  # of `sessions/`: by age, then the oldest past the total size
LIVE_SECS = 3600  # a log written this recently belongs to a live session, whatever its size


def prune_sessions(live=()):
    """Old session logs go, then the oldest past KEEP_BYTES; never one in `live` ((host, session) pairs) or just written."""
    logs, now = [], time.time()
    for d in sessions_dir().glob("*/*"):
        try:
            if d.is_symlink() or d.parent.is_symlink() or not d.is_dir():
                continue
            stats = [p.lstat() for p in d.iterdir()] or [d.stat()]
            logs.append((max(s.st_mtime for s in stats), sum(s.st_size for s in stats), d))
        except OSError:
            continue
    total = 0
    for at, size, d in sorted(logs, key=lambda x: x[0], reverse=True):
        total += size
        if (now - at > KEEP_DAYS * 86400 or total > KEEP_BYTES) and now - at > LIVE_SECS and (d.parent.name, d.name) not in live:
            shutil.rmtree(d, ignore_errors=True)
            total -= size


def _tidy(D):
    """At the daemon's start and once a day after (by the wall clock: a sleeping machine stops monotonic time)."""
    last = 0.0
    while True:
        if time.time() - last >= 86400:
            last = time.time()
            try:
                with D.lock:
                    live = {k for k, s in D.sessions.items() if last - s.seen <= LIVE_FOR}
                prune_sessions(live)
            except Exception as exc:
                _log("pruning failed: %s" % _where(exc))
        time.sleep(3600)


# ---------- lifecycle ----------

def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _held():
    """(pid, port) of the live daemon holding the pidfile, else None. Live = the pidfile's flock is held."""
    try:
        fd = os.open(pid_path(), os.O_RDONLY)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:  # held exclusively: a daemon owns it
            try:
                pid = int(os.read(fd, 32).decode().strip() or 0)
            except ValueError:
                pid = 0
            try:
                port = int(port_path().read_text().strip())
            except (OSError, ValueError):
                port = None
            return (pid, port) if pid and _alive(pid) else None
        return None  # nobody holds it: stale
    finally:
        os.close(fd)


def status():
    h = _held()
    return {"running": bool(h), "pid": h[0] if h else None, "port": h[1] if h else None, "home": str(home())}


def configured_port():
    """The one place the port is decided: the running daemon's, else $TETHERD_PORT, else the port the installed hooks
    were rendered with (a hook's lazy start has no TETHERD_PORT), else DEFAULT_PORT."""
    h = _held()
    if h and h[1]:
        return h[1]
    if os.environ.get("TETHERD_PORT"):
        return int(os.environ["TETHERD_PORT"])
    try:
        rec = json.loads((home() / "installed.json").read_text())
        return next(int(v["port"]) for v in rec.values() if v.get("port"))
    except (OSError, ValueError, TypeError, AttributeError, StopIteration):
        return DEFAULT_PORT


def serve(port=None, root=None, runs=None):
    """Run in the foreground: take the pidfile (exit 0 when a live daemon has it), serve until SIGTERM."""
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    port = configured_port() if port is None else port  # before the lock: _held() would see our own
    fd = os.open(pid_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        _log("another daemon holds %s" % pid_path())
        return 0
    os.ftruncate(fd, 0)
    os.pwrite(fd, b"%d\n" % os.getpid(), 0)  # a stale pidfile is replaced
    from . import netguard
    netguard.install()  # the compression service talks to 127.0.0.1 only
    srv = make_server(port, root, runs)
    srv.pidfile = fd
    _write_atomic(port_path(), "%d\n" % srv.server_address[1])
    (home() / "tetherd.stalled").unlink(missing_ok=True)  # the hooks' pause after an unanswered one (hookfwd)
    threading.Thread(target=_tidy, args=(srv.daemon,), daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    _log("listening on 127.0.0.1:%d" % srv.server_address[1])
    try:
        srv.serve_forever(poll_interval=10)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        srv.runs.stop_all()
        srv.server_close()
        for p in (port_path(), pid_path()) if _ours(fd) else ():
            try:
                if p == pid_path() or p.read_text().strip() == str(srv.server_address[1]):
                    p.unlink()
            except OSError:
                pass
        os.close(fd)
    return 0


def start(port=None, wait=5.0):
    """Lazy start: a no-op when a live daemon owns the pidfile; else spawn `serve` detached and wait for its port."""
    if h := _held():
        return {"started": False, "pid": h[0], "port": h[1]}
    port = configured_port() if port is None else port
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    ensure_token()
    try:
        port_path().unlink()
    except OSError:
        pass
    logf = open(home() / "tetherd.log", "ab")
    os.chmod(home() / "tetherd.log", 0o600)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO)] + [x for x in [os.environ.get("PYTHONPATH")] if x])}
    proc = subprocess.Popen([sys.executable, "-m", "harness.daemon", "serve", "--port", str(port)],
                            cwd=str(REPO), env=env, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                            start_new_session=True, close_fds=True)
    logf.close()
    end = time.time() + wait
    while time.time() < end:
        if (h := _held()) and h[1]:
            return {"started": h[0] == proc.pid, "pid": h[0], "port": h[1]}
        if proc.poll() is not None and not _held():
            raise RuntimeError("daemon exited with code %s (see %s)" % (proc.returncode, home() / "tetherd.log"))
        time.sleep(0.02)
    raise RuntimeError("daemon did not start within %.0f s" % wait)


def stop(wait=5.0):
    h = _held()
    if not h:
        return {"stopped": False}
    os.kill(h[0], signal.SIGTERM)
    end = time.time() + wait
    while time.time() < end and _held():
        time.sleep(0.02)
    if _held():
        os.kill(h[0], signal.SIGKILL)
    return {"stopped": True, "pid": h[0]}


def ping(port, token, timeout=1.0):
    req = urllib.request.Request("http://127.0.0.1:%d/api/health" % port, headers={TOKEN_HEADER: token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m harness.daemon")
    ap.add_argument("cmd", choices=("start", "stop", "status", "serve"))
    ap.add_argument("--port", type=int, default=None)
    a = ap.parse_args(argv)
    if a.cmd == "serve":
        return serve(a.port)
    try:
        out = start(a.port) if a.cmd == "start" else stop() if a.cmd == "stop" else status()
    except RuntimeError as e:
        print(json.dumps({"error": str(e)}))
        return 1
    if a.cmd == "start" and out.get("port"):
        out["dashboard"] = "http://127.0.0.1:%d/#t=<token in %s>" % (out["port"], token_path())  # never print the token
    print(json.dumps(out))
    return 0 if a.cmd != "status" or out["running"] else 3


if __name__ == "__main__":
    sys.exit(main())
