"""The engine's completion gate.

A finish attempt is judged on the run's state and on probes into the workspace, never on the model's word. The state the
gate reads and writes is one explicit object (`GateState`); what it measures goes through `Probes`, the engine's callables
(the check runner `cfin`, the change probes, the logger). The engine's loop builds both per finish; a host (a daemon fed
by another agent's Stop event) can build its own. Every rule fails open, and at most REJECTS rejections happen per run:
a wrong rule must never trap a run."""
import os
import re
from collections import namedtuple
from dataclasses import dataclass, field
from typing import Any, Callable

from . import accept, memory, tools
from . import verify as vmod

# one run is said by its exit code, never passed or failed
CHECK_FAILED = "finish rejected: your check exited non-zero this turn; fix it, then finish."
TAMPERED = ("finish rejected: test code the task provided was removed or altered: {}. Provided tests judge the result; "
            "change the code they check, not the tests.")  # no text asks to restore or undo anything
UNVERIFIED = ("finish rejected: you changed files but have not checked the change since. Verify it first "
              "(run it or the tests, or read the file back), then call finish again.")

# terminal mode (6 tasks, gemini-3.5-flash-lite: 0/6 solved, finish accepted with no change 3 times)
MISSING = ("finish rejected: not found: {}. The task names these as outputs: create them, then finish. If the task wants one only "
           "in a case that did not occur, do not make a placeholder: name it in the summary, say why, and finish again.")
NOCHANGE = ("finish rejected: no deliverable file differs from the start. Make the change the task asks for. If none is "
            "needed, finish again and say which evidence shows the current files already meet each requirement.")

REJECTS = 4  # rejections per run over all kinds, then finish is accepted: a wrong rule must never trap a run

# the finish gate on evidence
STUB = ("finish rejected: {path} {why}. A stub, a refusal or an emptied value is not a result: write the real one, then "
        "finish.")
# key `gate`: its check facts are the engine's own runs (made safe by the write guard)
MISSING_WIDE = ("finish rejected: not found: {path}. The task text mentions it beside a making verb; create it, or, if it is "
                "not yours to create, say so in the summary and finish again.")
# soft, cap 1; any non-view command after the last change satisfies it
UNCHECKED = "finish rejected: nothing has run since your last change to {file}; run the result once and finish again."
OUTSIDE = ("finish rejected: {file} line {line} refers to {path}, which this run created outside the workspace; it may be "
           "absent when the result is judged. Move what the result needs into the deliverables, or show why it will exist.")
REQUIREMENTS = "requirements as the task states them: {}"
# the gate's check rules read only the engine's own runs of the declared or shipped check;
# every sentence is a measured fact of those runs (the command, its exit codes, a line it printed, quoted whole)
REGRESSED = ("finish rejected: the engine ran {cmd} on the present files: exit {c1}, and again: exit {c2}; its run at "
             "request {at} exited 0:\n{excerpt}\nFix the result, or drop the check with the task's words if the task "
             "contradicts it.")
PROVIDED = ("finish rejected: the engine ran {cmd}, a command the task text gives and you named, on the present files: exit {code}:\n{excerpt}\nIf this exit code predates "
            "your change or the check does not apply, say so in the summary and finish again.")  # why it is the task's
PROVIDED_OWN = ("finish rejected: {cmd}, which you ran at request {at}, exited {code}, and the engine has seen no file change since:\n{excerpt}\nIt names "
                "a test runner, or a test-like file that came with the task or its folder. If it does not apply, say so in the summary and finish again.")
PROVIDED_UNRUN = ("finish rejected: files with test-like names came with the task ({files}) and since your last change you ran no command "
                  "that names them or a test runner, ends with its own exit code (no pipe after it) and ran to its end (not stopped, not "
                  "exit 126 or 127). Run them, then finish; if they do not apply, say so in the summary and finish again.")
