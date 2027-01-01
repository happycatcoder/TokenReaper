"""The completion gate for host sessions: harness/gate.py, fed by a host's hook events.

One `HostGate` per host session is built from the normalized events the daemon ingests: the user's prompts (the task
text), the model's file writes and edits (the change epoch), and the model's shell runs. At Stop / SubagentStop the gate
runs as in the engine, with one limit: the daemon runs nothing but what this session's model
itself ran (so the host's permission rules let it through), unchanged, and nothing at all once a prompt says not to run
something. A command in backticks in a prompt only tells which of those runs is the shipped check. The run is in the
session's cwd, with a timeout, through `sandbox.run`; a failure it shows counts only when it is a test's own and nothing
in the output points to the sandbox.

What the host sees is facts, never commands (Codex refused command-style Stop reasons): the rule that rejected and what
the daemon's own runs measured, e.g. "check `pytest -q` failed: 2 tests (test_a, test_b)". The other checks are fed from
the files (harness/hostchecks.py). Off here: the turn budget and late window (a host's run budget is not told), `unrun` /
`unchecked` (nothing measured to say), `regen` (needs the model's image reads), and
`provided_unrun` (a session that ran no test is not thereby wrong). Fail open: any error gives no decision."""
import collections
import json
import os
import re
import subprocess
import time

from . import accept, advise, condense, gate as gatemod, heredoc, hostchecks, memory, sandbox, verify as vmod
from .policy import REDACTED

CHECK_TIMEOUT = 45  # seconds per run of the check
STOP_BUDGET = 100  # seconds for all of one stop's runs (a re-run included); the Stop hooks are registered with timeout 120
STOP_BLOCKS = 3  # adapters.STOP_BLOCKS: past it the host stops freely, so nothing is run
EXCERPT = 600
CTL = ("selfconfirm", "vacuous", "pipeline", "reqcover")  # the engine's optional keys that run on what a host gives
SPAN = re.compile(r"`([^`\n]{2,200})`")
FAILED = re.compile(r"^(?:FAILED|ERROR)\s+(\S*::\S+|\S+\.py)\b", re.M)  # pytest -rf / -q summary lines (not unittest's
# closing "FAILED (failures=1)")
FAIL_COUNT = re.compile(r"\b(\d+) (?:failed|errors?)\b")
UNITTEST_FAIL = re.compile(r"^(?:FAIL|ERROR): (\w+)", re.M)
EXIT = re.compile(r"^(?:Process exited with|Exit) code:? [1-9]", re.M)  # what the hosts print for a failed command
PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$", re.M)  # the apply_patch envelope
# shortcut: one such phrase anywhere in a prompt stops every run of the session, whatever it forbids
# "it doesn't run" and "won't run on Windows" report a fault: only words that instruct count
FORBIDS = re.compile(r"\b(?:(?:do|must|should|may|shall)\s+not|(?:do|must|should)n['\u2019]?t|(?:you|we)\s+(?:can(?:not|['\u2019]?t)|can\s+not)|"
                     r"never|not\s+to|without|avoid|refrain\s+from)\b(?:\s+[\w-]+){0,2}?\s+(?:re-?)?(?:run|execut|launch|invok)|"
                     r"\b(?:run|execut|launch|invok)\w*\b[^.\n]{0,60}\b(?:forbidden|prohibited|not\s+(?:allowed|permitted))\b", re.I)
# parts of a chained command that change nothing beyond the shell itself
HARMLESS = re.compile(r"(?:cd|echo|printf|true|export|set|source|\.|cat|head|tail|grep|egrep|rg|sort|uniq|wc|cut|ls|pwd|date|sleep)(?:\s|$)")
# our run has no home folder and no network: any of these in a failing run's output may be ours, not the code's
SANDBOXED = re.compile(r"Permission denied|Operation not permitted|PermissionError|\bE(?:PERM|ACCES|NOENT|NOTFOUND|CONNREFUSED|"
                       r"NETUNREACH|AI_AGAIN)\b|No such file or directory|FileNotFoundError|Network is unreachable|"
                       r"Connection ?(?:refused|reset|error)|Could not (?:resolve|connect)|Name or service not known|"
                       r"nodename nor servname|name resolution|getaddrinfo|gaierror|URLError|ModuleNotFoundError|ImportError|"
                       r"No module named|Cannot find (?:module|package)|command not found", re.I)
