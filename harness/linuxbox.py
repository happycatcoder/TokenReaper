"""The Linux profile. Started by path (`python -I -S linuxbox.py SPEC -- argv...`, stdlib only, never
imports the engine; SPEC is the JSON or `fd:N`, an inherited fd holding it: one argument is capped at 128 KiB), it confines itself, then execs `argv`; any step that fails ends it with exit 126 before the exec, so
nothing ever runs unconfined. SPEC (JSON, built by sandbox.linux_spec):
  read  [paths]   folders and files opened for reading and running (Landlock, every handled right but writes)
  write [paths]   folders and files opened for every writing right (Landlock); what is read there comes from `read`
  pin   [folders] existing folders bound onto themselves: a mount point cannot be renamed or removed (EBUSY)
  ro    [paths]   existing paths under a write root bound read-only onto themselves (mount namespace)
  hide  [paths]   existing folders covered by an empty read-only tmpfs (the D-Bus session bus, the keyring sockets)
  map   [[a, b]]  folder a (/tmp, /var/tmp: no granted path under it) shows folder b, the run's temp folder (a bind)
  net   bool      false: a new, empty network namespace (no TCP, UDP or raw socket reaches any host, loopback included)
  deny_tcp [port] with net on: TCP connects to these ports refused (Landlock ABI 4 rules for every other port)
  fd    int       a unix socket the user namespace is sent on, as an fd with its inode (the sweep finds every process of
                  the call by it; the engine holds the fd, so the inode names no later namespace)
Order: user + mount (+ net) namespace, mounts, Landlock ruleset, no_new_privs, restrict, exec. Landlock forbids mount
and umount to the confined process, so a bind made here cannot be undone below it; the user namespace cannot be left."""
import ctypes
import json
import os
import struct
import sys

ABI_MIN = 6  # REFER (2), TRUNCATE (3), TCP rules (4), abstract unix socket scope (6): Linux 6.12; an older kernel gets no
# profile at all (sandbox.available is false: hacker runs as before, developer and intern have no shell)
SCOPE_ABSTRACT_UNIX = 1  # no connect to an abstract unix socket made outside this command (a session bus, a keyring)
CLONE_NEWNS, CLONE_NEWUSER, CLONE_NEWNET = 0x00020000, 0x10000000, 0x40000000
MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC = 1, 2, 4, 8
MS_REMOUNT, MS_BIND, MS_REC, MS_PRIVATE = 32, 4096, 16384, 1 << 18
MS_NOATIME, MS_NODIRATIME, MS_RELATIME = 1024, 2048, 1 << 21
ST_FLAGS = ((1, MS_RDONLY), (2, MS_NOSUID), (4, MS_NODEV), (8, MS_NOEXEC), (1024, MS_NOATIME), (2048, MS_NODIRATIME),
            (4096, MS_RELATIME))  # statvfs f_flag -> mount flag: a locked flag must be kept on a remount in a user namespace
SYS_CREATE, SYS_ADD, SYS_RESTRICT = 444, 445, 446  # the same numbers on every architecture
PR_SET_NO_NEW_PRIVS = 38
RULE_PATH, RULE_PORT = 1, 2
EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1, 2, 4, 8
TRUNCATE, IOCTL_DEV = 1 << 14, 1 << 15
FILE_RIGHTS = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV  # the only rights a rule on a non-folder may hold
CONNECT_TCP = 2
O_PATH = getattr(os, "O_PATH", 0o10000000)

_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long


class Refused(Exception):
    pass


def _err(what):
    e = ctypes.get_errno()
    return Refused(f"{what}: {os.strerror(e)}")


