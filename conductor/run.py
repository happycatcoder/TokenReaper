"""Run one job on one CLI through its documented headless mode and report answer, changed files and checks."""
import contextlib
import hashlib
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.parse
import uuid
from pathlib import Path

from harness import condense, osdep, policy, sandbox, toolkit

from . import guard, state

LABEL = "[tokenReaper team]"
EFFORTS = ("low", "medium", "high")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,59}")  # never starts with "-", so it is never a flag
KILL_GRACE = 2.0
POLL = 0.2
DIGEST_MAX = 200_000_000  # bytes: a larger file is compared by size and time
# Claude's own login and routing stay with Claude, and the providers of conductor/api.py are for that alone
PRIVATE_ENV = re.compile(r"^(?:ANTHROPIC_|CLAUDE)|^(?:GEMINI|NVIDIA|GROQ|OPENROUTER)_API_KEY$")
REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


class Failed(Exception):
    pass


class Limited(Failed):
    def __init__(self, text, seconds=None):
        super().__init__(text)
        self.seconds = seconds or state.retry_after(text)


def callers(env):
    """`env` with the PYTHONPATH of whoever started us. Ours is set to start us alone: the project's Python must not see our modules, and needs its own path. The command and the
    hook keep that one in TOKENREAPER_PYTHONPATH."""
    env = dict(env)
    path, saved = env.get("PYTHONPATH", ""), env.pop("TOKENREAPER_PYTHONPATH", "")
    parts = path.split(os.pathsep)
    rest = [p for p in parts if not p or os.path.realpath(p) != REPO]
    if len(rest) < len(parts):
        path = os.pathsep.join(rest) or saved
        env.pop("PYTHONPATH")
        if path:
            env["PYTHONPATH"] = path
    return env


def child_env(**extra):
    return dict(callers({k: v for k, v in os.environ.items() if not PRIVATE_ENV.match(k)}), **extra)


def elsewhere():
    """Why no small model may be asked: the user's Codex sends to another place than OpenAI itself. Our own runs of Codex leave the user's configuration out, so what was meant
    for a company's gateway would go to OpenAI. None when there is nothing of the kind."""
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    named = None
    try:
        text = path.read_text("utf-8-sig")
        d = tomllib.loads(text)
        profile = d["profiles"][d["profile"]] if d.get("profile") in (d.get("profiles") or {}) else {}
        provider = profile.get("model_provider") or d.get("model_provider") or "openai"
        urls = [x.get(k) for x in (d, profile) for k in ("openai_base_url", "chatgpt_base_url")] + [((d.get("model_providers") or {}).get("openai") or {}).get("base_url")]
        named = provider if provider != "openai" else next((
            u for u in urls if u and not re.fullmatch(r"(?:.+\.)?(?:openai|chatgpt)\.com", urllib.parse.urlsplit(u).hostname or "")), None)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        # a file with a slip in it stops nothing, unless it speaks of another place
        if isinstance(e, tomllib.TOMLDecodeError) and not re.search(r"model_provider|base_url", text):
            return None
        return "Codex's %s cannot be read, so it is not known where your code may go. Nothing was sent." % path
    return named and "Codex's config.toml sends your requests to `%s`. The small models are reached at OpenAI itself only, so nothing was sent." % one_line(clip(str(named), 100))


def dispatched():
    """This process belongs to a job of another team: it may not hand work on."""
    return os.environ.get(sandbox.TAG, "").startswith("conductor-")


def reads():
    """This server serves the reading tools to a job of conductor/lean.py: its readers have no tools, so nothing is handed on further."""
    return os.environ.get("TOKENREAPER_READS") == "1"


def codex_options(write=None, effort=None, model=None):
    """The extra argv of `codex exec`, from checked values only. Read-only unless `write` is true; without effort and model the
    user's own settings stand."""
    if write not in (None, True, False):
        raise Failed("write must be true or false")
    if effort is not None and effort not in EFFORTS:
        raise Failed("effort must be one of: " + ", ".join(EFFORTS))
    if model is not None and not (isinstance(model, str) and MODEL.fullmatch(model)):
        raise Failed("model must be a plain model name")
    return [*osdep.sandbox_options(), "-s", "workspace-write" if write else "read-only", *(["-c", 'model_reasoning_effort="%s"' % effort] if effort else []),
            *(["-m", model] if model else [])]