PROVIDED_DEAD = ("finish rejected: {cmd}, which you ran at request {at}, could not run to an end ({how}): the tests that came with the "
                 "task ({files}) have not run since your last change. Run them with a command that starts here (check the tool is "
                 "installed, or call the test files directly), then finish; if they do not apply, say so in the summary and finish again.")  # the sentence says what happened
COUNT = ("finish rejected: the engine ran {cmd} on the present files: exit 0, and it printed{q}. If that line counts "
         "failures, fix them: a check exits non-zero while any remain. If it does not, finish again.")
NO_CHECK = "no check was named"  # what the engine did run is said by those runs' own texts
TICK = "the named check holds a backtick: name one command without backticks"  # never passed to a shell
NO_RUN = "finish rejected: the engine ran no check on the present files: %s."  # a sole named check that was skipped because it may not run
LOST_FILES = ("[engine: the engine's runs of the check removed or changed {n} file(s) no backup held; {what}. If you had "
              "changed one of them, redo your change, then finish again.]")
NO_ROOT_SKIP = "no state directory for a backup"  # a check run's skip reason when the run has no state root
# rejections per kind (inside REJECTS); `tampered`, `provided_unrun` hard, `unchecked` soft
GATE_CAPS = {"tampered": 2, "missing": 2, "stub": 2, "regressed": 2, "provided": 2, "count": 2, "unchecked": 1,
             "provided_unrun": 1, "outside": 1, "missing_wide": 1, "nochange": 1, "weak": 1,  # weak: the check stays green on broken copies
             "vacuous": 1, "pipeline": 1, "selfconfirm": 1,  # each behind its own key
             "regen": 1,  # the result compared with a perceptual spec in the spec's form (key `regen`)
             "coverage": 1}  # requirements coverage (key `reqcover`)
SOFT = ("unchecked", "outside", "missing_wide", "nochange")  # a repeated finish with no change and no new check run passes these


TESTLIKE = (r"(^|/)(tests?|spec)/|(^|/)(test_[^/]*|[^/]*_test\.[A-Za-z]+|[^/]*\.test\.[A-Za-z]+|"
            r"(check|verify|validate|score|grade)[^/]*\.(py|sh|js|ts|rb|pl))$")
# files under dependency or build trees are never the task's tests (one probe task: three vendored helpers drew a
# false `provided_unrun`)
DEPS = r"(^|/)(" + "|".join(d.replace(".", r"\.") for d in sorted(tools.SKIP_DIRS | {"vendor", "site-packages"})) + ")/"
RUNNER = re.compile(memory.RUNNER.pattern + r"|\bprove\b")  # memory's runners (JS, JVM, bats) and prove


def runs_provided(cmd, prov):
    """`cmd` runs a provided test: it names one of their paths, directories or file names, or a test runner."""
    names = {x for p in prov for x in (p, p.split("/")[0] if "/" in p else None, os.path.basename(p)) if x}
    return bool(prov) and bool(RUNNER.search(cmd := re.sub(r"(?<![\w.])\./", "", cmd)) or any(  # 1j: `./tests/x` names tests/x
        re.search(r"(?<![\w./-])" + re.escape(n) + r"(?![\w.-])", cmd) for n in names))


HAND_INLINE = re.compile(r"^(?:\w+=\S*\s+)*(?:python[\d.]*|node(?:js)?|ruby|perl)\s+(?:-u\s+)?(?:-[ce]\b|-?\s*<<)")
HAND_WRITE = re.compile(r"^(?:\w+=\S*\s+)*(echo|printf|cat|tee)\b")
HAND_TO = re.compile(r"(?<![<>&\d])\d?>>?\s*(['\"]?)([^\s'\";&|<>()]+)\1")
HAND_TEE = re.compile(r"\|\s*tee\s+(?:-\w+\s+)*(['\"]?)([^\s'\";&|<>()]+)\1")


