"""The five tools. Every function returns a string; errors are strings too."""
import ast
import base64
import difflib
import hashlib
import errno
import itertools
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import time
from collections import Counter
from pathlib import Path

from . import carry, condense, policy, sandbox, symbols
from .policy import BADPATH, BADPATH_TEXT  # the rule lives at the admit point

CAP = 20_000
PYTEST = "python3 -m pytest -q --tb=short"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target"}
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")


def _tool(name, desc, props, required):
    # shortcut: no description when the name says it (~60 schema tokens); restore one if a model misuses a tool
    params = {"type": "object", "properties": props, **({"required": required} if required else {})}
    return {"type": "function", "function": {"name": name, **({"description": desc} if desc else {}),
                                             "parameters": params}}


_S, _I = {"type": "string"}, {"type": "integer"}
LONG = 1800  # seconds: the ceiling of one shell command; builds, proofs and training runs need more than 120
def shell_tool(shell="sh"):
    """The shell tool names the shell the executor runs every command with (Local: sh, Remote: bash)."""
    return _tool("shell", f"Run a shell command. timeout_s: seconds before it is stopped (default 120, max {LONG}). Each "
                 f"call is a fresh {shell} in the working directory with empty stdin and no terminal; cd and export do not "
                 "carry over to the next call.", {"command": _S, "timeout_s": _I}, ["command"])


SHELL = shell_tool()
OTHERS = [
    _tool("read", "Read a file; symbol: one Python def/class.", {"path": _S, "offset": _I, "limit": _I, "symbol": _S},
          ["path"]),
    _tool("write", "", {"path": _S, "content": _S}, ["path", "content"]),
    _tool("edit", "old must occur once.", {"path": _S, "old": _S, "new": _S}, ["path", "old", "new"]),
    _tool("search", "", {"pattern": _S, "path": _S}, ["pattern"]),
    _tool("finish", "", {"summary": _S}, ["summary"]),
]


# key `gate`: the finish call may name its check and set checks aside with the task's own words
FINISH_G = _tool("finish", "", {"summary": _S,
                                "check": {**_S, "description": "a command the engine runs now; only its exit code "
                                                               "counts; no backtick, use $(...) (optional)"},
                                "drop": {"type": "array", "description": "checks to set aside, each with the task's own "
                                                                         "words that contradict it (optional)",
                                         "items": {"type": "object", "properties": {"check": _S, "task_words": _S},
                                                   "required": ["check", "task_words"]}}}, ["summary"])


def definitions(allow_shell, search=True, gate=False, shell="sh"):
    return ([shell_tool(shell)] if allow_shell else []) + [FINISH_G if gate and t["function"]["name"] == "finish" else t
                                               for t in OTHERS if search or t["function"]["name"] != "search"]


LEAN_KEEP = ("do not carry over",)  # a sentence stating a fact no other text gives the model stays in the lean schema


def _first(text):
    """The first sentence of `text` (up to a full stop followed by a space or the end), and every later sentence holding a
    LEAN_KEEP fact (the shell's fresh-sh sentence: its loss would make the model rely on a `cd` from an earlier call)."""
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    return " ".join([parts[0]] + [x for x in parts[1:] if any(k in x for k in LEAN_KEEP)])


def lean(defs):
    """Token cut: `defs` (OpenAI-shaped tool definitions) with every description cut to its first sentence
    (and its LEAN_KEEP sentences), a new list
    derived from the full ones so the two cannot drift: the same names, parameter names, types and required lists. The
    provider layer sends it from the second request on, only where the provider has no prompt cache."""
    def cut(x):
        if isinstance(x, dict):
            return {k: _first(v) if k == "description" and isinstance(v, str) else cut(v) for k, v in x.items()}
        return [cut(v) for v in x] if isinstance(x, list) else x
    return [cut(d) for d in defs or []]


UNCLOSED = ("error: heredoc `{}` is not closed (the command was cut). Nothing was run. Send it again in smaller pieces, "
            "each with its closing line.")  # six cut heredocs ran in one trial and left empty or truncated files
OPENER = re.compile(r"<<(-?)[ \t]*(?:'([^']*)'|\"([^\"]*)\"|\\?([A-Za-z_][\w.-]*))")


def heredocs(cmd):
    """(the delimiter of the first heredoc whose closing line is missing, or None; the command without heredoc bodies).
    Openers count outside quotes and comments: `<<WORD`, `<<-WORD`, `<<'WORD'`, `<<"WORD"`; `<<<` is a here-string.
    shortcut: a hand scanner, not a shell parser; `$((a << b))` counts as an opener of `b`, upgrade if that shows up."""
    lines, kept, i, q = cmd.split("\n"), [], 0, ""
    while i < len(lines):
        line, opens, j = lines[i], [], 0
        kept.append(line)
        i += 1
        while j < len(line):
            ch = line[j]
            if q:  # inside quotes, which may span lines
                j += 2 if ch == "\\" and q == '"' else 1
                q = "" if ch == q else q
            elif ch == "\\":
                j += 2
            elif ch in "'\"":
                q, j = ch, j + 1
            elif ch == "#" and (j == 0 or line[j - 1] in " \t;&|("):
                break
            elif line.startswith("<<", j) and not line.startswith("<<<", j) and (m := OPENER.match(line, j)):
                opens.append((m[1] == "-", next(g for g in m.groups()[1:] if g is not None)))
                j = m.end()
            else:
                j += 2 if line.startswith("<<<", j) else 1
        for dash, word in opens:  # the bodies follow the line, in opener order
            while i < len(lines) and (lines[i].lstrip("\t") if dash else lines[i]).rstrip() != word:
                i += 1
            if i >= len(lines):
                return word, "\n".join(kept)
            i += 1
    return None, "\n".join(kept)