def kill_group(proc, grace=KILL_GRACE):
    """TERM then KILL to the whole process group `proc` leads (it was started with start_new_session)."""
    if osdep.WINDOWS:
        return osdep.end(proc)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        end = time.monotonic() + grace
        while time.monotonic() < end:
            proc.poll()  # reap the leader so an empty group can vanish
            try:
                os.killpg(proc.pid, 0)
            except (ProcessLookupError, PermissionError):
                break
            time.sleep(0.02)
        else:
            continue
        break
    proc.wait()


# ---------- what the job changed, by content: the CLI's own file events miss whatever its shell wrote ----------

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


GIT_SECONDS = 30
_hung = [0.0]  # until when git is not asked again: one that hangs (a dead network drive) holds a prompt once, not at every call


def git(cwd, *args, seconds=None, fine=(0,)):
    """stdout of a git command, or None when git is missing, hangs or refuses: it ends with a code that is not in `fine`."""
    exe = osdep.which("git")
    if not exe or time.monotonic() < _hung[0]:
        return None
    env = child_env(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="none")

    def call(*argv, **more):
        try:
            return subprocess.run([exe, "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *argv], cwd=cwd,
                                  env={**env, **more}, stdin=subprocess.DEVNULL, capture_output=True, timeout=seconds or GIT_SECONDS)
        except subprocess.TimeoutExpired:
            if seconds is None:  # a caller's own short limit says nothing about git
                _hung[0] = time.monotonic() + 60
            return None
        except (OSError, subprocess.SubprocessError):
            return None
    off = []
    if args[0] in ("status", "diff"):  # they run the filter programs a project names; submodules have a config of their own
        args = (args[0], "--ignore-submodules=all", *args[1:])
        got = call("config", "--null", "--name-only", "--get-regexp", r"^filter\.")
        if got is None or got.returncode not in (0, 1):
            return None
        for name in {k[7:].rpartition(".")[0] for k in os.fsdecode(got.stdout).split("\0") if k}:
            if "=" in name:
                return None  # -c cannot name it, so it cannot be turned off
            for k in ("clean=", "smudge=", "process=", "required=false"):
                off += ["-c", "filter.%s.%s" % (name, k)]
    p = call(*off, *args, GIT_ATTR_SOURCE=EMPTY_TREE)
    if p is not None and p.returncode not in fine:
        p = call(*off, *args)  # a repository with SHA-256 names has another empty tree
    return os.fsdecode(p.stdout) if p and p.returncode in fine else None


def digest(path, stop=lambda: None):
    """The content of `path` as a short text. `stop` raises when the job is to end; it is asked at every block."""
    stop()
    try:
        if os.path.islink(path):
            return "link " + os.readlink(path)
        with open(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)), "rb") as f:  # a pipe never holds the job
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > DIGEST_MAX:
                return "%o %d %d" % (st.st_mode, st.st_size, st.st_mtime_ns)
            h = hashlib.sha1()
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
                stop()
        return h.hexdigest()
    except IsADirectoryError:
        return "dir"
    except OSError:
        return None


