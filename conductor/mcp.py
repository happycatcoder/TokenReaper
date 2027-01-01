"""The conductor's MCP stdio server: `dispatch` and `status`. JSON-RPC 2.0, one message per line."""
import copy
import json
import os
import re
import shutil
import signal
import sys
import threading
import time

from harness import REAPER_VERSION, desktopcall, netguard

from . import api, lean, reader, records, run, state

try:
    from . import opencode  # noqa: F401  (optional)
except ImportError:
    pass
try:
    from . import workers  # needs the desktop app; not part of the public copy
except ImportError:
    workers = None

WAIT = 50.0  # one tool call waits this long for the job, then hands back its id
# Codex as the lead waits in one call: its scripts can (`reaper team` sets the tool's time limit to 900 s), and looking every second
# cost 25 requests with the whole chat in each
WAIT_CODEX = 840.0
CODEX_CALL = (" It takes 20 to 120 s. Call it alone in one script that starts with the line `// @exec: {\"yield_time_ms\": 900000}` and "
              "prints the result, so that you wait once.")
RUNNING = re.compile(r"\[tokenReaper hand-off\] job ([0-9a-f]+): running")  # desktopcall's answer for a job not done yet

MAX_RUNNING = 4  # jobs at once: each is a whole agent CLI spending the user's own limits

TOOLS = [
    {"name": "dispatch",
     "description": "Hand a task to another coding CLI installed on this machine (runs in this project, with that CLI's own "
                    "login). Returns its final answer, changed files and check results; a long job returns an id for "
                    "`status`. codex can only read unless `write` is true; then it may change files in this project, and without `model` and `effort` "
                    "a cheap model does the task and a stronger one takes over when it does not finish.",
     "inputSchema": {"type": "object", "properties": {
         "cli": {"type": "string", "enum": ["codex"]},
         "task": {"type": "string", "description": "The whole task; the other CLI sees nothing else of this conversation."},
         "files": {"type": "array", "items": {"type": "string"}, "description": "Project paths to point it at."},
         "write": {"type": "boolean", "description": "codex only: may edit files in the project (its workspace-write sandbox). Default false: read-only."},
         "effort": {"type": "string", "enum": list(run.EFFORTS), "description": "codex only: how hard it thinks. Left out: the user's own setting."},
         "model": {"type": "string", "description": "codex only: a model name the user asked for. Left out: the user's own setting."}},
         "required": ["cli", "task"]}},
    {"name": "read_long",
     "description": "Have cheap models read long project files for you. You get only the passages that answer `question`, each with its "
                    "place and a quote checked against the file; every section is judged, and what is marked is read again closely. Use it, in place of reading, "
                    "whenever the answer lies in the meaning of more than about 60,000 characters of text (reports, reviews, "
                    "transcripts, notes, logs, saved web pages, manuals), then decide from the quotes without reading the files "
                    "yourself. One call is enough: a second one on the same question finds nothing new. Not for code you will edit, nor for what a search command finds.",
     "annotations": {"readOnlyHint": True, "destructiveHint": False},
     "inputSchema": {"type": "object", "properties": {
         "files": {"type": "array", "items": {"type": "string"}, "description": "Project paths or patterns such as notes/**/*.md."},
         "question": {"type": "string", "description": "What to find, in the user's own words. Several questions at once are fine; number them."},
         "how": {"type": "string", "description": "What counts, as a test the literal readers can apply to one "
                 "sentence, and at least eight different indirect ways it can be worded without the obvious words. They see one section "
                 "at a time and nothing of this conversation. Do not list what is out: name nothing the user did not rule out. What may "
                 "fit comes back as doubtful and you decide."}},
         "required": ["files", "question", "how"]}},
    {"name": "read_records",
     "description": "Have cheap models read many project texts (saved web pages, reports, letters, listings) and fill in one record for each: two readers "
                    "per text, compared value by value, a third where they differ. The records go into one new file, with the fields named and ordered as you give them, so give them as the user wants them; you get a summary and what stayed open. "
                    "Use it, in place of reading, when the same facts are wanted from about 15 or more texts whose wording differs, so that no script can pick "
                    "them out. First look at one or two of the texts to write the rules. Not for texts of one fixed form: a script is better there.",
     "annotations": {"readOnlyHint": False, "destructiveHint": False},
     "inputSchema": {"type": "object", "properties": {
         "files": {"type": "array", "items": {"type": "string"}, "description": "Project paths or patterns such as pages/*.html: one record per file."},
         "fields": {"type": "array", "items": {"type": "object", "properties": {
             "name": {"type": "string"}, "type": {"type": "string", "enum": list(records.TYPES)},
             "what": {"type": "string", "description": "What it is, in one sentence of at most 25 words: which of several prices or dates counts, what is "
                      "added or left out, when it is null. Say nothing on how to calculate, count days or format: the readers know, and rules on it make them wrong. They see nothing of this conversation."},
             "options": {"type": "array", "items": {"type": "string"}, "description": "For `choice`; say in `what` when each one applies."}},
             "required": ["name", "type", "what"]}},
         "file_as": {"type": "string", "description": "If the records are to name their file: the name of that field, such as page. It then holds the bare file name."},
         "out": {"type": "string", "description": "A new .json, .jsonl or .csv file in the project."}},
         "required": ["files", "fields", "out"]}},
    {"name": "status", "description": "Wait for a job that was still running and return its result; `cancel` stops it.",
     "annotations": {"readOnlyHint": True, "destructiveHint": False},
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "cancel": {"type": "boolean"}},
                     "required": ["id"]}},
]


