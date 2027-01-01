"""Find the processes of one run: by environment tag, by an inherited marker fd, by process group (stdlib only). Loaded by path
by vary.py (a helper runs isolated) and by harness/sandbox.py: one implementation of the leftover check."""
import errno
import os
import select
import signal
import subprocess
import sys
import time
from contextlib import suppress


def env_pids(pat):
    """Pids whose environment matches the bytes regex `pat` (/proc on Linux, `ps -E` on macOS). SIP hides the environment
    of Apple platform binaries (/bin/sh, /bin/sleep), so this alone misses them: see holders()."""
    if os.path.isdir("/proc/self"):
        pids = set()
        for x in filter(str.isdigit, os.listdir("/proc")):
            with suppress(OSError), open("/proc/%s/environ" % x, "rb") as f:
                if pat.search(f.read()):
                    pids.add(int(x))
        return pids
    out = subprocess.run(["ps", "-axwwE", "-o", "pid=,command="], capture_output=True, timeout=10, check=True).stdout
    return {int(l.split(None, 1)[0]) for l in out.splitlines() if pat.search(l)}


def fd_pids(markers):
    """Pids holding one of the `markers` (files a run opened without CLOEXEC before spawning: every descendant inherits it,
    platform binaries too). /proc/*/fd on Linux, `lsof -t` on macOS (missing lsof raises FileNotFoundError)."""
    markers = [os.path.realpath(m) for m in markers]
    if not markers:
        return set()
    if os.path.isdir("/proc/self"):
        pids = set()
        for x in filter(str.isdigit, os.listdir("/proc")):
            with suppress(OSError):
                if any(os.path.realpath("/proc/%s/fd/%s" % (x, f)) in markers for f in os.listdir("/proc/%s/fd" % x)):
                    pids.add(int(x))
        return pids
    out = subprocess.run(["lsof", "-t", "--", *markers], capture_output=True, timeout=30).stdout  # exit 1 = nobody holds one
    return {int(w) for w in out.split() if w.isdigit()}