def dirty(root):
    """Paths that differ from HEAD, untracked files included; None when git cannot say."""
    out = git(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
    return None if out is None else [e[3:] for e in out.split("\0") if e]


def head_of(root):
    return (git(root, "rev-parse", "--verify", "-q", "HEAD") or "").strip()


def tree_state(cwd, stop=lambda: None):
    """(root, HEAD, {path: digest} of what was already dirty), or None outside git."""
    root = (git(cwd, "rev-parse", "--show-toplevel") or "").strip()
    paths = dirty(root) if root else None
    if paths is None:
        return None
    return root, head_of(root), {p: digest(os.path.join(root, p), stop) for p in paths}


def tree_changes(state_before, stop=lambda: None):
    """Absolute paths whose content the work tree or a commit changed since `state_before`; None when git cannot say."""
    root, head, before = state_before
    now, new_head = dirty(root), head_of(root)
    committed = ""
    if new_head and new_head != head:
        committed = git(root, "diff", "--name-only", "-z", "--no-renames", head or EMPTY_TREE, new_head)
    if now is None or committed is None:
        return None
    changed = {p for p, d in before.items() if digest(os.path.join(root, p), stop) != d}
    changed |= (set(now) | set(filter(None, committed.split("\0")))) - set(before)
    return [os.path.join(root, p) for p in sorted(changed)]


def prompt_for(task, files, cwd):
    """The prompt text. It travels on stdin or in a JSON body, never in argv, so no value can be read as a flag."""
    if not isinstance(task, str) or not task.strip() or "\0" in task:
        raise Failed("task must be non-empty text")
    files = [] if files is None else files
    if not isinstance(files, list):
        raise Failed("files must be a list of paths")
    root = os.path.realpath(cwd)
    for f in files:
        if not isinstance(f, str) or not f or f.startswith("-") or any(ord(c) < 32 or ord(c) == 127 for c in f):
            raise Failed("bad file name %r: empty, starts with '-' or holds control characters" % (f,))
        if os.path.commonpath([root, os.path.realpath(os.path.join(root, f))]) != root:
            raise Failed("file %r is outside the project" % f)
    return task + ("\n\nFiles to look at:\n" + "\n".join("- " + f for f in files) if files else "")


class Job:
    tracks = True  # says what it changed
    idle = False  # it made no edit itself: what changed meanwhile is the user's

    def __init__(self, cli, prompt, cwd, timeout, options=()):
        self.id = uuid.uuid4().hex[:12]
        self.cli, self.prompt, self.cwd, self.options = cli, prompt, cwd, options
        self.deadline = time.monotonic() + timeout
        self.strict = set()  # checks that ran line by line and ended at the first that failed
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self.report = None
        self.root = cwd  # the git top level, once known: what relative paths in opencode's diff are relative to
        # every process of the job inherits both: the tag in its environment and the marker file's descriptor
        self.tag = "conductor-" + uuid.uuid4().hex
        self.marker = os.path.join(tempfile.gettempdir(), self.tag)
        self.marker_fd = None
        self.guard = None
        self.tree, self.looked = guard.Tree(), 0
        self.grace, self.closing = KILL_GRACE, False

    def arm(self):
        """Starts the guard. Python makes the pipe's end close-on-exec, so no other process holds it."""
        self.guard = subprocess.Popen(
            [sys.executable, "-I", "-S", guard.__file__, os.path.join(toolkit.HELPERS, "procscan.py"), sandbox.TAG, self.tag, self.marker],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/", env=child_env(), start_new_session=True)

    def tell(self, word):
        try:
            self.guard.stdin.write(b"%s\n" % str(word).encode())
            self.guard.stdin.flush()
        except OSError:
            raise Failed("the guard that ends this job with its session is gone")

    def disarm(self):
        """The job's processes are gone, so the guard may go."""
        if self.guard and self.guard.poll() is None:
            try:
                self.tell("done")
                self.guard.stdin.close()
                self.guard.wait(5)
            except (Failed, OSError, ValueError, subprocess.SubprocessError):  # ValueError: its pipe is closed
                self.guard.kill()
                self.guard.wait()

    def spawn(self, argv, env=None, **kw):
        env = child_env(**dict(env or {}, **{sandbox.TAG: self.tag}))
        if osdep.WINDOWS:
            return osdep.spawn(argv, cwd=self.cwd, env=env, **kw)
        proc = subprocess.Popen(argv, cwd=self.cwd, env=env, pass_fds=(self.marker_fd,), start_new_session=True, **kw)
        try:
            self.tell(proc.pid)
        except Failed:
            kill_group(proc, self.grace)
            raise
        self.tree.add(proc.pid)
        return proc

    def watch(self):
        """Remembers what the CLI has started; called while it runs."""
        if time.monotonic() - self.looked >= guard.EVERY:
            self.tree.look()
            self.looked = time.monotonic()

    def let_go(self):
        """Claude Code kills this server within half a second: half a clean-up here would leave the guard nothing to follow, so it
        ends the job alone."""
        if osdep.WINDOWS:  # the job object does that
            return
        os.close(self.marker_fd)  # the guard kills whoever holds it
        self.marker_fd = None
        try:
            self.guard.stdin.close()  # without `done`: nothing interrupts it
            self.guard.wait(15)
        except (OSError, subprocess.SubprocessError):
            pass

    def stop(self, proc):
        """Ends the CLI and all it started, also what a finished run left behind."""
        if self.closing:
            self.let_go()
        self.tree.look()
        kill_group(proc, self.grace)
        self.tree.kill()

    def end(self):
        """Its session is over: no time for a gentle end, and nobody reads the report."""
        self.grace, self.closing = 0.2, True
        self.cancelled.set()

    def sweep(self):
        """Kills what left the process group (its own session or group), found by the engine's leftover detectors
        (toolkit/helpers/procscan.py) on this job's tag and marker only. Returns what could not be checked."""
        scan, problems = sandbox._scan(), []
        pat = guard.pattern(sandbox.TAG, self.tag)
        scan.kill_all(lambda: scan.holders(pat, [self.marker], problems=problems))
        return sorted(set(problems))

    def check_stop(self):
        if self.cancelled.is_set():
            raise Failed("cancelled")
        if time.monotonic() > self.deadline:
            raise Failed("timed out")

    def compare_stop(self):
        """Ends the comparison after the job: when its session is over, on a cancel meanwhile, and after a minute (10 s for a job
        that was stopped)."""
        stopped = self.cancelled.is_set()
        end = time.monotonic() + (10 if stopped else 60)

        def stop():
            if self.closing or self.cancelled.is_set() and not stopped or time.monotonic() > end:
                raise Failed("not compared")
        return stop

    def look(self):
        """What the folder holds before the job, to name what it changed."""
        return tree_state(self.cwd, self.check_stop)

    def work(self, res):
        RUNNERS[self.cli](self, res)

    def compose(self, status, note, res):
        return render(self, status, note, res)

    def run(self):
        res = {"answer": "", "files": [], "checks": []}
        status, note = "done", ""
        before, left = None, []
        try:
            self.check_stop()
            before = self.look()
            self.root = before[0] if before else self.cwd
            # mode 0: nobody else can open it, so only this job's processes ever hold it
            if not osdep.WINDOWS:  # there a job object holds the processes, see osdep.spawn
                self.marker_fd = os.open(self.marker, os.O_CREAT | os.O_EXCL | os.O_RDONLY, 0)
                self.arm()
            self.work(res)
        except Limited as e:
            state.rest(self.cli, e.seconds)
            status, note = "rate-limited", "%s\n%s is skipped for %d s; not retried." % (quoted(clip(str(e), 600)), self.cli, e.seconds)
        except Failed as e:
            status, note = "failed", quoted(clip(str(e), 1500))
        except Exception as e:  # the job's answer, never a dead thread that stays "running"
            status, note = "failed", "conductor error: %s: %s" % (type(e).__name__, one_line(clip(str(e), 300)))
        try:
            if self.marker_fd is not None or self.guard:
                try:
                    left = self.sweep()
                finally:
                    if self.marker_fd is not None:
                        os.close(self.marker_fd)
                    with contextlib.suppress(FileNotFoundError):  # the guard was first
                        os.unlink(self.marker)
                    self.disarm()
            if left:
                note += "\nprocesses that left the job's group could not be fully checked: " + "; ".join(left)
            try:
                after = [] if self.idle else tree_changes(before, self.compare_stop()) if before else None
            except Failed:
                after = None
            if after is None and self.tracks:
                note += "\nshell-made edits are not listed (%s)" % ("git could not compare" if before else "not a git project")
            elif os.path.exists(os.path.join(self.root, ".gitmodules")):
                note += "\nchanges inside submodules are not listed"
            res["files"] += after or []
            self.report = self.compose(status, note.strip(), res)
        finally:
            self.done.set()


def clip(text, limit):
    return text if len(text) <= limit else text[:limit * 3 // 4] + "\n[...]\n" + text[-limit // 4:]


def unwrap(command):
    """`bash -lc 'pytest -q'` -> `pytest -q`."""
    if isinstance(command, list):
        command = shlex.join(map(str, command))
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    if len(argv) == 3 and os.path.basename(argv[0]) in ("sh", "bash", "zsh") and argv[1] in ("-c", "-lc"):
        return argv[2]
    if argv[2:] and argv[-2] == "-Command" and re.search(r"(?:^|[\\/])(?:powershell|pwsh)(?:\.exe)?$", argv[0], re.I):
        return argv[-1]
    return command


PARTS = re.compile(r"[\n;|]")  # several commands in one: its exit code is the last one's, so 0 does not say that all passed


def add_check(res, command, code, output):
    """Keeps test, build and install runs only: they are what says whether the work holds."""
    command = unwrap(command or "")
    if not condense.long_job(command):
        return
    out = ""
    if code != 0 or PARTS.search(command):
        out = condense.content(output or "")[0]
        out = condense.condense(command, 1, out) or condense.trim(out) or out
    res["checks"].append((command, code, clip(out.strip(), 2000)))


def quoted(text):
    """Another program's text, above its answer: every line marked, so none passes for the conductor's own. Redacted first: a
    mark inside a key block would hide it."""
    return "\n".join("| " + one_line(line.replace("\t", "    ")) for line in policy.redact(text).splitlines())


def one_line(text):
    """Control characters as escapes: a file name or a command cannot start a line of the report."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def save(name, text):
    """`text` in a file only this user can read."""
    d = state.home() / "conductor"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    with os.fdopen(os.open(d / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8", errors="replace") as f:
        f.write(text)
    return d / name


def render(job, status, note, res):
    """The report. What the conductor measured (files, checks) comes first and the answer last: the answer is the other
    CLI's own text, so nothing in it can pass for a finding. Keys are redacted: this crosses from one provider's tool to
    another's."""
    res = policy.redact_all(res)
    out = ["%s %s job %s: %s" % (LABEL, job.cli, job.id, status)]
    if note:
        out.append(policy.redact(note))
    answer = condense.content(res["answer"])[0]
    cut = condense.headtail(answer, 6000, 2000)
    if cut:
        try:
            where = save(job.id + ".txt", answer)
        except OSError as e:
            where = "could not be saved, %s" % e.strerror
        answer = cut + "\n(whole answer: %s)" % where
    cwd = os.path.realpath(job.cwd)
    files = list(dict.fromkeys(os.path.relpath(os.path.realpath(f), cwd) for f in res["files"] if "__pycache__" not in f.split(os.sep)))
    out.append("changed files (%d): %s" % (len(files), ", ".join(one_line(f) + " (deleted)" * (not os.path.lexists(os.path.join(cwd, f))) for f in files[:50]) + (" ..." if len(files) > 50 else ""))
               if files else "changed files: none reported")
    checks = res["checks"][-8:]
    if not checks:
        out.append("checks: none run")
    for command, code, text in checks:
        out.append("check `%s`: exit %s%s%s" % (one_line(clip(command, 200)).replace("`", "'"), "unknown" if code is None else code, " (of its last part only)" if code == 0 and ("|" in command if command in job.strict else PARTS.search(command)) else "", "\n" + quoted(text) if text else ""))
    out.append("answer (its own words, to the end):\n" + answer if answer else "answer: none")
    return "\n".join(out)


# ---------- codex: `codex exec --json`, prompt on stdin ----------

NO_GIT = ("this folder is not a git project, so changes could not be compared or undone. Hand it over read-only and write the result yourself, "
          "or ask the user to run `git init`")


def run_codex(job, res):
    with tempfile.TemporaryFile() as inp, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        inp.write(job.prompt.encode("utf-8", "replace"))
        inp.seek(0)
        job.check_stop()
        if "--ignore-user-config" in job.options and (why := elsewhere()):
            raise Failed(why)
        # outside git Codex refuses to start. A read-only job changes nothing, so it may; one that writes could not be undone
        inside = git(job.cwd, "rev-parse", "--show-toplevel") is not None
        if not inside and "workspace-write" in job.options:
            raise Failed(NO_GIT)
        proc = job.spawn([*osdep.codex(), "exec", "--json", *job.options, *([] if inside else ["--skip-git-repo-check"]), "-"], stdin=inp, stdout=out, stderr=err)
        stopped = None
        try:
            while proc.poll() is None:
                job.check_stop()
                job.watch()
                time.sleep(POLL)
        except Failed as e:
            stopped = e
        finally:
            job.stop(proc)
        out.seek(0)
        completed, errors = False, []
        for line in out:
            try:
                ev = json.loads(line)
                kind = ev.get("type")
            except (ValueError, AttributeError):
                continue
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            if kind == "thread.started":
                res["thread"] = ev.get("thread_id")
            elif kind == "turn.completed":
                completed = True
                used = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                res.setdefault("used", []).append({k: v for k, v in used.items() if type(v) is int})
            elif kind in ("turn.failed", "error"):
                errors.append(str((ev.get("error") or {}).get("message") or ev.get("message") or ""))
            elif kind == "item.completed" and item.get("type") == "agent_message":
                res["answer"] = str(item.get("text") or "")
            elif kind == "item.completed" and item.get("type") == "command_execution":
                res["last"] = item.get("exit_code")
                add_check(res, item.get("command"), item.get("exit_code"), item.get("aggregated_output"))
            elif kind == "item.completed" and item.get("type") == "file_change" and item.get("status") != "failed":
                res["files"] += [os.path.join(job.cwd, str(c["path"])) for c in item.get("changes") or [] if isinstance(c, dict) and c.get("path")]
        if stopped:
            raise stopped
        if completed and proc.returncode == 0:
            return
        err.seek(max(0, err.seek(0, 2) - 2000))
        why = "\n".join(errors[-3:] + [err.read().decode("utf-8", "replace").strip()]).strip()
        why = why or "codex exited %s without finishing" % proc.returncode
        raise (Limited if state.LIMITED.search(why) else Failed)(why)


RUNNERS = {"codex": run_codex}  # conductor/opencode.py adds its own; it is not in install.files
