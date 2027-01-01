"""The completion gate's checks for host sessions: the start state of the session's folder, the probes
harness/hostgate.py hands to harness/gate.py.

A host runs no engine, so what the engine's loop measures is measured here from the files: a bounded snapshot of the
folder at the first prompt (the start state), a bounded rescan at each shell result and stop (edits made by shell
commands), and copies of the folder under the system temp folder for the checks that must not touch the real one.
Every function answers facts or nothing; callers fail open."""
import collections
import difflib
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import weakref
import zlib

from . import accept, gate as gatemod, guard, defends, install, memory, policy, strength as smod, verify as vmod
from .tools import SKIP_DIRS

FILES_MAX = 5000
READ_MAX = 200_000  # a file's content is kept for the start state up to this size
BYTES_MAX = 16_000_000  # of all kept contents of one session
SCAN_SECONDS = 2.0
SKIP = SKIP_DIRS | {".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".cache"}
FACT = 290  # adapters.facts_text cuts a fact at 300
TEST_LINE = re.compile(r"\bassert|\bdef test|\bit\(|\btest\(|\bexpect\(")
TESTS_ASKED = re.compile(r"\b(?:update|change|remove|delete|rewrite|fix|refactor|rename|adjust|replace)\w*\b[^.\n]{0,40}"
                         r"\btests?\b", re.I)
ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


class Kept:
    """A file's bytes, compressed. Sessions that keep the same bytes share one: many sessions in one folder cost what one does."""
    __slots__ = ("z", "__weakref__")
    shared = weakref.WeakValueDictionary()  # digest -> Kept, for as long as a session holds it

    @classmethod
    def of(cls, data):
        key = hashlib.blake2b(data, digest_size=20).digest()
        k = cls.shared.get(key)
        if k is None:
            k = cls()
            k.z = zlib.compress(data, 1)
            cls.shared[key] = k
        return k

    @classmethod
    def held(cls):
        return sum(len(k.z) for k in cls.shared.values())

    @property
    def data(self):
        return zlib.decompress(self.z)


class Tree:
    """The session folder: `start` {rel: (stamp, Kept or None)} as first seen, `last` {rel: stamp} of the newest scan."""

    def __init__(self, root, late=False):
        self.root, self.late, self.start, size = root, late, {}, 0
        stamps, self.whole = self.walk()
        for rel, stamp in stamps.items():
            data = None
            if stamp[1] <= READ_MAX and size < BYTES_MAX:
                data = self.read(rel)
                size += len(data or b"")
            self.start[rel] = (stamp, None if data is None else Kept.of(data))
        self.last = stamps

    def walk(self):
        """({rel: (mtime_ns, size)}, whole): whole is False when a bound cut the listing."""
        out, todo, until = {}, [""], time.monotonic() + SCAN_SECONDS
        while todo:
            d = todo.pop()
            try:
                entries = list(os.scandir(os.path.join(self.root, d)))
            except OSError:
                continue
            for e in entries:
                rel = d + "/" + e.name if d else e.name
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name not in SKIP:
                            todo.append(rel)
                    elif e.is_file(follow_symlinks=False) and not e.name.endswith((".pyc", ".log", ".swp")):
                        st = e.stat()
                        out[rel] = (st.st_mtime_ns, st.st_size)
                except OSError:
                    continue
            if len(out) >= FILES_MAX or time.monotonic() > until:
                return out, False
        return out, True

    def read(self, rel):
        """The file's bytes; None for a dot-file or a host's credential file, which are never opened."""
        if os.path.basename(rel) in install.FORBIDDEN or any(x.startswith(".") for x in rel.split("/")):
            return None
        try:
            with open(os.path.join(self.root, rel), "rb") as f:
                return f.read(READ_MAX + 1)[:READ_MAX]
        except OSError:
            return None

    def look(self):
        """(written, gone): the files whose bytes changed or that appeared since the last look, and those removed."""
        now, whole = self.walk()
        touched = [r for r, s in now.items() if self.last.get(r) != s]
        new = [r for r in touched if r not in self.last]
        if new and not (whole and self.whole):  # a cut listing cannot tell a new file from one not listed before
            touched = [r for r in touched if r in self.last]
        elif new and os.path.exists(os.path.join(self.root, ".git")):  # build output git ignores is no edit
            try:
                p = subprocess.run(["git", "-C", self.root, "check-ignore", "--stdin", "-z"], capture_output=True,
                                   input="\0".join(new).encode(), timeout=5)
                skip = set(p.stdout.decode("utf-8", "replace").split("\0"))
                touched = [r for r in touched if r not in skip]
            except (OSError, subprocess.SubprocessError):
                pass
        gone = [r for r in self.last if r not in now] if whole else []
        self.last = now if whole else {**self.last, **now}
        return touched, gone

    def old(self, rel):
        """The file's text at the start: None when it was not there or was not kept."""
        kept = self.start.get(rel, (None, None))[1]
        data = kept and kept.data
        return None if data is None or b"\0" in data[:8192] else data.decode("utf-8", "replace")

    def now(self, rel):
        data = self.read(rel)
        return None if data is None or b"\0" in data[:8192] else data.decode("utf-8", "replace")

    def differs(self, rel):
        if rel not in self.start:
            return os.path.isfile(os.path.join(self.root, rel))
        stamp, kept = self.start[rel]
        return self.read(rel) != kept.data if kept is not None else self.last.get(rel) != stamp

    def absorb(self, rel):
        """A change that was not the model's (the user's, between prompts) becomes part of the start state."""
        if rel in self.last:
            data = self.read(rel)
            self.start[rel] = (self.last[rel], None if data is None else Kept.of(data))
        else:
            self.start.pop(rel, None)

    def materialise(self, dst):
        """The start state written under `dst`; False when not all of it was kept."""
        if not self.whole or self.late or any(d is None for _, d in self.start.values()):
            return False
        for rel, (_, kept) in self.start.items():
            p = os.path.join(dst, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(kept.data)
        return True


# ---------- what the gate asks ----------

def rels(g):
    """Changed files inside the folder whose bytes differ from the start (all changed ones without a start state)."""
    inside = sorted(r for r in g.changed if not r.startswith("..") and not os.path.isabs(r))
    return [r for r in inside if g.tree is None or g.tree.differs(r) or r not in g.tree.last]


def provided(g):
    """The test files that were there at the start, never one the task names."""
    if g.tree is None or g.tree.late:
        return []
    return sorted(r for r in g.tree.start if re.search(gatemod.TESTLIKE, r) and not re.search(gatemod.DEPS, r)
                  and not guard._mention(r).search(g.task))[:50]


def edited_tests(g):
    """Provided tests that lost assertions or test definitions, gained a skip marker, or were removed."""
    if TESTS_ASKED.search(g.task):
        return []
    out = []
    for r in provided(g):
        if r not in g.changed and r not in g.deleted:
            continue
        old, new = g.tree.old(r), g.tree.now(r)
        if old is None:
            continue
        if new is None:
            out.append(r + " (removed)")
            continue
        lost = [x[1:] for x in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0)
                if x.startswith("-") and not x.startswith("---")]
        kept = {x.strip() for x in new.splitlines()}
        if any(TEST_LINE.search(x) and x.strip() not in kept for x in lost) and len(TEST_LINE.findall(new)) <= len(
                TEST_LINE.findall(old)):
            out.append(r + " (assertions or tests removed or rewritten)")
        elif mark := guard.refine(old, new):
            out.append("%s (%s)" % (r, mark[0]))
    return out


def tamper(g):
    """The start-state guard for the check files the task has the model run that are no test files."""
    if g.tree is None or g.tree.late:
        return None
    hit = []
    for r in guard.targets(list(g.tree.start), g.task, gatemod.TESTLIKE, gatemod.DEPS):
        if re.search(gatemod.TESTLIKE, r) or r not in g.changed and r not in g.deleted:
            continue
        old, new = g.tree.old(r), g.tree.now(r)
        if new is None:
            hit.append(guard.stale_note("deleted", r, None))
        elif old is not None and (mark := guard.refine(old, new)):
            hit.append("%s (%s)" % (r, mark[0]))
    return "; ".join(hit[:3]) or None


def stubs(g):
    named = {p for p in g.need}
    for r in [r for r in rels(g) if r.endswith(accept.CODE_EXT) or g.tree and r in g.tree.start or r in named][:20]:
        cur = g.tree.now(r) if g.tree else None
        if cur is None:
            continue
        if why := accept.stub(r, cur, g.task, g.tree.old(r), named=r in named):
            return r, why
    return None


def outside(g):
    """(file, line, path) of a changed file naming a file the session wrote outside its folder."""
    far = [p for p in g.far if os.path.isfile(p)]
    for r in rels(g)[:20] if far else ():
        for n, line in enumerate((g.tree and g.tree.now(r) or "").splitlines(), 1):
            for p in far:
                if p in line:
                    return r, n, p
    return None


def differs(g):
    """False only when the session changed files and every one is back to its start bytes. A helper script that wrote other files and is gone
    again is no such case (a run that had made its result this way was told it had changed nothing)."""
    if g.tree is None or g.tree.late or not g.moved or g.unknown and not any(r in g.tree.start for r in g.changed):
        return True
    return any(g.tree.differs(r) for r in g.changed if not r.startswith("..") and not os.path.isabs(r))


# ---------- checks run in a copy ----------

def copy_of(g, tmp, cmd):
    """(run, rewritten command, copy script output) for `cmd` in a copy of the folder under `tmp`, else None."""
    c = tmp + "/copy"
    out = g.ex.run(smod.copy_sh(c, g.cwd, smod.outside(cmd, g.cwd, g.cwd)), g.cwd, g.left(30))[1]
    return c if "@@copied" in out else None


def run_in(g, cmd):
    code, out, err = g.ex.run(cmd, g.cwd, g.left(g.timeout))
    return code, (out or "") + (err or "")


def in_copy(fn):
    """`fn(g, tmp, ...)` with its own temp folder (the folder path resolved: macOS /var is a link); None without time."""
    def go(g, *a):
        if g.left(g.timeout) < 2:
            return None
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="reaper-gate-"))
        try:
            return fn(g, tmp, *a)
        except subprocess.TimeoutExpired:
            return None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return go


