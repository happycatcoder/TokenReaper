"""Many small readers in one Codex process, used by reader.py for long texts.

`codex exec` starts a process for each reader and sends the model about 12,900 tokens of Codex's own instructions and
tools before the first word of the text, which a reader has no use for. Here all readers are threads of one
`codex app-server`, with 300 tokens in front. A thread can also be set back to before
its first turn and asked again: the second reader knows nothing of the first one's answer, and the text it reads comes
from the provider's cache at a twentieth of the price.

`Pool` is the process, and `Pool.ask` gives a text to a reader; the `Seat` it returns is that reader, and `Seat.over` has
its answer. `slim` and `without_servers` find the options that keep Codex's instructions and the user's tools out.

What the interface does not offer (an older Codex, a changed one) falls back to `codex exec`, in reader.py."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
from pathlib import Path

from harness import osdep

from . import run, state

SAY = "You read texts and answer exactly in the form that is asked for."
# Codex features a reader has no use for, by a part of their name
OFF = re.compile(r"shell|hooks|apps|plugin|skill|browser|computer|image|goal|multi_agent|collab|code_mode|tool|memor"
                 r"|unified|voice")
# what replaces the model's own entry in Codex's list of models, so that it gets no tools and only SAY as instructions
BARE = {"tool_mode": None, "multi_agent_version": None, "experimental_supported_tools": [], "apply_patch_tool_type": None,
        "supports_search_tool": False, "shell_type": "disabled", "model_messages": None, "input_modalities": ["text"],
        "base_instructions": SAY}
START = 20.0  # seconds for the server's answers that need no model
KEPT_FOR = 7200  # seconds after which a job's folder is taken for one of a killed job


def _codex(*args):
    """What a `codex` command prints, "" when it fails."""
    p = subprocess.run([*osdep.codex(), *args], capture_output=True, text=True, timeout=START, stdin=subprocess.DEVNULL,
                       env=run.child_env())
    return p.stdout if p.returncode == 0 else ""


def slim(model):
    """The options that leave out Codex's own instructions and tools for `model`; none where this Codex does not know
    them."""
    try:
        models = json.loads(_codex("debug", "models"))["models"]
        known = [m for m in models if m["slug"] == model]
        # a line is: name, stage, true or false
        rows = [line.split() for line in _codex("features", "list").splitlines()]
        features = [row[0] for row in rows if row and row[-1] == "true"]
        if not known or not features:
            return []
        bare = {k: v for k, v in BARE.items() if k in known[0]}
        state._write("conductor-models.json", {"models": [{**known[0], **bare}]})
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return []
    settings = ["model_catalog_json=%s" % json.dumps(str(state.home() / "conductor-models.json")),
                "include_permissions_instructions=false", "include_environment_context=false",
                "include_apps_instructions=false", "skills.include_instructions=false", "project_doc_max_bytes=0"]
    options = []
    for feature in features:
        if OFF.search(feature):
            options += ["--disable", feature]
    for setting in settings:
        options += ["-c", setting]
    return options


def without_servers():
    """The options that switch off the user's MCP servers: `app-server` cannot ignore the user's configuration. None when
    one cannot be named."""
    try:
        with open(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml", "rb") as f:
            servers = tomllib.load(f).get("mcp_servers") or {}
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None
    if not isinstance(servers, dict) or not all(re.fullmatch(r"[\w-]+", name) for name in servers):
        return None
    options = []
    for name in servers:
        options += ["-c", "mcp_servers.%s.enabled=false" % name]
    return options


class Seat:
    """One reader at work, or done: `thread` and `turn` say where its text is."""

    def __init__(self, pool, thread, text, effort):
        self.pool, self.thread, self.since = pool, thread, time.monotonic()
        self.reply, self.used, self.end = "", {}, None
        pool.seats[thread] = self  # before the turn starts: its first messages may come at once
        started = pool.call("turn/start", {"threadId": thread, "input": [{"type": "text", "text": text}],
                                           "effort": effort})
        self.turn = started["turn"]["id"]

    def heard(self, method, params):
        """A message of the server about this thread."""
        if method == "item/completed" and params["item"].get("type") == "agentMessage":
            self.reply += "\n" + str(params["item"].get("text") or "")
        elif method == "thread/tokenUsage/updated":
            last = params["tokenUsage"]["last"]
            self.used = {"input_tokens": last["inputTokens"], "cached_input_tokens": last["cachedInputTokens"],
                         "output_tokens": last["outputTokens"]}
        elif method == "error":
            self.pool.refused += 1
            self.pool.refused_at = time.monotonic()
        elif method == "turn/completed":
            turn = params["turn"]
            why = None
            error = turn.get("error") or {}
            if turn["status"] != "completed":
                why = "%s %s" % (error.get("message") or "a reader ended without an answer",
                                 error.get("codexErrorInfo") or "")
            self.end = (self.reply, why, self.used)

    def over(self):
        """None while it reads, then (the reply, why there is none, the tokens used)."""
        if self.end:
            return self.end
        return ("", "codex app-server ended", {}) if self.pool.dead else None

    def shut(self):
        if not self.end and not self.pool.dead:
            self.pool.tell("turn/interrupt", {"threadId": self.thread, "turnId": self.turn})


class Pool:
    """The one process. Raises run.Failed when this Codex cannot do it."""

    def __init__(self, spawn, model, options):
        servers = without_servers()
        if servers is None or not options:
            raise run.Failed("the readers cannot share one Codex")
        self.model = model
        self.seats = {}  # thread id: the Seat on it
        self.asked = {}  # request id: [event, answer], see `tell`
        self.last_id = 0
        self.lock = threading.Lock()
        self.dead = False
        self.refused, self.refused_at = 0, 0  # connections to the provider that failed: how many, and when last

        # Codex keeps every thread on disk with the text in it. Its database goes into a folder of this job, and the file
        # `kept` there names the other files, for `forget`.
        jobs = state.home() / "conductor"
        jobs.mkdir(parents=True, exist_ok=True, mode=0o700)
        for old in jobs.glob("readers-*"):
            if time.time() - old.stat().st_mtime > KEPT_FOR:
                forget(old)
        self.at = Path(tempfile.mkdtemp(prefix="readers-", dir=jobs))
        command = [shutil.which("codex"), "app-server", *options, *servers, "-c", 'web_search="disabled"',
                   "-c", 'model_provider="openai"', "-c", "sqlite_home=%s" % json.dumps(str(self.at))]
        try:
            self.proc = spawn(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except BaseException:
            forget(self.at)
            raise
        threading.Thread(target=self.listen, daemon=True).start()
        try:
            self.call("initialize", {"clientInfo": {"name": "tokenreaper", "version": "1"},
                                     "capabilities": {"experimentalApi": True}})
        except run.Failed:
            self.close()
            raise
        self.send({"method": "initialized"})

    def busy(self):
        """Connections were refused just now: all readers are late then, and a second copy of one would only add to it."""
        return self.refused and time.monotonic() - self.refused_at < 10

    def send(self, message):
        try:
            with self.lock:
                self.proc.stdin.write(json.dumps(message).encode() + b"\n")
                self.proc.stdin.flush()
        except (OSError, ValueError):
            self.dead = True

    def listen(self):
        """Runs in a thread of its own until the process ends. A line is an answer to a request of ours (an id, no
        method), a request to us (both), or news about a thread (a method, no id)."""
        with self.proc.stdout as lines:
            for line in lines:
                try:
                    message = json.loads(line)
                    params, request_id = message.get("params") or {}, message.get("id")
                    if "method" not in message:
                        box = self.asked.pop(request_id, None)
                        if box:
                            box[1] = message
                            box[0].set()
                    elif request_id is not None:  # it asks for leave to do something: a reader does nothing
                        self.send({"id": request_id, "error": {"code": -32601, "message": "not here"}})
                    elif params.get("threadId") in self.seats:
                        self.seats[params["threadId"]].heard(message["method"], params)
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
        self.dead = True
        for box in list(self.asked.values()):  # nobody waits for an answer that cannot come
            box[0].set()

    def tell(self, method, params):
        """Sends a request; its answer arrives in the list that is returned: [event, answer]."""
        box = [threading.Event(), None]
        with self.lock:
            self.last_id += 1
            request_id = self.last_id
        self.asked[request_id] = box
        self.send({"id": request_id, "method": method, "params": params})
        return box

    def call(self, method, params):
        """Sends a request and returns its result; run.Failed when there is none within START seconds."""
        box = self.tell(method, params)
        end = time.monotonic() + START
        while not box[0].wait(0.5):
            if self.dead or time.monotonic() > end:
                break
        answer = box[1] or {}
        if not isinstance(answer.get("result"), dict):
            why = run.clip(str(answer.get("error") or "no answer"), 300)
            raise run.Failed("codex app-server: %s: %s" % (method, why))
        return answer["result"]

    def ask(self, text, effort, seat=None):
        """A Seat reading `text`; on the thread of `seat`, which must have ended, as if that one had never been there."""
        if seat:
            self.call("thread/revert", {"threadId": seat.thread, "beforeTurnId": seat.turn})
            return Seat(self, seat.thread, text, effort)
        started = self.call("thread/start", {
            "model": self.model, "cwd": str(self.at), "approvalPolicy": "never", "sandbox": "read-only",
            "historyMode": "paginated", "developerInstructions": ""})
        thread = started["thread"]
        with self.lock, open(self.at / "kept", "a") as f:
            f.write(str(thread["path"]) + "\n")
        return Seat(self, thread["id"], text, effort)

    def close(self):
        """Ends the process and removes what it kept."""
        run.kill_group(self.proc, 1.0)
        try:
            self.proc.stdin.close()
        except OSError:  # it ended with a request unread
            pass
        forget(self.at)


def forget(folder):
    """Removes a job's database folder and the thread files it names."""
    try:
        for path in (folder / "kept").read_text().splitlines():
            # only what is named like a thread file of Codex, whatever the list says
            if re.fullmatch(r"rollout-[\w-]+\.jsonl(\.\w+)?", os.path.basename(path)):
                Path(path).unlink(missing_ok=True)
    except OSError:
        pass
    shutil.rmtree(folder, ignore_errors=True)