def cap(text, limit=CAP, fault=None):
    """Keep head and tail of an oversized result, whole lines, the cut named exactly; row-like output up to
    condense.TABLE_MAX is kept whole. Returns (text, truncated). A condense exception is reported to `fault`
    and the plain cut is used."""
    if len(text) <= limit:
        return text, False
    try:
        if len(text) <= condense.TABLE_MAX and condense.table(text):
            return text, False
        return condense.ends(text, limit // 2, limit // 2), True
    except Exception as e:
        _fault(fault, "condense", e)
        return plain(text, limit), True


def plain(text, limit=CAP):
    """Unprocessed output, only bounded: its first and last limit/2 characters around a named cut."""
    return text if len(text) <= limit else text[:limit // 2] + f"\n[{len(text) - limit} characters cut]\n" + text[-(limit // 2):]


def _fault(fault, item, e):
    if fault is not None:
        fault(item, e)


def _write(fault, ex, cwd, p, data):
    """ex.write for a model call. Its own answers (OSError with the reason, a path outside the working
    directory, the executor failing, a timeout) reach the model as before; any other exception is the engine's: logged
    through `fault`, and the model is told only that the write may not have happened."""
    try:
        ex.write(cwd, p, data)
    except (OSError, ValueError, ExecutorError, subprocess.TimeoutExpired):
        raise
    except Exception as e:
        _fault(fault, "tools write", e)
        raise OSError("error: the write may not have happened (an engine fault, logged): read the file to check") from None


def _eng(fault, item, fn, *a, default=None):
    """An engine step of the tool pipeline; an exception is the engine's, reported to `fault` (the agent logs
    `engine_error`), never shown to the model as its command's error: `default` stands in."""
    try:
        return fn(*a)
    except Exception as e:
        _fault(fault, item, e)
        return default


WARN_MARK = re.compile(r"^\[(\d+) warnings shown earlier omitted\]$", re.M)


def _content(text, raw, seen, ex, root):
    """condense.content's lossless rules on any shell output, whatever the command.
    A warning dropped as shown earlier this run (`seen`, the agent's per-run set) needs the raw text spilled: the marker
    then names the file (tools.spill); with no spill path the warning rule stays off for this result. The Observer's rows are checked
    unchanged (observe.rows before == after) and any exception or a longer text leaves `text` untouched."""
    try:
        from .memory import plain_len  # "longer" counts prose, so the spill path's length never decides
        from .observe import rows  # late: observe imports accept, which imports condense
        got = set(seen) if seen is not None else None
        new, counts = condense.content(text, got)
        if counts.get("warn"):
            path = spill(raw, ex, root)[0]
            if path:
                new = WARN_MARK.sub(lambda m: f"[{m[1]} warnings shown earlier this run omitted; full output: {path}]", new, 1)
            else:
                got = set(seen) if seen is not None else None
                new, counts = condense.content(text, got, condense.RULES - {"warn"})
        if seen is not None:  # the pairs this result shows (kept here or whole) count as shown this run
            seen |= got
        return text if new == text or plain_len(new) >= plain_len(text) or rows(new) != rows(text) else new
    except Exception:
        return text


def _filter(code, raw, cmd, ex=None, keep=False, root=None, seen=None, outline=False):
    """Shell output: no ANSI, repeated lines collapsed, the lossless content rules; recognised noisy
    commands condensed (full output spilled under the run's state root); with `keep` (a view of a doc,
    condense.doc_read) the text is not cut. `outline` (key `outline`): a spilled text's note carries its
    carry.outline, with the line numbers of the spill file."""
    lines = []
    for line, g in itertools.groupby(ANSI.sub("", raw).split("\n")):
        n = len(list(g))
        lines += [line] + [f"[previous line repeated {n - 1} more times]"] if n >= 4 else [line] * n
    text = "\n".join(lines)
    text = text if keep else _content(text, raw, seen, ex, root)  # a doc view is never condensed
    text = policy.redact(text, isinstance(ex, Local))  # before any cut: a part of a key matches no key pattern
    short = condense.condense(cmd, code, text)
    if short is None and condense.kind(cmd) != "test" and not keep:  # shell outputs up to 54k chars per trial re-sent each request
        short = condense.view(text) if condense.viewed(cmd) else condense.trim(text)
    if short is not None and len(text) <= condense.TABLE_MAX and condense.table(text):
        short = None  # a table is kept whole: trimming dropped the data rows a model needed
    if short is None:
        return text
    omitted = sum(int(b) - int(a) + 1 for a, b in re.findall(r"\[lines (\d+)-(\d+) of \d+ omitted", short)) \
        or max(0, text.count("\n") - short.count("\n"))
    path = spill(raw, ex, root)[0]  # the one spill writer; no state root: the re-run note (fail-safe)
    note = (f"[output condensed; full output: {path} (use shell: grep or sed -n on it)]" if path else
            f"[output condensed: {omitted} lines omitted; re-run with | grep PATTERN, | head -n or | tail -n to see a part]")
    if outline and path and (o := carry.outline(raw)):  # the spill file holds `raw`: its line numbers are the outline's
        note += "\n" + o
    return note + "\n" + short


def spill(text, ex, root):
    """`text` saved whole as <root>/spill/<sha256[:16]>.txt through the atomic writer (never
    in the workspace); (path, None) or (None, why it was not saved)."""
    if not root:
        return None, "no state directory"
    text = policy.redact(text, isinstance(ex, Local))  # a spill file holds no secret
    path = f"{root}/spill/{hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()[:16]}.txt"
    err = atomic_write(ex, "/", path, text.encode("utf-8", "replace"))
    return (path, None) if err is None else (None, err.removeprefix("error: nothing was written: "))


# one atomic, verified, byte-exact writer for both executors. Tried with Docker 29.9 (
# python:3.12-slim, an ordinary user): `docker cp` leaves the file owned by the host uid with mode 0644, writes
# through symlinks, and the agent user cannot chmod/chown it; so the bytes travel as base64 chunks over exec into a stage
# file beside the target (same file system, so the rename is atomic), whose size and sha256 are checked before the rename.
CHUNK = 96 * 1024  # base64 chars per exec (Linux caps one argument at 128 KiB: 120 KB ran, 140 KB E2BIG)
STAGE_ID = secrets.token_hex(4)  # this process's stage-file suffix
_DECODE = ("B={b}; { printf %s \"$B\" | base64 -d 2>/dev/null || printf %s \"$B\" | python3 -I -c "
           "'import sys,base64;sys.stdout.buffer.write(base64.b64decode(sys.stdin.read()))'; }")  # the chunk once: E2BIG
WRITE_FIRST = """command -v base64 >/dev/null 2>&1 || command -v python3 >/dev/null 2>&1 || {{ echo "@@fail this image lacks base64 and python3"; exit 0; }}
command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 || command -v python3 >/dev/null 2>&1 || {{ echo "@@fail this image lacks sha256sum, shasum and python3"; exit 0; }}
T={t}; R=$(readlink -f -- "$T" 2>/dev/null) || R="$T"; [ -n "$R" ] || R="$T"
if [ -d "$R" ]; then echo "@@refuse is a directory"; exit 0; fi
if [ -e "$R" ] && [ ! -f "$R" ]; then echo "@@refuse is not a regular file"; exit 0; fi
k=$(stat -c %h "$R" 2>/dev/null || stat -f %l "$R" 2>/dev/null); if [ -f "$R" ] && [ "${{k:-1}}" -gt 1 ]; then echo "@@links $k"; exit 0; fi
D=$(dirname -- "$R"); mkdir -p -- "$D" || {{ echo "@@fail cannot create the directory"; exit 0; }}
b=$(basename -- "$R"); [ "$(printf %s "$b" | wc -c)" -le 241 ] || b=long  # the stage name adds 14 bytes
rm -f -- "$D"/.*.tth~{id} 2>/dev/null; S="$D/.$b.tth~{id}"
U={up}; dev() {{ stat -c %d -- "$1" 2>/dev/null || stat -f %d -- "$1" 2>/dev/null; }}
if [ -n "$U" ] && mkdir -p -- "$U" 2>/dev/null; then a=$(dev "$U"); [ -n "$a" ] && [ "$a" = "$(dev "$D")" ] && S="$U/w.tth~{id}"; fi
{decode} > "$S" || {{ rm -f -- "$S"; echo "@@fail cannot write the stage file"; exit 0; }}
printf '@@stage %s\\n' "$S"
printf '@@real %s\\n' "$R"
"""  # the stage file lives in <state>/up when that is on the target's file system (the rename stays atomic)
WRITE_MORE = """S={s}
{decode} >> "$S" || {{ rm -f -- "$S"; echo "@@fail cannot write the stage file"; exit 0; }}
echo @@more"""
WRITE_LAST = """S={s}; R={r}
h=$(sha256sum < "$S" 2>/dev/null || shasum -a 256 < "$S" 2>/dev/null || python3 -I -c 'import sys,hashlib;print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())' < "$S"); h=${{h%% *}}
n=$(wc -c < "$S" | tr -d ' ')
if [ "$h" != {h} ] || [ "$n" != {n} ]; then rm -f -- "$S"; echo "@@fail the staged bytes did not match"; exit 0; fi
if [ -e "$R" ]; then chmod "$(stat -c %a "$R" 2>/dev/null || stat -f %Lp "$R")" "$S" 2>/dev/null; [ "$(id -u)" = 0 ] && chown "$(stat -c %u:%g "$R" 2>/dev/null || stat -f %u:%g "$R")" "$S" 2>/dev/null; else chmod "$(printf %o $((0666 & ~$(umask))))" "$S"; fi
sync "$S" 2>/dev/null
if mv -f -- "$S" "$R" 2>/dev/null; then echo @@ok; elif [ -w "$R" ] && cat "$S" > "$R"; then rm -f -- "$S"; echo @@inplace; else rm -f -- "$S"; echo "@@fail cannot replace the file"; exit 0; fi
for f in {t} "$R"; do case $f in *.py) d=$(dirname -- "$f"); m=$(basename -- "$f" .py)
  rm -f -- "$d/__pycache__/$m".*.pyc 2>/dev/null
  [ -z "${{PYTHONPYCACHEPREFIX:-}}" ] || rm -f -- "$PYTHONPYCACHEPREFIX$(cd -- "$d" 2>/dev/null && pwd)/$m".*.pyc 2>/dev/null;; esac; done"""
# a .py's cached bytecode goes with the old text: Python trusts a .pyc whose recorded mtime (whole seconds) and size match,
# so a same-size rewrite within the second would run the old code (by the name written and by the real file)
REASONS = (("No space left", "no space left on the device"), ("Read-only file system", "read-only file system"),
           ("Permission denied", "permission denied"))


def atomic_write(ex, cwd, path, data):
    """`data` (bytes) written to `path` through a verified stage file and one rename; a link stays a
    link (its target gets the bytes). None on success, else the error text; the target is never left half-written."""
    if BADPATH.search(path):  # before any shell is built
        return BADPATH_TEXT
    if any(len(c.encode("utf-8", "surrogatepass")) > 255 for c in path.split("/")):  # Linux NAME_MAX, one
        # answer on both executors (APFS takes some longer non-ASCII names; a container file system does not)
        return "error: nothing was written: a path component is longer than 255 bytes"
    b64 = base64.b64encode(data).decode()
    parts = [b64[i:i + CHUNK] for i in range(0, len(b64), CHUNK)] or [""]
    q = shlex.quote
    dec = lambda b: _DECODE.replace("{b}", q(b))
    try:
        up = getattr(ex, "state", None)
        code, out, err = ex.run(WRITE_FIRST.format(t=q(path), id=STAGE_ID, decode=dec(parts[0]),
                                                   up=q(up + "/up") if up else "''"), cwd, 60)
        if m := re.search(r"^@@links (\d+)", out, re.M):
            return f"error: {path} has {m[1]} hard links; change it with a shell command"
        if not (m := re.search(r"^@@stage (.+)$", out, re.M)) or not (r := re.search(r"^@@real (.+)$", out, re.M)):
            why = re.search(r"^@@(?:refuse|fail) (.+)$", out, re.M)
            return "error: nothing was written: " + (f"{path} {why[1]}" if why and why[0].startswith("@@refuse") else why[1] if why
                                                     else _reason(err or out))
        stage = m[1]
        try:
            for part in parts[1:]:
                code, out, err = ex.run(WRITE_MORE.format(s=q(stage), decode=dec(part)), cwd, 60)
                if "@@more" not in out:
                    return "error: nothing was written: " + _reason(err or out)
            real = r[1]
            code, out, err = ex.run(WRITE_LAST.format(s=q(stage), r=q(real), t=q(path), h=hashlib.sha256(data).hexdigest(),
                                                      n=len(data)), cwd, 60)
        except BaseException as e:  # a stage file left beside the target is removed now or at the run end
            _left(ex).add(stage)
            if isinstance(e, Exception):
                drop_stages(ex, cwd)
            raise
    except subprocess.TimeoutExpired:
        return "error: nothing was written: timed out"
    if re.search(r"^@@(ok|inplace)$", out, re.M):
        return None
    why = re.search(r"^@@fail (.+)$", out, re.M)
    return "error: nothing was written: " + (why[1] if why else _reason(err or out))


def _left(ex):
    """The executor's own set of stage files of writes that broke off between the first chunk and the
    rename; per executor, so one run's cleanup never forgets or touches another run's (one Harbor process)."""
    if not isinstance(getattr(ex, "left", None), set):
        ex.left = set()
    return ex.left


def drop_stages(ex, cwd):
    """Remove `ex`'s stage files, by exact name, through `ex`; best effort (the run-end cleanup calls it again)."""
    left = _left(ex)
    for s in list(left):
        try:
            if ex.run(f"rm -f -- {shlex.quote(s)}", cwd, 10)[0] == 0:
                left.discard(s)
        except Exception:
            pass


def _reason(text):
    return next((r for k, r in REASONS if k in text), (text.strip().splitlines() or ["unknown failure"])[-1][:200])


def read_bytes(ex, cwd, p, cap=5_000_000):
    """The bytes of `p` through the executor: size, then base64; a decoded length different from the size is an error,
    never data."""
    if BADPATH.search(p):
        raise OSError(BADPATH_TEXT)
    q = shlex.quote(p)
    code, out, err = ex.run(f"[ -f {q} ] || {{ echo 'not a regular file' >&2; exit 2; }}; n=$(wc -c < {q}) || exit 2; "
                            "command -v base64 >/dev/null || { echo 'this image lacks base64' >&2; exit 3; }; "
                            f"echo $n; [ $n -le {int(cap)} ] && base64 < {q} | tr -d '\\n'", cwd, 60)
    size, _, body = out.partition("\n")
    if code == 3:  # a missing tool is said, never read as an empty file
        raise OSError(err.strip())
    if code or not size.strip().isdigit():
        raise FileNotFoundError(err.strip() or p)
    if int(size) > cap:
        raise OSError(f"file is {size.strip()} bytes, too large to read: use shell with head, sed -n or grep")
    data = base64.b64decode(body.strip())
    if len(data) != int(size):
        raise OSError(f"read of {p} came back short ({len(data)} of {size.strip()} bytes)")
    return data


ENTER = getattr(os, "O_PATH", None) or getattr(os, "O_SEARCH", os.O_RDONLY)  # a folder that may be entered but not listed too


def _open_real(root, f):
    """An fd of the regular file `f`, a resolved path below the folder `root` (or `root` itself, a linked file), opened one
    component at a time without following a link: a link put there after `_path` looked leads nowhere, and a FIFO or a device
    is refused instead of waited on."""
    parts = f.relative_to(root).parts
    fd = None
    try:
        for i, part in enumerate((str(root), *parts)):
            last = i == len(parts)
            nxt = os.open(part, os.O_CLOEXEC | os.O_NOFOLLOW | (os.O_RDONLY | os.O_NONBLOCK if last else os.O_DIRECTORY | ENTER), dir_fd=fd)
            if fd is not None:
                os.close(fd)
            fd = nxt
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(f))
        if not stat.S_ISREG(mode):
            raise OSError(f"{f} is not a regular file")
        os.set_blocking(fd, True)
        return fd
    except OSError as e:
        if fd is not None:
            os.close(fd)
        if e.filename is not None:
            e.filename = str(f)
        raise


class Local:
    """Where the tools act: shell, files, search on this machine. A remote twin may take its place; both
    answer to these methods (cwd is always passed, paths are relative to it)."""
    # the outside-workspace scan roots; none here (shortcut: a scan of a developer machine's / is slow
    # and full of unrelated files; the container executor scans /)
    outside_roots = ()
    shell = "sh"  # the shell that runs every command here (sandbox.run: /bin/sh -c)
    state = None  # the run's state root (the run sets it; its spill/ holds every spill file): an allow
    run_id = None  # the run's id, the prefix of each model command's tag (the run sets it)

    stop = None  # an Event-like is_set(); set, it ends a running command and raises the provider's Stopped
    links = ()  # linked folders (real paths) the file tools read and never write

    def __init__(self, stop=None, links=()):
        """`left`, this executor's broken-off stage files (tools._left makes one for a subclass too)."""
        self.stop, self.left, self.links = stop, set(), tuple(links)

    def root(self, cwd):
        return str(Path(cwd).resolve())

    def run(self, cmd, cwd, timeout, model=False):
        # (code, stdout, stderr); raises subprocess.TimeoutExpired. The profile allows the run's root (spill/ inside)
        return sandbox.run(cmd, cwd, timeout, model, self.state, self.links,  # links: reads only
                           **({"run": self.run_id} if self.run_id else {}), stop=self.stop)

    def has(self, cwd, cmd):
        return shutil.which(cmd) is not None

    def reads(self):
        """The folders besides cwd the read tool may open: the linked folders, and the
        run's own spill files and toolkit copies under its state root (no local out/spill root)."""
        st = (os.path.join(self.state, "spill"), os.path.join(self.state, "toolkit")) if self.state else ()
        return self.links + st

    def read_bytes(self, cwd, p):
        f = _path(cwd, p, self.reads(), self.links)
        f.stat()  # a missing file is named by its whole path
        roots = [r for r in (Path(x).resolve() for x in (cwd, *self.reads())) if f.is_relative_to(r)]
        with os.fdopen(_open_real(max(roots, key=lambda r: len(r.parts)), f), "rb") as h:
            if (n := os.fstat(h.fileno()).st_size) > 5_000_000:  # shortcut: whole-file reads only, switch to line iteration if big files matter
                raise OSError(f"file is {n} bytes, too large to read: use shell with head, sed -n or grep")
            return h.read()

    def read(self, cwd, p, errors="replace"):
        return self.read_bytes(cwd, p).decode("utf-8", errors)

    def write(self, cwd, p, data):
        """Through atomic_write; `data` bytes or text (UTF-8). Raises OSError with the reason."""
        _path(cwd, p)  # the escape check; the name goes on as named (as Remote's), so a link's own cache is found
        f = os.path.join(Path(cwd).resolve(), p)
        if err := atomic_write(self, cwd, f, data if isinstance(data, bytes) else data.encode("utf-8", "surrogateescape")):
            raise OSError(err)

    perl = None  # perl present (probed once, by run_search)

    def search(self, cwd, pattern, path):
        _path(cwd, path, self.links)  # the path rule first: inside the working directory or a linked folder
        return run_search(self, cwd, pattern, path)  # the path as the model named it, a symlink too

    def walk(self, cwd):
        """(dir relative to cwd, file names) for cwd, then each subdirectory one level down; SKIP_DIRS skipped."""
        root = self.root(cwd)
        for d, dirs, names in os.walk(root):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
            yield os.path.relpath(d, root), names
            if d != root:
                dirs[:] = []


LOCAL = Local()


PROBE_TOOLS = "git pytest node npm gcc make curl pdftotext sqlite3 cargo go java".split()
PROBE = ('printf "py=%s\\n" "$(python3 -I -c \'import sys;print("%d.%d"%sys.version_info[:2])\' 2>/dev/null)";'
         'python3 -I -m pip --version >/dev/null 2>&1 && echo +pip || echo -pip;'
         'for t in apt-get python ' + " ".join(PROBE_TOOLS) + '; do command -v $t >/dev/null 2>&1 && echo +$t || echo -$t; done')
NO_PYTHON = "run python as python3: there is no `python`"  # the look lost attach's hint, one request lost


def env_probe(cwd, ex=LOCAL, fault=None):
    """One shell call -> "env: python 3.11, pip yes, apt-get yes; have: ...; missing: ..." (<= 300 chars), "" on failure.
    Models guessed at absent tools (pdftotext, git, pytest) for many turns."""
    try:
        code, out, _ = ex.run(PROBE, cwd, 20)
    except Exception:
        return ""
    return _eng(fault, "tools env", _env_line, out, default="") if code == 0 else ""


def _env_line(out):
    got = {l[1:]: l[0] == "+" for l in out.split() if l[:1] in "+-" and len(l) > 1}
    py = next((l[3:] for l in out.splitlines() if l.startswith("py=")), "")
    yn = lambda k: "yes" if got.get(k) else "no"
    have = [t for t in PROBE_TOOLS if got.get(t)]
    gone = [t for t in PROBE_TOOLS if not got.get(t)]
    line = f"env: python {py or 'none'}, pip {yn('pip')}, apt-get {yn('apt-get')}"
    if have:
        line += "; have: " + " ".join(have)
    if gone:
        line += "; missing: " + " ".join(gone)
    return line[:300]


def attach(cwd, ex=LOCAL, probe=False, fault=None, python=True):
    """Turn-1 note for the first user message: file listing (depth <= 2, at most 40), python hint (with `python`;
    a run without shell gets none), AGENTS.md, and with probe the env_probe line."""
    files = sorted(os.path.normpath(os.path.join(d, n)) for d, names in ex.walk(cwd) for n in names)
    out = "Files: " + ", ".join(files[:40]) + (f" [{len(files) - 40} more]" if len(files) > 40 else "")
    if python and not ex.has(cwd, "python") and ex.has(cwd, "python3"):  # the hint only where python3 exists
        out += "\nUse python3 (there is no `python`)."
    if probe and (e := env_probe(cwd, ex, fault)):
        out += "\n" + e
    try:
        md = ex.read(cwd, "AGENTS.md")
        out += "\nAGENTS.md:\n" + md[:1500] + (" [cut]" if len(md) > 1500 else "")
    except (OSError, UnicodeDecodeError):
        pass
    return out


# the start-of-run look, one batched script and no model request
LOOK_MAX, LOOK_FILE, LOOK_DOC, LOOK_TREE, LOOK_BIG = 24000, 4000, 3000, 120, 2**20  # chars, chars, chars, entries, bytes
LOOK_TREE_CHARS, LOOK_DOCS, LOOK_PKGS = 4000, 6000, 800  # tree chars, all docs, package list chars
# the look is in the prefix of every request (41% of a free-tier run's input): named files over LOOK_FILE, or past
# LOOK_NAMED in all, show LOOK_PEEK chars and a pointer; the model reads parts on demand
LOOK_NAMED, LOOK_PEEK = 8000, 1200
# runtimes probed for the extensions present (one `command -v` each)
RUNTIMES = {".rs": "cargo rustc", ".go": "go", ".c": "gcc cc clang make", ".h": "gcc cc", ".cpp": "g++ clang++ cmake",
            ".cc": "g++ cmake", ".java": "javac java mvn gradle", ".js": "node npm", ".ts": "node npm tsc npx",
            ".rb": "ruby", ".v": "coqc coqtop", ".lean": "lean lake", ".hs": "ghc cabal stack", ".ml": "ocaml dune",
            ".jl": "julia", ".r": "Rscript", ".php": "php", ".kt": "kotlinc", ".swift": "swift", ".zig": "zig",
            ".scala": "scala sbt", ".cs": "dotnet", ".sql": "sqlite3 psql", ".tex": "pdflatex", ".thy": "isabelle",
            ".agda": "agda", ".idr": "idris2", ".asm": "nasm", ".s": "as", ".wasm": "wasmtime"}
QUIET = set("sh bash dash zsh ash ksh fish tmux screen sleep tail cat awk sed sort uniq head find grep cut tr wc xargs "
            "timeout env su sudo tini dumb-init docker-init init systemd ps ls tar du df nproc getconf".split())
SCRIPTS = (".sh", ".py", ".pl", ".rb", ".js", ".bash")
# about a quarter of command failures in the benchmark were a missing executable: common
# commands the look reports as missing, so the model does not spend a request finding out
COMMON = "xxd hexdump od file strings which bc jq curl wget git make gcc python3 perl unzip"
LOOK_SH = r"""P='{prune}'; T=$(if timeout 1 true >/dev/null 2>&1; then echo 'timeout 10'; elif timeout -t 1 true >/dev/null 2>&1; then echo 'timeout -t 10'; fi)
echo @@dirs; eval "$T find . -maxdepth 3 $P -type d -print" 2>/dev/null | head -{tree} | cut -c1-300
echo @@files; eval "$T find . -maxdepth 3 $P -type f -print" 2>/dev/null | head -{tree} | cut -c1-300
echo @@big; eval "$T find . -maxdepth 3 $P -type f -size +1024k -print" 2>/dev/null | head -50 | while IFS= read -r f; do echo "$(wc -c < "$f") $f"; done
echo @@exe; eval "$T find . -maxdepth 3 $P -type f -perm -u+x -print" 2>/dev/null | head -50 | cut -c1-300
ls -1 README* AGENTS.md *.md 2>/dev/null | sort -u | head -10 | while IFS= read -r f; do [ -f "$f" ] && {{ echo "@@doc $(wc -c < "$f") $f"; head -c {doc} "$f"; echo; }}; done
for f in {named}; do if [ -f "$f" ]; then n=$(wc -c < "$f"); if [ "$n" -gt 0 ] && ! head -c 8192 "$f" | LC_ALL=C grep -Iq . 2>/dev/null; then echo "@@bin $n $f"; else l=-; [ "$n" -lt 50000000 ] && l=$(wc -l < "$f"); echo "@@named $n $l $f"; if [ "$n" -le {whole} ]; then head -c {whole} "$f"; else head -n 80 "$f" | cut -c1-2000 | head -c {peek}; fi; echo; fi; elif [ ! -e "$f" ]; then echo "@@absent $f"; fi; done
echo @@ports; cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk '$4=="0A"{{print $2, $10}}' | head -200
echo @@socks; ls -l /proc/[0-9]*/fd/ 2>/dev/null | sed -n 's/.*socket:\[\([0-9]*\)\].*/\1/p' | sort -u | head -5000
echo @@procs; for p in /proc/[0-9]*; do head -c 64 $p/comm 2>/dev/null; done | sort -u | head -60
echo @@machine; echo "cores $(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null)"
echo "memory $(awk '/MemTotal/{{print int($2/1024)}}' /proc/meminfo 2>/dev/null || sysctl -n hw.memsize 2>/dev/null | awk '{{print int($1/1048576)}}') MB"
echo "disk $(df -Pk . 2>/dev/null | awk 'NR==2{{print int($4/1024)}}') MB free"
echo @@env; {probe}
echo @@runtimes; for t in {runtimes}; do command -v $t >/dev/null 2>&1 && echo $t; done
echo @@detected; {detect}
echo @@packages; $T python3 -I -m pip list --format=freeze 2>/dev/null | sed 's/==.*//' | tr '
' ' ' | head -c 2000
echo; echo @@end"""
# list-only test detection (file tests and greps of manifests; nothing from the project runs)
DETECT_SH = r"""[ -f pytest.ini ] || [ -f conftest.py ] || grep -qs '^\[tool.pytest' pyproject.toml || grep -qs '^\[tool:pytest' setup.cfg || ls tests/test_*.py >/dev/null 2>&1 || ls test_*.py >/dev/null 2>&1 && echo 'python3 -m pytest'
grep -qs '"test" *:' package.json && echo 'npm test'
[ -f Cargo.toml ] && echo 'cargo test'
[ -f go.mod ] && echo 'go test ./...'
grep -qs '^test:' Makefile && echo 'make test'
for f in check* verify* validate* score* grade* tests/check* tests/verify*; do [ -f "$f" ] || continue; case "$f" in *.py) echo "python3 $f";; *.sh) echo "sh $f";; *) [ -x "$f" ] && echo "./$f";; esac; done | head -10"""
LOOK_EMPTY = "no service is listening and no service process is running"


def look(task, cwd, ex=LOCAL, extra=(), fault=None):
    """(text for the first user message, facts) from one batched read-only shell script; the detected test
    or check command is named, never run. Facts: section sizes, named_read, named_absent, ports, procs,
    cores, whole (path -> text shown whole), files, named, exe, test. None when the script fails: the caller falls back
    to attach(). `extra` tool names (lessons tier 1, allow-listed there) are probed with the common ones, so
    the look states have or missing for this container."""
    from . import accept  # accept imports this module
    extra = [t for t in extra if re.fullmatch(r"[\w.+-]{1,40}", t) and t not in COMMON.split()]
    named = accept.candidates(task)
    prune = ("\\( -path ./proc -o -path ./sys -o -path ./dev -o -name '.?*' -o "  # a root of / skips the kernel trees
             + " -o ".join(f"-name {d}" for d in sorted(SKIP_DIRS)) + " \\) -prune -o")
    script = LOOK_SH.format(prune=prune, tree=LOOK_TREE, doc=LOOK_DOC, whole=LOOK_FILE, peek=LOOK_PEEK, probe=PROBE, detect=DETECT_SH,
                            named=" ".join(shlex.quote(p) for p in named) or "''",
                            runtimes=" ".join(shlex.quote(t) for t in sorted({t for v in RUNTIMES.values() for t in v.split()}
                                                                             | set(COMMON.split()) | set(extra))))
    try:
        code, out, _ = ex.run(script, cwd, 30)
    except Exception:
        return None
    complete = "@@end" in out  # a cut or timed-out script still gives the sections that arrived
    if "@@dirs" not in out:
        return None
    blocks = []  # (marker words, body lines) in output order
    for line in out.split("\n"):
        if line.startswith("@@"):
            blocks.append((line[2:].split(), []))
        elif blocks:
            blocks[-1][1].append(line)
    lines = lambda k: [l.strip() for w, b in blocks if w[0] == k for l in b if l.strip()]
    clean = lambda p: os.path.normpath(p[2:] if p.startswith("./") else p)
    files = [clean(f) for f in lines("files")]
    big = {clean(l.split(None, 1)[1]): int(l.split()[0]) for l in lines("big") if l.split()[0].isdigit()}
    tree = sorted([clean(d) + "/" for d in lines("dirs") if d != "."] + files)[:LOOK_TREE]
    tree = [f + (f" ({big[f] // 2**20} MB)" if big.get(f, 0) > LOOK_BIG else "") for f in tree]
    while len("\n".join(tree)) > LOOK_TREE_CHARS:
        tree.pop()
    have = set(lines("runtimes"))
    runtimes = dict.fromkeys(t for e in sorted({os.path.splitext(f)[1].lower() for f in files})
                             for t in RUNTIMES.get(e, "").split() if t in have)
    socks = set(lines("socks"))  # a listener no visible process owns is container plumbing, not a service
    ports = sorted({int(a.split()[0].rsplit(":", 1)[1], 16) for a in lines("ports")
                    if ":" in a and len(a.split()) == 2 and a.split()[1] in socks})
    procs = [p for p in lines("procs") if p not in QUIET]
    machine = dict(l.split(" ", 1) for l in lines("machine") if " " in l)
    nopy = "-python" in lines("env") and any(l.startswith("py=") and len(l) > 3 for l in lines("env"))
    missing = [t for t in COMMON.split() + extra if t not in have] if have else []
    env = "; ".join(x for x in (_eng(fault, "tools env", _env_line, "\n".join(lines("env")), default=""), NO_PYTHON if nopy else "", "runtimes: " + " ".join(runtimes) if runtimes else "",
                                "missing commands: " + " ".join(missing) if missing else "",
                                "python packages: " + " ".join(lines("packages"))[:LOOK_PKGS] if lines("packages") else "") if x)
    secs, whole = [("tree (depth 3)", "\n".join(tree) or "(empty)")], {}  # (title, body[, path shown whole])
    docs_left, named_left = LOOK_DOCS, LOOK_NAMED
    for w, b in blocks:
        body = "\n".join(b).rstrip("\n")
        if w[0] == "named" and len(w) == 4:
            if int(w[1]) <= LOOK_FILE and int(w[1]) <= named_left:  # shown whole as a seeded read result, not in the first message
                named_left -= int(w[1])
                secs.append((f"named file {w[3]}", body, w[3]))
            else:
                secs.append((f"named file {w[3]} ({w[2]} lines, {w[1]} chars; its start only: read the parts you need "
                             "with offset and limit)", body[:LOOK_PEEK]))
        elif w[0] == "bin" and len(w) == 3:
            secs.append((f"named file {w[2]}", f"binary, {w[1]} bytes"))
        elif w[0] == "doc" and len(w) == 3 and w[2] not in named and docs_left > 0:
            cut, body = len(body) > docs_left, body[:docs_left]
            docs_left -= len(body)
            secs.append((f"instructions {w[2]}", body, w[2]) if int(w[1]) <= LOOK_DOC and not cut
                        else (f"instructions {w[2]} (the first {len(body)} chars)", body))
    absent = [w[1] for w, _ in blocks if w[0] == "absent" and len(w) == 2]
    secs.append(("tools", env or "unknown"))
    live = bool(ports or procs)
    secs.append(("services", (f"listening ports: {' '.join(map(str, ports)) or 'none'}; processes: "
                              f"{' '.join(procs[:20]) or 'none'}") if live else LOOK_EMPTY))
    secs.append(("machine", ", ".join(f"{k} {v}" for k, v in machine.items())))
    if absent:
        secs.append(("absent now", f"absent now: {', '.join(absent)}; outputs to create, or inputs that arrive later"))
    detected = list(dict.fromkeys(lines("detected")))[:10]  # listed, never run
    if detected:
        secs.append(("detected test commands", "detected test commands (not run): " + "; ".join(detected)))
    sizes, left, chunks = {}, LOOK_MAX, []
    for sec in secs:
        title, body = sec[0], sec[1]
        if len(body) > left:
            body = body[:max(0, left)] + f"\n[cut: the look is limited to {LOOK_MAX} chars]"
        elif len(sec) > 2:
            whole[sec[2]] = body
            body = "shown whole as a read result below"
        left -= len(body) if len(sec) < 3 else len(whole.get(sec[2], body))
        sizes[title.split(" (")[0]] = len(whole.get(sec[2], body)) if len(sec) > 2 else len(body)
        chunks.append(f"== {title} ==\n{body}")
    facts = {"sections": sizes, "named_read": [x[2] for x in secs if len(x) > 2 and x[0].startswith("named")],
             "named_absent": absent, "missing": missing, "ports": ports, "procs": procs[:20], "cores": machine.get("cores"),
             "whole": whole, "files": files, "named": named,
             "exe": [clean(f) for f in lines("exe") if not clean(f).endswith(SCRIPTS)], "test": detected[0] if detected else None,
             "detected": detected, "complete": complete}
    return "[start-of-run look]\n" + "\n\n".join(chunks), facts


def _lines(text):
    """The lines of `text` as grep, sed and wc count them: split at "\n" only (a form feed or U+2028 is text), a
    trailing "\r" belongs to the break."""
    lines = [l.removesuffix("\r") for l in text.split("\n")]
    return lines[:-1] if lines[-1] == "" else lines


def _numbered(lines, o, n):
    return "\n".join(f"{i}\t{s}" for i, s in enumerate(lines[o - 1:o - 1 + n], o))


HUNK_CTX = 2  # unchanged lines shown on each side of a changed block


def hunks(before, after, ctx=HUNK_CTX):
    """The changed blocks of `after` (lists of lines), numbered as the file is now, each with `ctx` unchanged
    lines around it; a removal says how many lines went. "" when nothing changed, or for a change too slow to align
    (carry.costly): the caller then shows the file."""
    if carry.costly(before, after):
        return ""
    sm = difflib.SequenceMatcher(None, before, after, autojunk=False)
    spans, gone = [], {}
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        spans.append([max(0, j1 - ctx), min(len(after), j2 + ctx)])
        if op in ("delete", "replace") and i2 - i1 > j2 - j1:
            gone[j2] = gone.get(j2, 0) + (i2 - i1) - (j2 - j1)
    merged = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out = []
    for a, b in merged:
        out.append(_numbered(after, a + 1, b - a) if b > a else "")
        out += [f"[{n} line{'s' if n != 1 else ''} removed before line {j + 1}]" for j, n in sorted(gone.items())
                if a <= j <= b]
    return "\n...\n".join(x for x in out if x)


def test_command(cwd, ex=LOCAL):
    """The project's test command, or None. # shortcut: Python only; add package.json/cargo/go detection when a
    non-Python task needs it"""
    for d, names in ex.walk(cwd):
        if d == ".":
            if "pytest.ini" in names or "conftest.py" in names:
                return PYTEST
            try:
                if "[tool.pytest" in ex.read(cwd, "pyproject.toml"):
                    return PYTEST
            except OSError:
                pass
        if any(n.startswith("test_") and n.endswith(".py") or n.endswith("_test.py") for n in names):
            return "python3 -m unittest -q"
    return None


def check_command(task, cwd, ex=LOCAL):
    """Shell command running the first two root-level .py scripts the task names, or None.
    # shortcut: runs scripts the task names as the check, Python only; replace when a task needs another runner"""
    root = {n for d, names in ex.walk(cwd) if d == "." for n in names}
    named = dict.fromkeys(b for m in re.findall(r"(?<![\w./-])[\w./-]+\.py", task) if (b := os.path.basename(m)) in root)
    return " && ".join(f"python3 {shlex.quote(n)}" for n in list(named)[:2]) or None


def _by_name(text, name, new):
    """`text` with the def/class `name` (top level first, then nested) replaced by `new`, decorators included;
    an error string when it cannot be done."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return "error: the file does not parse, so name cannot find the def: give old (the exact text to replace)"
    defs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    hit = next((n for n in defs if n.name == name), None)
    if hit is None:
        return f"error: no def named {name}; names: {', '.join(dict.fromkeys(n.name for n in defs))}"
    lines = text.splitlines(keepends=True)
    start = min([hit.lineno] + [d.lineno for d in hit.decorator_list]) - 1
    indent = lines[start][:len(lines[start]) - len(lines[start].lstrip())]
    new = new.rstrip()
    if indent and not new[:1].isspace():  # a method sent at column 0: move it to the method's depth
        new = "\n".join(indent + l if l.strip() else l for l in new.splitlines())
    return "".join(lines[:start]) + new + "\n" + "".join(lines[hit.end_lineno:])


def protected(text):
    """Counter of a .py text's test items: every assert, every top-level call and those of a __main__ block, as
    ast.unparse (so reformatting is not a change); None when it does not parse."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    items = [n for n in ast.walk(tree) if isinstance(n, ast.Assert)]
    for n in tree.body:
        main = isinstance(n, ast.If) and ast.unparse(n.test) in ("__name__ == '__main__'", "'__main__' == __name__")
        items += [s for s in (n.body if main else [n]) if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)]
    return Counter(ast.unparse(n) for n in items)


