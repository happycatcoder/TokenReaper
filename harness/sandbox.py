"""Run shell commands, under a macOS Seatbelt profile when available (the local twin of the watchdog
executor: output through a pipe that a drain thread copies into a file up to OUT_MAX bytes, then closes (the producer gets
SIGPIPE); stdin empty; own process group; the shell's pid is waited on, never pipe EOF; the group is stopped at the timeout)."""
import contextlib
import contextvars
import functools
import glob
import json
import os
import shutil
import stat
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

from . import policy

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
OUT_MAX = 64 * 2**20  # bytes of output of one call; past it the process group is stopped (a full disk loses every write)
HEAD = 65536  # bytes of head and of tail a model command's output keeps; engine reads get every byte


def _signal(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):  # already gone
        pass


def _stop(p):
    """TERM to the group, KILL 2 s later."""
    _signal(p.pid, signal.SIGTERM)
    try:
        p.wait(2)
    except subprocess.TimeoutExpired:
        pass
    _signal(p.pid, signal.SIGKILL)
    p.wait()


TAG = "HARNESS_CALL"  # every model command's environment carries a per-call tag; a process that left the
# group (setsid, a double fork into a new session) keeps it, so the leftover check finds it


def tagged(tag, prefix=False):
    """Pids of live processes whose environment holds TAG=tag, or with `prefix` a TAG value starting with `tag` (/proc on
    Linux, else `ps -E`); an empty set on failure."""
    want, pids = f"{TAG}={tag}", set()
    pat = re.compile(r"(?:^|[\0 ])" + re.escape(want) + (r"[^\0 ]*" if prefix else "") + r"(?=[\0 ]|$)")
    try:
        if os.path.isdir("/proc/self"):
            for d in os.listdir("/proc"):
                if d.isdigit():
                    try:
                        with open(f"/proc/{d}/environ", "rb") as f:
                            if pat.search(f.read().decode("utf-8", "replace")):
                                pids.add(d)
                    except OSError:
                        continue
        else:
            out = subprocess.run(["ps", "-A", "-wwE", "-o", "pid=,command="], capture_output=True, text=True, timeout=10,
                                 errors="replace").stdout
            pids = {l.split(None, 1)[0] for l in out.splitlines() if pat.search(l) and l.split(None, 1)[0].isdigit()}
    except (OSError, subprocess.SubprocessError):
        pass
    pids.discard(str(os.getpid()))
    return pids