def group_pids(pgids):
    """Live (not zombie) pids whose process group is one of `pgids` (ps -A filtered here: `ps -g` means session on Linux)."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, timeout=10, check=True).stdout
    rows = [l.split() for l in out.splitlines()]
    return {int(r[0]) for r in rows if len(r) == 3 and r[1].isdigit() and int(r[1]) in set(pgids) and not r[2].startswith("Z")}


def _sandbox_check():
    """macOS libsystem_sandbox `sandbox_check(pid, op, type | NO_REPORT, name)` as fn(pid, name) -> 1 denied, 0 allowed, -1
    error, for op mach-lookup by global name. The name is a variadic argument: on arm64 Darwin those go on the stack, so five
    padding words fill x3-x7 first (x86_64 passes them in registers like fixed ones)."""
    import ctypes
    import platform
    f = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True).sandbox_check
    f.restype = ctypes.c_int
    op, typ, pad = ctypes.c_char_p(b"mach-lookup"), ctypes.c_int(2 | 0x40000000), [ctypes.c_int64(0)] * 5  # GLOBAL_NAME | NO_REPORT
    arm = platform.machine() == "arm64"
    return lambda pid, name: f(ctypes.c_int(pid), op, typ, *(pad if arm else []), ctypes.c_char_p(name.encode()))


def seatbelt_pids(names):
    """(4) macOS: pids of this user whose Seatbelt profile denies mach-lookup of one of `names` (names only the engine's profile
    for one run or call denies) and allows a random name no profile lists (an app sandbox denies every unknown name: not ours).
    A sandbox is inherited by every descendant and cannot be left: a platform binary that closes every fd AND calls setsid keeps
    it, which the other three detectors miss. Raises OSError when the check cannot run (no libsystem_sandbox, or it errs on
    this process)."""
    names = [n for n in names if n]
    if not names:
        return set()
    try:
        chk = _sandbox_check()
    except AttributeError as e:  # a libSystem without sandbox_check
        raise OSError(str(e))
    ctl = "org.harness.none.%s" % os.urandom(8).hex()
    if chk(os.getpid(), ctl) != 0:
        raise OSError("sandbox_check failed on this process")
    me = os.getuid()
    out = subprocess.run(["ps", "-A", "-o", "pid=,uid=,stat="], capture_output=True, text=True, timeout=10, check=True).stdout
    pids = set()
    for r in (l.split() for l in out.splitlines()):
        if len(r) == 3 and r[0].isdigit() and r[1] == str(me) and not r[2].startswith("Z"):
            pid = int(r[0])
            if chk(pid, ctl) == 0 and any(chk(pid, n) == 1 for n in names):
                pids.add(pid)
    return pids


NS_GET_PARENT = 0xB702  # ioctl on a namespace fd: an fd of its parent user namespace


def userns_pids(inodes):
    """(5) Linux: pids running in one of the user namespaces `inodes` (linuxbox.py makes one per command)
    or in one below it. A process cannot leave its user namespace, so one that closes every fd, clears its environment AND
    calls setsid is found too."""
    import fcntl
    want, own, pids, memo = set(inodes), os.stat("/proc/self/ns/user").st_ino, set(), {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            fd = os.open("/proc/%s/ns/user" % d, os.O_RDONLY)
        except OSError:
            continue  # gone, or another user's
        walked = []
        try:
            while True:
                ino = os.fstat(fd).st_ino
                hit = True if ino in want else False if ino == own else memo.get(ino)
                if hit is not None:
                    break
                walked.append(ino)
                try:
                    up = fcntl.ioctl(fd, NS_GET_PARENT)
                except OSError:
                    hit = False  # the top: no parent this process may see
                    break
                os.close(fd)
                fd = up
        finally:
            os.close(fd)
        memo.update(dict.fromkeys(walked, hit))
        if hit:
            pids.add(int(d))
    return pids


def _stat(pid):
    """(ppid, start time in clock ticks) of a live Linux process from /proc/<pid>/stat (the fields after the last `)`: a
    command name may hold `)` and spaces), or None when it is gone or a zombie."""
    with open("/proc/%s/stat" % pid, "rb") as f:
        rest = f.read().rsplit(b")", 1)[1].split()
    return None if rest[0] == b"Z" else (int(rest[1]), int(rest[19]))


def tree_pids(roots):
    """Live pids below the process `roots` (Linux, /proc ppid links), the roots excluded. A root
    is a call's holder (`hold`): a child subreaper, so every orphan of its call is re-parented to it, never to init, whatever
    it did (setsid, a double fork, every fd closed, `env -i`): no unprivileged call moves a process to another parent.
    A missing /proc raises OSError (holders() reports it)."""
    roots = {int(r) for r in roots}
    if not os.path.isdir("/proc/self"):
        raise OSError("no /proc: the tree check needs Linux")
    kids = {}
    for x in filter(str.isdigit, os.listdir("/proc")):
        with suppress(OSError, IndexError, ValueError):
            st = _stat(x)
            if st:
                kids.setdefault(st[0], []).append(int(x))
    out, todo = set(), [r for r in roots if r in kids]
    while todo:
        for k in kids.get(todo.pop(), ()):
            if k not in out and k not in roots:
                out.add(k)
                todo.append(k)
    return out


SANDBOX_FILTER_GLOBAL_NAME = 2  # SandboxSPI.h enum sandbox_filter_type: NONE 0, PATH 1, GLOBAL_NAME 2


def _sandbox_spi():
    """-> (sandbox_check, SANDBOX_CHECK_NO_REPORT) from libSystem (macOS), declared as the variadic function it is
    (`int sandbox_check(pid_t, const char *operation, enum sandbox_filter_type, ...)`: argtypes name the three fixed arguments
    only; the filter's argument goes as an extra c_char_p, on arm64 on the stack). OSError if unavailable."""
    import ctypes
    if sys.platform != "darwin":
        raise OSError("sandbox_check needs macOS")
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    try:
        check, quiet = lib.sandbox_check, ctypes.c_int.in_dll(lib, "SANDBOX_CHECK_NO_REPORT").value
    except (AttributeError, ValueError) as e:
        raise OSError("sandbox_check unavailable") from e
    check.restype, check.argtypes = ctypes.c_int, [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    return check, quiet


def canary_codes(pid, canary):
    """The raw sandbox_check answers of `pid` for the canary pair (denied name, allowed name): (0 allowed / 1 denied / -1
    error, same, errno of the last). A process of the run answers (1, 0); for a diagnosis when it does not."""
    import ctypes
    check, quiet = _sandbox_spi()
    got = []
    for name in canary:
        ctypes.set_errno(0)
        got.append(check(pid, b"mach-lookup", SANDBOX_FILTER_GLOBAL_NAME | quiet, ctypes.c_char_p(name.encode())))
    return (*got, ctypes.get_errno())


def canary_pids(canary, problems=None):
    """macOS: pids whose Seatbelt sandbox denies the mach-lookup of the run's canary name and
    allows its twin (`canary` = (denied, allowed)). The run's profile holds both rules; a sandbox is inherited by every
    descendant and can be neither removed nor stacked, so a platform binary that closed its fds and called setsid still
    answers. The twin keeps out sandboxes that deny both (App Sandbox). The canary is a pair of global (mach service) names,
    not file paths: sandbox_check with a path filter did not answer "denied" for the run's own canary path on a real Mac
    (every pid, a process started under sandbox-exec included, read as not of the run), while
    a global-name check involves no file system at all (it is the form WebKit's SandboxSPI users call).
    sandbox_check: 0 allowed, 1 denied, -1 error. A pid that exits between `ps` and its check (ESRCH) is no failure; any
    other failing pid is said in `problems`; unavailable (not macOS, no symbol) or failing for every pid raises OSError.
    Whether the pair answers at all on this machine is sandbox.canary_ok's one-time self-test."""
    import ctypes
    check, quiet = _sandbox_spi()
    deny, ok = (ctypes.c_char_p(c.encode()) for c in canary)
    out = subprocess.run(["ps", "-A", "-o", "pid=,uid="], capture_output=True, text=True, timeout=10, check=True).stdout
    pids = [int(r[0]) for r in map(str.split, out.splitlines()) if len(r) == 2 and r[1] == str(os.getuid())]
    got, bad, gone = set(), [], 0
    for pid in pids:
        for name in (deny, ok):
            ctypes.set_errno(0)
            a = check(pid, b"mach-lookup", SANDBOX_FILTER_GLOBAL_NAME | quiet, name)
            if a < 0:
                if ctypes.get_errno() == errno.ESRCH:
                    gone += 1
                else:
                    bad.append(pid)
                break
            if name is deny and a != 1:
                break
            if name is ok and a == 0:
                got.add(pid)
    if bad and len(bad) == len(pids) - gone:
        raise OSError("sandbox_check failed for every process")
    if bad:
        _say(problems, "sandbox check failed for %d of %d processes (pids %s): a run's process among them is not found"
             % (len(bad), len(pids), " ".join(map(str, bad[:20]))))
    return got


def holders(pat=None, markers=(), pgids=(), problems=None, names=(), userns=(), roots=(), canary=None):
    """-> set of pids belonging to a run: ANY of (1) environment matches `pat` (non-platform binaries), (2) holds an inherited
    marker file, (3) is in one of the process groups `pgids`, (4) on macOS, runs under a Seatbelt profile that denies one of
    `names` (seatbelt_pids: covers a platform binary that closes every fd AND setsids), (5) on Linux, runs in one of the user
    namespaces `userns` (userns_pids, the same cover), (6) is below one of the call holders `roots` (Linux,
    tree_pids) or answers the run's sandbox `canary` (macOS, canary_pids). A detector that cannot run adds its reason to
    `problems` (a list): it never passes silently. (1) to (3) each describe state a process can drop (environment, fds,
    group); (4) to (6) describe state it cannot (its sandbox, its user namespace, its subreaper ancestry), so a platform
    binary that closes every fd AND calls setsid is still found. No walk up parent pids (orphans reparent to launchd or init
    and pids are reused); tree_pids walks down from a live subreaper, which holds its call's orphans."""
    pids = set()
    for name, fn, arg in (("env", env_pids, pat), ("fd", fd_pids, markers), ("group", group_pids, pgids),
                          ("seatbelt", seatbelt_pids, names if sys.platform == "darwin" else ()),
                          ("userns", userns_pids, userns if sys.platform.startswith("linux") else ()),
                          ("tree", tree_pids, roots), ("sandbox", canary_pids, canary)):
        if not arg:
            continue
        try:
            pids |= fn(arg, problems) if fn is canary_pids else fn(arg)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            (problems if problems is not None else []).append("%s check failed (%s)" % (name, type(e).__name__))
    return pids - {os.getpid()}


KILL_MAX = 0.5  # seconds of kill_all's rounds: a process nobody may kill (another user's) never holds the caller


def kill_all(find, most=KILL_MAX):
    """KILL what `find()` (a set of pids) returns until it returns none, for `most` seconds. One scan is a snapshot: a
    process alive between the scan and its kill can fork a child in a session of its own that the scan did not see. A
    killed process forks nothing more, so the rounds end with the whole tree."""
    end = time.monotonic() + most
    while pids := find():
        for p in pids:
            with suppress(OSError):
                os.kill(p, signal.SIGKILL)
        if time.monotonic() >= end:
            return
        time.sleep(0.01)


def subreaper(label):
    """Linux: make this process the parent of every orphan below it (tree_pids then finds them); False, said, when refused."""
    import ctypes
    ok = ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0  # 36: PR_SET_CHILD_SUBREAPER
    if not ok:
        print("%stree check unavailable: a process that left its run may outlive it" % label, file=sys.stderr)
    return ok


def orphans(live, tagged):
    """For a subreaper: what a run left that no tag, marker or group shows: below this process, in none of the `live` runs
    (pids) and with no run's tag or marker (`tagged(live)`): a daemon with one is found by that run's own scan."""
    got = tree_pids([os.getpid()]) - live - tree_pids(live)
    return got - tagged(live) if got else got


def collect(pgid):
    """Reap the KILLed group `pgid`'s members a subreaper adopted (none: at once), so none is left a zombie."""
    end = time.monotonic() + KILL_MAX
    with suppress(ChildProcessError):
        while time.monotonic() < end:
            if not os.waitpid(-pgid, os.WNOHANG)[0]:
                time.sleep(0.001)


def hold(status, argv):
    """The holder of one call (Linux). It makes itself a child subreaper (prctl PR_SET_CHILD_SUBREAPER), forks the
    call's command (its own session, so the engine signals the command's group without the holder), writes the command's
    pid then its wait status to the fd `status` (one line each), then reaps every orphan its subtree hands it until it has no
    child left (ECHILD) and exits 0. The command is gated: its child waits for the holder's go (a byte on a pipe) and the
    holder sends it only after the pid line is written, so the engine never has a running command whose pid it cannot read,
    and a holder that dies first (the gate's EOF) leaves a child that exits without running anything. A refused prctl writes
    "E" first and runs the command all the same (the engine says the tree check is off for it). The holder is alive exactly
    while a process of its call is: tree_pids walks down from it."""
    import ctypes
    os.set_inheritable(status, False)
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:  # 36: PR_SET_CHILD_SUBREAPER
        os.write(status, b"E\n")
    gate, go = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(go)
            os.setsid()
            if os.read(gate, 1) == b"g":
                os.close(gate)
                os.execv(argv[0], argv)
        finally:
            os._exit(127)
    os.close(gate)
    # the holder keeps nothing of the call but its status pipe. Holding the call's stdout/stderr write ends
    # (or its marker fd) while it waits for an orphan would keep the engine's readers open: `sleep 4 >/dev/null & echo hi`
    # took a second longer than without a holder.
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    for lo, hi in sorted(((3, min(status, go)), (min(status, go) + 1, max(status, go)), (max(status, go) + 1, os.sysconf("SC_OPEN_MAX")))):
        os.closerange(lo, hi)
    with suppress(OSError):
        os.write(status, b"%d\n" % pid)
    os.write(go, b"g")
    os.close(go)
    _, ws = os.waitpid(pid, 0)
    with suppress(OSError):
        os.write(status, b"%d\n" % ws)
        os.close(status)
    while True:
        try:
            os.wait()
        except ChildProcessError:
            os._exit(0)
        except InterruptedError:
            continue


class Held:
    """One command run under its holder (`hold`, Linux), with the Popen calls its callers use (sandbox.run, vary.run):
    `pid` is the command's (its own session and group), `wait`/`poll` read its wait status from the holder's status pipe,
    `holder` is the holder's Popen (alive while any process of the command is; tree_pids walks down from it).
    Nothing waits for the holder to start (a fixed 10 s start wait made a slow start read as the command's
    timeout): its start is part of the call, under the caller's own timeout and stop. Until its pid line is read the command
    has not run (the gate in `hold`), so asking for `pid` then cancels the call: the holder is killed, the command never
    starts, the call reads as killed (-9) and is said. A holder that dies before the command's pid or its status is said in
    `problems` with `label` before it."""

    def __init__(self, argv, prog, pass_fds=(), problems=None, label="", **kw):
        r, w = os.pipe()
        try:
            self.holder = subprocess.Popen([sys.executable, "-I", "-S", prog, "--hold", str(w), *argv],
                                           pass_fds=(*pass_fds, w), **kw)
        except BaseException:
            os.close(r)
            raise
        finally:
            os.close(w)
        self.r, self.buf, self.returncode, self.problems, self.label, self._pid = r, b"", None, problems, label, None

    def _line(self, timeout):
        end = time.monotonic() + timeout
        while b"\n" not in self.buf:
            if not select.select([self.r], [], [], max(0.0, end - time.monotonic()))[0]:
                raise subprocess.TimeoutExpired("holder", timeout)
            b = os.read(self.r, 64)
            if not b:
                return ""  # EOF: the holder is gone
            self.buf += b
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode().strip()

    def _lost(self, before):
        """The holder is gone before the command's `before`: the command's group is killed, the call reads as killed."""
        if self._pid is not None:
            with suppress(OSError):
                os.killpg(self._pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            self.holder.wait(2)
        _say(self.problems, "%sa call's holder was killed (exit %s) before its command's %s: %s"
             % (self.label, self.holder.returncode, before, "its orphans went to init" if self._pid else "the command did not run"))
        self.returncode = -signal.SIGKILL
        os.close(self.r)

    def _start(self, timeout):
        """Reads the command's pid (and a refused-subreaper "E" before it) within `timeout`; False: the holder is gone."""
        while self._pid is None:
            line = self._line(timeout)
            if line == "E":
                _say(self.problems, "%stree check unavailable (the holder's subreaper was refused): orphans of this call go "
                     "to init" % self.label)
            elif line.isdigit():
                self._pid = int(line)
            else:
                self._lost("pid")
                return False
        return True

    @property
    def pid(self):
        if self._pid is None and self.returncode is None:
            try:
                self._start(0)
            except subprocess.TimeoutExpired:  # not started yet: the gate holds the command, so killing the holder cancels it
                self.holder.kill()
                self.holder.wait()
                self._lost("start (the caller stopped the call)")
        return self._pid if self._pid is not None else self.holder.pid

    def wait(self, timeout=None):
        if self.returncode is None:
            end = None if timeout is None else time.monotonic() + timeout
            left = lambda: 10 ** 9 if end is None else max(0.0, end - time.monotonic())
            if not self._start(left()):
                return self.returncode
            line = self._line(left())
            if line.lstrip("-").isdigit():
                self.returncode = os.waitstatus_to_exitcode(int(line))
                os.close(self.r)
            else:
                self._lost("status")
        return self.returncode

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None


def _say(problems, msg):
    """A problem to a list (append) or a stream (one line); None drops nothing because no caller passes it."""
    if hasattr(problems, "write"):
        problems.write(msg + "\n")
    elif problems is not None:
        problems.append(msg)


def spawn(argv, prog, pass_fds=(), problems=None, label="", **kw):
    """`argv` under its holder (Held, Linux), else a plain Popen; a holder that could not start is said in
    `problems` (list or stream) and the command runs plainly."""
    if sys.platform.startswith("linux"):
        try:
            return Held(argv, prog, pass_fds, problems, label, **kw)
        except OSError as e:
            _say(problems, "%stree check unavailable (the holder did not start: %s): a call ran without its holder"
                 % (label, type(e).__name__))
    return subprocess.Popen(argv, pass_fds=pass_fds, **kw)


def keep(p, held, timeout=0.5):
    """After a call: its holder (if any) exits once nothing of the call is left; one still holding a process joins `held`."""
    h = getattr(p, "holder", None)
    if h is not None:
        try:
            h.wait(timeout)
        except subprocess.TimeoutExpired:
            held.append(h)


if __name__ == "__main__" and sys.argv[1:2] == ["--hold"]:
    hold(int(sys.argv[2]), sys.argv[3:])