# An engine command that runs the workspace's tests (a verification command, the auto-test) reads the present source,
# never a bytecode cache: CPython trusts a .pyc whose recorded source mtime (whole seconds) and size match, so a file
# rewritten in the same second at the same size (`x * 2` -> `x + 3`, `return 1` -> `return 2`) ran as its old self
# (the engine said a changed check still passed, the auto-test that a fix still failed). The cache prefix lies under
# /dev/null, which can hold no directory: no cache is read and none is written. The model's own commands keep Python's
# defaults.
NO_PYC = "export PYTHONPYCACHEPREFIX=/dev/null/pycache; "


def _syntax(f, text):
    if Path(f).suffix != ".py":
        return ""
    try:
        compile(text, str(f), "exec")  # compiled only, never executed
    except SyntaxError as e:
        return f"\n[syntax error line {e.lineno}: {e.msg}] fix it before anything else"
    return ""


# The one matcher of every search, on both executors: perl, which reads the pattern from $PAT as data, never as source. Its rules
# are its own, not the host's locale or grep: a line (and the pattern) decodes as UTF-8 when valid, else bytes; a file with a NUL
# in its first 32 KiB is skipped, nothing else; lines split at "\n" only; the bytes printed are the file's own (`file:N:line`).
PERL_SRC = r'''$r = $ENV{PAT}; $c = $r; utf8::decode($c); $re = eval { qr/$c/ };
if (!$re) { $@ =~ s/ at \S+ line \d+\.?\s*\z//; $@ =~ s/\n/\\n/g; print STDERR '@@', $ENV{T}, 're ', $@, "\n"; exit 2 }
$rb = eval { qr/$r/ } || $re; $bad = 0; for $f (@ARGV) { next unless -f $f; ($g = $f) =~ s/([\\:\n])/"\\" . ($1 eq ":" ? "c" : $1 eq "\n" ? "n" : "\\")/ge;  # the name holds no ":" or newline: `name:N:line`
$n = $f; utf8::decode($n) or $g =~ s/([\x80-\xff])/sprintf("\\x%02x", ord $1)/ge;  # a name that is not UTF-8: its high bytes as \xHH
if (!open(H, "<:raw", $f)) { print STDERR "perl: $g: $!\n"; $bad = 1; next }
read(H, $b, 32768); if (index($b, "\0") >= 0) { close H; next } seek(H, 0, 0);
while (<H>) { chomp; $l = $_; if (utf8::decode($l) ? $l =~ $re : $_ =~ $rb) { ($p = substr($_, 0, 1000)) =~ s/\0/\\0/g; print "$g:$.:$p\n" } } close H } exit($bad ? 2 : 0)'''
PERL = 'perl -e "$M" --'
PROBE_PERL = "command -v perl >/dev/null 2>&1 && echo perl"
NO_PERL = "error: search needs perl, and this machine has none"