def abi():
    """The kernel's Landlock ABI version, 0 when it has none (or it is disabled)."""
    r = _libc.syscall(SYS_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    return max(int(r), 0)


def handled(v):
    """Every filesystem right of ABI `v`: 13 base rights, REFER from 2, TRUNCATE from 3, IOCTL_DEV from 5."""
    return (1 << 13) - 1 | (1 << 13 if v >= 2 else 0) | (TRUNCATE if v >= 3 else 0) | (IOCTL_DEV if v >= 5 else 0)


def _write(path, text):
    fd = os.open(path, os.O_WRONLY)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def _mount(src, dst, fstype, flags, data=None):
    if _libc.mount(src and src.encode(), dst.encode(), fstype and fstype.encode(), ctypes.c_ulong(flags),
                   data and data.encode()) != 0:
        raise _err(f"mount {dst}")


def _locked(path):
    """The flags of the mount holding `path` that a read-only remount must keep (else EPERM in a user namespace)."""
    f = os.statvfs(path).f_flag
    return sum(m for s, m in ST_FLAGS if f & s and m != MS_RDONLY)


def namespaces(spec):
    """New user and mount namespaces (and a network one when the spec turns the network off), this process's ids mapped to
    themselves, so a non-root user keeps no capability past the exec; then the read-only binds and the hidden folders."""
    uid, gid = os.getuid(), os.getgid()
    if _libc.unshare(CLONE_NEWUSER | CLONE_NEWNS | (0 if spec.get("net", True) else CLONE_NEWNET)) != 0:
        raise _err("unshare")
    _write("/proc/self/setgroups", "deny")
    _write("/proc/self/uid_map", f"{uid} {uid} 1")
    _write("/proc/self/gid_map", f"{gid} {gid} 1")
    _mount(None, "/", None, MS_REC | MS_PRIVATE)  # nothing done here reaches the engine's namespace
    for p in spec.get("hide", ()):
        if os.path.isdir(p) and not os.path.islink(p):
            _mount("tmpfs", p, "tmpfs", MS_NOSUID | MS_NODEV | MS_NOEXEC | MS_RDONLY, "size=4k,mode=000")
    for p in spec.get("pin", ()):  # a mount point cannot be renamed or removed (EBUSY): the roots stay where they are
        if os.path.isdir(p) and not os.path.islink(p):
            _mount(p, p, None, MS_BIND | MS_REC)
    for p in spec.get("ro", ()):
        if os.path.lexists(p) and not os.path.islink(p):  # a link is not followed: its target is not what was named
            _mount(p, p, None, MS_BIND | MS_REC)
            _mount(None, p, None, MS_REMOUNT | MS_BIND | MS_RDONLY | _locked(p))
    for at, to in spec.get("map", ()):  # a literal /tmp is the run's temp folder (sandbox._tmp_maps: no grant under it)
        try:
            src = os.open(to, O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue  # no temp folder (a deleted state root): the folder stays as the host shows it, refused as before
        try:
            if os.path.isdir(at) and not os.path.islink(at):
                _mount(f"/proc/self/fd/{src}", at, None, MS_BIND)
        finally:
            os.close(src)
    os.chdir(os.getcwd())  # the working folder as the new mounts show it: the old one would walk under them


def _add_path(fd, path, rights, all_fs):
    try:
        pfd = os.open(path, O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return  # not there (or a link): nothing to open, so nothing granted
    try:
        st = os.fstat(pfd)
        import stat as _st
        if _st.S_ISLNK(st.st_mode):
            return
        r = rights & all_fs & (FILE_RIGHTS if not _st.S_ISDIR(st.st_mode) else ~0)
        if not r:
            return
        attr = struct.pack("=Qi", r, pfd)
        if _libc.syscall(SYS_ADD, fd, RULE_PATH, attr, ctypes.c_uint32(0)) != 0:
            raise _err(f"landlock rule {path}")
    finally:
        os.close(pfd)


def landlock(spec, v):
    """The ruleset: `read` paths get the reading rights, `write` paths the writing ones (Seatbelt's file-read* and
    file-write* are separate too: a writable folder under a read-deny stays unreadable); with `deny_tcp` (network
    on) a TCP connect is allowed to every port but those; abstract unix sockets made outside the command are closed."""
    all_fs = handled(v)
    deny = sorted({int(p) for p in spec.get("deny_tcp", ()) if 0 < int(p) < 65536}) if spec.get("net", True) else []
    attr = struct.pack("=QQQ", all_fs, CONNECT_TCP if deny else 0, SCOPE_ABSTRACT_UNIX)
    fd = _libc.syscall(SYS_CREATE, attr, ctypes.c_size_t(len(attr)), ctypes.c_uint32(0))
    if fd < 0:
        raise _err("landlock ruleset")
    readr = EXECUTE | READ_FILE | READ_DIR | IOCTL_DEV
    for p in spec.get("read", ()):
        _add_path(fd, p, readr, all_fs)
    for p in spec.get("write", ()):  # reading comes from `read` alone: a write root holding a read-denied folder (a temp
        _add_path(fd, p, all_fs & ~readr | IOCTL_DEV, all_fs)  # folder holding the home) writes there but reads nothing
    skip = set(deny)
    for port in range(1, 65536):
        if deny and port not in skip and _libc.syscall(SYS_ADD, fd, RULE_PORT, struct.pack("=QQ", CONNECT_TCP, port),
                                                       ctypes.c_uint32(0)) != 0:
            raise _err("landlock port rule")
    return fd


def confine(spec):
    """Every step of the profile on this process; Refused (nothing confined is half-applied past an exec) on failure."""
    v = abi()
    if v < ABI_MIN:
        raise Refused(f"Landlock ABI {v} (needs {ABI_MIN}: Linux 6.12 or later)")
    namespaces(spec)
    if spec.get("fd") is not None:  # the namespace itself, as an fd: the engine holds it, so its inode names no other
        import socket
        with socket.socket(fileno=spec["fd"]) as s:
            ns = os.open("/proc/self/ns/user", os.O_RDONLY)
            try:
                socket.send_fds(s, [b"%d\n" % os.fstat(ns).st_ino], [ns])
            finally:
                os.close(ns)
    fd = landlock(spec, v)
    if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise _err("no_new_privs")
    if _libc.syscall(SYS_RESTRICT, fd, ctypes.c_uint32(0)) != 0:
        raise _err("landlock restrict")
    os.close(fd)


def _spec(arg):
    """The spec's JSON text: the argument itself, or with `fd:N` read whole from fd N (closed here)."""
    if not arg.startswith("fd:"):
        return arg
    with os.fdopen(int(arg[3:]), "rb") as f:
        return f.read()


def main(argv):
    if argv[1:] == ["--probe"]:  # sandbox.available(): the whole profile, network off, then a no-op
        try:
            confine({"read": ["/"], "write": [], "net": False})
        except (Refused, OSError) as e:
            print(f"linuxbox: {e}", file=sys.stderr)
            return 126
        return 0
    try:
        sep = argv.index("--")
        spec, cmd = json.loads(_spec(argv[1])), argv[sep + 1:]
        if not cmd:
            raise Refused("no command")
        confine(spec)
        os.execv(cmd[0], cmd)
    except (Refused, OSError, ValueError) as e:
        print(f"sandbox: the Linux profile could not be applied, nothing ran ({e})", file=sys.stderr)
        return 126


if __name__ == "__main__":
    sys.exit(main(sys.argv))
