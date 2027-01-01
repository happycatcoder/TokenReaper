"""Ends a job whose server is gone, a SIGKILL included. One per job, started before the job's own processes, in a session of its own:
    python3 -I -S guard.py PROCSCAN TAG_NAME TAG MARKER
Only the server holds the other end of stdin. It writes the process group of the job, then `done` once it has cleaned up itself.
End of file without `done`: the server died, so the group, all that descends from it and everything that carries the job's tag or
marker is killed here."""
import importlib.util
import os
import re
import select
import signal
import subprocess
import sys
import time

EVERY = 0.5  # seconds between two looks


def pattern(name, tag):
    """What a process environment that holds NAME=tag matches."""
    return re.compile(rb"(?:^|[\0 ])" + re.escape(("%s=%s" % (name, tag)).encode()) + rb"(?=[\0 ]|$)")


def table():
    """{pid: (parent, process group, start time)} of what runs now, empty when that cannot be told."""
    out = {}
    if os.path.isdir("/proc/self"):
        for x in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open("/proc/%s/stat" % x, "rb") as f:
                    rest = f.read().rsplit(b")", 1)[1].split()
            except (OSError, IndexError):
                continue
            if rest[0] != b"Z":
                out[int(x)] = int(rest[1]), int(rest[2]), rest[19]
        return out
    try:
        ps = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,pgid=,stat=,lstart="], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env={"LC_ALL": "C"}, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return out
    for line in ps.stdout.splitlines():
        pid, parent, group, stat, start = line.split(None, 4)
        if not stat.startswith(b"Z"):
            out[int(pid)] = int(parent), int(group), start
    return out


class Tree:
    """All that descends from a job's process. Codex runs each command in a session of its own, with every descriptor closed,
    and macOS hides the environment of its own shells, so neither tag nor marker finds them. A process whose parent has ended
    keeps no link to it: what was seen is remembered, so look often.
    shortcut: a program that starts and loses its parent between two looks is missed; needs a kernel facility (cgroup) to close."""

    def __init__(self):
        self.seen = {}  # pid: start time

    def look(self):
        """The live processes of the job."""
        if not (now := table()):  # no list this time: what was seen stands
            return set(self.seen)
        self.seen = {p: s for p, s in self.seen.items() if p in now and now[p][2] == s}
        size = -1
        while size != len(self.seen):
            size = len(self.seen)
            groups = {now[p][1] for p in self.seen if now[p][1] in self.seen}  # led by one of ours
            self.seen.update((p, x[2]) for p, x in now.items() if x[0] in self.seen or x[1] in groups)
        return set(self.seen)

    def add(self, pid):
        if pid in (now := table()):
            self.seen[pid] = now[pid][2]

    def kill(self, most=2):
        end = time.monotonic() + most
        while (pids := self.look()) and time.monotonic() < end:
            for p in pids:
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(0.02)


def main(helper, name, tag, marker):
    for s in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(s, signal.SIG_IGN)
    groups, tree, text = [], Tree(), b""
    while True:
        if not select.select([0], [], [], EVERY)[0]:
            tree.look()
            continue
        got = os.read(0, 4096)
        if not got:
            break
        *lines, text = (text + got).split(b"\n")
        for line in lines:
            if line == b"done":
                return
            groups.append(int(line))
            tree.add(int(line))
    tree.kill()  # first: once the group is gone, nothing leads to its children
    for g in groups:
        try:
            os.killpg(g, signal.SIGKILL)
        except OSError:
            pass
    spec = importlib.util.spec_from_file_location("procscan", helper)
    scan = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scan)
    scan.kill_all(lambda: scan.holders(pattern(name, tag), [marker]), 10)
    try:
        os.unlink(marker)
    except OSError:
        pass


if __name__ == "__main__":
    main(*sys.argv[1:])