def grep_cmd(pattern, path, tag):
    """The one search command of both executors: perl checks the pattern once; `find` lists a directory (the skip
    list prunes only below the named root; no FIFOs or devices; names sorted bytewise, one order everywhere) and its files go to
    perl in batches; awk keeps the first 50 hit lines and counts every hit (`@@hits=N`). On stderr, each marker is `@@<tag>` and one
    word, the tag fresh per call so that no file name can forge one: `re <message>` (perl could not compile the pattern), `bad`
    (a perl or find failure), `gone <path>` (no such path), `grep` (the end of the command)."""
    prune = " -o ".join(f"-name {shlex.quote(d)}" for d in sorted(SKIP_DIRS))
    root = shlex.quote("./" + path if path.startswith("-") else path)  # never read as an option
    return (f"{{ export LC_ALL=C M={shlex.quote(PERL_SRC)} PAT={shlex.quote(pattern)} T={tag}; P={root}; {PERL} </dev/null; "
            f"if [ $? -gt 1 ]; then echo @@{tag}bad >&2; "
            f"elif [ -d \"$P\" ]; then {{ find -H \"$P\" -mindepth 1 -type d \\( {prune} \\) -prune -o -type f -print0 "
            f"|| echo @@{tag}bad >&2; }} | sort -z | "
            f"xargs -0 sh -c '[ $# -gt 0 ] || exit 0; {PERL} \"$@\"; [ $? -lt 2 ] || echo @@{tag}bad >&2' _; "
            f"elif [ -e \"$P\" ]; then {PERL} \"$P\"; [ $? -lt 2 ] || echo @@{tag}bad >&2; "
            f"else echo \"@@{tag}gone $P\" >&2; fi; echo @@{tag}grep >&2; }} | "
            "LC_ALL=C awk 'n++ < 50 { print } END { print \"@@hits=\" n + 0 }'")