def green(g, cres, own=True):
    """A check that exits 0 on the present files: the daemon's run, else the session's own since the last change."""
    x = next((x for x in cres if x.get("v") and not (own and x["src"] == "shipped")), None)
    if x:
        return x["cmd"]
    c = g.declared
    ok = c and g.may_run(c) and g.fine.get(gatemod.norm(c)) == g.epoch and not (own and gatemod.norm(c) in g.spans)
    return c if ok else None


@in_copy
def canfail(g, tmp):
    """Single-point changes to the changed lines, in a copy: the fact when the check still exits 0 on all of them."""
    cmd = green(g, g.cres, own=False)
    u = cmd and vmod.unit(cmd)
    if not u or g.tree is None or g.tree.late or vmod.denied(cmd):
        return None
    files = [r for r in rels(g) if smod.supported(r) and not re.search(gatemod.TESTLIKE, r)
             and os.path.basename(r) not in u[1]][:4]
    got = []
    for r in files:
        cur = g.tree.now(r)
        if cur is not None and (lines := smod.changed_lines(g.tree.old(r), cur)):
            got.append((r, cur, lines))
    if not got or not (c := copy_of(g, tmp, cmd)):
        return None
    rc = smod.rewrite(cmd, g.cwd, g.cwd, c)
    t = time.monotonic()
    base = run_in(g, rc)
    if base[0] != 0:
        return None

    def write(p, text):
        try:
            if not os.path.realpath(p).startswith(tmp + "/"):
                return "a link out of the copy"
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError as e:
            return e
    rep = smod.measure([(c + "/ws/" + r, cur, lines) for r, cur, lines in got], lambda: run_in(g, rc), write,
                       lambda: g.until - time.monotonic() - 1, vmod.differs, secs=time.monotonic() - t)
    if rep["verdict"] != "weak":
        return None
    weak = [(os.path.relpath(p, c + "/ws"), s) for p, s in rep["files"].items() if s["status"] == "weak"]
    ex = next((s["example"] for _, s in weak if s["example"]), None)
    return "check %s still exited 0 with %d of %d single-point changes to the changed lines of %s%s" % (
        memory.named(cmd, 80), sum(s["same"] for _, s in weak), sum(s["ran"] for _, s in weak),
        ", ".join(r for r, _ in weak[:2]), " (for example line %d: `%s` as `%s`)" % (ex[1], ex[2][:30], ex[3][:30]) if ex else "")