ASSERTED = re.compile(r"AssertionError|^--- FAIL:", re.M)
RM = re.compile(r"(?:^|&&|;|\|\|)[ \t]*(?:git[ \t]+)?rm[ \t]+([^;&|<>\n]+)", re.M)  # the files it names are written too
OURS = " (checked by tokenReaper in a sandbox)"


def own_failure(out):
    """A failing run's output shows a test's own failure and nothing that points to our sandbox."""
    return not SANDBOXED.search(out) and bool(failing_tests(out)[0] or ASSERTED.search(out))


def ours(fact):
    """A fact our run measured says so (cut to fit the host's 300 characters), and names a sandbox only where one ran."""
    said = OURS if sandbox.available() else " (checked by tokenReaper)"  # Linux without Landlock ABI 6 has none
    return fact[:hostchecks.FACT - len(said)] + said


class Exec:
    """The gate's executor: `run(cmd, cwd, timeout) -> (code, out, err)` through sandbox.run (engine command)."""

    def run(self, cmd, cwd, timeout):
        with sandbox.untrusted():  # the project's own code: Python finds modules in the working folder, as in the user's shell
            return sandbox.run(cmd, cwd, timeout)

    def exists(self, path, cwd, folder=False):
        """Asked for every file a prompt names: looked up here, a sandboxed shell took 175 ms."""
        return (os.path.isdir if folder else os.path.exists)(os.path.join(cwd or ".", path))


def failing_tests(out):
    """(count or None, names) of failing tests a run printed (pytest, unittest); names short, at most 5."""
    names = [n.split("::")[-1] for n in FAILED.findall(out)] or UNITTEST_FAIL.findall(out)
    m = FAIL_COUNT.findall(out)
    count = sum(int(x) for x in m) if m else (len(names) or None)
    return count, list(dict.fromkeys(names))[:5]


NOFILE = re.compile(r"[A-Z]\.[A-Z]|[A-Z][A-Za-z]*\.js|[\w-]+\.(?:com|org|net|io|dev|ai|app|edu|gov)")  # a placeholder, a library, a site


