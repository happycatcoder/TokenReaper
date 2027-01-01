"""What native Windows does another way, in one place; on macOS and Linux each function is the plain call."""
import os
import re
import shutil
import subprocess
import time
import tomllib
from pathlib import Path

WINDOWS = os.name == "nt"
VERBS = ("status", "help", "do", "codex", "saved", "bill", "version")  # what works there; the rest needs the hooks or the daemon
ONLY = "on Windows only `reaper do`, `reaper codex`, `reaper saved` and `reaper bill` work for now; nothing was changed"
# The check, line by line. Not Git's bash: it cannot start inside Codex's Windows sandbox (github.com/openai/codex/issues/15016). It must hide no failure, as `bash -eo pipefail` hides none
LINES = r'''import os, re, subprocess, sys
for line in sys.stdin.buffer.read().decode().splitlines():
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    if re.search(r"(?<![|&>])[|&](?![|&])", re.sub(r'"[^"]*"', "", line)):
        sys.exit("not run, a | or & would hide a failure: " + line)
    code = subprocess.run(line, shell=True, stdin=subprocess.DEVNULL, env={**os.environ, "PYTHONIOENCODING": "utf-8"}).returncode
    if code:
        sys.exit(code)
'''


def which(name):
    """The program's path. On Windows never one in the current folder, where shutil.which looks first: that is the project's."""
    if not WINDOWS:
        return shutil.which(name)
    for d in os.environ.get("PATH", "").split(os.pathsep):
        for end in (".exe", ".cmd"):
            p = os.path.join(d.strip('"'), name + end)
            if os.path.isabs(p) and os.path.isfile(p) and not _stub(name, p):
                return p
    return None


def _stub(name, path):
    """Windows ships a `python` that only opens the Store."""
    if not name.startswith("python") or "windowsapps" not in path.lower():
        return False
    try:
        return subprocess.run([path, "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=20).returncode != 0
    except (OSError, subprocess.SubprocessError):
        return True


def codex():
    """The start of a Codex command line, [None] without one. npm's codex.cmd is passed by: cmd.exe would read quotes, % and line ends in the arguments its own way."""
    exe = which("codex")
    if not WINDOWS or not exe or not exe.endswith(".cmd"):
        return [exe]
    js = re.search(r'%~?dp0%?\\([^"%\n]+\.js)"', Path(exe).read_text(errors="replace"))
    path, node = js and os.path.join(os.path.dirname(exe), *js[1].split("\\")), which("node")
    if not path or not node or not os.path.isfile(path):
        raise OSError(2, "the program behind this batch file was not found; install Codex again (npm install -g @openai/codex)", exe)
    return [node, path]


def sandbox_options():
    """Codex's Windows sandbox is off unless it is named, and `codex exec` is told to ignore the user's settings: the user's own choice, else the one that needs no administrator."""
    if not WINDOWS:
        return []
    try:
        with open(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml", "rb") as f:
            kind = tomllib.load(f)["windows"]["sandbox"]
    except (OSError, ValueError, KeyError, TypeError):
        kind = None
    return ["-c", 'windows.sandbox="%s"' % (kind if kind in ("elevated", "unelevated", "mxc") else "unelevated")]


def script(text, python):
    """(argv, standard input) that runs a check script up to its first failure."""
    return ([python, "-I", "-c", LINES], text) if WINDOWS else (["bash", "-eo", "pipefail", "-c", text], "")


def replace(src, dst):
    """os.replace; Windows refuses while another process has `dst` open, so it is tried for a second."""
    end = time.monotonic() + (1 if WINDOWS else 0)
    while True:
        try:
            return os.replace(src, dst)
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.02)


def lock(f):
    """Waits for the lock on the open file `f`; closing it lets go."""
    if WINDOWS:
        import msvcrt
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX)


# ---------- a process and all it starts: a job object, which Windows ends with its last handle, so also when this process is killed ----------

def _limits():
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION that says KILL_ON_JOB_CLOSE."""
    import ctypes as c
    size, u32, i64 = c.c_size_t, c.c_uint32, c.c_int64

    class Limits(c.Structure):
        _fields_ = [("process_time", i64), ("job_time", i64), ("flags", u32), ("least", size), ("most", size), ("active", u32), ("affinity", size),
                    ("priority", u32), ("scheduling", u32), ("io", c.c_uint64 * 6), ("memory", size * 4)]
    return Limits(flags=0x2000)


def _kernel(name, *args):
    """A call of kernel32 with whole-width handles; OSError when it fails."""
    import ctypes as c
    f = getattr(c.WinDLL("kernel32", use_last_error=True), name)
    f.restype, f.argtypes = c.c_void_p if name.startswith("Create") else c.c_int, [c.c_uint32 if isinstance(a, int) and i else c.c_void_p for i, a in enumerate(args)]
    got = f(*args)
    if not got:
        raise c.WinError(c.get_last_error())
    return got


def spawn(argv, **kw):
    """Windows: a Popen whose descendants all belong to `proc.job`; it starts suspended, so none can slip out before."""
    import ctypes as c
    job, limits = _kernel("CreateJobObjectW", None, None), _limits()
    proc = None
    try:
        _kernel("SetInformationJobObject", job, 9, c.byref(limits), c.sizeof(limits))
        proc = subprocess.Popen(argv, creationflags=0x4 | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW, **kw)
        _kernel("AssignProcessToJobObject", job, c.c_void_p(int(proc._handle)))
        if c.WinDLL("ntdll").NtResumeProcess(c.c_void_p(int(proc._handle))):
            raise OSError("the process could not be started")
    except BaseException:
        if proc:
            proc.kill()
            proc.wait()
        _kernel("CloseHandle", job)
        raise
    proc.job = job
    return proc


def end(proc):
    """Windows: ends `proc` and all it started."""
    job, proc.job = proc.job, None
    if job:
        _kernel("TerminateJobObject", job, 1)
        _kernel("CloseHandle", job)
    proc.wait()