QUANT_OLD = re.compile(r"\{\d+(?:,\d*)?\}")  # a quantifier in every perl
QUANT_ANY = re.compile(r"(?:[*+?]|\{(\d+)(,?)(\d*)\})[?+]?")  # one in every perl: minimum in group 1, `,` and maximum in 2, 3
WS = "[ \t\n\x0b\x0c\r]"  # perl's \s in ASCII
QUANT_SHAPE = re.compile(rf"\{{{WS}*(?:\d+{WS}*(?:,{WS}*\d*{WS}*)?|,{WS}*\d+{WS}*)\}}")  # a quantifier since 5.34 with
# blanks or as {,n}, text with other white space; before 5.34 text, and an error ("illegal here") with any white space
BLANK_IN = re.compile(r"\{[^}]*[ \t]")  # `\b{ wb }`, `\g{a b}`: a blank in the braces, an error (and its place) that 5.34 changed
G_NUMBER = re.compile(r"\{-?\d+(?!\d*\})")  # `\g{1x}`, `\g{2,}`: "Unterminated" before 5.34, read another way since
BLANK_LEAD = {"x": re.compile(r"\{[ \t]+(?:_?0)*_?[1-9a-fA-F]"), "o": re.compile(r"\{[ \t]+(?:(?:_?0)*_?[1-7]|\})")}  # `\x{ 41}`: 0
# before 5.34 (the scan stops at the blank), the number since; a trailing blank ends it alike, and with no digit but 0 after
# the blank (`\x{ wb }`, `\o{ 0}`) both read 0; but `\o{ }` is "Empty \o{}" since 5.34. Since 5.34 one `_` before a digit is
# skipped (`\x{ _1}` is 1) and two end the number (`\x{ __1}`, `\x{ 0__1}` read 0 in every version)
CODE_POINT = re.compile(r"\{U\+[0-9A-Fa-f_.]*\}")  # `\N{U+41}`, `\N{U+41.42}`: no charnames needed, alike in every perl (a
# blank, or a number too big for perl, reads otherwise)
ZERO_WIDTH = ("A", "z", "Z", "G", "b", "B")  # quantified (minimum 1 or more) these matched nothing before 5.34
LAX = set("wWsSdDhHvVRXNetnrfaAzZGbBKElLuUQ")  # escapes after which 5.30 takes a brace as text too (`\\d{\n2}`), not "illegal here"
ODD_WS = re.compile(r"[\n\r\x0b\x0c]")  # white space that is no blank: 5.34 reads a quantifier shape holding it as text
X_SPACE = re.compile("(?:[\t\n\x0b\x0c\r \x85\u200e\u200f\u2028\u2029]|#[^\n]*)+")  # what /x leaves out: perl's
# Pattern_White_Space, and `#` to the end of the line
POSIX_CLASS = re.compile(r"\[:\^?(?:alpha|alnum|ascii|blank|cntrl|digit|graph|lower|print|punct|space|upper|word|xdigit):\]")
# `[:alpha:]` in a class; any other `[:` (`[[:a]x`, `[[:a:]x`) is plain members, and the class ends at its first `]`
GROUP_COMMENT = re.compile(r"\(\?#[^)]*\)")  # perl drops it: what stood before it is still quantified
GROUP_FLAGS = re.compile(r"\(\?\^?[adilmnpsux-]*\)")  # `(?i)`: nothing to quantify after it
GROUP_CALL = re.compile(r"\(\?(?:R|[+-]?\d+|&\w+|P>\w+|P=\w+)\)")  # recursion or a named backreference: an atom
GROUP_OPEN = re.compile(r"\((?:\?(?:\^?[adilmnpsux-]*:|[=!|>]|<[=!]|<\w+>|'\w+'|P<\w+>))?")  # nothing to quantify after it
GROUP_PLAIN = re.compile(r"\(\?(?:\^?[adilmnpsux-]*:|\|)")  # a group perl sees through: (?: (?i: (?|


def _code_point(p, i):
    """Whether `p[i:]` opens the braces of a `\\N{U+...}` that every perl reads alike: hex digits (`_` between them, `.` between
    code points), none above 15 significant digits (a bigger one is an error whose text 5.30 spells otherwise)."""
    m = CODE_POINT.match(p, i)
    return bool(m) and all(len(h.replace("_", "").lstrip("0")) <= 15 for h in m[0][3:-1].split("."))


def _x_on(x, flags):
    """Whether /x holds after the flags of `(?flags)` or `(?flags:` when it held before (`x`)."""
    on, _, off = flags[2:].rstrip(":)").partition("-")
    return "x" in on or not on.startswith("^") and x and "x" not in off