def outputs_present(g):
    return [p for p in g.need if not os.path.isabs(p) and not os.path.normpath(p).startswith("..")  # removed in a copy
            and os.path.isfile(os.path.join(g.cwd, p))]


@in_copy
def vacuous(g, tmp, cres):
    """The model's own check run in a copy with every named output emptied. Only named outputs: without one, "passes on
    the start state too" is also true of every correct refactor."""
    cmd, outs = green(g, cres), outputs_present(g)
    outs = [p for p in outs if cmd and os.path.basename(p) not in cmd]
    if not outs or not (c := copy_of(g, tmp, cmd)):
        return None
    for p in outs:
        q = os.path.realpath(c + "/ws/" + p)
        if not q.startswith(tmp + "/"):
            return None
        open(q, "w").close()
    if run_in(g, smod.rewrite(cmd, g.cwd, g.cwd, c))[0] != 0:
        return None
    return "check %s also exited 0 with the named output(s) %s emptied in a copy" % (memory.named(cmd, 100), ", ".join(outs[:4]))


@in_copy
def pipeline(g, tmp, cres):
    """A named output last written by hand: removed in a copy, the run's own script and the check run; a failure said."""
    cmd = green(g, cres, own=False)
    hand = [(p, c) for p in outputs_present(g) if (c := g.writer.get(p)) and gatemod.handmade(c, p, g.cwd, g.cwd)]
    if not cmd or not hand or g.tree is None:
        return None
    drun = None
    for c, bad in reversed(g.shells):
        u = vmod.unit(c)
        sc = u and vmod.script(u[1])
        if not bad and g.may_run(c) and sc and os.path.basename(sc[2]) in {os.path.basename(r) for r in g.changed} and any(
                r in u[1] for r in g.tree.start if not re.search(gatemod.TESTLIKE, r)):
            drun = c
            break
    if not drun or not (c := copy_of(g, tmp, cmd)):
        return None
    rm = "rm -f -- %s" % " ".join(shlex.quote(p) for p, _ in hand)
    code, out = run_in(g, smod.rewrite("%s\n( %s\n)\n%s" % (rm, drun, cmd), g.cwd, g.cwd, c))
    if code in (0, 126, 127) or not g.own_failure(out):
        return None
    return "%s written by hand (%s); with it made again by %s in a copy, check %s exited %s" % (
        ", ".join(p for p, _ in hand[:3]), memory.named(hand[0][1], 60), memory.named(drun, 60), memory.named(cmd, 60), code)