def clis():
    """`reaper team` hands work to Codex only."""
    return ("codex",) if state.config().get("team") is True else tuple(run.RUNNERS)


def tools():
    """TOOLS, with `api` among the targets once the user set a key, or has hand-off on in the desktop app."""
    if not state.enabled() or run.dispatched() and not run.reads():
        return []
    if os.environ.get("TOKENREAPER_LEAD") == "codex":  # Codex hands no work to itself
        out = copy.deepcopy(TOOLS[1:])
        for t in out[:2]:
            t["description"] += CODEX_CALL
        many = out[1]  # Codex runs without anyone to ask (`codex exec`) refuse a tool that writes into the project: its lead copies the records itself
        many["description"] = many["description"].replace("go into one new file,", "go into a file outside the project, which you then copy to its place,")
        many["annotations"]["readOnlyHint"] = True
        del many["inputSchema"]["properties"]["out"]
        many["inputSchema"]["required"].remove("out")
        return out
    desktop, own = desktopcall.offered()["ask"], list(api.chosen())
    out = copy.deepcopy(TOOLS)
    out[0]["inputSchema"]["properties"]["cli"]["enum"] = list(clis())
    if not desktop and not own:
        return out
    out[0]["description"] += (" `api` instead asks a model on the user's own API key: it has no tools, sees only `task` and "
                              "the text of `files`, and changes nothing.")
    props = out[0]["inputSchema"]["properties"]
    props["cli"]["enum"].append("api")
    if not desktop:
        props["provider"] = {"type": "string", "enum": own, "description": "For `api` only; leave out for the first that can answer."}
        return out
    props["model"]["description"] += " For `api`: one the user allowed; leave out for the first that can answer."
    if workers and workers.available():
        out[0]["description"] += (" With `kind`, a worker reads long material for you and returns an unverified report: "
                                  "`web` (fetch `url`, answer `task`), `notes`, `survey`, `digest`. Not for text you must "
                                  "see exactly or will edit.")
        props["kind"] = {"type": "string", "enum": list(workers.KINDS), "description": "For `api` only."}
        props["url"] = {"type": "string", "description": "For kind `web`: the public http(s) page."}
    return out


class Handed:
    """A hand-off running in the desktop app, stopped the way a run.Job is: `cancelled.set()`."""

    def __init__(self, id):
        self.id, self.done, self.cancelled = id, threading.Event(), self

    def set(self):
        if not self.done.is_set():
            desktopcall.status(self.id, cancel=True)
            self.done.set()