class HostGate:
    def __init__(self, cwd=None, ex=None, timeout=CHECK_TIMEOUT):
        self.cwd, self.ex, self.timeout = cwd, ex or Exec(), timeout
        self.task, self.spans = "", set()
        self.epoch, self.wrote, self.changed, self.deleted, self.last_change = 0, False, set(), set(), []
        self.checks_run, self.cnamed, self.drops, self.asked = {}, [None, None, {}], set(), set()
        self.rej, self.soft_at, self.cgone, self.ran_at = collections.Counter(), [None], [None, set(), False], [None]
        self.steps, self.mc, self.calls, self.cruns, self.declared = 0, 0, {}, {}, None
        self.sums, self.checks_pass = {}, {}
        self.fine = {}  # norm(command) -> the epoch at which the session's own run of it showed no failure
        self.ran = {}  # norm(command) -> the command as the model ran it: all the daemon may run
        self.forbidden, self.unknown, self.host = False, False, None
        self.events = []  # the gate's own log lines (kept for the session, capped)
        self.until = None  # monotonic deadline of the current stop's runs
        # the start state and what the checks read from the session
        self.tree, self.need, self.moved, self.far, self.writer = None, [], False, set(), {}
        self.shells, self.failed = [], set()
        self.table, self.cres, self.found, self.memo = None, [], {}, {}
        self.s81 = {"on": True, "can": True}
        self.v = vmod.Verifier()
        self.told = set()
        self.read, self.notes = set(), []  # files looked at for `hostchecks.defended`; notes for the next hook that carries context

    def left(self, most):
        """Seconds one run of this stop may take: `most`, never past the stop's budget."""
        return most if self.until is None else max(1, min(most, self.until - time.monotonic()))

    # ---------- the files ----------

    own_failure = staticmethod(own_failure)
    sandboxed = staticmethod(SANDBOXED.search)

    def may_run(self, cmd):
        """`cmd` is one the model itself ran in this session, no prompt says not to run something, and nothing but checks
        is chained in it (`pytest && ./deploy.sh` is never repeated). Codex runs commands in a sandbox and does not tell a hook
        when: without one of our own (Linux before Landlock ABI 6) nothing it ran is repeated outside it."""
        if self.host == "codex" and not sandbox.available():
            return False
        return not self.forbidden and self.ran.get(gatemod.norm(cmd)) == cmd and self._only_checks(cmd)

    def _only_checks(self, cmd):
        rest = []
        for seg in vmod.segments(cmd):
            b = vmod.bare(seg)
            if "$(" in b or "`" in b:
                return False
            parts = [p.strip() for p in re.split(r"\|\|?|(?<![>&])&(?![>&\d])", b)]
            # one part: the segment itself, with its quotes and script
            rest += [seg] if len(parts) == 1 else [p for p in parts if p]
        rest = [p for p in rest if not vmod.SETUP.match(p) and not HARMLESS.match(condense.PREFIX.sub("", p))]
        return len(rest) < 2 or all(gatemod.norm(p) in self.spans or self.is_check(p) or
                                    condense.kind(p) == "build" and not re.match(r"make\b", p) for p in rest)

    def named_by(self, name, a):
        """(paths, those relative to the folder) a call names as written: an edit's files, or a shell command's."""
        if name == "shell":
            from . import adapters
            cmd = adapters.command_of(a).replace("sed -i '' ", "sed -i ")  # BSD sed, as on a Mac
            gone = [w for m in RM.findall(cmd) for w in m.split() if not w.startswith("-")]
            paths = advise.changed(advise.written(cmd) + gone, self.cwd)
        elif name in ("write", "edit"):
            paths = [p for p in (a.get("file_path"), a.get("path")) if isinstance(p, str) and p][:1]
            for v in a.values():  # Codex apply_patch: the paths are in the patch envelope, not in a key
                for x in (v if isinstance(v, list) else [v]):
                    if isinstance(x, str):
                        paths += PATCH_FILE.findall(x)
        else:
            return [], []
        root = os.path.realpath(self.cwd) if self.cwd else None
        return paths, [os.path.relpath(os.path.realpath(p), root) if root and os.path.isabs(p) else os.path.normpath(p)
                       for p in paths]

    def live(self, e):
        """Before a live event is fed (never on a log read back): the start state at the first one, the outputs a prompt
        names, and the files changed by a shell command."""
        t = e.get("type")
        if t not in ("start", "prompt", "tool_call", "tool_result", "stop"):
            return
        cwd = self.cwd or (e.get("cwd") if isinstance(e.get("cwd"), str) else None)
        if not cwd or not os.path.isdir(cwd) or os.path.realpath(cwd) in ("/", os.path.realpath(os.path.expanduser("~"))):
            return
        self.cwd = self.cwd or cwd
        self.v.root = self.cwd
        if self.tree is None:
            self.tree = hostchecks.Tree(os.path.realpath(cwd), late=self.wrote)
        elif t == "prompt":
            written, gone = self.tree.look()
            for r in written + gone:
                if r not in self.changed:  # changed between prompts and not by the model
                    self.tree.absorb(r)
        elif t in ("tool_result", "stop"):
            name, a = self.calls.get(e.get("id"), (None, {})) if t == "tool_result" else (None, {})
            written, gone = self.tree.look()
            mine = set(self.named_by(name, a)[1])
            for r in written + gone:  # somebody else's change (a save, another session) is part of the start state
                if r not in mine and r not in self.changed:
                    self.tree.absorb(r)
                    self.unknown = True
            written, gone = [r for r in written if r in mine], [r for r in gone if r in mine]
            if written or gone:
                if name in ("write", "edit"):  # the edit's call already counted the change
                    self.moved = True
                else:
                    self._changed(written, gone)
                self.changed.update(written)
                for r in written:  # the model's scripts, for the verifier's points
                    self.v.written.add(os.path.basename(r))
                    self.v.texts[os.path.basename(r)] = (self.tree.now(r) or "")[-60000:]
                if name == "shell":
                    from . import adapters
                    for r in written:
                        self.writer[r] = adapters.command_of(a)
        if t == "tool_result" and not self.tree.late:
            if note := hostchecks.defended(self, e):
                self.notes.append(note)
        if t == "prompt":
            text = str(e.get("text") or "")
            made = accept._made(text, [])
            for p in accept.outputs(text, self.cwd, self.ex, wide=True):
                # a person's prompt quotes names that are no files ("Vue.js", `example.com`, "X.Y"): a bare one counts only when the
                # text says to make it (a false hold cost the answer of a research run)
                if "/" not in p and (p not in made or NOFILE.fullmatch(p)):
                    continue
                if (p := os.path.normpath(p)) not in self.need:
                    self.need.append(p)

    def _changed(self, written, gone=()):
        self.epoch += 1
        self.wrote = self.moved = True
        self.changed.update(written)
        self.deleted.update(gone)
        self.last_change[:] = sorted(written or gone)[-3:]
        self.v.event({"type": "change", "paths": sorted(written)})

    # ---------- events ----------

    def event(self, e):
        t = e.get("type")
        if t == "start" and isinstance(e.get("cwd"), str):
            self.cwd = self.cwd or e["cwd"]
        elif t == "prompt":
            text = str(e.get("text") or "")
            self.task = (self.task + "\n" + text).strip()[-20000:]
            self.forbidden = self.forbidden or bool(FORBIDS.search(text))
            for s in SPAN.findall(text):
                if REDACTED not in s and condense.kind(s) == "test":
                    self.spans.add(gatemod.norm(s))
        elif t == "tool_call":
            self.steps += 1
            self.mc += 1
            args = e.get("arguments")
            if isinstance(args, str):
                try:
                    args = heredoc.loads(args)
                except ValueError:
                    args = {}
            self.calls[e.get("id")] = (e.get("name"), args if isinstance(args, dict) else {})
            name, a = self.calls[e.get("id")]
            if name == "shell":
                from . import adapters
                self.v.event({"type": "tool_call", "id": e.get("id"), "name": name,
                              "arguments": json.dumps({"command": adapters.command_of(a)})})
            if name in ("write", "edit"):
                paths, rels = self.named_by(name, a)
                if rels:
                    self.epoch += 1
                    self.wrote = True
                    self.changed.update(rels)
                    self.last_change[:] = rels[-1:]
                    self.v.event({"type": "change", "paths": rels})
                    self.far.update(os.path.realpath(p) for p, r in zip(paths, rels) if r.startswith(".."))
        elif t == "tool_result":
            name, a = self.calls.pop(e.get("id"), (None, {}))
            if name == "shell":
                from . import adapters
                cmd = adapters.command_of(a)
                if cmd and not condense.VIEW.match(cmd.strip()):
                    self.ran_at[0] = self.epoch
                # ran: it has a result, and a failed one an exit code (a refused call has neither). Whole and as sent: not
                # cut at the adapter's limit, no key redacted when read back from the log
                ran = cmd and REDACTED not in cmd and len(cmd) < adapters.COMMAND_MAX and (
                    not e.get("failed") or e.get("exit") is not None)
                if ran:
                    self.ran[gatemod.norm(cmd)] = cmd
                if ran and self.is_check(cmd):
                    self.declared = cmd
                    text = str(e.get("content", ""))
                    bad = e.get("failed") or EXIT.search(text) or any(adapters._says(adapters.ERROR_LINE, x) for x in text.splitlines())
                    self.fine[gatemod.norm(cmd)] = None if bad else self.epoch
                    # for the engine's own-run rule only a failure the output states: an exit line or a failing-test count
                    red = bool(e.get("failed") or EXIT.search(text) or failing_tests(text)[0])
                    if red:
                        self.failed.add(gatemod.norm(cmd))
                    self.checks_run[cmd] = (self.steps, not red, self.epoch, (self.steps, "1" if red else "0", text[-EXCERPT:]))
                if cmd:
                    text = str(e.get("content", ""))
                    bad = bool(e.get("failed") or EXIT.search(text))
                    self.shells = (self.shells + [(cmd, bad)])[-50:]
                    self.v.event({"type": "tool_result", "id": e.get("id"), "content": "exit code %d\n%s" % (bad, text[-20000:])})

    def is_check(self, cmd):
        """A test runner's command, or one that runs a test or check script this session wrote."""
        if condense.kind(cmd) == "test":
            return True
        u = vmod.unit(cmd)
        sc = u and vmod.script(u[1])
        rel = sc and os.path.normpath(sc[2])
        return bool(rel and rel in self.changed and re.search(gatemod.TESTLIKE, rel))

    # ---------- probes ----------

    def _log(self, type_, **kw):
        self.events.append({"type": type_, **kw})
        del self.events[:-200]

    def cchecks(self, fin=""):
        out = [(c, "shipped") for n, c in self.ran.items() if n in self.spans and self.may_run(c)]
        if self.declared and gatemod.norm(self.declared) not in self.spans and self.may_run(self.declared):
            out.append((self.declared, "declared"))
        # the session's own run has the user's environment, ours has not: what it saw pass after the last change stays passed
        return [(c, s) for c, s in out if self.fine.get(gatemod.norm(c)) != self.epoch]

    def crun(self, cmd, src):
        r = {"cmd": cmd, "src": src, "request": self.steps, "mc": self.mc, "exit": None, "v": None, "again": None,
             "base": None, "line": None, "excerpt": "", "out": "", "timed_out": False, "timeout_s": self.timeout,
             "lost": [], "left": 0}
        if "`" in cmd:
            r["skipped"] = gatemod.TICK
            return r
        left = self.timeout if self.until is None else min(self.timeout, self.until - time.monotonic())
        if left < 1:  # the stop's budget is spent: this run did not happen, as a timeout
            r["timed_out"] = True
            self.cruns.setdefault(cmd, []).append(r)
            return r
        r["timeout_s"] = int(left)
        try:
            code, out, err = self.ex.run(cmd, self.cwd, left)
        except subprocess.TimeoutExpired:
            r["timed_out"] = True
            self.cruns.setdefault(cmd, []).append(r)
            return r
        text = (out or "") + ("\n" + err if err else "")
        v = True if code == 0 else False if code not in (126, 127) and own_failure(text) else None  # None: no verdict
        r.update(exit=code, v=v, out=text[-20000:], excerpt=memory.clean(text[-EXCERPT:], EXCERPT),
                 line=next((x for x, up in memory.counts(text) if up), None), epoch=self.epoch)
        self.cruns.setdefault(cmd, []).append(r)
        for old in self.cruns[cmd][:-2]:  # a long session stops often: only the newest outputs are read again
            old["out"] = ""
        return r

    def cfin(self, cmd, src, late):
        """As the engine's: a non-zero exit after an earlier exit-0 run (with a model call between) or of a shipped
        check is run once more on the same files; `base` is that exit-0 run's step when both runs failed."""
        r = self.crun(cmd, src)
        base = next((x["request"] for x in reversed(self.cruns.get(cmd, ())[:-1]) if x.get("v") and x["mc"] < r["mc"]),
                    None) if r.get("v") is False else None
        if base is not None or r.get("v") is False and src == "shipped":
            r["again"] = self.crun(cmd, src)
            r["base"] = base if r["again"].get("v") is False else None
        return r

    def cline(self, r, name):
        c_ = name(r["cmd"])
        if "skipped" in r:
            return "%s not run: %s" % (c_, r["skipped"])
        if r["timed_out"]:
            return "%s did not finish in %d s" % (c_, r["timeout_s"])
        return "%s exited %s" % (c_, "unknown" if r["exit"] is None else r["exit"])

    def probes(self):
        none = lambda *a, **k: None  # noqa: E731

        def fsafe(item, fn, *a, default=None):
            try:
                return fn(*a)
            except Exception as exc:
                self._log("engine_error", item=item, error=type(exc).__name__)
                return default

        def keep(kind, fact):
            """The measured fact of rule `kind` (what the host is told), and the truth value the rule reads."""
            self.found[kind] = [fact] if fact else []
            return fact

        def outputs_now():
            gone = accept.missing(self.need, self.cwd, self.ex, self.task) if self.need else []
            narrow = set(accept.candidates(self.task))
            for kind, part in (("missing", [p for p in gone if p in narrow]), ("missing_wide", [p for p in gone if p not in narrow])):
                keep(kind, part and "not found: %s; the task names %s as output%s" % (
                    ", ".join(part[:6]), "it" if len(part) == 1 else "them", "" if len(part) == 1 else "s"))
            return gone

        def edited_tests():
            got = hostchecks.edited_tests(self)
            keep("tampered", got and "test files that were there at the start were removed or altered: %s" % ", ".join(got[:4]))
            return got

        def s81_tamper():
            got = hostchecks.tamper(self)
            keep("tampered", got and "check files that were there at the start were altered: " + got)
            return got

        def stubs():
            got = hostchecks.stubs(self)
            keep("stub", got and "%s %s" % got)
            return got

        def outside():
            got = hostchecks.outside(self)
            keep("outside", got and "%s line %d names %s, a file this session wrote outside the project folder" % got)
            return got

        def differs():
            ok = hostchecks.differs(self)
            keep("nochange", not ok and "every file this session edited is identical to what it was at the start")
            return ok

        def canfail():
            if self.memo.get("canfail", (None,))[0] != self.epoch:  # once per edit: it runs the check many times
                self.memo["canfail"] = (self.epoch, hostchecks.canfail(self))
            fact = keep("weak", self.memo["canfail"][1])
            return fact and ("weak", fact)

        def vpoint(at, keys, mid):
            return keep("verify", fsafe("078 verify", hostchecks.defect, self, keys))

        def rule(kind, fn):
            def go(cres, *a):
                return keep(kind, fn(self, cres))
            return go

        def fcover(cres, gone, fin):
            return keep("coverage", hostchecks.coverage(self, cres))

        def fonce(name, fn):
            def go(*a):
                k = (name, self.epoch)
                if k not in self.memo:
                    self.memo[k] = fn(*a)
                return keep(name, self.memo[k])
            return go

        def cchecks_seen(fin=""):
            return self.cchecks(fin)

        def cfin(cmd, src, late):
            r = self.cfin(cmd, src, late)
            self.cres.append(r)
            return r

        def f086(cres):
            got = fsafe("086 finish", hostchecks.start_info, self, cres)
            keep("info", got)
            return got

        budget = lambda: gatemod.Budget(1.0, 0, None, 99, 10 ** 9, 1.0)  # noqa: E731 - no turn budget in a host session
        return gatemod.Probes(
            log=self._log, fault1=lambda item, exc: self._log("engine_error", item=item, error=type(exc).__name__),
            fsafe=fsafe, vsafe=fsafe, heat=none, set_epoch=lambda n: setattr(self, "epoch", n), budget=budget,
            merge=none,  # no change store: so `provided_unrun` is off (module text)
            outputs_now=outputs_now, cchecks=cchecks_seen, cfin=cfin, cline=self.cline,
            provided=lambda: hostchecks.provided(self), runs_provided=gatemod.runs_provided, edited_tests=edited_tests,
            s81_tamper=s81_tamper, stubs=stubs, outside=outside, differs=differs, vpoint=vpoint, canfail=canfail,
            s81_info=none,  # its lines read the engine's retry and failing-test log; the deny hook refuses retry loops
            absp=lambda p: os.path.join(self.cwd or "", p), aexc=lambda o: memory.clean(str(o)[-EXCERPT:], EXCERPT),
            hfirst=lambda c: c.split("\n", 1)[0], ctl=lambda key: key in CTL, requests=lambda: self.steps, f086=f086,
            fonce=fonce, fvacuous=lambda cres, gone: hostchecks.vacuous(self, cres),
            fpipeline=lambda cres, gone: hostchecks.pipeline(self, cres),
            fselfconfirm=rule("selfconfirm", hostchecks.selfconfirm), fverified=none,  # its table goes with fcover's fact
            fcover=fcover, ctable=none, ctable_ev=none)

    def state(self):
        cwd = self.cwd or "."
        return gatemod.GateState(
            task=self.task, cwd=cwd, ex=self.ex, wsr=os.path.realpath(cwd), epoch=self.epoch,
            wrote=self.wrote, kept=None if self.tree is None or self.tree.late else set(self.tree.start), turns=self.steps,
            sums=self.sums, changed=self.changed, deleted=self.deleted, last_change=self.last_change,
            checks_run=self.checks_run, cnamed=self.cnamed, drops=self.drops, asked=self.asked, rej=self.rej,
            soft_at=self.soft_at, cgone=self.cgone, ran_at=self.ran_at, spans=self.spans, s81=self.s81, vfy=[self.v],
            checks_pass=self.checks_pass, citems=(), vis=None, told=self.told, need=self.need)

    # ---------- the decision ----------

    def facts(self, kind):
        """The measured facts behind a rejection of `kind`, from the daemon's newest runs: statements only."""
        out = []
        for cmd, runs in self.cruns.items():
            r = runs[-1]
            label = memory.named(cmd, 120)
            if kind == "count" and r.get("v") and r.get("line"):
                out.append(ours("check %s exited 0 and printed `%s`" % (label, memory.clean(r["line"], 120))))
            if r.get("v") is not False:
                continue
            n, names = failing_tests(r.get("out", ""))
            what = ("%d test%s" % (n, "" if n == 1 else "s") if n else "exit %s" % r["exit"]) + \
                (" (%s)" % ", ".join(names) if names else "")
            fact = "check %s failed: %s" % (label, what)
            if kind == "regressed":
                fact += "; it exited 0 at step %s and failed twice since on the same files" % (
                    next((x["request"] for x in runs if x.get("v")), "?"))
            elif len(runs) >= 2 and runs[-2].get("v") is False:
                fact += "; the same on a second run"
            out.append(ours(fact))
        if not out and kind == "provided":  # the rule read the session's own run
            out = ["your run of %s at step %s failed and nothing has changed since" % (memory.named(c, 120), v[0])
                   for c, v in self.checks_run.items() if v[2] == self.epoch and not v[1]][-1:]
        return out

    def rejected(self):
        """The gate's rejection as (rule, facts), or (None, []): the daemon runs the checks, then only what was measured
        is said."""
        self.ran_at[0] = self.epoch  # the daemon runs the check now: the change is checked
        self.cres, self.found, self.table = [], {}, None
        ok, _text = gatemod.gate(self.state(), {}, self.probes())
        if ok:
            return None, []
        kind = next((e.get("step") for e in reversed(self.events) if e.get("type") == "gate" and e.get("step") != "error"), None)
        facts = self.found.get(kind) or (self.facts(kind) if kind in ("regressed", "provided", "count") else [])
        if kind in ("weak", "vacuous", "pipeline", "verify"):
            facts = [ours(f) for f in facts]
        if facts and self.found.get("info"):
            facts = facts + [ours(f) for f in self.found["info"]]
        if kind == "coverage" and self.table:
            facts = facts + [self.table]
        return kind, facts

    def stop(self):
        """{"facts": [...]} when the gate rejects on measured facts, else None. Nothing is
        run for a session that changed no file."""
        if not self.wrote or not self.cwd or not os.path.isdir(self.cwd):
            return None
        self.until = time.monotonic() + STOP_BUDGET
        try:
            kind, facts = self.rejected()
            facts = facts[:4]
        finally:
            self.until = None
        return {"facts": facts, "rule": kind} if facts else None