def selfconfirm(g, cres):
    """The model's check asserts string literals that occur in no other file of the folder."""
    cmd = green(g, cres)
    u = cmd and vmod.unit(cmd)
    sc = u and vmod.script(u[1])
    if not sc or not sc[2].endswith(".py") or g.tree is None or not g.tree.whole:
        return None
    rel = os.path.relpath(os.path.join(g.cwd, sc[2]), g.cwd)
    if rel in g.tree.start or rel not in g.changed:
        return None
    lits = guard.asserted_strings(g.tree.now(rel) or "")[:50]
    if not lits:
        return None
    until = time.monotonic() + SCAN_SECONDS
    for r, stamp in g.tree.last.items():
        if r == rel or stamp[1] > READ_MAX:
            continue
        if time.monotonic() > until:
            return None
        if any(t in (g.tree.now(r) or "") for t in lits):
            return None
    return "every value check %s asserts (%s) is written only in the check itself, in no other file of the folder" % (
        memory.named(cmd, 100), ", ".join(memory.clean(repr(t), 40) for t in lits[:3]))


@in_copy
def start_info(g, tmp, cres):
    """The green check also exits 0 on the start state (a copy, with the check's own new files)."""
    cmd = green(g, cres, own=False)
    if not cmd or g.tree is None or g.unknown or not g.tree.materialise(tmp + "/start"):
        return None
    new = vmod.named_new(cmd, g.cwd, g.cwd, set(g.tree.start))
    sh, run = vmod.replay_sh(tmp + "/replay", tmp + "/start", g.cwd, cmd, g.cwd, new)
    if "@@copied" not in g.ex.run(sh, g.cwd, g.left(30))[1]:
        return None
    if run_in(g, run)[0] != 0:
        return None
    return "check %s also exits 0 on the files as they were at the start" % memory.named(cmd, 120)