def handmade(cmd, rel, cwd, ws):
    """Key `pipeline`: True when a segment of the shell command `cmd` writes the workspace file `rel`
    (relative to `ws`) by hand: an inline interpreter body that names the file, or echo/printf/cat/tee whose redirect
    (tee: argument) is the file. By the command's structure only."""
    full = os.path.normpath(os.path.join(ws, rel))
    here = os.path.relpath(full, cwd or ws)
    for seg in vmod.segments(str(cmd)):
        b = seg.strip()
        if HAND_INLINE.match(b):
            if re.search(r"(?<![\w./-])(?:\./)?%s(?![\w-])|%s(?![\w-])" % (re.escape(here), re.escape(full)), b):
                return True
            continue
        m = HAND_WRITE.match(b)
        if not m:
            continue
        head = b.split("\n", 1)[0]  # a heredoc's redirect is on its first line, never in its body
        tos = [t for _, t in HAND_TO.findall(head) + HAND_TEE.findall(("| " if m[1] == "tee" else "") + head)]
        if any(os.path.normpath(os.path.join(cwd or ws, t)) == os.path.normpath(os.path.join(ws, rel)) for t in tos):
            return True
    return False


def norm(cmd):
    """A check's lookup key: unwrapped, whitespace collapsed; never run or shown in this form."""
    return " ".join(memory.unwrap(cmd).split())


# what is left of the run at a finish: latency (s, the slowest of the last 50 requests), the last request's input tokens,
# seconds to the run's end (None: no wall limit), requests and input tokens left, the assumed latency before 5 requests
Budget = namedtuple("Budget", "lat last_in left requests_left input_left p95")


@dataclass
class GateState:
    """What the gate reads and writes. Containers are the run's own, shared by reference: the gate's writes are the
    run's. Scalars are read at the finish; `epoch` is the one the gate changes (a changed file found deleted is a change),
    set here and handed back through `Probes.set_epoch`."""
    task: str  # the task text (requirements, named outputs, drop words)
    cwd: str
    ex: Any  # the executor: ex.run(cmd, cwd, timeout) -> (code, out, err)
    wsr: str  # the workspace root as the executor sees it
    epoch: int  # edit epoch: +1 per change the engine sees
    wrote: bool  # the run changed a file
    kept: Any  # the pristine copy's paths; None without one
    turns: int  # the model's step count (the oracle event)
    sums: dict  # path -> the last scan's checksum (written: a vanished file is forgotten)
    changed: set  # paths the run changed
    deleted: set  # changed paths seen deleted (written)
    last_change: list  # the newest epoch's changed paths (written)
    checks_run: dict  # the model's own runs: command -> (step, passed, epoch, (request, exit, output))
    cnamed: list  # [newest named check, the one a finish field replaced, {norm: command} of all named] (written)
    drops: set  # checks the finish call's drop field set aside (written)
    asked: set  # (rule, command, line or exit) facts a finish was rejected on once (written)
    rej: Any  # Counter: rejections by kind (written)
    soft_at: list  # [the soft rules' key at their last rejection] (written)
    cgone: list  # [_, files check runs lost, said once] (written)
    ran_at: list  # [epoch of the newest non-view run after the last change]
    spans: set  # norm() of the commands the task text gives in backticks: a shipped check
    s81: dict  # strength state ("on", "can", ...)
    vfy: list  # [the verifier, or None]
    checks_pass: dict  # the model's exit-0 runs (a failure its own earlier run explains)
    citems: Any  # the items the task names (key `reqcover`); empty without
    vis: Any  # key `regen`: the perceptual-spec comparison, or None
    told: set = field(default_factory=set)  # outputs a finish was rejected for: the next summary may say why one does not apply (written)
    need: Any = ()  # the named outputs absent at the run's start; empty: no output is ever let go