def _unsupported(p):
    """The first construct of pattern `p` whose meaning or error text differs between perl versions (5.30 to 5.40), else "",
    as measured on 5.30.3, 5.32.1, 5.34.3, 5.36.3, 5.38.2 and 5.40.0: `\\K` quantified (minimum 1 or more, or no maximum),
    `\\K` in a lookaround (allowed in 5.30), `\\N{name}` (a host with perl-base has no charnames; `\\N{U+41}` needs none and
    reads alike), `(*...)` verbs and `(*{ })`, code blocks `(?{ })` `(??{ })`, and what 5.34 changed: a quantifier `{,n}` or
    with white space where one can stand (after an atom; at the start, after `|`, `(` or `(?i)` it is text in every version;
    white space that is no blank, as in `{\\n2}`, is text in 5.34 and also in 5.30 after `^`, a quantifier or an escape such
    as `\\d`, so there it is served), a blank inside `\\b{ }` `\\B{ }` `\\g{ }` `\\k{ }` or first inside `\\x{ }` `\\o{ }`
    before a digit that is not 0 (and `\\o{ }`), `\\g{1x}` (a number and more), and a quantifier of minimum 1 or more on `\\A \\z \\Z \\G
    \\b \\B` (also `\\b{..}`), alone or as the one item of a `(?:...)`; and from 5.36, the error for a pattern that ends in
    `(?=`. Under /x, white space and `#` comments stand for nothing (`(?x)\\A +` is `\\A+`). Escapes and character classes are
    skipped, so `\\\\N{x}` and `[(*]` are plain; but inside a class `\\N{...}` is always a name, so `[\\N{x}]` is not."""
    i, atom, last = 0, False, None  # atom: a quantifier here applies to what precedes; last: "Z" assertion, "K", "G" group of one
    strict = True  # what precedes is one that 5.30 lets no unescaped `{` follow: a literal, `.`, `$`, a class, a group's end, ...
    soft = False  # ... or an escape such as `\\d` `\\z` `\\K` that it does, but not with white space or `(?#c)` between
    stack = [[False, 0, 0, False, False]]  # per open group: one perl sees through, assertions in it, anything else in it, a
    # lookaround, /x on (white space and `#` comments then stand for nothing: `(?x)\\A +` quantifies `\\A`)
    bare_look = False  # the last thing read (comments aside) opened a lookaround: at the end, its error text changed in 5.36

    blank = max(p.rfind(" "), p.rfind("\t"))  # past the last one, no `\\b{` is searched to the pattern's end

    def seen(zero_width):
        stack[-1][1 if zero_width else 2] += 1
    while i < len(p):
        if stack[-1][4] and (m := X_SPACE.match(p, i)):  # but after it, as after `(?#c)`, 5.30 lets no brace follow `\\d`
            i, strict = m.end(), strict or soft
            continue
        if not GROUP_COMMENT.match(p, i):
            soft = False
        if not GROUP_COMMENT.match(p, i):
            bare_look = False
        if last and (m := QUANT_ANY.match(p, i)):
            if (int(m[1]) if m[1] else int(p[i] == "+")) >= 1 or last == "K" and (p[i] in "*+" or m[2] and not m[3]):
                return "\\K before a quantifier" if last == "K" else "a quantifier on an assertion"
            i, last, strict = m.end(), None, False
            seen(False)
            continue
        c = p[i + 1:i + 2]
        if p[i] == "\\":
            if c == "N" and re.match(r"\{(?!\d*,?\d*\})", p[i + 2:]) and not _code_point(p, i + 2):
                return "\\N{name}"
            if c in ("b", "B", "g", "k") and i + 2 < blank and BLANK_IN.match(p, i + 2) or c in ("x", "o") and BLANK_LEAD[c].match(p, i + 2):
                return f"a blank inside \\{c}{{...}}"
            if c == "g" and G_NUMBER.match(p, i + 2):
                return "\\g{...} holding more than a number"
            if c == "K" and any(f[3] for f in stack):
                return "\\K inside a lookaround"
            if (c in ("x", "o", "b", "B", "g", "k", "p", "P") or c == "N" and _code_point(p, i + 2)) and p[i + 2:i + 3] == "{":  # its own braces
                i = (p.find("}", i + 3) + 1) or len(p)
            else:
                i += 2
            strict = c not in LAX or p[i - 1:i] == "}"  # `\b{wb}` and `\N{U+41}` end in their braces
            soft = not strict and c not in "NA"
            atom, last = True, ("K" if c == "K" else "Z" if c in ZERO_WIDTH else None)
            seen(last is not None)
        elif p[i] == "[":  # a class ends at the first `]` that is not first, escaped or inside `[:name:]`
            i += 1 + (c == "^")
            i += p[i:i + 1] == "]"
            while i < len(p) and p[i] != "]":
                if p.startswith("\\N{", i) and not _code_point(p, i + 2):  # no quantifier in a class: every `\N{...}` is a name
                    return "\\N{name}"
                if p.startswith(("\\x", "\\o"), i) and BLANK_LEAD[p[i + 1]].match(p, i + 2):
                    return f"a blank inside \\{p[i + 1]}{{...}}"
                i = m.end() if (m := POSIX_CLASS.match(p, i)) else i + 1 + (p[i] == "\\")
            i, atom, last, strict = i + 1, True, None, True
            seen(False)
        elif p[i] == "{" and atom and (m := QUANT_SHAPE.match(p, i)) and not QUANT_OLD.match(p, i) and (strict or not ODD_WS.search(m[0])):
            return "a quantifier {,n} or with white space"
        elif atom and p[i] in "*+?{" and (m := QUANT_ANY.match(p, i)):  # a quantifier: a brace after it is text in 5.30 too
            i, last, strict = m.end(), None, False
            seen(False)
        elif p.startswith("(*", i):
            return "(*...)"
        elif p.startswith(("(?{", "(??{"), i):
            return "a code block"
        elif m := GROUP_COMMENT.match(p, i):
            i, strict = m.end(), strict or soft
        elif m := GROUP_FLAGS.match(p, i):
            stack[-1][4] = _x_on(stack[-1][4], m[0])
            if stack[-1][1]:  # after an assertion it is something else in the group; before one, nothing
                seen(False)
            i, atom, last = m.end(), False, None
        elif m := GROUP_CALL.match(p, i):
            i, atom, last, strict = m.end(), True, None, True
            seen(False)
        elif p[i] == "(":
            m = GROUP_OPEN.match(p, i)
            stack.append([bool(GROUP_PLAIN.fullmatch(m[0])), 0, 0, m[0] in ("(?=", "(?!", "(?<=", "(?<!"),
                          _x_on(stack[-1][4], m[0]) if m[0].endswith(":") else stack[-1][4]])
            i, atom, last, bare_look = m.end(), False, None, stack[-1][3]
        elif p[i] == ")" and len(stack) > 1:
            plain, zero, other, _, _ = stack.pop()
            last = "G" if plain and zero == 1 and not other else None
            seen(last is not None)
            i, atom, strict = i + 1, True, True
        else:  # `|` leaves nothing to quantify; after `^` a brace is text in 5.30 too
            i, atom, last, strict = i + 1, p[i] != "|", None, p[i] != "^"
            seen(False)
    return "a lookaround opened at the end" if bare_look else ""


def run_search(ex, cwd, pattern, path):
    """The model's text for a search on executor `ex` (both executors call this). Whether the host has perl is probed once
    per executor and kept on `ex.perl`."""
    try:
        size = len(pattern.encode())
    except UnicodeEncodeError:  # a lone surrogate has no bytes; the same answer on both executors
        return "error: bad regex: the pattern holds a lone surrogate, which is no text"
    if what := _unsupported(pattern):
        return f"error: bad regex: {what} is not supported (its meaning differs between perl versions)"
    if ex.perl is None:
        ex.perl = ex.run(PROBE_PERL, cwd, 10)[1].strip() == "perl"
    tag = secrets.token_hex(6)
    try:
        return grep_hits(*ex.run(grep_cmd(pattern, path, tag), cwd, 60)[1:], tag=tag) if ex.perl else NO_PERL
    except (NotRun, OSError) as e:  # the limit of one command: the fact, and a shorter pattern (the shell tool's text suits a script)
        if isinstance(e, OSError) and e.errno != errno.E2BIG:  # a Linux Local's kernel says E2BIG where Remote says NotRun
            raise
        limit = re.search(r"limit of (\d+) bytes", str(e)) or [0, 131071]  # MAX_ARG_STRLEN less the NUL, as Remote's
        return (f"error: not run: the pattern is {size} bytes and one command here takes at most "
                f"{limit[1]} bytes in all; use a shorter pattern")


def _shown(rec):
    """A file name from perl's record (backslash, colon, newline and a byte of a name that is not UTF-8 are written `\\\\`, `\\c`,
    `\\n`, `\\xHH`) as the model reads it: as it is, but a name that would look like another (a newline, a byte that is not UTF-8,
    a leading quote) is JSON-quoted, where a real newline is `\\n` and a real backslash `\\\\`. `.` parts and repeated `/` are
    dropped, `..` never (it may follow a symlink)."""
    def one(e):
        c = e[1]
        return bytes([int(c[1:], 16)]) if len(c) == 3 else {b"c": b":", b"n": b"\n"}.get(c, c)
    name = re.sub(rb"\\(x[0-9a-f]{2}|.)", one, rec.encode(), flags=re.S).decode("utf-8", "surrogateescape")
    name = re.sub(r"^(?:\./)+", "", re.sub(r"/(?:\.?/)+", "/", name))
    return json.dumps(name) if re.search('[\n\udc80-\udcff]|^"', name) else name


def grep_hits(out, err, cap=50, tag=""):
    """The model's text for one `grep_cmd` run; ExecutorError when its end markers are missing. Every stdout line is one hit,
    split at "\\n" only (a form feed or U+2028 is text); perl wrote the name with `\\`, `:` and newline escaped (see `_shown`)."""
    n = re.findall(r"^@@hits=(\d+)$", out, re.M)
    mark = lambda w: re.compile(rf"^@@{tag}{w}(?: (.*))?$", re.M)
    if tag and not mark("grep").search(err):  # an executor that merges stderr into stdout (harbor): take the markers from out
        ms = re.compile(rf"^@@{tag}(?:grep|re|gone|bad)(?: .*)?\n?", re.M)  # a hit is `path:N:text`, so it never starts with the random tag
        err, out = err + "".join(m[0] if m[0].endswith("\n") else m[0] + "\n" for m in ms.finditer(out)), ms.sub("", out)
    if not mark("grep").search(err) or not n:
        raise ExecutorError((err or out).strip()[:300] or "the search printed no result marker")
    if m := mark("re").search(err):  # perl's own words, the same on both executors
        return f"error: bad regex: {m[1]}"
    if m := mark("gone").search(err):
        return f"error: no such path: {_shown(m[1])}"
    said = "; ".join(re.sub(r"^find: '(.*)': ", r"find: \1: ", l.strip()) for l in err.split("\n")  # GNU find quotes the name, BSD does not
                     if l.strip() and not l.startswith("@@"))[:200]
    total, hits = int(n[-1]), []
    for line in out[:out.rindex("@@hits=")].removesuffix("\n").split("\n"):
        if m := re.fullmatch(r"([^:]*):(\d+):(.*)", line, re.S):
            hits.append(f"{_shown(m[1])}:{m[2]}:{m[3].rstrip(chr(13))[:200]}")
    shown = hits[:cap] + ([f"[{total} matching lines; the first {cap} are shown]"] if total > cap else [])
    return "\n".join(shown or ["no matches"]) + (f"\n[some paths could not be searched: {said}]" if mark("bad").search(err) else "")


def _binary(cwd, p, ex, data):
    """One line instead of the bytes of a binary file (an xlsx read sent 6000 chars of zip data on every request)."""
    size = len(data)
    kind = Path(p).suffix.lstrip(".") or "no extension"
    return (f"binary file ({size} bytes, {kind}): read it with a shell command and a suitable tool (for example "
            "python with a library that parses this format)")


def _path(cwd, p, roots=(), links=None):
    """The resolved path of `p`, inside cwd or (reads only) inside one of the folders `roots`; the refusal
    names linked folders when `links` (default: `roots`) holds any (the state root's spill/ and toolkit/ are
    read roots the model is never told about)."""
    root = Path(cwd).resolve()
    full = (root / p).resolve()  # an absolute p replaces root; symlinks are resolved
    if not full.is_relative_to(root) and not any(full.is_relative_to(Path(r).resolve()) for r in roots):
        raise ValueError(f"path escapes working directory and linked folders: {p}" if (roots if links is None else links)
                         else f"path escapes working directory: {p}")
    return full


def _norm(line):
    body = line.rstrip().lstrip(" \t")
    indent = line[:len(line) - len(line.lstrip(" \t"))].replace("\t", "    ")
    return indent + body