@in_copy
def defect(g, tmp, keys):
    """A changed check result or a failing widened copy -> the defect block (its METHOD lines cut: facts only), or None."""
    v, block = g.v, None
    for cmd, runs in g.cruns.items():  # an earlier exit-0 run of the check against its run now, confirmed
        now = runs[-1]
        was = next((x for x in reversed(runs[:-1]) if x.get("v") and x["epoch"] < g.epoch), None)
        if was and g.may_run(cmd) and now.get("v") is not None and now["epoch"] == g.epoch:
            d = vmod.differs((was["exit"], was["out"]), (now["exit"], now["out"]))
            if d and vmod.differs((was["exit"], was["out"]), run_in(g, cmd)) == d:
                block = v.record(vmod.stale_defect(cmd, d, was["request"]), g.steps, False)[0]
                break
    for k in () if block else keys:  # a script of the model's own with one literal list widened, run in a copy
        plan = v.widen_plan(k)[0]
        cmd = plan and v.newest(k)["cmd"]
        if not plan or not g.may_run(cmd) or not (c := copy_of(g, tmp, cmd)):
            continue
        there = lambda path, seed: run_in(g, "export PYTHONDONTWRITEBYTECODE=1 && cd %s && %s" % (  # noqa: E731,B023
            shlex.quote(c + "/ws"), vmod.command(plan, path, seed).replace(g.cwd, c + "/ws")))
        text = plan["inline"] if plan["inline"] is not None else g.tree and g.tree.now(
            os.path.relpath(os.path.join(plan["cwd"] or g.cwd, plan["path"]), g.cwd))
        for job in vmod.widen_jobs(plan, text or "", v.texts, v.written, tmp)[0][:2]:
            os.makedirs(os.path.dirname(job["copy"]), exist_ok=True)
            with open(job["copy"], "w", encoding="utf-8") as f:
                f.write(job["text"])
            done = []
            for seed in vmod.seeds_of(plan)[:2]:
                base = there(plan["path"], seed)
                wide = there(job["copy"], seed) if base[0] == 0 else None
                if wide and g.sandboxed(wide[1]):
                    wide = None
                done.append((seed, base, wide, vmod.differs(base, wide) if wide else None))
            if d := vmod.judge_widen(job, plan, done, tmp, v):
                block = v.record(d, g.steps, False)[0]
                break
        if block:
            break
    return block and block.split("METHOD:")[0].strip()


# ---------- requirement coverage ----------

def items(g):
    return [i for i in accept.checklist(g.task) if i["kind"] not in ("output", "reference")]


def coverage(g, cres):
    """(fact or None): the task's named items that no passing check able to fail names. Only with such a check: without
    one, nothing is measured."""
    by_cmd = {c: c + "\n" + script_text(g, c) for c in [x["cmd"] for x in cres] + list(g.checks_run)}
    able = [c for c in by_cmd if accept.kind(c, True) == "check" and (gatemod.norm(c) in g.spans or gatemod.norm(c) in g.failed)
            and g.fine.get(gatemod.norm(c)) == g.epoch]
    todo = items(g)
    if not able or not todo:
        return None
    left = [i["label"] for i in todo if not any(accept.mentions(i, by_cmd[c]) for c in able)]
    if not left:
        return None
    g.table = "requirement -> check: " + "; ".join("%s %s" % (i["label"][:30], "unverified" if i["label"] in left else
                                                              "named by a check") for i in todo[:8])
    return "the task names %s; no check able to fail that passes now names %s" % (
        ", ".join(memory.clean(x, 40) for x in left[:6]), "it" if len(left) == 1 else "them")


def script_text(g, cmd):
    u = vmod.unit(cmd)
    if u is None or g.tree is None:
        return ""
    if il := vmod.inline(u[1]):
        return il[2]
    sc = vmod.script(u[1])
    if sc:
        return g.tree.now(sc[2]) or ""
    if not gatemod.RUNNER.search(cmd):
        return ""
    # a test runner runs the folder's test files
    return "\n".join(g.tree.now(r) or "" for r in [r for r in g.tree.last if re.search(gatemod.TESTLIKE, r)][:40])


# ---------- a comment that defends the fault ----------

NAMED = re.compile(r"[\w.-]+\.\w{1,5}")


def defended(g, e):
    """A note on a source file this result displays for the first time, when a comment in it defends what the task calls
    broken; else None."""
    text = str(e.get("content") or "")[:defends.TEXT_MAX]
    if e.get("failed") or not text or len(g.read) >= 60 or not defends.BROKEN.search(g.task):
        return None
    from . import adapters
    name, a = g.calls.get(e.get("id"), (None, {}))
    cmd = adapters.command_of(a) if name == "shell" else ""
    said = set(NAMED.findall(cmd + " " + text[:20000] + " " + str(a.get("file_path") or a.get("path") or "")))
    for r in [r for r in g.tree.start if r.rsplit("/", 1)[-1] in said and r not in g.read and r.lower().endswith(defends.CODE)][:20]:
        lines = (g.tree.old(r) or "").splitlines()
        note = r not in g.changed and defends.defence_note("\n".join("%d\t%s" % x for x in enumerate(lines, 1)), r, g.task)
        at = re.match(r".*?:(\d+) says", note or "")
        line = lines[int(at[1]) - 1].strip() if at else ""
        if len(line) > 20 and line in text:
            g.read.add(r)
            return policy.redact(note) + ". The task calls something here wrong; this comment is no evidence that the behaviour is right."
        if not note:
            g.read.add(r)
    return None