@dataclass
class Probes:
    """The engine's callables the gate uses. One that raises fails open (the gate's `step`, or fsafe/vsafe)."""
    log: Callable  # log(type, **fields): one event
    fault1: Callable  # fault1(item, exc): an engine_error line once per item
    fsafe: Callable  # fsafe(item, fn, *a, default=None): fn(*a), or default on a fault
    vsafe: Callable  # vsafe(item, fn, *a, default=None): the same for verifier calls
    heat: Callable  # heat(why): the effort ramp hears a rejection
    set_epoch: Callable  # set_epoch(n): the engine's epoch is n from now on
    budget: Callable  # budget() -> Budget
    merge: Callable  # merge(at) -> the change store's snapshot (has .healthy), or None
    outputs_now: Callable  # outputs_now() -> named outputs that do not exist now
    cchecks: Callable  # cchecks(fin) -> [(command, source)] the engine runs at a finish
    cfin: Callable  # cfin(cmd, src, late) -> one engine run of a check (dict: cmd, src, exit, v, again, base, line, ...)
    cline: Callable  # cline(run, name) -> its information line
    provided: Callable  # provided() -> test-like files that came with the task
    runs_provided: Callable  # runs_provided(cmd, prov) -> cmd runs the task's tests
    edited_tests: Callable  # edited_tests() -> provided test files edited
    s81_tamper: Callable  # the start-state guard's finding, or None
    stubs: Callable  # stubs() -> (path, why) of a stub, refusal or emptied value, or None
    outside: Callable  # outside() -> (file, line, path) of a reference outside the workspace, or None
    differs: Callable  # differs() -> a deliverable differs from the pristine copy
    vpoint: Callable  # point (c): a reproduced defect's text, or None
    canfail: Callable  # ("weak", text) or None
    s81_info: Callable  # information lines, or None
    absp: Callable  # absp(path) -> its absolute path in the workspace
    aexc: Callable  # aexc(output) -> the excerpt a rejection quotes
    hfirst: Callable  # hfirst(cmd) -> its first line
    ctl: Callable  # ctl(key) -> the controller key is on
    requests: Callable  # requests() -> model requests so far
    f086: Callable  # f086(runs) -> information lines
    fonce: Callable  # fonce(name, rule) -> the rule, run once per epoch
    fvacuous: Callable  # (runs, gone) or (runs) -> a rejection text, or None
    fpipeline: Callable
    fselfconfirm: Callable
    fverified: Callable  # (runs, gone, fin) -> (coverage table, ...)
    fcover: Callable  # fcover(runs, gone, fin) -> the coverage rejection, or None
    ctable: Callable  # ctable(table) -> its text
    ctable_ev: Callable  # ctable_ev(table) -> its event form