def _fuzzy(text, old):
    """Where `old` matches whole lines apart from whitespace (trailing whitespace; tab as 4 spaces; then any indentation):
    (first line, last line, the file's exact lines) for exactly one hit, else None. It only locates: nothing is written."""
    lines, want = _lines(text), [_norm(l) for l in _lines(old)]
    k = len(want)
    hits = [i for i in range(len(lines) - k + 1) if k and [_norm(l) for l in lines[i:i + k]] == want]
    if not hits and any(w.strip() for w in want):
        bare = [w.strip() for w in want]  # the same lines at another indentation depth
        hits = [i for i in range(len(lines) - k + 1) if [l.strip() for l in lines[i:i + k]] == bare]
    if len(hits) != 1:
        return None
    i = hits[0]
    return i + 1, i + k, lines[i:i + k]


def _closest(text, old):
    first = next((l.strip() for l in _lines(old) if l.strip()), "")
    lines = [l.strip() for l in _lines(text)]
    best = difflib.get_close_matches(first, lines, n=1, cutoff=0.5)
    return f"; closest line {lines.index(best[0]) + 1}: {best[0]!r}" if best else ""


# import name -> pip name where they differ; pip-installing the import name would fetch an unrelated package
PIP_NAMES = {"PIL": "pillow", "cv2": "opencv-python", "yaml": "pyyaml", "sklearn": "scikit-learn", "bs4": "beautifulsoup4",
             "fitz": "pymupdf", "dateutil": "python-dateutil", "Crypto": "pycryptodome", "docx": "python-docx"}
MISSING = re.compile(r"No module named '([\w.]+)'|(?:^|\n)(?:(?:(?:/bin/)?(?:ba)?sh: (?:line \d+: )?)?([\w.+-]+): command not found"
                     r"|(?:/bin/)?(?:da)?sh: \d+: ([\w.+-]+): not found)")  # bash; dash (/bin/sh on Debian and Ubuntu)


# Linux base: dash (Debian's /bin/sh) exits 2 when `sh FILE` cannot open FILE, where POSIX sh gives 127 (not found)
# or 126 (found, not readable), as bash (macOS's sh) does: the same could-not-start read as a verdict on Linux only
NOFILE = re.compile(r"(?:^|\n)[\w./-]*sh: \d+: cannot open [^\n]+: (No such file|Permission denied)\n*\Z")


def posix_exit(code, text):
    """`code`, or the POSIX sh code when the command's output ends with dash's cannot-open message under exit 2."""
    m = NOFILE.search(text) if code == 2 else None
    return code if m is None else 127 if m[1] == "No such file" else 126


def _missing_hint(m, cwd, ex):
    """Install hint for a missing module/command, "" when it is the workspace's own file or not worth a hint.
    A benchmark task: 15 requests cycling over uninstalled PDF libraries, never installing one.
    None in developer and intern, where the install ask decides; on this machine (the local executor) a
    module hint only for an import name of the known table, and never `--break-system-packages` (it overrides the
    user's system Python); the task container (benchmarks) keeps every hint as it was."""
    if (pol := policy.CURRENT.get()) is not None and pol.asks:
        return ""
    local = isinstance(ex, Local)
    if m[1]:
        top = m[1].split(".")[0]
        if not re.fullmatch(r"\w+", top) or local and top not in PIP_NAMES:
            return ""
        try:  # a local module (solution.py, pkg/) is the model's own file: pip-installing the public namesake is wrong
            if ex.run(f"test -e {top}.py || test -e {top}", cwd, 10)[0] == 0:
                return ""
        except Exception:
            return ""
        return (f"[module {m[1]} is not installed: try pip install {PIP_NAMES.get(top, top)}"
                + (", " if local else " (add --break-system-packages if pip refuses), ") + "then retry]")
    cmd = m[2] or m[3]
    if len(cmd) < 2 or "/" in cmd or "." in cmd:  # a dotted name is an attribute or file, no package
        return ""
    try:  # no hint naming a package manager the image does not have
        if ex.run("command -v apt-get >/dev/null 2>&1", cwd, 10)[0] != 0:
            return ""
    except Exception:
        return ""
    return f"[{cmd} is not installed: try apt-get install -y {cmd} (the package name may differ), then retry]"


DENIED = re.compile(r"Operation not permitted|Permission denied|Read-only file system")
DENIED_PATH = re.compile(r"(?:\.{1,2}/|/)[^\s:'\"`,;()\u2018\u2019]*")
WRITE_NOTE = ("[engine: a command here writes only in the working folder and in the run's temp folder {tmp} ($TMPDIR); "
              "put scratch files there]")
WRITE_SEEN = ("\0engine: write note", "")  # the run's `seen` (warning pairs) marks the note given: once per run


def write_note(text, cwd, root):
    """WRITE_NOTE when a refused write in `text` names a path outside the working folder `cwd` and the
    run's temp folder (the trap events: /tmp, a sibling of the workspace, mktemp under the shared temp folder), else "".
    The path is the last one before the refusal on its line (`mkdir: /tmp: ...`) or the first after it (`PermissionError:
    ... denied: '/tmp/x'`); a refusal inside the working folder (a script without its x bit, a read-only .git) gets none."""
    if not root or not DENIED.search(text):
        return ""
    tmp = os.path.join(sandbox.scratch(root), "tmp")
    inside = lambda p, d: p == d or p.startswith(d.rstrip("/") + "/")  # noqa: E731
    for line in text.splitlines():
        for m in DENIED.finditer(line):
            before = [p for p in DENIED_PATH.findall(line[:m.start()]) if len(p) > 1 or p == "/"]
            after = [p for p in DENIED_PATH.findall(line[m.end():]) if len(p) > 1 or p == "/"]
            for p in before[-1:] + after[:1]:
                q = os.path.normpath(os.path.join(cwd, p))
                if not inside(q, os.path.normpath(cwd)) and not inside(q, tmp):
                    return WRITE_NOTE.format(tmp=tmp)
    return ""


STOPPED = ("error: stopped at {s} s by the engine with its whole process group (timeout_s {t}). Output so far:\n{out}\n"
           "Files changed: unknown. For a long job, run it once with timeout_s set to cover it and its output in a log "
           "file under {root}.")  # one long-job strategy, as STEP_TEXT; the agent
# fills in the files changed
UNWRAPPED = "error: timed out after {t} s; the command may still be running in the container."
ENGINE_STOPPED = "error: timed out after {t} s; the engine stopped it."


def secs(t):
    """A timeout in seconds as the messages write it: 3, 2.5, 0.125 (Harbor's timer stops to the
    millisecond, so an executor's TimeoutExpired may carry 3.0; the text never says `3.0 s`)."""
    return ("%.3f" % t).rstrip("0").rstrip(".") if isinstance(t, float) else t
NOT_STARTED = "error: not run: the run's deadline is too near to start a command."


class NotRun(Exception):
    """A model command that was never sent; the text is the model's answer, as it is."""


class ExecutorError(Exception):
    """The executor itself failed (no marker came back): never shown as a command's exit code."""


def _int(v, default):
    try:
        return max(1, int(float(v)))
    except (TypeError, ValueError):
        return default


NET_TIMEOUT = 120  # s: a probe gets the tool's own default even beside a long job
SEGMENT = re.compile(r"&&|\|\||;|\||\n|\(|\)|\$\(|`")
LEAD = re.compile(r"^(?:\w+=\S*\s+|(?:sudo|env|time|nohup|exec)\s+)+")
# a probe form anywhere in the command: a bash socket, a Python socket connect (its address is a tuple: never sqlite's)
NET_PROG = re.compile(r"nc|netcat|curl|wget")
NET_ANY = re.compile(r"/dev/(?:tcp|udp)/|socket\.create_connection\(|\.connect\(\s*\(")
LOCAL_URL = re.compile(r"^(?:[a-z]+://)?(?:localhost|127\.\d+\.\d+\.\d+|0\.0\.0\.0|\[::1\])(?:[:/]|$)|^(?:[a-z]+://)?[\w.-]+:\d+(?:/|$)")
# short options that take a value (the rest of the cluster or the next word): curl's and wget's common ones
ARG_OPTS = {"curl": set("dDeEFHKmorTuUwxXyYzAbcCPQ"), "wget": set("OoaePtTwQUARDIXl")}
DISCARD = ("-", "/dev/null")  # an output there is printed or dropped: no file is saved
# installs the tool package managers do beside condense.long_job's (pip, npm...): a killed one leaves a lock
SYS_INSTALL = re.compile(r"(?:apt-get|apt|aptitude|yum|dnf|zypper|apk|conda|mamba|micromamba|gem|cargo|go|brew)\s+"
                         r"(?:(?:-\S+\s+)*)(?:install|add|get)(?:\s|$)")


def _words(seg):
    try:
        return shlex.split(seg)
    except ValueError:
        return seg.split()


def net_probe(cmd):
    """`cmd` probes a socket or port and can block until the run's limit: `nc -z` or `nc HOST
    PORT` (not -l), /dev/tcp, socket.create_connection or a socket's connect((host, port)), curl or wget of localhost or
    of a host:port that saves no file (-o/-O). An install, a download to a file, `python3 process.py data.nc` or
    sqlite3.connect(...) is no probe."""
    if NET_ANY.search(cmd):
        return True
    for seg in SEGMENT.split(cmd):
        if not NET_PROG.search(seg):
            continue  # split only what can hold one: shlex reads a character at a time
        w = _words(LEAD.sub("", seg.strip()))
        if not w:
            continue
        prog, rest = w[0].rsplit("/", 1)[-1], w[1:]
        if prog in ("nc", "ncat", "netcat"):
            flags = "".join(x[1:] for x in rest if re.fullmatch(r"-[A-Za-z]+", x))
            pos = [x for x in rest if not x.startswith("-")]
            if "z" in flags or "l" not in flags and len(pos) >= 2 and pos[-1].isdigit():
                return True
        elif prog in ("curl", "wget") and not _saves(prog, rest) and any(LOCAL_URL.match(x) for x in rest if not x.startswith("-")):
            return True
    return False


def _outputs(prog, rest):
    """(output targets, remote-name save) of a curl or wget command: curl -o F/--output F, -O/--remote-name; wget
    -O F/--output-document F. A short option cluster is read letter by letter (`-sSLo f`, `-XPOST`: X takes POST)."""
    targets, remote, i = [], False, 0
    while i < len(rest):
        x, nxt = rest[i], rest[i + 1] if i + 1 < len(rest) else None
        i += 1
        if x.startswith("--"):
            k, eq, v = x[2:].partition("=")
            if k in ("output", "output-document") and (prog == "curl") == (k == "output"):
                targets.append(v if eq else nxt)
                i += 0 if eq else 1
            elif k in ("remote-name", "remote-name-all") and prog == "curl":
                remote = True
            continue
        if not x.startswith("-") or x == "-":
            continue
        for j, ch in enumerate(x[1:], 1):
            if prog == "curl" and ch == "O":
                remote = True
            elif ch in ARG_OPTS[prog]:
                v = x[j + 1:] or nxt
                if not x[j + 1:]:
                    i += 1
                if ch == ("o" if prog == "curl" else "O"):
                    targets.append(v)
                break
    return targets, remote


def _saves(prog, rest):
    """curl or wget writes a file: curl with -o F/-O, wget unless its document goes to stdout or /dev/null, or --spider."""
    targets, remote = _outputs(prog, rest)
    if prog == "curl":
        return remote or any(t not in DISCARD for t in targets)
    return "--spider" not in rest and not (targets and all(t in DISCARD for t in targets))