def _scan():
    """The one process-detection implementation: the stdlib-only toolkit/helpers/procscan.py, loaded by path (a helper
    runs standalone from a copy, so it cannot import the engine; the engine loads it instead)."""
    import importlib.util
    from . import toolkit
    spec = importlib.util.spec_from_file_location("_harness_procscan", os.path.join(toolkit.HELPERS, "procscan.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


SWEPT, _RUN_LINE = set(), re.compile(r"run (\S+): ")  # run ids swept already; a PROBLEMS line of one run
MARKS, LEADERS, PROBLEMS = {}, {}, []  # per run id: its marker files (one per call), the pgids of its calls that left members; last failed detectors
NAMES = {}  # per run id: the mach name its commands' profile denies (procscan.seatbelt_pids finds what they left by it)
NSIDS = {}  # per run id (Linux): the user namespaces its commands left a process in (procscan.userns_pids finds them)
NSFDS = {}  # per run id (Linux): an fd on each of those namespaces, held until the sweep: a freed namespace's inode is the
# kernel's next one (lowest free number), so an unheld inode would name another run's (or process's) command
HOLDERS = {}  # per run id, the holders (Popen) of its calls that still hold a process (Linux)
_lock = threading.Lock()


def _marker(run, state):
    """A new marker file for one call of `run` (in the run's state root, where no model command can swap it for a link, else
    the system's temp folder if a command deleted the root: never recreated here): the call opens it without CLOEXEC, so
    every descendant, an Apple platform binary whose environment SIP hides included, holds it until it exits."""
    with _lock:
        fd, path = tempfile.mkstemp(prefix=".harness-run-", dir=state if state and os.path.isdir(state) else tempfile.gettempdir())
        os.close(fd)
        MARKS.setdefault(run, []).append(path)
        return path


def _name(pid):
    """'pid name' of a live process, or None."""
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f"{pid} {f.read().strip()}"
    except OSError:
        pass
    try:
        out = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return f"{pid} {os.path.basename(out.strip())}" if out.strip() else None


def canary(run_id):
    """macOS: the run's two canary names (denied, allowed): global (mach service) names no service holds, the last
    rules of every tagged call's profile, so every process of the run answers sandbox_check with deny, allow
    (procscan.canary_pids). Names, not paths: see canary_pids (a path canary did not answer on a real Mac)."""
    return (f"org.tokenreaper.canary.{run_id}.deny", f"org.tokenreaper.canary.{run_id}.allow")


def _canary_rules(c):
    return f"(deny mach-lookup (global-name {json.dumps(c[0])}))(allow mach-lookup (global-name {json.dumps(c[1])}))"


CANARY_OK = []  # [True/False] once tried: the canary pair answers sandbox_check on this machine


def canary_ok():
    """Whether the canary detector works on this machine, tried once: a /bin/sleep started under sandbox-exec with
    a canary pair must be found by procscan.canary_pids, and this process (no such sandbox) must not. It does not: said in
    PROBLEMS with the raw answers (a setsid platform binary that closed its fds is then not found), and the sweep runs
    without it rather than trust a detector that finds nothing."""
    if not CANARY_OK:
        c, why, q = canary(f"selftest-{os.getpid()}"), None, None
        try:
            q = subprocess.Popen([SANDBOX_EXEC, "-p", "(version 1)(allow default)" + _canary_rules(c), "/bin/sleep", "30"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            end, got = time.monotonic() + 5, set()
            while q.pid not in got and q.poll() is None and time.monotonic() < end:  # sandbox-exec applies the profile, then execs
                got = _scan().canary_pids(c, [])
                time.sleep(0.05) if q.pid not in got else None
            if q.pid not in got or os.getpid() in got:
                why = "pid %d answers %s, this process %s" % (q.pid, _scan().canary_codes(q.pid, c), _scan().canary_codes(os.getpid(), c))
        except (OSError, subprocess.SubprocessError) as e:
            why = type(e).__name__
        finally:
            if q is not None:
                q.kill(), q.wait()
        CANARY_OK.append(why is None)
        if why:
            PROBLEMS.append(f"sandbox check (canary) does not work on this machine ({why}): a process of a run that closed its fds "
                            "and called setsid is not found by the sweep")
            print("sandbox:", PROBLEMS[-1], file=sys.stderr)
    return CANARY_OK[0]


HOLD = sys.platform.startswith("linux")  # a tagged call of a run runs under its holder (procscan.hold)


def _holder():
    """The holder program: procscan.py itself (`--hold`), from the toolkit's helpers."""
    from . import toolkit
    return os.path.join(toolkit.HELPERS, "procscan.py")


def _spawn(argv, hold, pass_fds, run=None, **kw):
    """Popen of `argv`, or with `hold` (Linux) procscan.spawn: the same command under its holder (a procscan.Held). A holder that
    cannot start, or is killed during the call, is named in PROBLEMS (never silently); the command then runs as before."""
    return _scan().spawn(argv, _holder(), pass_fds, PROBLEMS, f"run {run}: ", **kw) if hold else subprocess.Popen(
        argv, pass_fds=pass_fds, **kw)


def _release(run_id, holders):
    """Waits for each holder of `run_id` (it exits once nothing of its call is left); one still alive after the sweep is
    killed; one killed by anyone else is said (its orphans went to init). Both in PROBLEMS."""
    for h in holders:
        try:
            h.wait(2)
        except subprocess.TimeoutExpired:
            h.kill(), h.wait()
            PROBLEMS.append(f"run {run_id}: a holder still held a process after the sweep (killed)")
            continue
        if h.returncode:
            PROBLEMS.append(f"run {run_id}: a call's holder was killed (exit {h.returncode}): its orphans went to init")


def sweep(run_id, grace=2.0):
    """Every process of run `run_id` a model command left, TERM, then KILL after `grace`
    seconds; the 'pid name' of each one signalled, sorted. Belongs to the run if its TAG value starts with `<run_id>.` (env,
    non-platform binaries), or it holds the run's marker fd, or it is in a process group of one of its calls (see
    procscan.holders), or on macOS it runs under a profile denying the run's mach name (NAMES), or on Linux it runs in a user
    namespace its commands left (NSIDS), or on Linux it sits below its call's holder (a child subreaper:
    procscan.tree_pids), on macOS its sandbox answers the run's canary (procscan.canary_pids). The last four describe what
    a process cannot drop (its sandbox, its namespace, its ancestry), so a platform binary that closes all fds AND calls
    setsid is found too. A detector that fails is named in PROBLEMS and on stderr, never silently skipped."""
    if not run_id:
        return []
    v, pat = _scan(), re.compile(rb"(?:^|[\0 ])" + re.escape(f"{TAG}={run_id}.".encode()) + rb"[^\0 ]*(?=[\0 ]|$)")
    marks, groups, mach = list(MARKS.get(run_id, ())), list(LEADERS.get(run_id, ())), [NAMES.get(run_id)]
    ns = sorted(NSIDS.get(run_id, ()))
    held = list(HOLDERS.pop(run_id, ()))
    # the canary is a Seatbelt rule: on Linux (where available() is true too) there is no sandbox-exec to test it
    roots, can = [h.pid for h in held if h.poll() is None], canary(run_id) if kind() == "seatbelt" and canary_ok() else None
    # PROBLEMS keeps every line of a run not yet swept (a holder lost during its calls, `run <id>: ...`), this
    # run's and other runs' alike (runs of a fleet share this process); untagged lines (a detector failure, the offline note)
    # were said when they were added, and a swept run's lines by its sweep: those go.
    PROBLEMS[:] = [x for x in PROBLEMS if (m := _RUN_LINE.match(x)) and m[1] not in SWEPT]
    find = lambda: v.holders(pat, marks, groups, PROBLEMS, mach, ns, roots, can) - {os.getpid()} - set(roots)
    pids = find()
    names = {p: n for p in pids if (n := _name(p))}
    for p in names:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(p, signal.SIGTERM)
    end = time.monotonic() + grace
    while names and time.monotonic() < end and find() & set(names):
        time.sleep(0.1)
    def left():
        """The run's processes now: one forked since the first scan (by a process answering TERM) is killed and named too."""
        got = find()
        names.update({p: n for p in got - set(names) if (n := _name(p))})
        return got
    v.kill_all(left)  # always: a process the first scan missed is found by the second
    for m in marks:
        with contextlib.suppress(OSError):
            os.unlink(m)
    MARKS.pop(run_id, None), LEADERS.pop(run_id, None), NAMES.pop(run_id, None), NSIDS.pop(run_id, None)
    for f in NSFDS.pop(run_id, ()):  # the run's namespaces are released: their inodes may name later ones
        with contextlib.suppress(OSError):
            os.close(f)
    if run_id in PLACED:  # Linux: the leftovers are gone, so no placeholder is held open any more
        _unplace(run_id)
    if seen := ABSENT.pop(run_id, None):  # Linux: what a process left behind made after the last command goes too
        for p, own in [(p, a) for p, a in seen.items() if a is not False]:
            ws = max((os.path.realpath(r) for r in list(_FIRST) if p.startswith(os.path.realpath(r).rstrip("/") + "/")), key=len,
                     default=None)
            _guard(ws, [p], {p: own}) if ws else None
    _release(run_id, held)
    SWEPT.add(run_id)
    said = [x for x in PROBLEMS if not (m := _RUN_LINE.match(x)) or m[1] == run_id]  # another run's lines wait for its sweep
    if said:
        print("sandbox.sweep:", "; ".join(sorted(set(said))), "(a process that left its run may outlive it)", file=sys.stderr)
    return sorted((f"{p} {n.split(None, 1)[1]}" for p, n in names.items()), key=lambda x: int(x.split()[0]))


def survivors(pgid, tag=None, marks=(), names=(), roots=()):
    """'pid name' of the live processes of one call: its process group `pgid`, and with `tag` every process carrying it in its
    environment, with `marks` every holder of the call's marker files, with `names` every process under a profile
    denying one of them (str) or in one of the user namespaces (int), with `roots` everything below the call's holder
    (procscan.holders: the one detector set)."""
    pat = re.compile(rb"(?:^|[\0 ])" + re.escape(f"{TAG}={tag}".encode()) + rb"(?=[\0 ]|$)") if tag else None
    bad = []
    try:
        mine = _scan().holders(pat, marks, [pgid], bad, [n for n in names if isinstance(n, str)],
                               [n for n in names if isinstance(n, int)], roots) - set(roots)
        out = subprocess.run(["ps", "-A", "-o", "pid=,stat=,comm="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as e:
        mine, out, bad = set(), "", bad + [f"process list failed ({type(e).__name__})"]
    if bad:  # a scan that could not run is never an empty answer without a word
        print("sandbox.survivors:", "; ".join(bad), "(a process left running may not be named)", file=sys.stderr)
    rows = [l.split(None, 2) for l in out.splitlines()]
    return [f"{r[0]} {os.path.basename(r[2])}" for r in rows if len(r) == 3 and r[0].isdigit() and int(r[0]) in mine
            and not r[1].startswith("Z")]


LINUXBOX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "linuxbox.py")  # the Linux profile
_LINUX = []  # the probe's answer, once per process


def kind():
    """The profile this machine enforces: "seatbelt" (macOS sandbox-exec), "linux" (Landlock ABI 6 and
    unprivileged user, mount and network namespaces, probed once by running the whole profile) or None (no sandbox)."""
    if sys.platform == "darwin":
        return "seatbelt" if os.path.exists(SANDBOX_EXEC) else None
    if not sys.platform.startswith("linux"):
        return None
    if not _LINUX:
        try:
            _LINUX.append(subprocess.run([sys.executable, "-I", "-S", LINUXBOX, "--probe"], stdin=subprocess.DEVNULL,
                                         capture_output=True, timeout=30, env={"PATH": "/usr/bin:/bin"}).returncode == 0)
        except (OSError, subprocess.SubprocessError):
            _LINUX.append(False)
    return "linux" if _LINUX[0] else None


def available():
    return kind() is not None


def boxed():
    """True when this process already runs under a Seatbelt profile (the trap trial's box hides sandbox-exec,
    so `available` is False there). libsystem_sandbox's sandbox_check(pid, NULL, 0) is nonzero for a sandboxed process; if the
    call is missing, a Mac without a visible sandbox-exec is taken as boxed (it ships on every macOS). Other systems: no."""
    if sys.platform != "darwin":
        return False
    try:
        import ctypes
        f = ctypes.CDLL(None).sandbox_check
        f.argtypes, f.restype = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int], ctypes.c_int
        return f(os.getpid(), None, 0) != 0  # 1 is boxed and an error (-1) fails closed
    except (OSError, AttributeError):
        return not os.path.exists(SANDBOX_EXEC)


# every child's environment is built from this allowlist, never inherited whole
ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "TZ", "USER", "LOGNAME", "SHELL", "JAVA_HOME",
            "GOPATH", "GOROOT", "CARGO_HOME", "RUSTUP_HOME", "NVM_DIR", "PYENV_ROOT", "VIRTUAL_ENV", "CONDA_PREFIX",
            "PKG_CONFIG_PATH", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "HTTP_PROXY", "HTTPS_PROXY",
            "NO_PROXY", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")  # the last: tools.write removes stale bytecode under it
SECRET_RE = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|COOKIE|SESSION", re.I)
SECRET_PREFIX = ("HARNESS_", "AWS_", "GITHUB_", "GH_")
SECRET_NAMES = {"SSH_AUTH_SOCK", "GPG_AGENT_INFO"}
ENGINE_ONLY = set()  # folders only the engine's own commands (not a model's, not workspace code) may write: the suite's restore copies
_mode = threading.local()  # trusted: engine-owned paths only (see `trusted`); reads: named paths an engine command may read (see `reading`)
OUTSIDE = set()  # outputs the task names outside the workspace (the run adds them): the profile lets a command write and read them
KEY_ENVS = set()  # api_key_env names of the run's configured providers (the run adds them); the catalog's are added here


def _key_envs():
    try:
        from .catalog import CATALOG
        return KEY_ENVS | {p["api_key_env"] for p in CATALOG if p.get("api_key_env")}
    except Exception:  # an unreadable catalog drops nothing more: the name rules above still hold
        return set(KEY_ENVS)


@functools.lru_cache(4096)
def _secret_name(pattern, name):
    """Whether `pattern` is in the name: the same for one name every time, so it is looked at once (names only, never a value)."""
    return bool(pattern.search(name))


def secret(name, keys=None):
    """True for an environment name never passed to a child, even when ENV_KEEP lists it. `keys`: _key_envs(), read once for
    many names."""
    return _secret_name(SECRET_RE, name) or name.startswith(SECRET_PREFIX) or name in SECRET_NAMES \
        or name in (_key_envs() if keys is None else keys)


def scratch(state):
    """The folder a run's commands write in besides the workspace (its `home` and `tmp`): beside the state root,
    never inside it, so nothing under the root is a model command's to write. None without a root."""
    return state.rstrip("/") + ".rw" if state else None


def _made(state, *names):
    """The named folders of `scratch(state)`, made 0700 when missing. The shared temp folder above lets anyone plant a name
    there first: one that is a link, no folder or another user's stops the run (RootChanged), it is never followed."""
    top = scratch(state)
    out = [os.path.join(top, n) for n in names]
    for p in (top, *out):
        with contextlib.suppress(FileExistsError):
            os.mkdir(p, 0o700)
            os.chmod(p, 0o700)  # whatever the umask
        st = os.lstat(p)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            _refuse(p)
    return out


def drop_tree(root):
    """`root` removed whole, folders without write access included; a link in it is removed, never followed. False when
    `root` is no folder (or a link) or a part of it stays."""
    if not root or os.path.islink(root) or not os.path.isdir(root):
        return False
    for d, dirs, _ in os.walk(root):
        for x in dirs:
            if not os.path.islink(p := os.path.join(d, x)):
                with contextlib.suppress(OSError):
                    os.chmod(p, 0o700)
    shutil.rmtree(root, ignore_errors=True)
    return not os.path.exists(root)


def child_env(tag=None, state=None):
    """The environment of every command this module starts (model and engine): ENV_KEEP names of os.environ that are not
    `secret`, a proxy value holding `@` (a password) dropped, TAG=tag for a model command. Under the Seatbelt profile with
    the run's state root HOME and GIT_CONFIG_GLOBAL point into its `scratch`: the real home is
    read-denied there. TMPDIR (TMP, TEMP) points into the scratch whenever the run has a state root, profile or not
    (on a host without the profile a check's temp files went to the shared /tmp and outlived the run, so a second
    run saw the first one's files)."""
    env = {k: v for k in ENV_KEEP if (v := os.environ.get(k)) is not None and not secret(k)
           and not (k.endswith("_PROXY") and "@" in v)}
    if "PATH" in env:  # an empty or relative entry (`.`) would run what the model left in the working folder first
        env["PATH"] = os.pathsep.join(e for e in env["PATH"].split(os.pathsep) if e and os.path.isabs(e))
    if state and os.path.isdir(state):  # a deleted state root is never re-created here (state loss is harmless)
        # the run's temp folder is its own with or without a sandbox; the shared /tmp let a check's
        # scratch file outlive its run and feed the next one
        tmp, = _made(state, "tmp")
        env.update(TMPDIR=tmp, TMP=tmp, TEMP=tmp)
        if available():  # the real home is read-denied under the profile only: unboxed, its tools' config stays in use
            home, = _made(state, "home")
            env.update(HOME=home, GIT_CONFIG_GLOBAL=os.path.join(home, ".gitconfig"))
    if tag:
        env[TAG] = tag
    return env


# reads denied under every folder that holds user data (the home folder, other users' and other
# runs' files, mounted volumes, the shared temp folders, the keychains) except the workspace, the run's state root and
# its spill folder; system and toolchain folders (/usr, /bin, /System, /Library, /opt, /Applications) stay readable
READ_DENY = ("/Users", "/Volumes", "/private/tmp", "/private/var/tmp", "/private/var/folders", "/private/var/root",
             "/Library/Keychains")
TEMP_ROOTS = ("/private/tmp", "/private/var/folders")  # writable without a state root (and then readable: a read-deny on a
# writable folder is bypassed by `mv`)
# the same kinds of folder on Linux (homes, mounted volumes, shared temp, per-user runtime sockets)
LINUX_READ_DENY = ("/home", "/root", "/media", "/mnt", "/tmp", "/var/tmp", "/run/user")
LINUX_TEMP_ROOTS = ("/tmp", "/var/tmp")


def _temps(box=None):
    """The system temp folders of the profile `box` (default: this machine's)."""
    return LINUX_TEMP_ROOTS if (box or kind()) == "linux" else TEMP_ROOTS
# keychain: no keychain lookup and no `security` tool from a command, every local mode
KEYCHAIN = ('(deny mach-lookup (global-name "com.apple.SecurityServer"))(deny mach-lookup (global-name "com.apple.securityd.xpc"))'
            '(deny process-exec (literal "/usr/bin/security"))(deny appleevent-send)')
# escape routes: no AppleScript, no `open`, no launchd jobs, no pasteboard, and no Launch Services by
# its API either (LSOpenCFURLRef started an app of the workspace outside the sandbox)
ESCAPE = ('(deny process-exec (literal "/usr/bin/osascript") (literal "/usr/bin/open") (literal "/bin/launchctl"))'
          '(deny mach-lookup (global-name "com.apple.pasteboard.1"))(deny lsopen)')
# no other process's arguments or exec-time environment (sysctl KERN_PROCARGS2 returns both to
# a same-user process). Seatbelt needs both rules: either alone still answers.
PROCS = ('(deny sysctl-read (sysctl-name-prefix "kern.procargs"))'
         '(deny process-info*)(allow process-info* (target same-sandbox))')
UI_PORT = "HARNESS_UI_PORT"  # the UI's port; a command may not connect to it


def ui_port_rule():
    """The deny of outbound connections to the UI's port on this machine; "" when HARNESS_UI_PORT is unset or no port
    number (1-65535, digits only: the value is written into the profile)."""
    v = os.environ.get(UI_PORT, "")
    return f'(deny network-outbound (remote ip "localhost:{int(v)}"))' if v.isascii() and v.isdigit() and 0 < int(v) < 65536 else ""


# folders holding secrets, relative to the home folder: denied last, so no re-allow (a PATH entry, a toolchain root) opens them
SECRET_DIRS = (".ssh", ".aws", ".gnupg", ".harness", ".config/gcloud", "Library/Keychains", ".netrc", ".docker", ".config/gh",
               ".git-credentials", ".npmrc", ".kube", ".cargo/credentials", ".cargo/credentials.toml", ".pypirc", ".azure",
               ".config/hub", ".gitconfig", ".config/git/credentials")
# environment names whose value is a toolchain folder: kept readable (and executable) under the read-deny
TOOL_ENVS = ("JAVA_HOME", "GOPATH", "GOROOT", "CARGO_HOME", "RUSTUP_HOME", "NVM_DIR", "PYENV_ROOT", "VIRTUAL_ENV", "CONDA_PREFIX")


def _sub(paths):
    return " ".join(f"(subpath {json.dumps(p, ensure_ascii=False)})" for p in paths)  # non-ASCII paths written as they are


def _ancestors(path):
    """Every folder above `path`, up to but not including `/`."""
    out = []
    while (path := os.path.dirname(path)) not in ("/", ""):
        out.append(path)
    return out


def _lit(paths):
    return " ".join(f"(literal {json.dumps(p, ensure_ascii=False)})" for p in paths)


def _unsafe_root(path, home):
    """`/`, the home folder or a folder above it, or a secret folder (or inside one): never a re-allowed root."""
    return path == "/" or home == path or home.startswith(path.rstrip("/") + "/") or any(
        path == d or path.startswith(d + "/") for d in secret_dirs(home))


def linked(path):
    """A link at any part of `path`: its real path is not its normalised absolute path (macOS's own /tmp, /var, /etc links excepted,
    and the temp folder the engine's own environment names, TMPDIR, taken at its real path: a root mkdtemp makes under a linked
    TMPDIR is no link; a link below it still is)."""
    a, r = os.path.abspath(path), os.path.realpath(path)
    t = os.path.abspath(tempfile.gettempdir())
    if t != "/" and (a == t or a.startswith(t + "/")):
        a = os.path.realpath(t) + a[len(t):]
    return r != a and r != "/private" + a


# git in the box on macOS: /usr/bin/git, like /usr/bin's other developer tools (clang, make, python3), is an
# xcrun shim: it looks up the active developer folder and keeps a cache under the per-user folders in /private/var/folders,
# which the profile denies (READ_DENY), so git in the box failed with an xcrun error whenever /usr/bin/git came first on PATH.
# Root cause: the shim's lookup, not git. The engine asks once, outside the box, for the developer folder (`DEVELOPER_DIR`, else
# `xcode-select -p`); a boxed command gets its usr/bin right before /usr/bin on PATH (the real binaries the shims stand for;
# nothing earlier on PATH, a Homebrew git say, is shadowed), DEVELOPER_DIR set (a tool that still calls xcrun skips the
# lookup), and read access to the folder (tool_roots). No developer folder: said once in PROBLEMS, PATH unchanged.
DEV = []  # [real path or None] once asked


def developer_dir():
    """The active developer folder (macOS) whose usr/bin/git exists, asked once outside the box; None elsewhere or if none."""
    if not DEV:
        d = None
        if sys.platform == "darwin":
            d = os.environ.get("DEVELOPER_DIR")
            if not d:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    d = subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, text=True, timeout=10).stdout.strip()
            d = os.path.realpath(d) if d else None
            if not (d and os.access(os.path.join(d, "usr", "bin", "git"), os.X_OK)):
                PROBLEMS.append(f"no developer folder with git ({d or 'xcode-select -p gave none'}): /usr/bin's developer tools "
                                "(git, clang, make) fail in the box with an xcrun error")
                print("sandbox:", PROBLEMS[-1], file=sys.stderr)
                d = None
        DEV.append(d)
    return DEV[0]


def dev_path(path, dev):
    """PATH with `dev`/usr/bin right before the first /usr/bin (the xcrun shims); unchanged without /usr/bin or `dev`."""
    return _before_usr_bin(path, os.path.join(dev, "usr", "bin") if dev else None)


def _before_usr_bin(path, bin_):
    parts = path.split(os.pathsep)
    if not bin_ or "/usr/bin" not in parts or bin_ in parts:
        return path
    i = parts.index("/usr/bin")
    return os.pathsep.join(parts[:i] + [bin_] + parts[i:])


def mac_sdk(dev):
    """The SDK folder the xcrun shims hand to clang and swiftc in SDKROOT: without it the real binaries behind them, which a
    boxed command gets, find no system header. The command line tools' place, then Xcode's; None when `dev` has neither."""
    return next((p for s in ("SDKs/MacOSX.sdk", "Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk")
                 if os.path.isdir(p := os.path.join(dev, s))), None)


# Apple's mktemp puts a name without a template into the per-user temp folder whatever TMPDIR says (its man page), and the box
# refuses that folder; -p names the run's own. A call with a template, a -p or a long option goes through as it is.
MKTEMP = """#!/bin/sh
own=
case " $*" in *" --"*) own=1;; esac
while getopts :dp:qt:u o; do case $o in p|:|\\?) own=1;; esac; done
[ -z "$own" ] && [ $OPTIND -gt $# ] && [ -n "$TMPDIR" ] && exec /usr/bin/mktemp -p "$TMPDIR" "$@"
exec /usr/bin/mktemp "$@"
"""


def mac_bin(state):
    """The folder in the state root (no command writes there) with the `mktemp` wrapper above, made when missing; None
    without a state root (then the per-user temp folder is writable) or when it cannot be made."""
    if kind() != "seatbelt" or not (state and os.path.isdir(state)):
        return None
    d = os.path.join(os.path.realpath(state), "macbin")
    p = os.path.join(d, "mktemp")
    try:
        if not os.path.isfile(p):
            os.makedirs(d, 0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d)  # replaced whole: calls run side by side
            with os.fdopen(fd, "w") as f:
                f.write(MKTEMP)
            os.chmod(tmp, 0o500)
            os.replace(tmp, p)
    except OSError:
        return None
    return d


def _python_roots():
    """The folders of the Python installations behind the interpreters on PATH: uv, pyenv, conda and python.org's CI builds sit in the home
    folder, and a PATH entry opens their `bin` alone, so no Python started there. Each link on the way is followed; a folder counts only when it holds
    a standard library, a venv's config or pyenv's versions, so `~/.local/bin/python3` does not open `~/.local`."""
    out = set()
    for q in _pythons(os.environ.get("PATH", "")).values():
        for _ in range(10):
            root = os.path.dirname(os.path.dirname(q))
            if (os.path.isfile(os.path.join(root, "pyvenv.cfg")) or glob.glob(os.path.join(glob.escape(root), "lib", "python3*", "os.py"))
                    or os.path.basename(os.path.dirname(q)) == "shims" and os.path.isdir(os.path.join(root, "versions"))):
                out |= {os.path.realpath(root)}
                if sys.platform == "darwin":  # Seatbelt also judges the reading of a link, at the link's own path
                    out |= {os.path.join(os.path.realpath(os.path.dirname(root)), os.path.basename(root))}
            if not os.path.islink(q):
                break
            q = os.path.normpath(os.path.join(os.path.realpath(os.path.dirname(q)), os.readlink(q)))
    return out


def tool_roots():
    """Real paths of the PATH entries and of the toolchain variables' folders (CARGO_HOME: its bin folder only), those that
    exist and are not `_unsafe_root`: a PATH entry that is `/` or $HOME opens nothing. On macOS also the
    developer folder (developer_dir: the real binaries behind /usr/bin's xcrun shims, and git's own libexec and share)."""
    home = os.path.realpath(os.path.expanduser("~"))
    vals = os.environ.get("PATH", "").split(os.pathsep) + [
        os.path.join(os.environ.get(k, ""), "bin") if k == "CARGO_HOME" and os.environ.get(k) else os.environ.get(k, "")
        for k in TOOL_ENVS] + ([developer_dir() or ""] if available() else [])
    return sorted({r for v in vals if v and os.path.isabs(v) and os.path.isdir(v)
                   and not _unsafe_root(r := os.path.realpath(v), home)}
                  | {r for r in _python_roots() if not _unsafe_root(r, home)})


# Choke point: a command the engine starts (not a model's, not under `untrusted()`) may write the
# whole state root (`full`) and has the workspace as cwd, where model-written json.py / zipfile.py / pip.py shadow the stdlib.
# `run` gives every such command PYTHONSAFEPATH=1 + PYTHONNOUSERSITE=1 (no cwd, script folder or user site on sys.path, in any
# nested `sh -c 'python3 x.py'`; PYTHONPATH is never passed, see ENV_KEEP). Python < 3.11 ignores PYTHONSAFEPATH: the engine's own
# python calls also carry `-I`, and `_shims` wraps every nested one. Workspace code (tests, checks) runs under `untrusted()`: it needs its own folder.
PY_SAFE = {"PYTHONSAFEPATH": "1", "PYTHONNOUSERSITE": "1"}
# `git` in the workspace: the same choke point for git. Its cwd is the workspace, so a
# git started there finds the workspace's repository by discovery and runs what its .git/config names (core.fsmonitor, diff.external,
# core.pager, an alias, a filter or textconv driver, core.hooksPath and the hooks, core.sshCommand) with the engine's full rights; the
# run's own home .gitconfig (GIT_CONFIG_GLOBAL under the profile) is model-writable too. Root cause: repository discovery and the
# writable config files. GIT_DIR names no repository (git then opens none, by discovery or otherwise: no repo config, no hooks, no
# attributes drivers), GIT_CONFIG_GLOBAL leaves no user config file (home or XDG: the model can write both), so no key names a program;
# the system file is not a command's to write; GIT_EXEC_PATH is never passed (not in ENV_KEEP: git's compiled-in folder). An engine git that needs a repository would have to
# name it on its own command line (none does). Model commands and workspace code (`untrusted()`) keep plain git.
GIT_SAFE = {"GIT_DIR": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull}
ENGINE_SAFE = {**PY_SAFE, **GIT_SAFE}
# (GIT_CONFIG_NOSYSTEM and GIT_TERMINAL_PROMPT are left out; a mutant test proves each key here needed: the system file is not a command's to write, and an engine command runs in its
# own session with stdin empty and no controlling terminal, so git has no terminal to prompt on.)
_PY_NAME = re.compile(r"(?:python|pypy)(?:\d+(?:\.\d+)?)?w?")


def _pythons(path):
    """{name: path} of every Python interpreter name on `path` (python, python3, python3.9, pypy3, ...), the first on the
    path winning as a shell finds it."""
    found = {}
    for d in path.split(os.pathsep):
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            q = os.path.join(d, n)
            if n not in found and _PY_NAME.fullmatch(n) and os.path.isfile(q) and os.access(q, os.X_OK):
                found[n] = q
    return found


@contextlib.contextmanager
def _shims(model, state):
    """Python < 3.11: PYTHONSAFEPATH is ignored below 3.11 (/usr/bin/python3 here is 3.9.6), so an engine command's
    nested `sh -c 'python3 x.py'` (or `env python3`, a `#!/usr/bin/env python3` tool) would put the workspace on sys.path. Every
    engine command (not a model's, not workspace code) gets a fresh folder of same-named wrappers, `exec <interpreter> -I "$@"`,
    first on PATH, removed after it. No interpreter is probed or run here; `-I` is safe on every Python 3 (on 3.11+ it adds only
    -E -s), and a Python 2 refuses `-I` (fail-closed). The folder is in the state root, which a model's command
    cannot write, so no leftover process can swap a wrapper. An interpreter named by an absolute path is not wrapped:
    `/x/python3 script.py` puts the script's own folder on sys.path, not the cwd, and every engine `-c` / `-m` string carries `-I`."""
    d = None
    try:
        if not model and not getattr(_mode, "strict", False):
            found = _pythons(child_env(None, None).get("PATH", ""))
            if found:
                own = state and os.path.isdir(state)
                d = tempfile.mkdtemp(prefix=".pyshim.", dir=os.path.realpath(state) if own else None)
                for n, q in found.items():
                    fd = os.open(os.path.join(d, n), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
                    with os.fdopen(fd, "w") as f:
                        f.write(f'#!/bin/sh\nexec {shlex.quote(q)} -I "$@"\n')
        _mode.shim = d
        yield
    finally:
        _mode.shim = None
        if d:
            shutil.rmtree(d, ignore_errors=True)


MODEL_RUN = "HARNESS_MODEL_RUN"  # set for a model's command only, never for an engine run (untrusted or plain)


@contextlib.contextmanager
def trusted():
    """The command started inside provably runs no workspace or model-written code (engine-owned paths only): it gets the
    engine-only allows (ENGINE_ONLY writes, `reading` paths). Every other command runs under the model's profile."""
    old, _mode.trusted = getattr(_mode, "trusted", False), True
    try:
        yield
    finally:
        _mode.trusted = old


@contextlib.contextmanager
def untrusted():
    """The command started inside runs workspace code (a test, a model's check): like a model's command it writes only the
    run's scratch home and tmp, never the state root. Not an engine allow either way (see `trusted`)."""
    old, _mode.strict = getattr(_mode, "strict", False), True
    try:
        yield
    finally:
        _mode.strict = old


@contextlib.contextmanager
def readonly(path):
    """The command started inside runs in `path` (its working folder) with no write there: a baseline run of a check script on
    the untouched copy leaves it as it was; its writes go to the run's tmp (TMPDIR)."""
    old, _mode.ro = getattr(_mode, "ro", ()), tuple(getattr(_mode, "ro", ())) + (path,)
    try:
        yield
    finally:
        _mode.ro = old


@contextlib.contextmanager
def reading(paths):
    """The engine's own scan of named paths (a task's output folder, an image the read tool was asked for): those paths are
    readable to engine commands started inside, never the secret folders."""
    old, _mode.reads = getattr(_mode, "reads", ()), tuple(getattr(_mode, "reads", ())) + tuple(p for p in paths if p)
    try:
        yield
    finally:
        _mode.reads = old


def secret_dirs(home):
    return [os.path.join(home, d) for d in SECRET_DIRS] + ["/Library/Keychains"]


def _writes(ws, state, outside, engine=False, temps=TEMP_ROOTS):
    """The folders a command under the profile may write (real paths): the workspace, the run's state root, the task's
    named outputs and /dev; without a state root the system temp folders instead of the root and the outputs.
    Against tampering a model's command (and workspace code) writes the shell's home and tmp, which lie in
    the run's `scratch` beside the state root; the whole root is the engine's to write."""
    if not state:
        return [ws, *temps, "/dev"]
    st = os.path.realpath(state)
    rw = scratch(st)
    return [ws, *([st] if engine else []), os.path.join(rw, "home"), os.path.join(rw, "tmp"), *outside, "/dev"]


def _under(path, roots):
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


def writable(path, shell, cwd=None, state=None):
    """Whether a model's command may write `path`, so whether a file there (the run's
    inbox, its answers) could be forged by the model. No shell: no command runs (the file tools stay in the workspace).
    A shell under the Seatbelt profile: the profile's write folders (with `cwd`, `state` and the named outputs when given).
    A shell without a profile (Linux, a Mac without sandbox-exec): anything this user may write, judged at the nearest
    folder that exists."""
    if not shell:
        return False
    real = os.path.realpath(path)
    if available():
        home = os.path.realpath(os.path.expanduser("~"))
        outside = sorted(set(sum(_outside(OUTSIDE, home), []))) if state else []  # what the profile opens, as it opens it
        return _under(real, _writes(os.path.realpath(cwd or "/"), state, outside, temps=_temps())[0 if cwd else 1:])  # [0] is cwd
    while not os.path.exists(real) and real not in ("/", ""):
        real = os.path.dirname(real)
    return os.access(real, os.W_OK)


WRITE_ROOTS = (*TEMP_ROOTS, "/dev")  # beside cwd, the Seatbelt profile's write-allowed roots without a state root


def shell_can_write(path, sandboxed, state=None):
    """True when no sandbox keeps a shell command from writing under `path`: no sandbox
    for the run, or `path` under a write-allowed root of the profile. With a state root a model's command
    writes only its scratch home and tmp besides the workspace, so a linked folder is never writable then."""
    p = os.path.realpath(path)
    if sandboxed and state:
        return any(p == r or p.startswith(r + "/") for r in (*(os.path.join(scratch(os.path.realpath(state)), n) for n in ("home", "tmp")), "/dev"))
    return not sandboxed or any(p == r or p.startswith(r + "/") for r in (*_temps(), "/dev"))


class RootChanged(BaseException):
    """A pinned root (workspace, state root, a named folder) is now another folder or a link: the run stops, nothing runs.
    A BaseException on purpose: the engine's `except Exception` guards must not swallow it."""


_PIN = {}  # root path as given -> (real path, st_dev, st_ino), recorded the first time a command uses it
_FIRST = {}  # root path as given -> (real path, was a link) of its first sighting: kept until release(), never re-learned
REFUSED = []  # what the profile or the pin check refused, for the log


def _refuse(p):
    REFUSED.append(p)
    print(f"sandbox: root {p} changed since the run started: stopping", file=sys.stderr)
    raise RootChanged(p)


def _pin(p):
    """Pin root `p` (None when it is not there). The first sighting fixes its real path for the whole run: any later pin must
    see that same real path and no new link at the path or above it, never "whatever is on disk now"."""
    real, link = os.path.realpath(p), os.path.islink(p)
    if not os.path.isabs(p):
        return None  # a relative name has no fixed meaning (the process's cwd moves): resolved each time
    if _FIRST.setdefault(p, (real, link)) != (real, link):
        _refuse(p)
    try:
        st = os.stat(p)
    except OSError:
        return None
    _PIN[p] = (real, st.st_dev, st.st_ino)
    return _PIN[p]


def _resolve(p):
    """The real path of root `p`, resolved once (the first sighting in the run) and never again: the profile and every later
    command keep that path, so a link swapped in for the folder later opens nothing."""
    return (_PIN.get(p) or _pin(p) or (_FIRST.get(p) or (os.path.realpath(p),))[:1])[0]


def check_pins(paths):
    """Fail closed: raise RootChanged when a root of this command changed real path, became or sits under a new link, or (while
    pinned) changed folder (inode). A lost or unpinned root is pinned again, against its first real path."""
    for p in paths:
        if p and p in _FIRST:
            before = _PIN.pop(p, None)
            now = _pin(p)
            if before and now and now != before:
                _refuse(p)


def unpin(path):
    """The engine itself re-made root `path` (a scratch copy it replaces): its inode may change at the next use, its real path
    and the absence of a link may not."""
    _PIN.pop(path, None)


def release():
    """The run is over: forget its pinned roots."""
    _PIN.clear()
    _FIRST.clear()
    del REFUSED[:]


def _outside(paths, home):
    """(folders, files) of named paths the profile opens: a folder as a subpath of its real path, a file as the literal node
    in its resolved parent; a link is refused (a link to ~/.zshrc must not open ~/.zshrc), as is a secret or broad root."""
    subs, lits = [], []
    for o in sorted({p for p in paths if p}):
        if linked(o):  # a link at any part, not only the last
            REFUSED.append(o)
            continue
        if os.path.isdir(o):
            r, into = _resolve(o), subs
        elif not os.path.lexists(o):  # not made yet: a file or a folder, so the name and what lies under it; with folders
            # above it not made either, the highest of those (the command makes them: nothing that exists opens)
            while (up := os.path.dirname(o)) and up != o and not os.path.lexists(up):
                o = up
            r, into = os.path.join(_resolve(os.path.dirname(o) or "."), os.path.basename(o)), subs
        else:
            r, into = os.path.join(_resolve(os.path.dirname(o) or "."), os.path.basename(o)), lits
        if not _unsafe_root(r, home):
            into.append(r)
    return subs, lits


# the engine runs a named check again, and workspace tests (auto_test), under `untrusted()`; the
# model ran the same command a moment before, so an effect outside the workspace (a push, an upload, a package registry, a
# daemon's socket) would happen twice and the write guard cannot put it back. Writes outside the workspace and the run's
# scratch home/tmp are already denied; these rules close the rest: nothing leaves the machine. No outbound connection except to
# this machine's loopback (a check of a served task talks to its server there) and to a socket inside the workspace or the
# run's scratch; the name service (mDNSResponder: its socket and its mach names) stays closed, because a lookup is itself a
# message off the machine (`<secret>.attacker.example`). `localhost` by name then resolves only if the
# system resolver answers it without the name service (/etc/hosts); offline_ok's probe finds out and, if it does not, says so
# in PROBLEMS (use 127.0.0.1). Designs weighed and rejected: the name service allowed with a filter that passes loopback
# names only (Seatbelt filters the connection, never a query's content: not expressible); the run's environment/hosts
# pointing tools at 127.0.0.1 (macOS has no per-process hosts file, and SIP strips DYLD_* for platform binaries: covers
# almost nothing); the name service closed and /etc/hosts left to answer (built).
# Last match wins, so the loopback allow comes last (placed before the unix-socket deny, a Mac denied
# 127.0.0.1). Which path filter `remote unix-socket` takes is not documented, so the forms in OFFLINE_FORMS are each tried
# once on this machine by a probe that must connect to loopback and to a socket inside, and be refused a socket outside, an
# address outside and the lookup of an outside name (offline_ok); the first form that passes is used. None passes: the rules
# are left out and said in PROBLEMS (never silently): a profile that blocks loopback would fail every served check.
OFFLINE_FORMS = ("path-prefix", "subpath", "path-regex")
NAME_SERVICE = ("com.apple.dnssd.service", "com.apple.mDNSResponder")  # mach names of the name service (its socket: below)
OUTSIDE_NAME = "example.com"  # a name any working resolver answers: the probe's lookup must fail under the rules


def _sock(form, root):
    """The `remote unix-socket` filter for `root` and everything below it, in path filter `form`; None if it cannot be said."""
    if form == "path-prefix":  # a prefix of the path string: "/ws" alone would also open "/ws2"
        return f"(remote unix-socket (path-prefix {json.dumps(root.rstrip('/') + '/', ensure_ascii=False)}))"
    if form != "path-regex":
        return f"(remote unix-socket ({form} {json.dumps(root, ensure_ascii=False)}))"
    if '"' in root or "\n" in root:
        return None
    return f'(remote unix-socket (path-regex #"^{re.escape(root.rstrip("/"))}(/|$)"))'


def _offline(ws, rw, form="path-prefix"):
    socks = " ".join(x for x in (_sock(form, r) for r in (ws, rw) if r) if x)
    names = " ".join(f"(global-name {json.dumps(n)})" for n in NAME_SERVICE)
    return ('(deny network-outbound (remote ip "*:*"))'
            f'(deny network-outbound {_sock(form, "/")})' + (f"(allow network-outbound {socks})" if socks else "")
            + f"(deny mach-lookup {names})"
            '(allow network-outbound (remote ip "localhost:*"))')


OFFLINE_OK = []  # [form or None] once tried: the path filter form whose rules pass the probe on this machine, None if none does

# The probe (run under each candidate profile): each argument is `want|kind|target`, want "ok" (connects / resolves) or "no"
# (refused by the sandbox: EPERM/EACCES, never a timeout; for a name: no address), kind "ip" (host:port, a name is resolved),
# "unix" (a path) or "name" (a lookup only). Prints one line per argument not as wanted; exit 0: all as wanted.
PROBE = r"""import errno, socket, sys
bad = []
for spec in sys.argv[1:]:
    want, kind, target = spec.split("|", 2)
    try:
        if kind == "name":
            socket.getaddrinfo(target, 443, proto=socket.IPPROTO_TCP)
        elif kind == "unix":
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(3)
            s.connect(target)
            s.close()
        else:
            host, port = target.rsplit(":", 1)
            socket.create_connection((host, int(port)), timeout=3).close()
        got = "ok"
    except socket.gaierror:
        got = "no" if kind == "name" else "no name"
    except OSError as e:
        got = "no" if e.errno in (errno.EPERM, errno.EACCES) else "error %s" % (e.errno,)
    if got != want:
        bad.append("%s %s: %s" % (kind, target, got))
print("\n".join(bad))
sys.exit(1 if bad else 0)
"""


def _listeners(root):
    """Loopback TCP and two unix-socket servers (root/in/s, root/out/s) that accept and close; -> (port, inside, outside, close)."""
    import socket
    socks = [socket.create_server(("127.0.0.1", 0))]
    paths = []
    for sub in ("in", "out"):
        os.makedirs(os.path.join(root, sub))
        paths.append(os.path.join(root, sub, "s"))
        u = socket.socket(socket.AF_UNIX)
        u.bind(paths[-1])
        u.listen(8)
        socks.append(u)

    def serve(srv):
        with contextlib.suppress(OSError):
            while True:
                srv.accept()[0].close()

    for srv in socks:
        threading.Thread(target=serve, args=(srv,), daemon=True).start()
    return socks[0].getsockname()[1], paths[0], paths[1], lambda: [x.close() for x in socks]


def offline_ok():
    """The path filter form (OFFLINE_FORMS) whose offline rules this machine's sandbox-exec both accepts and
    enforces as meant (PROBE: loopback and a socket inside allowed; a socket outside, 192.0.2.1 and the lookup of
    OUTSIDE_NAME refused), tried once; None, said in PROBLEMS, when no form does. `localhost` by name is probed too: if it
    does not resolve under the rules (the name service stays closed), the form is still used and PROBLEMS says so. A lookup of
    OUTSIDE_NAME that fails outside the sandbox too is said: the probe then proves nothing about lookups on this machine."""
    if not OFFLINE_OK:
        # never under TMPDIR: a unix socket's path holds 103 bytes (107 on Linux), and a longer one read as "rules refused"
        root = os.path.realpath(tempfile.mkdtemp(prefix="off", dir=next((d for d in ("/private/tmp", "/tmp") if os.path.isdir(d)), None)))
        why, notes = [], []
        try:
            port, inside, outside, close = _listeners(root)
            try:
                name = f"ip localhost:{port}: "
                specs = [f"ok|ip|127.0.0.1:{port}", f"ok|ip|localhost:{port}", f"ok|unix|{inside}", f"no|unix|{outside}",
                         "no|ip|192.0.2.1:443", f"no|name|{OUTSIDE_NAME}"]
                for form in OFFLINE_FORMS:
                    prof = "(version 1)(allow default)" + _offline(os.path.dirname(inside), None, form)
                    try:
                        r = subprocess.run([SANDBOX_EXEC, "-p", prof, sys.executable, "-I", "-S", "-c", PROBE, *specs],
                                           capture_output=True, text=True, timeout=60)
                    except (OSError, subprocess.SubprocessError) as e:
                        why.append(f"{form}: {type(e).__name__}")
                        continue
                    bad = [x for x in r.stdout.splitlines() if x]
                    if r.returncode in (0, 1) and all(x.startswith(name) for x in bad):
                        OFFLINE_OK.append(form)
                        if bad:
                            notes.append(f"`localhost` by name does not resolve in offline mode ({bad[0][len(name):]}): "
                                         "engine runs of workspace code reach this machine as 127.0.0.1 only")
                        break
                    why.append(f"{form}: exit {r.returncode} {('; '.join(bad) or r.stderr.strip())[:200]}")
            finally:
                close()
            if OFFLINE_OK:
                r = subprocess.run([sys.executable, "-I", "-S", "-c", PROBE, f"ok|name|{OUTSIDE_NAME}"], capture_output=True,
                                   text=True, timeout=60)
                if r.returncode:
                    notes.append(f"{OUTSIDE_NAME} does not resolve outside the sandbox either: the offline probe could not "
                                 "prove that lookups are closed")
        except (OSError, subprocess.SubprocessError) as e:
            why.append(f"probe setup: {type(e).__name__}")
        finally:
            shutil.rmtree(root, ignore_errors=True)
        if not OFFLINE_OK:
            OFFLINE_OK.append(None)
            notes.append("sandbox-exec refused or did not enforce the offline rules (" + "; ".join(why)
                         + "): engine runs of workspace code keep the network")
        for n in notes:
            PROBLEMS.append("offline: " + n)
            print("sandbox:", PROBLEMS[-1], file=sys.stderr)
    return OFFLINE_OK[0]


def _floor(cwd, state, reads, box="seatbelt"):
    """The folder sets every profile is built from (one computation; Seatbelt text and the Linux spec format it, `box`
    naming which, for its deny and temp folders): the refusals of a linked or home-holding root first."""
    temps = _temps(box)
    home = os.path.realpath(os.path.expanduser("~"))
    for r in (cwd, state):  # a working folder or state root is judged at its first use: no link, nothing that holds the home
        if r and r != "/" and r not in _FIRST and (linked(r) or _unsafe_root(os.path.realpath(r), home)):
            _refuse(r)
    ws = _resolve(cwd)
    own = [] if ws == "/" else [ws]  # the engine's `/` working folder (absolute-path writes) grants nothing: only the roots below
    st = _resolve(state) if state else None
    rw = scratch(st)
    deny = list(LINUX_READ_DENY if box == "linux" else READ_DENY) + [home]
    engine = bool(getattr(_mode, "engine", False))
    osub, olit = _outside(list(OUTSIDE) + (list(ENGINE_ONLY) if engine else []), home)
    esub = osub if engine else []  # an engine command re-makes the suite folder and its copies (restore, scratch base)
    rsub, rlit = _outside(getattr(_mode, "reads", ()) if engine else (), home)
    writes = _writes(ws, st, osub, bool(getattr(_mode, "full", False)), temps)[0 if own else 1:]  # a model's command writes nothing of the state root
    if not state:
        deny = [d for d in deny if d not in temps]
    allow = own + ([st, rw] if st else []) + [_resolve(r) for r in reads if r] + ((osub + rsub) if state else [])
    alit = (olit + rlit) if state else []
    # the roots and every folder above them cannot be removed, renamed or replaced by a command (a link swapped in for one)
    fixed = sorted({q for r in [ws, st, *osub, *((os.path.join(rw, n) for n in ("home", "tmp")) if rw else ())] if r for q in ([r] if r not in esub else []) + _ancestors(r) if os.path.exists(q)})
    return {"home": home, "ws": ws, "own": own, "st": st, "rw": rw, "deny": deny, "writes": writes, "allow": allow, "alit": alit,
            "olit": olit if state else [], "secret": secret_dirs(home), "tools": tool_roots(), "fixed": fixed,
            "ro": any(_resolve(r) == ws for r in getattr(_mode, "ro", ())), "temps": temps}


def profile(cwd, state=None, reads=(), canary=None, names=(), spec=None):
    """Seatbelt profile (last match wins): writes only to cwd, /dev and the run's `scratch` home and tmp (an engine
    command: its state root too); reads denied under READ_DENY
    and the real home, allowed again for cwd, the state root and scratch, `reads` and the tool roots (never the secret folders of the
    home); the keychain, the escape routes and the UI's port closed. The exact ancestor folders of cwd, state root and `reads` (literals, never their
    contents) keep their metadata readable: `git` and `mkdir -p` stat each folder above the workspace. Without a state root (its creation, or a run that has none)
    writes also go to the system temp folders, which then stay readable: a read-deny on a writable folder is bypassed by
    `mv` (BUILD-KEYSAFE finding 4). `names`: mach names denied, so the sweep finds every process under this profile (they
    are random hex names no service has: the deny changes nothing else). `spec` (Policy.profile, None
    for hacker: the text above, byte for byte) adds its mode's rules: `ro` folders and files no write reaches (a later
    deny: last match wins), `net` false closes the network but local unix sockets, `tmp` false takes the system temp
    folders off the write list. `canary` (denied, allowed), the run's, closes the profile: the sweep finds every
    process of the run by its sandbox (procscan.canary_pids); `_mode.offline` (an engine run of workspace code) adds the
    offline rules. The spec's network deny comes after them: a mode that closes the network keeps it closed, the
    offline rules' loopback allow (last match wins) never reopens it."""
    f = _floor(cwd, state, reads, "seatbelt")
    home, ws, writes, allow, alit, olit, secret, tools = (f[k] for k in (
        "home", "ws", "writes", "allow", "alit", "olit", "secret", "tools"))
    if spec and not spec.get("tmp", True):
        writes = [w for w in writes if w not in f["temps"]]
    parents = sorted({q for a in allow + alit + tools for q in _ancestors(a)})  # tools: Python resolves its own path through them, or does not start
    # the tool roots are allowed except the secret folders, in one rule: no later deny to order against
    tool_rule = (f"(allow file-read* (require-all (require-any {_sub(tools)}) (require-not (require-any {_sub(secret)}))))"
                 if tools else "")
    # deny last wins: the ws/state/outside allows above may sit over a secret folder (a root's link target), so close them again
    nosecret = f"(deny file-read* {_sub(secret)})"
    wl = f"(allow file-write* {_lit(olit)})" if olit else ""
    al = f"(allow file-read* {_lit(alit)})" if alit else ""
    nolink = f"(deny file-write-unlink {_lit(f['fixed'])})" if f["fixed"] else ""
    # no write to a dotfile or dot-folder of the home folder (a shell rc, authorized_keys), nor to a secret folder, whatever
    # root was allowed above; a root that sits inside a home dot-folder is allowed again, never a secret folder
    dots = f"(deny file-write* (regex {json.dumps('^' + re.escape(home) + '/[.]')}))"
    inside = [w for w in writes if w.startswith(home + "/.")]
    dots += f"(allow file-write* {_sub(inside)})" if inside else ""
    dots += f"(deny file-write* {_sub(secret)})"
    ro = f"(deny file-write* {_sub([ws])})" if f["ro"] else ""
    net = ""
    if spec:  # after every allow, so no allow above reopens them
        ro += f"(deny file-write* {_sub(m)})" if (m := _mode_ro(spec, ws)) else ""
        net = "" if spec.get("net", True) else "(deny network*)(allow network* (local unix))"
    return (f"(version 1)(allow default)(deny file-write*)(allow file-write* {_sub(writes)}){wl}"
            f"(deny file-read* {_sub(f['deny'])})(allow file-read* {_sub(allow)}){al}{tool_rule}{nosecret}"
            f"(allow file-read-metadata {_lit(parents)}){nolink}{dots}{ro}{KEYCHAIN}{ESCAPE}{PROCS}"
            + (_offline(ws if f["own"] else None, f["rw"], offline_ok()) if getattr(_mode, "offline", False) and offline_ok() else "")
            + net + ui_port_rule()
            + "".join(f'(deny mach-lookup (global-name "{n}"))' for n in names if n and re.fullmatch(r"[a-z.]+[0-9a-f]+", n))
            + (_canary_rules(canary) if canary else ""))


def _mode_ro(spec, ws):
    """The spec's read-only paths (names relative to the working folder: `.git`, `.vscode/tasks.json`) under its real path."""
    return sorted({os.path.join(ws, n) for n in spec.get("ro", ()) if n and not os.path.isabs(n) and ".." not in n.split("/")})


def _except(root, out):
    """Paths whose subtrees together hold all of `root` except every path of `out` (real paths) and what lies under it:
    `root` itself when no path of `out` is at or under it, else each entry of each folder on the way down to them. A link
    is no rule (Landlock judges what it points to at its own path); an entry made later at a split level gets nothing."""
    inside = [o for o in out if o == root or o.startswith(root.rstrip("/") + "/")]
    if not inside:
        return [root]
    if root in inside:
        return []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [q for n in names if not os.path.islink(p := os.path.join(root, n)) for q in _except(p, inside)]


def linux_spec(cwd, state=None, reads=(), spec=None, fd=None):
    """The Linux twin of `profile` as linuxbox.py's spec (same floor, same mode rules). Landlock grants
    and never denies, so a deny becomes "everything else": reads cover `/` but READ_DENY and the home (then the roots
    allowed again), and no granted path holds a secret folder (a root over one is split around it). Seatbelt's last-match
    rules become kernel objects: `fixed` roots under a write root are mount points (EBUSY on rename or removal), `ro`
    paths read-only binds, the session bus folder an empty tmpfs (the keyring's door, as the keychain deny on macOS)."""
    f = _floor(cwd, state, reads, "linux")
    ws, secret = f["ws"], f["secret"]
    writes = [w for w in f["writes"] if not (f["ro"] and w == ws)]  # readonly(): the working folder is not written
    if spec and not spec.get("tmp", True):
        writes = [w for w in writes if w not in f["temps"]]
    writes += f["olit"]
    cover = lambda roots: sorted({q for r in roots if r and not any(r == d or r.startswith(d + "/") for d in secret)
                                  for q in _except(r, secret)})
    read = cover(_except("/", f["deny"]) + f["allow"] + f["alit"] + f["tools"])
    wr = cover(_dotless(writes, f["home"]))
    under = lambda p: any(p == w or p.startswith(w.rstrip("/") + "/") for w in wr)
    pin = [q for q in f["fixed"] if under(os.path.dirname(q))]
    ro = [p for p in (_mode_ro(spec, ws) if spec else []) if under(p)]
    # a read-only path's top folder below a write root is pinned too: a folder holding a bind could be renamed away
    pin += sorted({t for p in ro if (t := _top(p, wr)) and t != p and os.path.isdir(t) and not os.path.islink(t)})
    run_ = f"/run/user/{os.getuid()}"
    hidden = [run_] if os.path.isdir(run_) and not any(run_.startswith(w + "/") or w.startswith(run_ + "/") for w in wr + f["allow"]) else []
    maps = _tmp_maps(read + wr + pin + ro + hidden + _tmp_link(), f["st"]) if f["st"] and os.path.isdir(os.path.join(f["rw"], "tmp")) else []
    if maps:  # the run's tmp is granted itself, so a path under the mounted folder reaches its rules (the walk from
        tmp = maps[0][1]  # /tmp/x meets the run's tmp as a mount root, never the scratch above it); no new rights
        read = sorted(set(read) | {tmp}) if any(tmp == r or tmp.startswith(r.rstrip("/") + "/") for r in read) else read
        wr = sorted(set(wr) | {tmp}) if under(tmp) else wr
    out = {"read": read, "write": wr, "pin": sorted(set(pin), key=len), "ro": ro,
           "hide": hidden, "net": not spec or spec.get("net", True), "map": maps if maps and tmp in read else []}
    port = os.environ.get(UI_PORT, "")
    if out["net"] and port.isascii() and port.isdigit() and 0 < int(port) < 65536:
        out["deny_tcp"] = [int(port)]
    if fd is not None:
        out["fd"] = fd
    return out


TEMP_MAP = ("/tmp", "/var/tmp")  # the shared temp folders a Linux box may show as the run's own tmp


def _tmp_link():
    """[the engine's temp folder as TMPDIR spells it] when a link leads to it, else []: `linked` lets a root be named through
    that link, and commands name files so. A TEMP_MAP folder holding the link must not be mapped: the mount would cover the
    link, and every path through it would be gone inside the box."""
    t = os.path.abspath(tempfile.gettempdir())
    return [t] if os.path.realpath(t) != t else []


def _tmp_maps(grants, st):
    """[[folder, <scratch>/tmp]] for each TEMP_MAP folder the box shows as the run's temp folder: those with
    no granted path at or under them. A grant under one would sit under the run's tmp once it is mounted there, and a
    Landlock rule holds for everything beneath its folder (mounts included): the run's tmp rights would reach it."""
    if not st:
        return []
    under = lambda p, d: p == d or p.startswith(d + "/")  # noqa: E731
    return [[d, os.path.join(scratch(st), "tmp")] for d in TEMP_MAP if not any(under(g, d) for g in grants)]


def _dotless(roots, home):
    """Seatbelt's deny of every write to a dot entry of the home folder, for Landlock, which only grants: a write root
    that holds the home (a temp folder when HOME is under it) is split around the home, and the home's own entries but its
    dot entries are granted again. A new file directly in the home is then refused too (Landlock cannot grant a name that
    does not exist yet), which is stricter than macOS. A root that lies inside a home dot-folder is kept as it is."""
    out = []
    for r in roots:
        if r and (home == r or home.startswith(r.rstrip("/") + "/")):
            out += _except(r, [home])
            try:
                out += [os.path.join(home, n) for n in sorted(os.listdir(home)) if not n.startswith(".")
                        and not os.path.islink(os.path.join(home, n))]
            except OSError:
                pass
        else:
            out.append(r)
    return out


def _top(p, roots):
    """The first folder of `p` below the write root that holds it (p itself when it lies directly in the root)."""
    for r in sorted(roots, key=len, reverse=True):
        if p.startswith(r.rstrip("/") + "/"):
            return os.path.join(r, os.path.relpath(p, r).split("/")[0])
    return None


def _text(f, model):
    """The bytes of output file `f` as text; a model command's keeps HEAD bytes of head and of tail."""
    size = os.fstat(f.fileno()).st_size
    f.seek(0)
    if model and size > 2 * HEAD:
        head = f.read(HEAD)
        i = next((i for i in (1, 2, 3) if head[-i] >= 0xC0 or head[-i] < 0x80), 0)  # the last byte that starts a character
        if i and head[-i] >= 0xC0 and i < (2 if head[-i] < 0xE0 else 3 if head[-i] < 0xF0 else 4):
            head = head[:-i]  # the head ends on a UTF-8 character boundary: drop a character the cut split
        f.seek(size - HEAD)
        tail = f.read(HEAD)
        tail = tail[next((k for k in range(3) if tail[k] & 0xC0 != 0x80), 3):]  # the tail starts on one: skip a split character's rest
        data = head + f"\n[... {size - len(head) - len(tail)} bytes omitted ...]\n".encode() + tail
    else:
        data = f.read()
    return data.decode("utf-8", "replace").replace("\r\n", "\n")


def _drain(r, fd, cap):
    """Copy pipe `r` into file `fd` (its own dup) up to `cap` bytes, then close both: past the cap the writer's next write
    gets SIGPIPE, so the bytes on disk never pass `cap` (bounded by the kernel's pipe, not by a poll)."""
    n = 0
    try:
        while n < cap and (b := os.read(r, min(65536, cap - n))):
            n += os.pwrite(fd, b, n)
    except OSError:
        pass
    finally:
        os.close(r)
        os.close(fd)


GONE = "the run's output folder was removed"


class Watch:
    """The run's one stop test, read where the engine waits (a command here, a send and each
    stream line of the provider). Set when the caller's `stop` event is set; when HARNESS_WATCH_PARENT=1 was set at start
    and this process's parent is not the one that started it: HARNESS_PARENT_PID where the parent says it (the UI server), so
    one that died before this look is seen too, else the parent at this look; and when the run's events file `fd` has no link left (its folder or the file was removed: nothing is recreated there)."""

    def __init__(self, stop=None, fd=None, watch=None):
        watch = os.environ.get("HARNESS_WATCH_PARENT") == "1" if watch is None else watch
        said = os.environ.get("HARNESS_PARENT_PID", "")
        self.stop, self.fd = stop, fd
        self.ppid = None if not watch else int(said) if said.isascii() and said.isdigit() and int(said) else os.getppid()

    def why(self):
        if self.stop is not None and self.stop.is_set():
            return "stopped"
        if self.ppid is not None and os.getppid() != self.ppid:
            return "the parent process is gone"
        if self.fd is not None:
            try:
                if os.fstat(self.fd).st_nlink == 0:
                    return GONE
            except OSError:
                return GONE
        return None

    def is_set(self):
        return self.why() is not None

    def set(self):
        if self.stop is not None:
            self.stop.set()

    def wait(self, secs):
        """Sleep `secs` seconds or until the stop: True when it is set."""
        if self.stop is None and self.ppid is None:  # no stop to look for (a removed folder is seen at the next event)
            time.sleep(secs)
            return self.is_set()
        while not self.is_set():
            if secs <= 0:
                return False
            (getattr(self.stop, "wait", None) or time.sleep)(min(secs, 1.0))
            secs -= 1.0
        return True


SPEC = contextvars.ContextVar("harness_spec", default=None)  # the run's mode spec (Policy.profile)


@contextlib.contextmanager
def profiled(spec):
    """Commands started inside run under `spec` (the run's mode; the approval point: a granted command's)."""
    tok = SPEC.set(spec)
    try:
        yield
    finally:
        SPEC.reset(tok)


ABSENT = {}  # per run id: {protected path absent at its first command: the links on the way to it then; else False} (Linux: no bind exists for a missing path)


def _guard(ws, names, gone):
    """Linux: a read-only path that did not exist when its run began has no bind to stop it, so the
    engine takes away what a command made there: the first link on the way to it (never followed), else the path itself.
    `gone`: path -> the links on the way when it was first seen (`_links`). Such a link is the user's: it stays, and what
    was made behind it goes only when it lies in the workspace. -> the relative names removed."""
    out = []
    for p in names:
        if p not in gone:
            continue
        for cur in _between(ws, p):
            if _owned(cur, gone[p]):
                if not os.path.realpath(cur).startswith(os.path.realpath(ws).rstrip("/") + "/"):
                    break  # outside the workspace no command can write
                continue
            if os.path.islink(cur) or cur == p and os.path.lexists(cur):
                with contextlib.suppress(OSError):
                    shutil.rmtree(cur) if os.path.isdir(cur) and not os.path.islink(cur) else os.unlink(cur)
                    out.append(os.path.relpath(cur, ws))
                break
            if not os.path.isdir(cur):
                break
    return out


def _before(ws, guard, seen):
    """The read-only paths with no bind for this command (`seen`: path -> its `_links` while it is to stay absent, else False): one absent now
    is guarded from now on; one that a process left by an earlier command made meanwhile is taken away first."""
    for p in guard:
        if (own := seen.get(p)) is not None and own is not False and (
                os.path.lexists(p) or any(os.path.islink(q) and not _owned(q, own) for q in _between(ws, p))):
            _guard(ws, [p], {p: own})
        elif not os.path.lexists(p):
            if seen.get(p, False) is False:
                seen[p] = _links(ws, p)
        else:
            seen.setdefault(p, False)
    return {p: seen[p] for p in guard if seen.get(p, False) is not False}


def _links(ws, p):
    """{path: target} of the links on the way from `ws` to `p`."""
    return {q: os.readlink(q) for q in _between(ws, p) if os.path.islink(q)}


def _owned(q, links):
    """True when `q` is one of `links` and still leads where it led."""
    return q in links and os.path.islink(q) and os.readlink(q) == links[q]


def _between(ws, p):
    """The paths from the first component under `ws` down to `p`."""
    cur, out = ws, []
    for part in os.path.relpath(p, ws).split("/"):
        cur = os.path.join(cur, part)
        out.append(cur)
    return out


PLACED = {}  # per run id (Linux): {named output: (inode, mtime_ns)} of the empty placeholders the engine made for it


def _place(run, home):
    """Linux: Landlock grants only what exists, so a named output outside the workspace (a file the task
    expects, absent, in a folder that exists) gets an empty placeholder before the command, granted as the literal file
    it is on macOS; its folder stays closed. `_unplace` takes it away again unless the command wrote it. Folders above it
    not made yet (dest/output/flag.txt, no dest) are made first, as placeholders too: still only the file is
    granted (`mkdir -p` of them then succeeds), and `_unplace` removes each one left empty."""
    held = PLACED.setdefault(run, {})
    for o in sorted(OUTSIDE):
        top = o
        while (up := os.path.dirname(top)) != top and not os.path.lexists(up):
            top = up
        par = os.path.dirname(top)
        if (o in held or os.path.lexists(o) or not os.path.isabs(o) or not os.path.isdir(par) or linked(par)
                or _unsafe_root(os.path.join(os.path.realpath(par), os.path.relpath(o, par)), home)):
            continue
        dirs = [d for d in reversed([os.path.dirname(o)] + _ancestors(os.path.dirname(o))) if d == top or d.startswith(top + "/")]
        try:
            for d in dirs:
                os.mkdir(d, 0o777)
                held[d] = (os.lstat(d).st_ino, None)  # None: a folder placeholder
            fd = os.open(o, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o666)
        except OSError:
            continue  # a folder made before the failure stays held: _unplace removes it
        try:
            st = os.fstat(fd)
            held[o] = (st.st_ino, st.st_mtime_ns)
        finally:
            os.close(fd)


def _held(path, pids):
    """Some process of `pids` has `path` open."""
    for pid in pids:
        with contextlib.suppress(OSError):
            for f in os.listdir(f"/proc/{pid}/fd"):
                with contextlib.suppress(OSError):
                    if os.readlink(f"/proc/{pid}/fd/{f}") == path:
                        return True
    return False


def _unplace(run, pids=()):
    """Remove each placeholder of `run` that no command wrote (same inode, still empty, mtime unchanged) and that no process
    left running (`pids`) holds open; one written is the command's output and stays."""
    held = PLACED.get(run, {})
    for o, (ino, mt) in sorted(held.items(), key=lambda x: (x[1][1] is None, -len(x[0]))):  # files, then folders deepest first
        if mt is None:  # a folder placeholder: removed when still the one made and empty, kept while a held file lies in it
            if not any(k.startswith(o + "/") for k in held):
                with contextlib.suppress(OSError):
                    if os.lstat(o).st_ino == ino and stat.S_ISDIR(os.lstat(o).st_mode):
                        os.rmdir(o)  # fails on a folder the command wrote in: its output, kept
                held.pop(o)
                _PIN.pop(o, None)
            continue
        try:
            st = os.lstat(o)
        except OSError:
            held.pop(o)
            continue
        if st.st_ino != ino or not stat.S_ISREG(st.st_mode) or st.st_size or st.st_mtime_ns != mt:
            held.pop(o)
            continue
        if _held(o, pids):
            continue
        with contextlib.suppress(OSError):
            os.unlink(o)
        held.pop(o)
        _PIN.pop(o, None)
    if not held:
        PLACED.pop(run, None)


def run(command, cwd, timeout, model=False, state=None, reads=(), run=None, stop=None, spec=None):
    with _shims(model, state):
        return _run(command, cwd, timeout, model, state, reads, run, stop, SPEC.get() if spec is None else spec)


def _ns(r, wait=10.0):
    """(inode, fd) of the user namespace linuxbox.py sends on socket `r` (closed here): the fd holds the namespace, so the
    inode names it alone while the fd is open; None when none came (the profile failed, nothing ran)."""
    import select
    import socket
    with socket.socket(fileno=r) as s:
        if not select.select([s], [], [], wait)[0]:
            return None
        try:
            data, fds, _, _ = socket.recv_fds(s, 64, 1)
        except OSError:
            return None
    for f in fds[1:]:
        os.close(f)
    if fds and data.strip().isdigit() and os.fstat(fds[0]).st_ino == int(data):
        return int(data), fds[0]
    if fds:
        os.close(fds[0])
    return None


def _keep_ns(run, ino, fd):
    """After a call: its namespace still holding a process (or unknown) stays held for the sweep; else its fd is closed and
    nothing of it is kept (its inode may name the next namespace)."""
    try:
        live = bool(_scan().userns_pids([ino]) - {os.getpid()})
    except Exception:
        live = True  # a failed scan keeps it: the sweep looks again
    if run and live:
        NSIDS.setdefault(run, set()).add(ino)
        NSFDS.setdefault(run, []).append(fd)
    else:
        os.close(fd)


def _run(command, cwd, timeout, model, state, reads, run, stop, spec):
    """(exit code, stdout, stderr). `model`: a model's shell command: stderr merged into stdout in order, output cut to
    head and tail, a background job left running is named in stderr; an engine command keeps both streams whole and its
    group's leftovers are killed. A timeout stops the whole group and raises subprocess.TimeoutExpired whose `output`
    holds the output so far. The shell's pid is waited on, never pipe EOF: a child holding the pipe cannot hang it.
    Any exit of the wait (a cancel, an error) stops the command's group first. `stop` set during the
    command stops its group and raises the provider's Stopped.
    `state`: the run's state root, `reads`: more folders the command may read (the spill folder) under the profile.
    `run`: the run's id, the prefix of a model command's tag (`sweep` finds what the run left by it)."""
    argv = ["/bin/sh", "-c", command]
    tagged_ = bool(model or getattr(_mode, "strict", False))
    box = kind() if available() else None
    names = (NAMES.setdefault(run, f"org.harness.run.{os.urandom(8).hex()}") if run else None,
             f"org.harness.call.{os.urandom(8).hex()}") if tagged_ and box == "seatbelt" else ()
    nsr = nsw = sfd = None
    guard, gone = [], set()
    if box:
        check_pins([cwd, state, *reads, *OUTSIDE, *ENGINE_ONLY])
        if state and os.path.isdir(state):  # before the profile: it pins (macOS) and grants (Landlock) only what exists
            _made(state, "home", "tmp")
        was = getattr(_mode, "engine", False), getattr(_mode, "full", False), getattr(_mode, "offline", False)
        _mode.engine = not model and getattr(_mode, "trusted", False)
        _mode.full = not model and not getattr(_mode, "strict", False)  # may write the whole state root (the engine's own copies)
        try:  # this command's profile only: the next one (or a profile built directly) never inherits them
            if box == "seatbelt":
                _mode.offline = not model and getattr(_mode, "strict", False)  # workspace code the engine starts
                argv = [SANDBOX_EXEC, "-p", profile(cwd, state, reads, canary(run) if tagged_ and run else None, names, spec)] + argv
            else:  # the user namespace comes back as an fd on a socket (the sweep's detector)
                if state:  # named outputs are opened only with a state root, as on macOS
                    _place(run, os.path.realpath(os.path.expanduser("~")))
                nsr, nsw = (s.detach() for s in socket.socketpair()) if tagged_ else (None, None)
                sfd = os.memfd_create("harness-spec")  # the spec through an fd: argv caps one argument at 128 KiB
                with open(sfd, "wb", closefd=False) as f:
                    f.write(json.dumps(linux_spec(cwd, state, reads, spec, nsw)).encode())
                os.lseek(sfd, 0, os.SEEK_SET)
                argv = [sys.executable, "-I", "-S", LINUXBOX, f"fd:{sfd}", "--"] + argv
        except BaseException:
            for f in (nsr, nsw, sfd):
                if f is not None:
                    os.close(f)
            raise
        finally:
            _mode.engine, _mode.full, _mode.offline = was
            if spec and spec.get("ro"):
                guard, seen = _mode_ro(spec, _resolve(cwd)), ABSENT.setdefault(run, {}) if run else {}
                gone = _before(_resolve(cwd), guard, seen)
    busy = []
    try:
        return _call(argv, command, cwd, timeout, model, state, run, stop, tagged_, names, nsr, nsw, guard, gone, box, busy,
                     sfd)
    finally:
        if run in PLACED:
            _unplace(run, busy)


@contextlib.contextmanager
def _held_signals():
    """A Python handler of SIGINT, SIGTERM or SIGHUP waits until the block ends (main thread only: no other runs handlers).
    On a loaded host a command runs before its Popen returns; an interrupt there left it with nobody to stop it.
    The handler is swapped, never the mask: a mask is inherited by the command."""
    got, old = [], {}
    try:
        if threading.current_thread() is threading.main_thread():
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                if callable(h := signal.getsignal(s)):
                    old[s] = h
                    signal.signal(s, lambda *a: got.append(a))
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    for a in got:
        old[a[0]](*a)


def _call(argv, command, cwd, timeout, model, state, run, stop, tagged_, names, nsr, nsw, guard, gone, box, busy, sfd=None):
    """_run's command itself, its profile built; `busy` gets the pids it left running."""
    with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
        pipes = [os.pipe()] + ([] if model else [os.pipe()])
        mfd = mark = p = got = None
        try:  # from the command's start on, every exit stops it
            try:
                tag = (f"{run}." if run else "") + os.urandom(6).hex() if tagged_ else None  # <run id>.<nonce>
                mark = _marker(run, state) if model and run else None
                mfd = os.open(mark, os.O_RDONLY | os.O_NOFOLLOW) if mark else None  # inherited by every descendant
                env = child_env(tag, state)
                if model:
                    env[MODEL_RUN] = "1"
                elif not getattr(_mode, "strict", False):
                    env.update(ENGINE_SAFE)
                    if getattr(_mode, "shim", None):
                        env["PATH"] = os.pathsep.join([_mode.shim, env.get("PATH", "")])
                if available() and (dev := developer_dir()) and "PATH" in env:  # no xcrun lookup in the box
                    env["PATH"], env["DEVELOPER_DIR"] = dev_path(env["PATH"], dev), dev
                    if sdk := mac_sdk(dev):
                        env.setdefault("SDKROOT", sdk)
                    if state and "TMPDIR" in env:  # else swiftc and clang -fmodules write to the per-user cache: refused
                        env.setdefault("CLANG_MODULE_CACHE_PATH", os.path.join(env["TMPDIR"], "clang-modules"))
                if "PATH" in env and (own := mac_bin(state)):
                    env["PATH"] = _before_usr_bin(env["PATH"], own)
                # a tagged call of a run runs under its holder (Linux); the box's fds (spec, namespace socket) pass
                # through the holder to the command (inherited across its fork and exec), the holder itself keeps none of them
                with _held_signals():
                    p = _spawn(argv, HOLD and tagged_ and bool(run), tuple(f for f in (mfd, nsw, sfd) if f), run, cwd=cwd,
                               stdin=subprocess.DEVNULL, stdout=pipes[0][1], stderr=pipes[-1][1], start_new_session=True, env=env)
            except BaseException:
                if nsr is not None:
                    os.close(nsr)
                raise
            finally:
                if mfd:
                    os.close(mfd)
                for f in (nsw, sfd):
                    if f is not None:
                        os.close(f)
                for _, w in pipes:
                    os.close(w)
            # the call's clock starts before the namespace handshake (as R's holder start runs under it): a slow
            # holder or box start is part of the call, never an extra wait of up to 10 s outside its timeout
            end, why = time.monotonic() + timeout, None
            got = _ns(nsr, max(0.0, min(10.0, end - time.monotonic()))) if nsr is not None else None
            if got:
                names = (None, got[0])
            drains = [threading.Thread(target=_drain, args=(r, os.dup(f.fileno()), OUT_MAX), daemon=True)
                      for (r, _), f in zip(pipes, (fo, fe))]
            for t in drains:
                t.start()
            while why is None:
                try:
                    p.wait(max(0.0, min(0.1, end - time.monotonic())))
                    break
                except subprocess.TimeoutExpired:
                    if stop is not None and stop.is_set():
                        why = "stop"
                    elif os.fstat(fo.fileno()).st_size + os.fstat(fe.fileno()).st_size >= OUT_MAX:
                        why = "size"
                    elif time.monotonic() >= end:
                        why = "time"
            if why:
                _stop(p)
        except BaseException:
            if p is not None and p.poll() is None:  # a cancel or an error in the wait never leaves the command running
                _stop(p)
            if got:
                os.close(got[1])
            if getattr(p, "holder", None) and run:
                HOLDERS.setdefault(run, []).append(p.holder)  # what left the group goes at the sweep
            raise
        h = getattr(p, "holder", None)  # a procscan.Held
        left = survivors(p.pid, tag, [mark] if mark else (), names[1:], [h.pid] if h else ()) if tag and not why else []
        busy += [int(x.split()[0]) for x in left if x.split()[0].isdigit()]
        if model and run and left:
            LEADERS.setdefault(run, set()).add(p.pid)  # a group with live members: the sweep finds them by it (an emptied group's pgid may be reused)
        if not model or why == "stop":
            _signal(p.pid, signal.SIGKILL)  # an engine command (or a stopped run's) leaves nothing behind
            if h:  # what left the group (setsid) is below the holder: killed too
                for k in _scan().tree_pids([h.pid]) if h.poll() is None else ():
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(k, signal.SIGKILL)
        if h:  # the holder exits once nothing of its call is left; one that still holds something waits for the sweep
            try:
                h.wait(1 if not left or not model or why == "stop" else 0.05)
            except subprocess.TimeoutExpired:
                HOLDERS.setdefault(run, []).append(h)
        if got:
            _keep_ns(run, *got)
        if not model and getattr(_mode, "trusted", False):
            for r in (*OUTSIDE, *ENGINE_ONLY):
                _PIN.pop(r, None)  # a trusted command may re-make the suite folder and its copies: its inode may change
            for r in ENGINE_ONLY:  # pinned right now, before any model command can swap the folder the engine just made
                if os.path.lexists(r):
                    if os.path.islink(r):
                        _refuse(r)
                    _pin(r)
        for t in drains:
            t.join(1)  # bounded: a setsid grandchild may hold the pipe; its drain thread ends at the cap or its exit
        if why is None and os.fstat(fo.fileno()).st_size + os.fstat(fe.fileno()).st_size >= OUT_MAX:
            why = "size"  # the producer died of SIGPIPE at the cap
        out, err = _text(fo, model), _text(fe, False)
        if model:  # the command's text first, the engine's own lines after
            out, err = policy.neutralise(out), policy.neutralise(err)
        if box == "linux" and run in ABSENT:  # a granted command (commit, push) may make what is read-only otherwise
            for q in [q for q, a in ABSENT[run].items() if a is not False and q not in guard and os.path.lexists(q)]:
                ABSENT[run][q] = False
        if guard and (cut := _guard(_resolve(cwd), guard, gone)):
            err += "".join(f"\n[removed {c}: this run's mode keeps it read-only]" for c in cut)
    if why == "stop":
        from .provider import Stopped
        raise Stopped()
    if why == "time":
        raise subprocess.TimeoutExpired(command, timeout, output=out + err)
    if why == "size":
        err += f"\n[output passed {OUT_MAX} bytes: the command and its process group stopped]"
    if left:
        err += f"\n[still running from this call: {', '.join(left)}]"
    return p.returncode, out, err


def open_under(root, path):
    """An fd of regular file `path` below folder `root` (its pinned real path), opened one component at a time with
    O_NOFOLLOW from the root's own fd: a link at or above the file is refused (OSError), and what is read is what was opened,
    so there is no check-then-use gap for a process to flip a link into. `path` must lie under `root`."""
    rel = os.path.relpath(os.path.normpath(path), root if os.path.normpath(path).startswith(root.rstrip("/") + "/") else _resolve(root))
    if rel == ".." or rel.startswith("../") or os.path.isabs(rel):
        raise OSError(f"{path} is not under {root}")
    parts, fd = rel.split("/"), os.open(_resolve(root), os.O_RDONLY | os.O_DIRECTORY)
    try:
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            nxt = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | (os.O_NONBLOCK if last else os.O_DIRECTORY), dir_fd=fd)
            os.close(fd)
            fd = nxt
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")  # a FIFO opened O_NONBLOCK returned at once: refused, never read
        os.set_blocking(fd, True)
        return fd
    except BaseException:
        os.close(fd)
        raise