class Server:
    def __init__(self, stdin, stdout, cwd=None, wait=WAIT):
        self.stdin, self.stdout = stdin, stdout
        self.wait = WAIT_CODEX if wait == WAIT and os.environ.get("TOKENREAPER_LEAD") == "codex" else wait
        self.cwd = cwd or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
        self.jobs = {}
        self.calls = {}  # request id -> job, for notifications/cancelled
        self.wlock = threading.Lock()
        self.clock = threading.Lock()  # over jobs, calls and early
        self.early = set()  # requests cancelled before their job was made
        self.quiet = lambda: None  # what main() does about signals once the end has begun

    def attach(self, rid, job):
        """Call with the lock held: from here on a cancel of request `rid` finds `job`. True when it came already."""
        self.calls[rid] = job
        return rid in self.early

    def send(self, msg):
        with self.wlock:
            self.stdout.write(json.dumps(msg) + "\n")
            self.stdout.flush()

    def result(self, job):
        if job.done.wait(self.wait):
            return job.report, not job.report.split("\n", 1)[0].endswith(": done")
        return "%s %s job %s: running. Call status with this id." % (run.LABEL, job.cli, job.id), False

    def handed(self, job):
        text, err = desktopcall.status(job.id, wait=self.wait)
        if not RUNNING.match(text):
            job.done.set()
        return text, err

    def start(self, job, rid):
        with self.clock:
            if sum(isinstance(j, run.Job) and not j.done.is_set() for j in self.jobs.values()) >= MAX_RUNNING:
                return "%d jobs are already running; wait for one with status, or cancel it" % MAX_RUNNING, True
            self.jobs[job.id] = job
            if self.attach(rid, job):
                job.cancelled.set()
        threading.Thread(target=job.run, daemon=True).start()
        return self.result(job)

    def ask_own(self, args, rid):
        """`api` without the desktop app: one provider whose key the user stored with `reaper keys set`."""
        own, want = list(api.chosen()), args.get("provider")
        if not own:
            return "no API key is set up; the user runs `reaper keys set <provider>`", True
        if args.get("model") is not None:
            return "`model` is for codex; the user sets an API model in conductor.json", True
        if want is not None and want not in own:
            return "provider must be one of: " + ", ".join(own), True
        rests = {n: state.resting("api:" + n) for n in ([want] if want else own)}
        free = [n for n, until in rests.items() if not until]
        if not free:
            return "api skipped: rate-limited for another %d s" % (min(rests.values()) - time.time()), True
        return self.start(api.Ask(free[0], api.text_for(args.get("task"), args.get("files"), self.cwd), self.cwd), rid)

    def ask(self, args, rid):
        """`api`: the desktop app asks the model; keys, routing and caps are its own. The id comes first, so a cancel finds it."""
        if not desktopcall.offered()["ask"] and (api.chosen() or not desktopcall._load("desktop.json")):
            return self.ask_own(args, rid)
        kind, extra = args.get("kind"), {}
        if kind is not None and not workers:
            return "`kind` is not part of this install", True
        if kind is not None:
            ok, why = workers.decide(kind, self.size(args.get("files")) if kind != "web" else None, workers.available())
            if kind == "web" and not (isinstance(args.get("url"), str) and args["url"]):
                return "kind `web` needs `url`", True
            if not ok:
                return "not handed off (%s); do this step yourself" % why, False
            extra = {"worker": kind, **({"url": args["url"]} if kind == "web" else {})}
        text, err = desktopcall.ask("conductor", args.get("task"), args.get("files"), args.get("model"), self.cwd, wait=0,
                                    **extra)
        got = RUNNING.match(text)
        if not got:
            return text, err
        with self.clock:
            job = self.jobs[got[1]] = Handed(got[1])
            early = self.attach(rid, job)
        if early:
            job.cancelled.set()
        return self.handed(job)

    def size(self, files):
        """Bytes of the named files; a bad list counts as 0 (read_files names what is wrong with it when sent)."""
        try:
            return sum(os.path.getsize(os.path.join(self.cwd, p)) for p in files or [])
        except (OSError, TypeError, ValueError):
            return 0

    def call(self, name, args, rid):
        if not state.enabled():
            return "the team is off on this machine; the user turns it on with `reaper team on`", True
        if run.dispatched() and not (run.reads() and name in ("read_long", "read_records", "status")):
            return "this session is itself a handed-over job; it does not hand work on. Do the task yourself", True
        if name == "status":
            job = self.jobs.get(args.get("id")) if isinstance(args.get("id"), str) else None
            if job is None:
                return "no such job (jobs end with the Claude Code session)", True
            if args.get("cancel") is True:
                job.cancelled.set()
            with self.clock:
                self.attach(rid, job)
            return self.handed(job) if isinstance(job, Handed) else self.result(job)
        if name in ("read_long", "read_records"):
            return self.many(name, args, rid)
        cli = args.get("cli")
        if cli not in (*clis(), "api"):
            return "cli must be one of: " + ", ".join((*clis(), "api")), True
        given = [k for k in ("write", "effort", *(() if cli == "api" else ("model",))) if args.get(k) not in (None, False)]
        if cli != "codex" and given:
            return "%s cannot take %s: only codex can" % (cli, ", ".join(given)), True
        if cli == "api":
            try:
                return self.ask(args, rid)
            except run.Failed as e:
                return str(e), True
        if not shutil.which(cli):
            return "%s is unavailable: not installed on this machine" % cli, True
        until = state.resting(cli)
        if until:
            return "%s skipped: rate-limited for another %d s" % (cli, until - time.time()), True
        try:
            prompt = run.prompt_for(args.get("task"), args.get("files"), self.cwd)
            options = run.codex_options(args.get("write"), args.get("effort"), args.get("model")) if cli == "codex" else ()
        except run.Failed as e:
            return str(e), True
        if cli == "codex" and args.get("write") is True and args.get("effort") is None and args.get("model") is None:
            return self.start(lean.Ladder(prompt, self.cwd, state.timeout()), rid)
        return self.start(run.Job(cli, prompt, self.cwd, state.timeout(), options), rid)

    def many(self, name, args, rid):
        if not shutil.which("codex"):
            return "unavailable: Codex is not installed on this machine. Do it yourself", True
        until = state.resting("codex")
        if until:
            return "skipped: Codex is rate-limited for another %d s. Do it yourself" % (until - time.time()), True
        if name == "read_records" and (args.get("out") is None) != (os.environ.get("TOKENREAPER_LEAD") == "codex"):
            return "`out` must name a new .json, .jsonl or .csv file in the project" if args.get("out") is None else "there is no `out` here", True
        try:
            return self.start((reader if name == "read_long" else records).start(args, self.cwd), rid)
        except run.Failed as e:
            return str(e), True

    def answer_call(self, mid, params):
        try:
            args = params.get("arguments")
            text, err = self.call(params.get("name"), args if isinstance(args, dict) else {}, mid)
        except Exception as e:
            text, err = "tool failed: %s" % type(e).__name__, True
        with self.clock:
            self.calls.pop(mid, None)
            self.early.discard(mid)
        self.send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}], "isError": err}})

    def handle(self, msg):
        if not isinstance(msg, dict):
            return self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
        mid, method = msg.get("id"), msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if mid is None:
            rid = params.get("requestId")
            if method == "notifications/cancelled" and isinstance(rid, (str, int)):
                with self.clock:
                    job = self.calls.get(rid)
                    if job is None and rid in self.calls:
                        self.early.add(rid)
                if job:
                    job.cancelled.set()
            return
        if not isinstance(mid, (str, int)):
            return self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
        if method == "tools/call" and params.get("name") in ("dispatch", "read_long", "read_records", "status"):
            with self.clock:
                self.calls[mid] = None  # its job comes later; a cancel may come first
            # off the read loop, so a cancel can arrive while a call waits
            return threading.Thread(target=self.answer_call, args=(mid, params), daemon=True).start()
        if method == "initialize":
            res = {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                   "serverInfo": {"name": "tokenreaper-team", "version": REAPER_VERSION}}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": tools()}
        else:
            return self.send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})
        self.send({"jsonrpc": "2.0", "id": mid, "result": res})

    def close(self):
        """Stops every job and waits until its processes are gone."""
        for job in list(self.jobs.values()):
            job.end() if isinstance(job, run.Job) else job.cancelled.set()
        for job in list(self.jobs.values()):
            job.done.wait(4 * run.KILL_GRACE + 10)

    def serve(self):
        try:
            for line in self.stdin:
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                    continue
                self.handle(msg)
        finally:
            self.quiet()
            self.close()
        return 0


def main():
    netguard.install()
    server = Server(sys.stdin, sys.stdout)

    def quiet():  # Claude Code sends INT, TERM and KILL within half a second: the first ends the server, the second not its clean-up
        for s in (signal.SIGINT, signal.SIGTERM):
            signal.signal(s, signal.SIG_IGN)

    def stop(*a):
        quiet()
        sys.exit(0)  # unwinds serve(), which kills the jobs; conductor/guard.py does what is left after a KILL
    server.quiet = quiet
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, stop)
    return server.serve()