def _download(w):
    """curl or wget that saves a file."""
    prog = w[0].rsplit("/", 1)[-1]
    return prog in ("curl", "wget") and _saves(prog, w[1:])


def long_job(cmd):
    """condense.long_job (test, install, build) or a segment that installs a system package or downloads a
    file (curl -o/-O, wget to a file): jobs whose run time is unknown in advance."""
    if condense.long_job(cmd):
        return True
    for seg in SEGMENT.split(cmd):
        seg = LEAD.sub("", seg.strip())
        if seg and (SYS_INSTALL.match(seg) or (w := _words(seg)) and _download(w)):
            return True
    return False


def default_timeout(cmd, long_default=None):
    """The timeout_s of a shell command that named none, or None for the tool's own default (120 s).
    A probe gets NET_TIMEOUT whatever else the command holds; with `long_default` (key `stride`), a
    test, install, build or download gets it; anything else the tool's default."""
    cmd = str(cmd or "")
    if net_probe(cmd):
        return NET_TIMEOUT
    return long_default if long_default and long_job(cmd) else None


def timeout_s(t):
    """A shell timeout_s as whole seconds: numbers and numeric strings count, anything else (bool, junk, <= 0) is 120."""
    try:
        t = int(float(t)) if not isinstance(t, bool) else 0
    except (TypeError, ValueError, OverflowError):  # JSON's 1e999 is inf
        t = 0
    return t if t > 0 else 120


def edited(text, args):
    """An edit call applied in memory to `text`: (new text, note for the result) or (None, error text).
    The tamper guard judges the would-be text with this before anything is written."""
    if args.get("name"):
        new = _by_name(text, str(args["name"]), args["new"])
        return (None, new) if new.startswith("error") else (new, "")
    if args["old"] == "" and text:  # an empty file: "" occurs there exactly once, so new fills it
        return None, "error: old is empty: give the exact text to replace (to create a file, use write)"
    if args["old"] == args["new"]:
        return None, "error: old and new are the same: nothing to change"
    n, where = text.count(args["old"]), lambda s: ", ".join(str(text.count("\n", 0, m.start()) + 1)
                                                         for m in list(re.finditer(re.escape(s), text))[:10])
    if n == 0 and (at := _fuzzy(text, args["old"])) is not None:
        return None, (f"error: old does not match the file exactly; lines {at[0]}-{at[1]} match it apart from "
                      "whitespace. Their exact text (tabs shown as \\t, backslashes as \\\\):\n"
                      + "\n".join(l.replace("\\", "\\\\").replace("\t", "\\t") for l in at[2])
                      + "\nResend old as that text.")
    if n != 1:
        hint = _closest(text, args["old"]) if n == 0 else ""
        if n == 0 and args["new"] and (k := text.count(args["new"])):  # new is already in the file: say where
            hint += f"; the text of new already occurs at line(s) {where(args['new'])} ({k} times)"
        at = f" (matches start at lines {where(args['old'])})" if n > 1 else ""
        return None, f"error: old string occurs {n} times, must occur exactly once{at}{hint}"
    at = text.index(args["old"])
    lead = text[text.rfind("\n", 0, at) + 1:at]
    if lead and not lead.strip() and args["new"].startswith(lead) and not args["old"][:1].isspace():
        at -= len(lead)  # `old` began after the indentation, `new` repeats it: do not indent twice
    return text[:at] + args["new"] + text[text.index(args["old"]) + len(args["old"]):], ""


def batches(paths, size=60000):
    """`paths` in runs whose joined length stays under `size` chars, so no engine command passes the 128 KiB
    argument limit (E2BIG read as "no change")."""
    out, cur, n = [], [], 0
    for p in paths:
        if cur and n + len(p) + 64 > size:
            out.append(cur)
            cur, n = [], 0
        cur.append(p)
        n += len(p) + 64  # the per-path shell text around it
    return out + [cur] if cur else out




def _kind(v):
    return ("null" if v is None else "a boolean" if isinstance(v, bool) else "a number" if isinstance(v, (int, float))
            else "a list" if isinstance(v, list) else "an object" if isinstance(v, dict) else "a string")


def _arg_error(name, args):
    """One check of the required arguments of the five tools; the error text, or "" when they are strings."""
    if name == "edit":  # by name: `name` and `new`; else `old` and `new`
        need = ["path", "name", "new"] if args.get("name") else ["path", "old", "new"]
    else:
        need = {"shell": ["command"], "read": ["path"], "write": ["path", "content"], "search": ["pattern"]}.get(name, [])
    for k in need:
        if not isinstance(args.get(k), str):
            return f"error: {name} needs {k} as a string; got {'none' if k not in args else _kind(args[k])}"
    if name == "search" and args.get("path") is not None and not isinstance(args["path"], str):
        return f"error: search needs path as a string; got {_kind(args['path'])}"
    return ""


def call(name, args, cwd, allow_shell, ex=LOCAL, keep=(), root=None, whole=False, seen=None, fault=None,
         outline=False):
    """One tool call's result text. The engine's own processing steps (condensing, filters, hints, outlines,
    syntax notes) run through `_eng`: an exception there goes to `fault`, and the model sees the unprocessed output."""
    try:
        if bad := _arg_error(name, args):  # a shell call without its command never ran: the run's check records read "not run"
            return bad.replace("error: ", "error: not run: ", 1) if name == "shell" else bad
        if bad := policy.bad_path(name, args):  # the admit point's predicate
            return bad
        if name == "shell":
            if not allow_shell:
                return "error: shell tool is disabled (run with --allow-shell)"
            cmd = args["command"]
            if (word := _eng(fault, "tools heredocs", heredocs, str(cmd), default=(None,))[0]) is not None:
                return UNCLOSED.format(word)
            t = min(_eng(fault, "tools timeout", timeout_s, args.get("timeout_s"), default=120), LONG)
            q, t0 = _eng(fault, "condense", condense.quiet, cmd, default=cmd), time.monotonic()
            try:
                code, out, err = ex.run(q, cwd, t, model=True)
            except subprocess.TimeoutExpired as e:
                if e.timeout and time.monotonic() - t0 < 0.5 * min(e.timeout, t):  # a "timeout" before its
                    _fault(fault, "executor", e)  # time passed is the executor failing, not the command running long

                if e.timeout == 0:  # the remote executor sent nothing, the deadline is too near
                    return NOT_STARTED
                if e.output is None:  # the remote executor: only the host side was stopped
                    return UNWRAPPED.format(t=t)
                out = e.output if isinstance(e.output, str) else e.output.decode("utf-8", "replace")
                return STOPPED.format(s=t, t=t, out=ANSI.sub("", out).rstrip("\n"),
                                      root=(os.path.join(sandbox.scratch(ex.state), "tmp") if isinstance(ex, Local) and ex.state else root)
                                  or "a directory outside the working directory")  # a command writes nothing of the root
            except NotRun:
                raise
            except Exception as e:  # the executor itself failed (the outer handlers still answer the model)
                _fault(fault, "executor", e)
                raise
            doc = whole or _eng(fault, "condense", condense.doc_read, name, args, keep, ex.root(cwd), default=False)
            code = posix_exit(code, out + err)
            body = _eng(fault, "tools filter", _filter, code, out + err, cmd, ex, doc, root, seen, outline)
            res = f"exit code {'unknown' if code is None else code}\n{plain(out + err) if body is None else body}"
            if code == 0 and _eng(fault, "condense", condense.kind, cmd) == "test":
                res += "\n[tests pass]"
            elif code and (m := MISSING.search(out + err)):
                if hint := _eng(fault, "tools hint", _missing_hint, m, cwd, ex):
                    res += "\n" + hint
            if code and isinstance(ex, Local) and ex.state and sandbox.available() and (seen is None or WRITE_SEEN not in seen) \
                    and (note := _eng(fault, "tools hint", write_note, out + err, cwd, ex.state, default="")):
                res += "\n" + note  # the first refused write outside the write folders says where to write
                if seen is not None:
                    seen.add(WRITE_SEEN)
            return res
        if name == "search":
            try:
                return ex.search(cwd, args["pattern"], args.get("path") or ".")
            except re.error as e:
                return f"error: bad regex: {e}"
        if name == "read":
            data = ex.read_bytes(cwd, args["path"])  # bytes, then text
            if not data:
                return "(empty file: 0 bytes)"
            if b"\0" in data[:8192]:
                return _binary(cwd, args["path"], ex, data)
            text = data.decode("utf-8", "replace")
            bad = len(data) - len(data.decode("utf-8", "ignore").encode())
            lines, o, n = _lines(text), _int(args.get("offset"), 1), _int(args.get("limit"), 400)
            if o > len(lines) > 0:
                return f"error: offset {o} is past the end: the file has {len(lines)} lines"
            if Path(args["path"]).suffix == ".py" and not _eng(fault, "symbols", symbols.outline, text, default="error").startswith("error"):
                if args.get("symbol") and (got := _eng(fault, "symbols", symbols.read_symbol, text, args["symbol"])) is not None:
                    return policy.neutralise(got)  # a file's text never starts an engine line
                if len(lines) > 400 and "offset" not in args and "limit" not in args:
                    return (policy.neutralise(symbols.outline(text))
                            + f"\n[file has {len(lines)} lines: read with symbol=NAME or offset/limit]")
            more = f"\n[lines {o}-{o + n - 1} of {len(lines)} shown; read with offset={o + n} for the rest]" \
                if "limit" not in args and o - 1 + n < len(lines) else ""  # say the read stopped
            return policy.neutralise(_numbered(lines, o, n)) + more + (f"\n[not UTF-8: {bad} bytes shown as replacement characters]"
                                                                       if bad else "")
        if name == "write":
            _write(fault, ex, cwd, args["path"], str(args["content"]).encode("utf-8", "surrogatepass"))
            return f"wrote {len(args['content'])} chars to {args['path']}" + _eng(fault, "syntax", _syntax, args["path"], args["content"], default="")
        if name == "edit":
            text = ex.read_bytes(cwd, args["path"]).decode("utf-8", "surrogateescape")  # other bytes stay exact
            crlf = "\r\n" in text and "\n" in str(args.get("old", "")) and str(args["old"]) not in text
            new, note = edited(text, {**args, "old": args["old"].replace("\n", "\r\n"),  # CRLF file, LF text: its endings
                                      "new": str(args["new"]).replace("\n", "\r\n")}) if crlf else (None, "")
            if new is None:
                new, note = edited(text, args)
            if new is None:
                return note
            _write(fault, ex, cwd, args["path"], new.encode("utf-8", "surrogateescape"))
            return f"edited {args['path']}{note}" + _eng(fault, "syntax", _syntax, args["path"], new, default="")
        return f"error: unknown tool {name!r}"
    except subprocess.TimeoutExpired as e:  # without output only the Remote host side stopped; else the engine stopped it
        return (UNWRAPPED if e.output is None else ENGINE_STOPPED).format(t=secs(e.timeout))
    except NotRun as e:
        return str(e)
    except ExecutorError as e:
        return f"executor error: {e}"
    except OSError as e:
        if str(e).startswith("error"):  # the writer's own text
            return str(e)
        return f"error: {type(e).__name__}: {e}"
    except Exception as e:  # any failure goes back to the model, never crashes the loop
        return f"error: {type(e).__name__}: {e}"