def _gate(session):
    """A new gate. `old_prompts`: those of a log read back, whole even where its events are not."""
    g = session.hostgate = HostGate(getattr(session, "cwd", None))
    g.host = getattr(session, "host", None)
    g.forbidden = any(FORBIDS.search(t) for t in getattr(session, "old_prompts", ()))
    session.old_prompts = ()
    return g


def feed(session, event):
    """The session's HostGate, given one event (live, or read back from the log; `stop_block` holds the facts asked)."""
    g = getattr(session, "hostgate", None)
    if g is None:
        g = _gate(session)
    if event.get("type") == "stop_block":
        g.asked.update(tuple(a) for a in event.get("asked") or () if isinstance(a, list))
    g.event(event)
    return g


def decide(session, event):
    """The daemon's decision hook: feeds the session's HostGate every event; on a stop event asks the gate. Any error:
    None (fail open)."""
    try:
        g = getattr(session, "hostgate", None)
        if g is None:
            g = _gate(session)
        try:
            g.live(event)
        except Exception as exc:  # the files cannot be read: the events alone still count
            g._log("engine_error", item="files", error=type(exc).__name__)
        g = feed(session, event)
        if g.notes:
            from . import daemon
            if daemon.ModeStore().extra("comments"):
                for text in g.notes:
                    session.note("comments", text)
            g.notes = []
        if event.get("type") == "stop":
            if event.get("stop_hook_active") or getattr(session, "stop_blocks", 0) >= STOP_BLOCKS:
                return None  # the host would not be blocked: run nothing
            return g.stop()
    except Exception:
        return None
    return None