def gate(s, args, p):
    """Gate G on a finish attempt (`args`: the finish call's): (accepted, result text); each step fails
    open; at most REJECTS rejections per run. Its check facts are only the engine's own runs of the named or
    shipped check (`cres`, run here through p.cfin); the change facts are the run's (one source)."""
    task, cwd, ex, wsr, epoch, wrote, kept, turns, sums = s.task, s.cwd, s.ex, s.wsr, s.epoch, s.wrote, s.kept, s.turns, s.sums
    changed, deleted, last_change, checks_run, cnamed, drops = s.changed, s.deleted, s.last_change, s.checks_run, s.cnamed, s.drops
    asked, rej, soft_at, cgone, ran_at, spans, s81, vfy = s.asked, s.rej, s.soft_at, s.cgone, s.ran_at, s.spans, s.s81, s.vfy
    checks_pass, citems, vis = s.checks_pass, s.citems, s.vis
    log, fault1, fsafe, vsafe, heat, set_epoch, budget = p.log, p.fault1, p.fsafe, p.vsafe, p.heat, p.set_epoch, p.budget
    merge, outputs_now, cchecks, cfin, cline, provided, runs_provided = (
        p.merge, p.outputs_now, p.cchecks, p.cfin, p.cline, p.provided, p.runs_provided)
    edited_tests, s81_tamper, stubs, outside, differs = p.edited_tests, p.s81_tamper, p.stubs, p.outside, p.differs
    vpoint, canfail, s81_info, absp, aexc, hfirst = p.vpoint, p.canfail, p.s81_info, p.absp, p.aexc, p.hfirst
    ctl, requests, f086, fonce, fvacuous, fpipeline, fselfconfirm = p.ctl, p.requests, p.f086, p.fonce, p.fvacuous, p.fpipeline, p.fselfconfirm
    fverified, fcover, ctable, ctable_ev = p.fverified, p.fcover, p.ctable, p.ctable_ev

    def step(name, fn, default=None):
        try:
            return fn()
        except Exception as e:
            log("gate", step="error", rule=name, error=type(e).__name__)
            fault1("gate " + name, e)  # an engine_error line once per rule
            return default
    grams = step("grams", lambda: accept._grams(task), set())
    fin = memory.checkcmd(args.get("check"))  # the one parse; "none" and the like name no check
    fin = str(args.get("check")).strip() if "`" in fin else fin  # as written when it is never run
    if fin and fin != cnamed[0]:  # a field is the named check from now on (the store's too), whatever it exits
        cnamed[:2], _ = [fin, cnamed[0]], cnamed[2].setdefault(norm(fin), fin)
        log("oracle", kind="", command=fin, step=turns, source="finish")
    for d in args.get("drop") if isinstance(args.get("drop"), list) else []:  # the finish call's drop field
        c, words = norm(str(d.get("check", ""))) if isinstance(d, dict) else "", str(d.get("task_words", "")) if isinstance(d, dict) else ""
        if len(c.split()) >= 2 and len(c) >= 12 and accept._quotes(words, grams):
            for x in [x for x, s_ in cchecks(fin) if s_ != "shipped" and not runs_provided(x, provided())]:
                if norm(x).startswith(c) and x not in drops:
                    drops.add(x)
                    log("gate", step="drop", command=x[:200])
    # a file this run changed and then deleted is a change no scan sees (find -newer): one existence test
    ours = sorted(p for p in changed - deleted if absp(p).startswith(wsr.rstrip("/") + "/"))  # scratch outside is no change
    vanished = set(step("vanished", lambda: accept._absent(ours, cwd, ex, False), []) or [])
    if vanished:
        deleted.update(vanished)
        for p in vanished:  # one made again is a change, also with the content it had
            sums.pop(absp(p), None)
        epoch, last_change[:] = epoch + 1, sorted(vanished)
        s.epoch = epoch
        set_epoch(epoch)  # the engine's own probes (a check run) read the new epoch
        log("change", paths=sorted(vanished), deleted=True, cid=None, source="gate")
    own = step("own", lambda: [c for c, v in checks_run.items() if v[2] == epoch and runs_provided(c, provided()) and v[3][1] not in (None, "126", "127")], [])  # 1j
    def unrun_text(prov):  # the model's command of this epoch for the task's tests that could not start (exit 126, 127 or none): named
        dead = [c for c, v in checks_run.items() if v[2] == epoch and v[3][1] in (None, "126", "127") and runs_provided(c, prov)]
        c = dead[-1] if dead else None
        return PROVIDED_UNRUN.format(files=", ".join(prov[:3])) if c is None else PROVIDED_DEAD.format(
            cmd=first(c), at=checks_run[c][3][0], how="stopped" if checks_run[c][3][1] is None else "exit " + checks_run[c][3][1],
            files=", ".join(prov[:3]))
    snap_ = merge("finish")  # the store's snapshot after the vanished test (its change reached the store)
    gone = step("missing", outputs_now, [])  # the live probe, never snapshot.outputs
    narrow = set(step("candidates", lambda: accept.candidates(task), []) or [])
    gn, gw = [p for p in gone if p in narrow], [p for p in gone if p not in narrow]
    if len(gone) < len(s.need):  # the run made some named output: one asked about before and named in this summary is let go
        told_ = [p for p in gn if p in s.told and os.path.basename(p) in str(args.get("summary", ""))]
        if told_:
            gn = [p for p in gn if p not in told_]
            log("gate", step="explained", paths=told_)
    lat, last_in, left, requests_left, input_left, p95 = budget()  # read here: after the vanished test and the merge
    late = left is not None and left < max(90, 2 * lat) or requests_left < 3 \
        or input_left < 3 * last_in
    # a closed one-line label; in a backtick span only when whole, else said as a name
    first = lambda c: fsafe("label", memory.named, c, 200, default="`%s`" % memory.clean(hfirst(c), 200))  # noqa: E731
    sk = (epoch, tuple(sorted(map(str, checks_run.values()))))  # the soft rules' key: no change and no new run since
    same_ = soft_at[0] == sk
    unrun = wrote and ran_at[0] != epoch
    clate = left is not None and left < max(90, 2 * lat) if ctl("unrun") else late  # wall only
    cres = [cfin(c_, s_, clate) for c_, s_ in cchecks(fin) if c_ not in drops]
    if (nw := next((x for x in cres if norm(x["cmd"]) == norm(cnamed[0] or "")), None)) and (nw.get("exit") in (126, 127) or "`" in nw[
            "cmd"]) and (c_ := cnamed[1]) and c_ not in drops and norm(c_) not in [norm(x["cmd"]) for x in cres]:
        cres.append(cfin(c_, "shipped" if norm(c_) in spans else "declared", clate))
    if cres and all(x.get("skipped") == NO_ROOT_SKIP for x in cres):  # never accepted, late or not
        log("gate", step="no_root", epoch=epoch)
        log("verify", name="completion_gate", passed=False, detail="no state directory")
        return None, "\n".join(cline(x, first) for x in cres)
    rul = [x for x in cres if x is not nw or len(cres) < 2 or x.get("exit") not in (126, 127)]  # the rest rule

    def o2(x):  # an engine run's failure the command's own earlier run explains (an exit-0 model run of it,
        q = vmod.self_dependent(x, checks_pass, epoch, norm)  # same epoch); the model's own newest red run is still told
        if q is not None:
            log("gate", step="self_dependent", command=x["cmd"][:200], at=q)
        return q is not None
    cx = {"regressed": next((x for x in rul if x.get("base") and x.get("exit") not in (126, 127)
                             and (x.get("again") or {}).get("exit") not in (126, 127)), None),  # exit 126 or 127 (could not start) is no verdict
          "provided": next((x for x in rul if x["src"] == "shipped" and x.get("exit") not in (126, 127) and (x["again"] or {}).get("v") is False and x["again"].get("exit") not in (126, 127)
                            and ("provided", norm(x["cmd"]), str(x["exit"]), epoch) not in asked and not o2(x)), None),  # a fact asked about once
          "count": next((x for x in rul if x.get("v") and x.get("line") and ("count", norm(x["cmd"]), x["line"], epoch) not in asked), None)}
    facts = {"count": (x_ := cx["count"]) and ("count", norm(x_["cmd"]), x_["line"], epoch),
             "provided": (x_ := cx["provided"]) and ("provided", norm(x_["cmd"]), str(x_["exit"]), epoch)}
    hard = [("tampered", lambda: (e := edited_tests()) and TAMPERED.format(", ".join(e[:5]))),
            ("tampered", lambda: s81["on"] and vfy[0] is not None and (t81 := vsafe("081 tamper", s81_tamper))
             and TAMPERED.format(t81)),  # the start-state guard (shares the `tampered` cap)
            ("missing", lambda: gn and MISSING.format(", ".join(gn))),
            ("stub", lambda: wrote and (b := stubs()) and STUB.format(path=b[0], why=b[1])),
            ("regressed", lambda: (x := cx["regressed"]) and REGRESSED.format(
                cmd=first(x["cmd"]), c1=x["exit"], c2=x["again"]["exit"], at=x["base"], excerpt=x["excerpt"])),
            ("provided", lambda: (x := cx["provided"]) and PROVIDED.format(cmd=first(x["cmd"]), code=x["exit"], excerpt=x["excerpt"])),
            ("provided", lambda: (c := next((c for i, c in enumerate(own) if not checks_run[c][1] and not any(checks_run[d][1] and norm(d) == norm(c) for d in own[i + 1:])
                                              and ("provided", norm(c), str(checks_run[c][3][1]), epoch) not in asked
                                              and not any(norm(x["cmd"]) == norm(c) and (x.get("v") or (x["again"] or {}).get("v")) for x in cres)), None))
             and facts.update(provided=("provided", norm(c), str(checks_run[c][3][1]), epoch)) is None and PROVIDED_OWN.format(cmd=first(c), at=checks_run[c][3][0], code=checks_run[c][3][1], excerpt=aexc(checks_run[c][3][2]))),  # 1j: the model's own failing run
            ("count", lambda: (x := cx["count"]) and memory._quoted(
                lambda q: COUNT.format(cmd=first(x["cmd"]), q=q), x["line"])),
            ("provided_unrun", lambda: not rej["provided"] and snap_ is not None and snap_.healthy and wrote and (prov := provided()) and not (any(
             x["src"] == "shipped" and runs_provided(x["cmd"], prov) and (x.get("v") or (x["again"] or {}).get("v")) for x in cres) or own) and unrun_text(prov)),
            # three optional rules (each its own key; measured in the workspace's files or a fresh copy)
            ("selfconfirm", lambda: ctl("selfconfirm") and fselfconfirm(cres)),
            ("vacuous", lambda: ctl("vacuous") and fonce("vacuous", fvacuous)(cres, gone)),
            ("pipeline", lambda: ctl("pipeline") and fonce("pipeline", fpipeline)(cres, gone))]
    soft = [("regen", lambda: vis is not None and vis.due(epoch, wrote)),  # its own key; first: a repeated finish skips the rest
            ("unchecked", lambda: cres and all(x.get("skipped") == TICK for x in cres) and NO_RUN % TICK),
            ("unchecked", lambda: ctl("unrun") and cres and all("skipped" in x for x in cres) and (w_ := next((
                x["skipped"] for x in cres if x["skipped"] not in (TICK, NO_ROOT_SKIP)), None)) and NO_RUN % w_),
            ("unchecked", lambda: unrun and UNCHECKED.format(file=", ".join(last_change[:3]) or "the workspace")),
            ("outside", lambda: (o := outside()) and OUTSIDE.format(file=o[0], line=o[1], path=o[2])),
            ("missing_wide", lambda: gw and MISSING_WIDE.format(path=", ".join(gw))),
            ("nochange", lambda: (not wrote or kept is not None and not step("differs", differs, True)) and NOCHANGE),
            ("coverage", lambda: ctl("reqcover") and fcover(cres, gone, fin))]  # its own key
    why = None
    if late:  # nothing runs and nothing rejects, but one MISSING while a request still fits (inside REJECTS)
        log("gate", step="late", left_s=None if left is None else round(left), requests_left=requests_left,
            missing=gn, unchecked=unrun)
        fits = requests_left >= 1 and (left is None or left > max(lat, p95))
        if gn and fits and rej["missing"] < GATE_CAPS["missing"] and sum(rej.values()) < REJECTS:
            why = ("missing", MISSING.format(", ".join(gn)))
    elif sum(rej.values()) < REJECTS:
        for kind, rule in hard + ([] if same_ else soft):
            if rej[kind] < GATE_CAPS[kind] and (text := step(kind, rule)):
                why = (kind, text)
                break
    # what the engine's own runs measured, one line per check (none named: said so)
    info = "\n".join([cline(x, first) for x in cres] + ["%s set aside by the finish call's drop field; not run by the "
                                                        "engine" % first(c_) for c_, _ in cchecks(fin) if c_ in drops]) or (
        NO_CHECK)
    if not why and not late and cgone[1] and not cgone[2]:  # once, as the verifier rejects (the model's files)
        cgone[2], why = True, ("verify", LOST_FILES.format(n=len(cgone[1]), what="could not be put back: " + ", ".join(sorted(cgone[1])[:5])))
    if not why and not late and vfy[0] is not None:  # a reproduced defect rejects the finish
        vt = vsafe("078 verify", vpoint, "c", vsafe("078 verify", vfy[0].targets, default=[]), False)
        why = ("verify", vt) if vt else None
    if not why and not late and s81["can"] and s81["on"] and vfy[0] is not None and rej["weak"] < GATE_CAPS["weak"] \
            and sum(rej.values()) < REJECTS:  # after point c, which measured the check's strength
        why = step("weak", canfail)
    if vfy[0] is not None and (b_ := vsafe("078 verify", vfy[0].builds_info)):  # information only
        info += "\n" + b_
    if s81["on"] and vfy[0] is not None and (b_ := vsafe("081 info", s81_info)):  # information
        info += "\n" + b_
    if not late and (b_ := fsafe("086 finish", f086, cres)):  # measured information lines, one key each
        info += "\n" + b_
    if why and why[0] == "stub" and s81["on"] and vfy[0] is not None and vfy[0].sent:  # the delta line
        at_ = min(x["at"] for x in vfy[0].sent.values())
        why = (why[0], why[1] + "\n[engine: the defect sent at request %d is still open: a stub or refusal does not "
               "repair it.]" % at_)
    if why:
        if why[0] != "verify":  # no cap on verifier rejections; they never use up another rule's cap
            rej[why[0]] += 1
        if facts.get(why[0]):  # the text says "finish again"; the same fact never rejects again
            asked.add(facts[why[0]])
        if why[0] == "missing":
            s.told.update(gn)
        soft_at[0] = sk if why[0] in SOFT else soft_at[0]
        heat("finish rejected: " + why[0])
        log("gate", step=why[0], epoch=epoch)
        log("verify", name="completion_gate", passed=False, detail=why[0])
        reqs, more = step("requirements", lambda: accept.requirements(task, n=5), None) or ([], 0)
        # each requirement is whole task lines, one after another, never joined or cut
        return False, "\n".join([why[1], info] + ([REQUIREMENTS.format("\n".join(reqs))] + (
            [accept.MORE.format(more)] if more else []) if reqs else []))  # the count apart
    if not late and citems and ctl("reqcover") and (cv_ := fsafe("040a table", fverified, cres, gone, fin)):
        info += "\n" + ctable(cv_[0])  # the accepted finish states it too
        log("verify", name="coverage", step="table", request=requests(), table=ctable_ev(cv_[0]))
    log("gate", step="accept", epoch=epoch, **({"unchecked": True} if unrun else {}))  # cap or late
    log("verify", name="completion_gate", passed=True, detail="accepted")
    return True, "ok\n" + info



def plain(wrote, turn_failed, verified, gated, readback, heat, log):
    """The finish gate of a run without a shell: a change is checked before finish; at most 3 rejections per run.
    `readback()` reads the changed files back, called only when nothing verified them.
    Returns (accepted, result text, verified, gated)."""
    if wrote and (turn_failed or not verified) and gated < 3:
        gated += 1
        if turn_failed:
            heat("finish rejected: check failed")
            log("verify", name="completion_gate", passed=False, detail="check failed in the finish turn")
            return False, CHECK_FAILED, verified, gated
        if not verified and readback():
            verified = True
            log("verify", name="completion_gate", passed=True, detail="engine read-back", auto=True)
        if verified:
            return True, "ok", verified, gated
        log("verify", name="completion_gate", passed=False,
            detail="last check failed or none ran after the last write/edit")
        return False, UNVERIFIED, verified, gated
    if wrote and verified:
        log("verify", name="completion_gate", passed=True, detail="change checked before finish")
    return True, "ok", verified, gated
