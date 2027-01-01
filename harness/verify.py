"""Key `verify`: the engine verifies during the run, in the container, at no model-token cost, and hands a
reproduced defect back with its evidence (DEFECT / WHERE / METHOD, at most BLOCK_MAX chars).

Pure: no shell, no file I/O, no import of the engine's loop. `Verifier.event(e)` is fed every event the run logs (live
or from a stored events.jsonl); `jobs(...)` says which commands a verification point would run
(only the model's own check, rerun, or that check with one literal value list widened in a copy of its script);
the agent runs them through the model's executor and hands each output to `judge(...)`. The rules come from recorded runs that
failed: a changed failure signature, an exit code hidden by a pipe, a program the model did not write that was tried on
listed values only, a run whose own change was not seen, one value tried per request.
"""
import collections
import hashlib
import itertools
import os
import re
import shlex
import string

from . import heredoc, memory, observe
from .toolkit import signals as S

WALL_S = 30  # seconds of engine runs per verification point (clamped to the run's deadline by the agent)
# a red seed's confirming reruns get their own allowance: (K - 1) x the red run's time x CONFIRM_X + CONFIRM_PAD,
# at most WALL_S more (the seed loop had used 28.4-29.7 s of 30, 2 reruns fit, the risk defect was dropped)
CONFIRM_X, CONFIRM_PAD = 1.5, 2.0
BLOCK_MAX, CASE_MAX = 700, 220  # chars of one defect block (an absolute path counts two, memory.plain_len);
# of the failing case it shows (was 600; the head now quotes two whole count lines, which are never cut)
SEEDS_MAX = 4  # seeds a widened check runs at (the model's own first, then new ones paired with an unwidened run)
WIDE_MAX = S.DOMAIN_MAX  # values a widened list holds at most
FAILING = "failing"  # subdirectory of the toolkit directory that holds widened copies and failing cases
VARY_ENTRY, STALE_ENTRY = "domain-vary", "snapshot-and-cmp"  # linked toolkit entries
CLASSES = {"widen": VARY_ENTRY, "stale": STALE_ENTRY}

# ---- the deny rule: commands the engine never runs, whoever wrote them (build, submit, install, network, writes)
_RO_GIT = r"git\s+(?:diff|status|log|show|ls-files|rev-parse)\b"
_TEST_JS = r"(?:npm|yarn|pnpm|bun)\s+(?:run\s+)?test\b|npx\s+(?:vitest|jest|mocha|tsc\s+--noEmit)\b"
# `make test` and `cargo test` build (a rerun after a change rewrites build products): denied like make and
# cargo; a tool named by path (/bin/rm, \rm) is the tool; database clients change server state no file scan can see
DENY_TOOL = re.compile(
    r"(?:^|[\s;&|(`/\\])(?:sudo\s+)?(?!" + _RO_GIT + "|" + _TEST_JS + r"|go\s+(?:test|vet)\b)"
    r"(?:apt(?:-get)?|apk|yum|dnf|brew|pip[\d.]*|conda|mamba|gem|cargo|go|make|cmake|ninja|gradlew?|mvn|ant|npm|npx|yarn|"
    r"pnpm|(?:bun|deno)\s+(?:add|i|x|create|upgrade|link|run\s+(?!test))|bunx|curl|wget|ssh|scp|sftp|rsync|ftp|nc|ncat|telnet|docker|podman|kubectl|helm|terraform|git|systemctl|"
    r"service|kill|pkill|killall|shutdown|reboot|nohup|setsid|crontab|rm|rmdir|unlink|mv|cp|dd|mkfs|chmod|chown|ln|tee|truncate|"
    r"touch|mkdir|patch|install|psql|mysql|mongo(?:sh)?|redis-cli|"
    r"shred|sleep|sed\s+(?:-[a-zA-Z]*i\S*|--in-place\S*)|perl\s+-\w*i\w*|ed|ex|vim?|nano|tar|zip|unzip|gzip|gunzip|python[\d.]*\s+-m\s+(?:pip|venv|build|"
    r"http\.server|twine)|uvicorn|gunicorn|flask|streamlit|jupyter|serve)(?=\s|$|;|&|\|)")

class Chain:
    """`first[^|;&]*last` as a search in linear time: in each stretch without | ; & the first `first` and a `last` after it
    (the pattern read the stretch again from every `first`: `jest ` repeated, 32 KB, took 1 s). `between`: a word that must
    stand between them."""

    def __init__(self, *rules):
        self.rules = [tuple(x and re.compile(x, re.I if i else 0) for x in r) for i, r in rules]

    def search(self, text):
        """(start, the text from there to the last `last` of its stretch) of the leftmost hit, or None."""
        hits = []
        for first, between, last in self.rules:
            for s in STRETCH.finditer(text):
                if not (m := first.search(text, s.start(), s.end())):
                    continue
                at = m.end()
                if between:
                    if not (b := between.search(text, at, s.end())):
                        continue
                    at = b.end()
                if ends := [x.end() for x in last.finditer(text, at, min(len(text), s.end() + 1)) if x.end() <= s.end()]:
                    hits.append((m.start(), text[m.start():ends[-1]]))
                    break
        return min(hits, default=None)


STRETCH = re.compile(r"[^|;&]+")
DENY_FIND = Chain((0, (r"\bfind\b", None, r"\s-(?:delete|exec|execdir|ok|okdir|fprint\w*|fls)\b")), (0, (r"\bsort\b", None, r"\s-o\b")))
DENY_ARGS = Chain((1, (r"\b(?:jest|vitest)\b", None, r"\s-u\b")), (1, (r"\b[gnm]?awk\b", r"\bprint\b", ">")))
# flags that tell a checker to write (formatters, snapshot updates), awk printing into a file, SQL that changes a database
DENY_MISC = re.compile(r"\s--(?:fix|write|update-?snapshots?|updateSnapshot|in-?place)\b|"
                       r"\b(?:delete\s+from|update\s+\w+\s+set|insert\s+(?:or\s+\w+\s+)?into|drop\s+(?:table|index|view)|alter\s+table|"
                       r"create\s+(?:table|index|view)|truncate\s+table|vacuum)\b", re.I)
# an inline or heredoc script body that deletes, renames, writes or runs other commands (os.system, subprocess)
# an inline or heredoc script body that deletes or renames files; a body that runs commands (subprocess, os.system) is
# denied when one of its string literals is itself a denied command (a differential check calls the
# reference through subprocess, which must stay runnable; the write guard covers what a program it runs writes)
DESTROY = re.compile(r"\bos\.(?:remove|unlink|rmdir|removedirs|rename|replace|truncate|chmod)\b|"
                     r"\bshutil\.|\.unlink\(|\.rmdir\(|\.rename\(|\.touch\(|\.mkdir\(|"
                     r"\b(?:unlink|rm|rmdir|rename|appendFile|copyFile|truncate)(?:Sync)?\(|"
                     r"\bFile\.(?:delete|write|open|rename)|\bFileUtils\b|\bunlink\b")
LITERAL = re.compile(r"""(['"])([^'"\n]{1,200})\1""")


def _runs_denied(body):
    """A string literal of a script body that is a denied command (`["rm", "x"]`, `os.system("rm -rf d")`)."""
    return next((w for _, x in LITERAL.findall(body) for w in [denied(x)] if w), None)


SHELL_STR = re.compile(r"(?:^|[\s;&|(])(?:(?:ba|da|z|k)?sh|eval|su\b[^;&|]{0,200}?)\s+(?:-\w+\s+)*?(?:-c\s+)?(\"(?:[^\"\\]|\\.)*\"|'[^']*')")
DENY_WORD = re.compile(r"(?<![\w-])(?:install|uninstall|publish|deploy|submit|upload|push|release|build|rebuild|compile|"
                       r"migrate|bootstrap|provision|package|setup\.py)(?![\w-])", re.I)
BUILDISH = re.compile(r"(?<![\w-])(?:build|rebuild|compile|submit|release|deploy|publish)(?![\w-])", re.I)
# a script whose name holds a deny word (`deploy_all.sh`), matched as a token (the old `[\w./-]*word[\w./-]*\.ext`
# was quadratic on one long word): the longest prefix of a [\w./-] token ending in a script extension, then the word in it
SCRIPT_NAME = re.compile(r"(?<![\w./-])[\w./-]+\.(?:sh|py|js|ts|mjs|rb|pl|mk)\b", re.I)
DENY_SCRIPT = re.compile(r"install|publish|deploy|submit|upload|push|release|build|migrate", re.I)
BUILD_SCRIPT = re.compile(r"build|submit|release|deploy|publish", re.I)
LONG_CMD, LONG_WORD = 65536, 4096  # a command or a word over these is never rerun (not judged by regex)


def _script(text, words):
    """The first script name in `text` whose name holds one of `words` (SCRIPT_NAME, DENY_SCRIPT / BUILD_SCRIPT), else None."""
    return next((m[0] for m in SCRIPT_NAME.finditer(text) if words.search(m[0])), None)


def buildish(text):
    """A build/submit word, or a script named after one, in `text` (the old BUILDISH alternation, linear)."""
    m = BUILDISH.search(text)
    return m[0] if m else _script(text, BUILD_SCRIPT)
# fd and `&>` redirects (`2>err.log`, `1>out`, `&>log`, `>|`) write files too; `2>&1` and /dev/null do not
DENY_IO = re.compile(r"https?://|(?<![<>])(?:\d{1,20}|&)?>>?\|?\s*(?!/dev/null\b)(?!&)[^\s&|;>]|(?<![|&>])&\s*(?:$|[^&>])")
NET = re.compile(r"https?://|\b(?:requests|urllib|httpx|aiohttp|socket)\b[\w.]*\(|\bfetch\(")
# an output option naming an absolute path writes outside the workspace the mtime guard watches
# (`--junitxml=/tmp/r.xml`, `--basetemp /tmp/b`, `-o /out/x`, `--cov-report=xml:/tmp/c.xml`): never rerun
DENY_OUTARG = re.compile(r"(?:^|\s)(?:-o|--(?:out|output|outdir|out-dir|output-dir|junitxml|junit-xml|basetemp|log-file|"
                         r"report|report-dir|result|results|results-dir|save|dump|write|dest|target-dir|cache-dir|"
                         r"cov-report|html|xml|json|lcov)[\w-]*)(?:=|\s+)(?:[a-z-]+:)?['\"]?(/[^\s;&|'\"]*)")


def denied(cmd):
    """Why the engine never runs `cmd` (its own verification command), else None: a build, submit, install, network,
    service or file-writing command (a redirect into a file, `tee`, `sed -i`, `cp`, `rm`), a background job, a heredoc."""
    if len(str(cmd)) > LONG_CMD or max(map(len, str(cmd).split()), default=0) > LONG_WORD:  # bounded input
        return "too long to judge"
    c = bare(cmd)  # shell syntax only: a script body or a quoted string is no command (checked below)
    if m := DENY_TOOL.search(c):
        return "denied tool: " + m[0].strip()[:40]
    if m := DENY_FIND.search(c):
        return "deletes or writes files: " + m[1].strip()[:40]
    m, a = DENY_MISC.search(str(cmd)), DENY_ARGS.search(str(cmd))
    if m or a:  # the leftmost one is named
        return "writes files or a database: " + (a[1] if a and (not m or a[0] < m.start()) else m[0]).strip()[:40]
    if m := DENY_WORD.search(c):
        return "build or submit word: " + m[0][:40]
    if w := _script(c, DENY_SCRIPT):
        return "build or submit word: " + w[:40]
    if m := DENY_IO.search(c):
        return "writes or backgrounds: " + m[0].strip()[:40]
    if (m := DENY_OUTARG.search(c)) and not m[1].startswith("/dev/null"):
        return "writes to an absolute path: " + m[0].strip()[:60]
    for m in SHELL_STR.finditer(str(cmd)):  # `bash -c '...'`, `eval "..."`: the string is a command
        if why := denied(m[1][1:-1]):
            return "its shell string: " + why
    for m in observe.HEREDOC.finditer(str(cmd)):  # a heredoc only into an interpreter, its body writing nothing
        line = str(cmd)[str(cmd).rfind("\n", 0, m.start()) + 1:m.start()]
        if not observe.INTERP.search(line + " ") and not re.search(r"(?:python[\d.]*|node)\s+(?:-\S+\s+)*-?\s*$", line):
            return "a heredoc into no interpreter"
        if WRITE_BODY.search(m[4]) or NET.search(m[4]) or DESTROY.search(m[4]) or _runs_denied(m[4]):
            return "its script body writes, deletes or runs commands, or uses the network"
    for q in observe.QUOTED.findall(str(cmd)):
        if NET.search(q) or WRITE_BODY.search(q) or DESTROY.search(q) or (len(q) > 2 and _runs_denied(q[1:-1])):
            return "its inline script writes, deletes or runs commands, or uses the network"
    return None


# ---- commands as segments (heredoc bodies and quoted spans kept whole)
SETUP = re.compile(r"^(?:cd\s+\S+|export\s+\w+=\S*|\w+=\S*|source\s+\S+|\.\s+\S+)$")


def segments(cmd):
    """The &&/;/newline segments of `cmd`, each with its heredoc bodies and quoted spans intact."""
    c, keep = str(cmd), []

    def hold(m):
        keep.append(m[0])
        return "\0%d\0" % (len(keep) - 1)

    def put(x):
        while re.search(r"\0\d+\0", x):
            x = re.sub(r"\0(\d+)\0", lambda m: keep[int(m[1])], x)
        return x
    c = observe.QUOTED.sub(hold, observe.HEREDOC.sub(hold, c))
    return [put(x).strip() for x in observe.SEGMENT.split(c) if x.strip()]


def bare(cmd):
    """`cmd` with heredoc bodies and quoted spans emptied (keywords inside a script body are no shell syntax).
    `bare`, `segments` and `SHELL_STR` are the one shell-syntax reader: `denied` uses them, and any
    command rule (`policy.ASKS`) must use them too; no second parser."""
    return observe.QUOTED.sub("''", observe.HEREDOC.sub(lambda m: m[1] + m[3], str(cmd)))


OPENS = re.compile(r"^(?:for|while|until|if|case|select)\b")
CLOSES = re.compile(r"^(?:done|fi|esac)\b")
TAILY = re.compile(r"\$\(|`|\bxargs\b|^\(|^\{|\bfunction\b|\(\)\s*\{")


def unit(cmd):
    """(setup, segment, piped): the check segment of `cmd` (its last top-level segment that runs something: no keyword,
    inert print, setup, view or search) and the top-level setup segments before it (cd, export, VAR=, source); `piped`:
    a trailing filter pipe was cut (its exit code is the filter's). None when a loop or branch runs after it, when it is
    itself a subshell, substitution or xargs, or when nothing runs."""
    flat, depth = [], 0  # (segment, inner, bare segment): each segment's heredocs are masked once (fuzz16 took 0.5 s)
    for s in segments(cmd):
        bs = bare(s)
        b = bs.strip()
        if CLOSES.match(b):
            depth = max(0, depth - 1)
            flat.append((s, True, bs))
            continue
        flat.append((s, depth > 0 or bool(OPENS.match(b)), bs))
        depth += bool(OPENS.match(b))
    i = next((k for k in range(len(flat) - 1, -1, -1) if not flat[k][1] and _runs(flat[k][0])), None)
    if i is None or any(f[1] for f in flat[i + 1:]) or TAILY.search(flat[i][2]):
        return None
    # a group split across segments (`(cd d && ./t)` left `./t)`, a syntax error on rerun) or a directory
    # change the rerun would drop (inside a branch, pushd/popd) runs elsewhere: no unit
    if any(bs.count("(") != bs.count(")") or bs.count("{") != bs.count("}") for _, _, bs in flat):
        return None
    if any(re.search(r"(?:^|[\s;&|(])(?:cd|pushd|popd)\b", bs) and not (not inner and SETUP.match(s))
           for s, inner, bs in flat[:i]):
        return None
    seg = observe.STDERR.sub("", flat[i][0]).strip()
    piped = False
    while (f := observe.FILTER.sub("", seg)) != seg:
        seg, piped = observe.STDERR.sub("", f).strip(), True
    if "|" in re.sub(r"\|\|", "", bare(seg)):
        return None  # a pipe left in the middle: the exit code is another command's
    return [x for x, inner, _ in flat[:i] if not inner and SETUP.match(x)], seg, piped


SCRIPT = re.compile(r"^((?:\w+=\S*\s+)*)(?:(python[\d.]*|node|bash|sh|ruby|perl)\s+(?:-u\s+)?)?((?:/|\./|\.\./)?[\w./-]+\.(?:py|js|mjs|cjs|sh|rb|pl))((?:\s+\S+)*)\s*$")


INLINE = re.compile(r"""^((?:\w+=\S*\s+)*)(python[\d.]*|node)\s+(?:-u\s+)?-[ce]\s+("(?:[^"\\]|\\.)*"|'[^']*')((?:\s+\S+)*)\s*$""", re.S)
INLINE_HD = re.compile(r"""^((?:\w+=\S*\s+)*)(python[\d.]*|node)\s+(?:-u\s+)?-?\s*<<-?\s*(['"]?)(\w+)\3[ \t]*\n(.*?)\n\s*\4\s*$""", re.S)


def inline(seg):
    """(env, interpreter, body) of a segment that runs an inline script (`python3 -c "..."`, a heredoc
    into an interpreter), the body as the interpreter reads it; None when the shell would expand something in it."""
    if m := INLINE.match(seg.strip()):
        q = m[3]
        if m[4].strip():
            return None  # arguments after an inline body: sys.argv would differ in a copy
        if q[0] == "'":
            return m[1].strip(), m[2], q[1:-1]
        body = q[1:-1]
        if re.search(r"(?<!\\)[$`]", body):
            return None
        return m[1].strip(), m[2], re.sub(r'\\([\\"$`])', r"\1", body)
    if (m := INLINE_HD.match(seg.strip())) and (m[3] or not re.search(r"[$`\\]", m[5])):
        return m[1].strip(), m[2], m[5] + "\n"
    return None


def script(seg):
    """(env, interpreter, script path, args) of a segment that runs a script file, else None."""
    m = SCRIPT.match(seg.strip())
    if not m or (m[2] is None and not m[3].startswith(("/", "./", "../"))):
        return None
    return m[1].strip(), m[2] or "", m[3], m[4].split()


# ---- a check whose exit depends on its own earlier run
FAILED_EXIT = lambda e: e is not None and str(e) not in ("0", "126", "127")  # noqa: E731  a run that started and failed


def own_pass(cmd, passes, epoch, norm):
    """The request of the model's own exit-0 run of `cmd` (under `norm`, the agent's command normaliser) in edit epoch `epoch`,
    else None. `passes`: {command: (steps, ok, epoch, (request, exit code text, result))}, the agent's record of the newest
    exit-0 model run of each command (the shape of `checks_run`). The engine's executor ran that command and measured the exit
    code itself: no output is read and no text is trusted."""
    n = norm(cmd)
    got = [v[3][0] for c, v in passes.items() if norm(c) == n and v[2] == epoch and str(v[3][1]) == "0"]
    return max(got) if got else None


def self_dependent(run, passes, epoch, norm):
    """The request of the model's exit-0 run of the command an engine run `run` ran (crun's record: cmd, exit,
    again), when that engine run and its confirming run both failed (FAILED_EXIT) and the model's run was made in the same edit
    epoch: no file changed between them, so what differs is the command's own earlier run (`mkdir out && pytest`, a setup step
    that refuses a second time). Else None. Used one way only: it withholds a `provided` rejection of that command, it never
    accepts a finish another gate rejects. Not withheld: a model run that failed too, an earlier epoch, another command, an engine
    run that could not start (126, 127) or did not finish, an engine failure not confirmed by its second run."""
    again = run.get("again") if isinstance(run.get("again"), dict) else None
    if not (FAILED_EXIT(run.get("exit")) and again and FAILED_EXIT(again.get("exit"))):
        return None
    return own_pass(run["cmd"], passes, epoch, norm)


# ---- one comparison of two engine runs
FAILWORD = re.compile(r"\b(?:fail\w*|error\w*|bad|wrong|mismatch\w*|differ\w*|assert\w*|traceback|exception)\b", re.I)


TIMING = re.compile(r"(?<!\d)\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds|min|minutes)\b")  # a duration ("in 0.12s", "950ms")


def _canon(line):
    """A count line with its durations masked: two runs of one failure print other timings, never other counts."""
    return TIMING.sub("T", line)


class Diff(dict):
    """A differs() result. Equal (and repr-equal: the flake rule keeps sets of reprs) when the exit codes and, per pair, each side's failure
    number and memory.norm_err of its line with durations masked are equal, whatever order the pairs came in: two runs of one
    defect print other timings ("in 0.12s" vs "in 0.13s"), and a raw compare never confirmed one. The raw
    lines stay in "pairs" for the texts (quoted whole)."""

    def key(self):
        side = lambda x: None if x is None else (memory.failnum(x), memory.norm_err(_canon(x)))  # noqa: E731
        return self["codes"], tuple(sorted(((side(x), side(y)) for x, y in self["pairs"]), key=repr))

    def __eq__(self, other):
        return self.key() == other.key() if isinstance(other, Diff) else dict.__eq__(self, other)

    __hash__ = None

    def __repr__(self):
        return "Diff%r" % (self.key(),)


def differs(base, run):
    """How a run of a program the engine made is WORSE than the base run (directional: an improvement is none); each is
    (exit code or None, raw output). None when it is not, else Diff({"codes": (base's, run's), "pairs": [(base's line, run's
    line)]}). The exit codes count only from a base that exited 0 to a run that exited non-zero or did not finish
    (1 -> 2, None -> 1: no verdict). The count lines (memory.counts, the one reader) are paired by label (the line
    with digits and durations masked; not by position: a lost line shifts no other), within a label lowest failure number
    with lowest, so line order decides nothing; pairs come in the run's line order. A pair counts where the run shows more
    failure (a higher failure number, or above zero against not); a run line with no partner counts only when above zero,
    its base side None (said "no such line")."""
    lab = lambda s: re.sub(r"\d+", "#", _canon(s))  # noqa: E731
    order = lambda xs: sorted(range(len(xs)), key=lambda i: (lab(xs[i][0]), memory.failnum(xs[i][0]), i))  # noqa: E731
    bs, rs, pairs, mate = memory.counts(base[1]), memory.counts(run[1]), [], {}
    bo = {}
    for i in order(bs):
        bo.setdefault(lab(bs[i][0]), collections.deque()).append(bs[i])
    for i in order(rs):
        xs = bo.get(lab(rs[i][0]), [])
        mate[i] = xs.popleft() if xs else None
    for i, y in enumerate(rs):
        x = mate[i]
        if y[1] if x is None else memory.failnum(y[0]) > memory.failnum(x[0]) or y[1] > x[1]:
            pairs.append((x and x[0], y[0]))
    worse = base[0] == 0 and run[0] != 0
    return Diff(codes=(base[0], run[0]), pairs=pairs) if worse or pairs else None


def told(d):
    """(run side, base side) of a differs() result for a text: each side's exit code ("did not finish" for none) and
    its line of the first differing pair, whole (memory._quoted), or "no such line"; more pairs are counted."""
    def side(code, i):
        t = "did not finish" if code is None else "exited %d" % code
        if not d["pairs"]:
            return t
        return t + (", no such line" if (x := d["pairs"][0][i]) is None else memory._quoted(lambda q: ", printed" + q, x))
    more = len(d["pairs"]) - 1
    return side(d["codes"][1], 1), side(d["codes"][0], 0) + (" (%d more differing lines)" % more if more > 0 else "")


def stale_defect(cmd, d, base_request):
    """The defect of a check whose engine run differs from its earlier exit-0 run (`d`: differs), confirmed."""
    now, was = told(d)
    new = [y for _, y in d["pairs"] if y] or ["(the exit codes differ)"]
    return {"cls": "stale", "command": cmd, "count": now, "base": was, "new": new, "case": new[0], "rerun": cmd,
            "cases_set": sorted({memory.norm_err(x) for x in new}), "green_at": base_request}


# ---- own-list widening
CH = {"A": string.ascii_uppercase, "a": string.ascii_lowercase, "9": string.digits}
FIELD = re.compile(r"(\w+)\s*[=:]\s*(?:[\w.]+\(\s*)?$")


def _values(sh):
    return ["".join(p) for p in itertools.product(*[CH.get(c, c) for c in sh])]


def lists(text):
    """[(start, end, field, shape, listed values)] of each literal same-shape list in `text` whose shape's domain is at
    most WIDE_MAX values (signals.STRLIST, same_shape, shape, domain: the c1 rules); file lists left out."""
    out = []
    for m in S.STRLIST.finditer(text):
        vals = re.findall(r"""["']([^"'\n]*)["']""", m[1])
        grp = S.same_shape(vals)
        if not grp or S.domain(S.shape(grp[0])) > WIDE_MAX or len(grp) >= S.domain(S.shape(grp[0])):
            continue
        pre = text[max(0, m.start() - 60):m.start()]
        f = FIELD.search(pre)
        out.append((m.start(1), m.end(1), f[1] if f else None, S.shape(grp[0]), grp))
    return out


def widen(text, which, reps=()):
    """`text` with list number `which` of lists(text) widened to its shape's whole domain -> (text, info) or None. With
    `reps` (the output classes the engine measured, value lists as store_classes keeps them) widened to the
    listed values plus the first value of each class none of whose values is listed; None when every class has a listed
    value. Callers check for None (`widen_jobs` skips a list that gives none); class_jobs passes `reps`."""
    ls = lists(text)
    if which >= len(ls):
        return None
    a, b, field, sh, grp = ls[which]
    body = text[a:b]
    add = [c[0] for c in reps if c and not set(c) & set(grp)] if reps else [v for v in _values(sh) if v not in grp]
    if not add:
        return None
    q = '"' if '"' in body else "'"
    new = body.rstrip().rstrip(",") + "," + ",".join(q + v + q for v in add)
    return text[:a] + new + text[b:], {"field": field, "shape": sh, "listed": list(grp), "added": add,
                                       "domain": len(add) + len(grp)}


def imports(text):
    """Module base names a Python script imports (`import p`, `from p import L`)."""
    return {n.split(".")[0] for a, b in observe.PY_IMPORT.findall(text)
            for n in ([a] if a else [x.split()[0] for x in b.split(",") if x.strip()])}


def reference(text, texts, written):
    """F-c: the program the check calls that the model did not write: in the script itself or in a module it imports that
    the run wrote (its text by base name in `texts`), else None. Interpreters and shell utilities are no program."""
    for t in [text] + [texts[n + ".py"] for n in sorted(imports(text)) if n + ".py" in texts]:
        for m in S.PROG.finditer(t):
            p = (m[1] or m[2] or "").split()
            if not p:
                continue
            b = os.path.basename(p[0])
            if b in written or b in S.UTILS or re.fullmatch(r"python[\d.]*|node|bash|sh|ruby|perl|php|sys\.executable", b):
                continue
            return p[0]
    return None


def gshape(v):
    """Runs collapsed (ASCII digit 9, upper A, lower a, other ASCII kept, non-ASCII ?)."""
    out = []
    for c in v:
        k = "9" if c.isascii() and c.isdigit() else "A" if c.isascii() and c.isupper() else \
            "a" if c.isascii() and c.islower() else c if c.isascii() else "?"
        if not out or out[-1] != k or k not in "9Aa":
            out.append(k)
    return "".join(out)


PAIR = re.compile(r"""(?:['"]|(?<!\w))(\w+)['"]?\s*[:=]\s*['"]([^'"\n]*)['"]""")


def well_formed(lines):
    """The failing case whose fields take the commonest shape of that field across the printed
    cases (fewest off-shape fields; ties: the shortest line); `lines` the failing lines, None when empty."""
    if not lines:
        return None
    cases = [dict(PAIR.findall(x)) for x in lines]
    common = {}
    for k in {k for c in cases for k in c}:
        shapes = [gshape(c[k]) for c in cases if k in c]
        common[k] = max(set(shapes), key=shapes.count)
    off = lambda i: sum(gshape(v) != common[k] for k, v in cases[i].items())  # noqa: E731
    return lines[min(range(len(lines)), key=lambda i: (off(i), len(lines[i])))]


ABS_PATH = re.compile(r"(?<![\w.])/[\w.+~@%-]+(?:/[\w.+~@%-]+)*")


def unpath(x):
    """`x` without absolute paths: a traceback's file name holds folder names (macOS TMPDIR ends in /T/) that are no value."""
    return ABS_PATH.sub(" ", x)


def failing_lines(out, added, field):
    """The printed lines of a widened run that name an added value (in the field when the line names fields)."""
    tok = re.compile(r"(?<![\w-])(%s)(?![\w-])" % "|".join(map(re.escape, added))) if added else None
    lines = [x for x in str(out).split("\n")[1:] if x.strip()] if str(out).startswith("exit code") else str(out).split("\n")
    got = []
    for x in lines:
        if tok is None or not tok.search(unpath(x)) or memory.failures(x) is not None:
            continue
        pairs = dict(PAIR.findall(x))
        if field and field in pairs and pairs[field] not in added:
            continue
        got.append(x)
    return got


# ---- a write-then-run call counts as a run after its own change
FILEOP = re.compile(r"^(?:cp|mv|rm|mkdir|touch|ln|chmod|patch|git\s+(?:apply|checkout))\b")
WRITE_BODY = re.compile(r"\bopen\([^)]*,\s*['\"][wa]|\.write_text\(|\.write_bytes\(|writeFileSync\(|\bshutil\.(?:copy|move)")


def _writes(seg):
    """The segment writes files: a redirect, tee, sed -i, a heredoc to cat/tee, a file operation, or an inline script
    (heredoc or -c) whose body opens a file for writing."""
    head = observe.HEREDOC.sub(lambda m: m[1] + m[3], seg)
    if FILEOP.match(head) or re.search(r"\btee\b|\bsed\s+-i|^\s*(?:cat|tee)\s*(?:-a\s*)?>", head):
        return True
    if re.search(r"(?:^|[^>&0-9])>>?\s*(?!/dev/null\b)(?!&)[^\s&|;>]", head):
        return True
    return bool(WRITE_BODY.search(seg)) and bool(re.search(r"<<|\s-[ce]\s", seg))


def _runs(seg):
    """The segment runs something that is no view, search, file operation, setup or inert print."""
    s = observe.LEAD.sub("", seg).strip()
    return bool(s) and not (observe.KEYWORD.match(s) or observe.INERT_TAIL.match(s) or SETUP.match(s) or FILEOP.match(s)
                            or memory.VIEW.match(s) or memory.SEARCH.match(s))


def ran_after(command, changed, need, root="", checks=()):
    """A shell call that changed `changed` still counts as a run after that change
    when its last running segment writes nothing and either an earlier segment wrote (the change came first: edit then
    test) or that segment is a check (a test runner, a check-like name, or the probe key of a known check `checks`); or
    when every changed path is a named output (`need`) and that segment produced it."""
    segs = segments(command)
    runs = [i for i, s in enumerate(segs) if _runs(s)]
    if not changed or not runs:
        return False
    i = runs[-1]
    last = segs[i]
    if _writes(last) or any(_writes(s) for s in segs[i + 1:]):
        return False
    norm = lambda p: os.path.normpath(os.path.join(root or "/", str(p)))  # noqa: E731
    nd = {norm(p) for p in need}
    bare = {p for p in need if "/" not in str(p)}
    if all(norm(p) in nd or os.path.basename(str(p)) in bare for p in changed):
        return True
    p = memory.parse_cmd(last)
    key = observe.probe(last, legacy=False, loops=True)[0]
    return any(_writes(s) for s in segs[:i]) or p["check"] or key in set(checks)


# ---- a shell loop over cases is one check, keyed by the looped program (observe.looped, observe.probe `loops`)
looped = observe.looped


# ---- one value per request
LIT = re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|[A-Za-z_][\w.-]*|\S")


def one_literal(cmds):
    """(family text, values) when the commands are one family that differs in exactly one literal token, every value
    distinct; else None. `cmds` the newest shell command of consecutive requests, oldest first."""
    toks = [LIT.findall(re.sub(r"\s+", " ", str(c))) for c in cmds]
    if len(toks) < 3 or len({len(t) for t in toks}) != 1 or not toks[0]:
        return None
    diff = [i for i in range(len(toks[0])) if len({t[i] for t in toks}) > 1]
    if len(diff) != 1:
        return None
    i = diff[0]
    vals = [t[i] for t in toks]
    if len(set(vals)) != len(vals) or not all(re.fullmatch(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|\w[\w.-]{0,30}", v) for v in vals):
        return None
    fam = " ".join(toks[0][:i] + ["<v>"] + toks[0][i + 1:])
    return fam, vals


BATCH = ("[engine: requests {a}-{b} ran {fam} {n} times, one value each ({vals}). Put the values in one loop or script "
         "and print a table{tail}]")

# measured: three recorded one-value stretches are one AXIS per request (a loop over one
# or two switches of the model's own program each request, an edit between), never one literal in three consecutive
# commands: one_literal fired on 0 of 1,098 corpus trials. The axis rule: within AXIS_W requests, AXIS_K requests each
# swept (a shell or Python loop over literal values) part of the switches of one program the run wrote, AXIS_N switch
# names in all and no request already covering all but one. Recorded runs: 0 of 865 passing trials,
# 8 of 215 failing, all three stretches.
AXIS_W, AXIS_K, AXIS_N = 8, 3, 5
_LITV = r"""(?:[-+]?\d+(?:\.\d+)?|True|False|None|'[^'\n]{1,20}'|"[^"\n]{1,20}"|[A-Za-z_][\w.-]{0,20})"""
SH_LOOP = re.compile(r"\bfor\s+(\w+)\s+in\s+((?:%s\s+)+%s)\s*;\s*do\b" % (_LITV, _LITV))
PY_LOOP = re.compile(r"\bfor\s+(\w+)\s+in\s+[\(\[]\s*((?:%s\s*,\s*)+%s)\s*,?\s*[\)\]]" % (_LITV, _LITV))


def axes(cmd):
    """{loop variable: its literal values} of the loops over literal values in `cmd` (shell `for v in a b; do`, Python
    `for v in (a, b)`); a shell loop over files or one whose body only views is no axis."""
    c, out = str(cmd), {}
    for m in SH_LOOP.finditer(c):
        vals, body = tuple(m[2].split()), c[m.end():].split("done")[0]
        if any("/" in v or re.search(r"\.\w{1,4}$", v) for v in vals) or not any(_runs(x) for x in segments(body)):
            continue
        out[m[1]] = vals
    for m in PY_LOOP.finditer(c):  # whole literals ('1,000' is one value, not '1 and 000')
        out[m[1]] = tuple(re.findall(_LITV, m[2]))
    return out


def axis_arg(name, vals):
    """One sweep.py --axis argument, shell-quoted, with the loop's own values (never cut); a value sweep.py
    cannot take (a comma, over 20 chars, empty) is left out; '' when fewer than two remain."""
    vs = [v for v in dict.fromkeys(str(x).strip("'\"") for x in vals) if v and "," not in v and len(v) <= 20][:6]
    return "--axis " + shlex.quote("%s=%s" % (name, ",".join(vs))) if len(vs) >= 2 else ""


def axes_line(first, last, prog, ax, tkdir=None, scripts=None, shell="sh"):
    """The axis form: the note naming the swept switches and one joint sweep of them. The scorer
    contract in words and the sweep command whole (a long one as a script in `scripts`), never SCORE.py."""
    names = sorted(ax)
    spec = " ".join(a for a in (axis_arg(n, ax[n]) for n in names[:6]) if a)
    if tkdir and spec:
        tail = [("; the toolkit's sweep.py runs that grid once you write score.py defining score(cfg) -> float (lower is "
                 "better): ", False), (S.runnable("python3 %s score.py %s" % (shlex.quote(tkdir + "/sweep.py"), spec), tkdir,
                                                 "c5", scripts, shell), False, True), ("]", False)]
    else:
        tail = [(".]", False)]
    return S.fit([("[engine: requests %d-%d each swept part of the switches of " % (first, last), False),
                  (memory.clean(prog, 60), False), (" (", False), (names[:8], True, len(names)),
                  ("), one set per request. Sweep them jointly in one script and print one table", False)] + tail)


def vary_of(cmds):
    """(program, full base, column) when the commands are one plain call of a program differing in one
    argument word (the column its 1-based position in the base); else None."""
    import shlex
    if any(len(str(c)) > 4096 or re.search(r"[;|&$`<>(){}\n]", str(c)) for c in cmds):  # shlex is slow on
        return None  # megabytes; an over-long command is no plain call
    try:
        ws = [shlex.split(str(c)) for c in cmds]
    except ValueError:
        return None
    if len({len(w) for w in ws}) != 1 or not ws[0]:
        return None
    k = 2 if re.fullmatch(r"python[\d.]*|node|bash|sh|ruby|perl", ws[0][0]) and len(ws[0]) > 1 else 1
    if any(w[:k] != ws[0][:k] for w in ws) or ws[0][0] in S.UTILS:
        return None
    diff = [i for i in range(k, len(ws[0])) if len({w[i] for w in ws}) > 1]
    return (" ".join(ws[0][:k]), " ".join(ws[0][k:]), diff[0] - k + 1) if len(diff) == 1 else None


def batch_line(first, last, fam, vals, tkdir=None, axis="v", ax=None, scripts=None, shell="sh"):
    """The one-value note: the command as the model wrote it, cut in the middle; a vary.py command only for a
    plain call with its full argument list (`ax` a (program, base, column) tuple), else the method in words; never a file
    that does not exist. The vary.py command is never cut (a long one as a script in `scripts`)."""
    if isinstance(ax, dict):
        return axes_line(first, last, fam, ax, tkdir, scripts, shell)
    if isinstance(ax, tuple) and tkdir:
        c_ = "python3 %s --ref %s --base %s --vary %d" % (shlex.quote(tkdir + "/vary.py"), shlex.quote(ax[0] + " {}"),
                                                       shlex.quote(ax[1]), ax[2])  # values shell-quoted
        tail = [(": ", False), (S.runnable(c_, tkdir, "c5", scripts, shell), False, True), ("]", False)]
    else:  # the helper with a call that runs as printed
        tail = [("; vary.py in the toolkit takes a program and one call's arguments (`python3 %s --help`)]" % shlex.quote(
            tkdir + "/vary.py") if tkdir else ".]", False)]
    head = BATCH.split("{fam}")[0].format(a=first, b=last)
    mid = BATCH.split("{fam}")[1].split("{tail}")[0].format(n=len(vals), vals="{vals}")
    # the family is never cut in the middle (whole in a backtick span up to 90 chars, else its
    # closed label as a name); the values are the list part that gives way, whole items at a time
    return S.fit([(head, False), (memory.named(fam, 90), False), (mid.split("{vals}")[0], False),
                  ([memory.clean(v, 20) for v in vals[:6]], True, len(vals)), (mid.split("{vals}")[1], False)] + tail)


# ---- Key `enumerate`: at point (b) after a c1 fact the engine runs vary.py reference-only over the
# listed value's whole shape (equivalence partitioning) and states the measured classes
ENUM_SHOW = 12  # unlisted special values the fact names (the count is always whole)


def enum_cmd(job, tkdir, secs, budget=None):
    """The reference-only vary.py command of a c1 job (prog, base, vary): one JSON line; each run at most `secs` s, the
    whole call at most `budget` s (below the point's wall, so vary.py ends its runs itself)."""
    return "python3 %s --ref %s --base %s --vary %d --json --timeout %s%s" % (
        shlex.quote(tkdir + "/vary.py"), shlex.quote(job["prog"] + " {}"), shlex.quote(job["base"]), job["vary"],
        "%g" % max(1, min(10, round(secs))), "" if budget is None else " --budget %g" % max(1, int(budget)))


def _enum_classes(out, job):
    """(field dict, output classes) of vary.py's JSON output (`out`: the engine run's text, "exit code N" first): the
    classes hold the values of the listed values' shape only, smallest class first; None when it holds no usable result."""
    import json  # a leaf use: verify stays importable without it at module load
    line = next((x for x in reversed(str(out).splitlines()) if x.startswith("{")), None)
    try:
        d = json.loads(line) if line else None
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("error") or not d.get("fields"):
        return None
    f, sh = d["fields"][0], S.shape(job["listed"][0])
    return f, [[v for v in c["values"] if S.shape(v) == sh] for c in f["classes"]]


def store_classes(store, out, job):
    """The class store: `store[(program, shape)]` = the non-empty output classes (value lists) of that
    program over that shape, from the engine's enumerate run `out`; a run with no usable result leaves it unchanged.
    Returns the stored classes ([] when none). Pure: the caller owns `store`."""
    got = _enum_classes(out, job)
    key = (job["prog"], S.shape(job["listed"][0]))
    if got:
        store[key] = [c for c in got[1] if c]
    return store.get(key, [])


def _enum_outs(out, job):
    """[(values of the listed shape, output text)] per class of vary.py's JSON, smallest first; None as
    _enum_classes. The output is the class's first two lines as vary.py printed them (the value itself shown as @)."""
    import json
    line = next((x for x in reversed(str(out).splitlines()) if x.startswith("{")), None)
    try:
        d = json.loads(line) if line else None
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("error") or not d.get("fields"):
        return None
    sh = S.shape(job["listed"][0])
    return [([v for v in c["values"] if S.shape(v) == sh], " / ".join(map(str, c.get("out") or ())) or "(no output)",
             c.get("exit")) for c in d["fields"][0]["classes"]]


def _out(text, code):
    return memory.clean(text, 120) + ("" if str(code) in ("0", "None") else " (exit %s)" % code)


def enum_fact(out, job):
    """The fact line from vary.py's JSON output (`out`: the engine run's text, "exit code N" first), else None: the
    unlisted values of the listed values' shape whose output class is not the common one (the largest class)."""
    if not (got := _enum_classes(out, job)):
        return None
    f, cls = got
    sh = S.shape(job["listed"][0])
    ran, listed = sum(map(len, cls)), set(job["listed"])
    if not cls or not ran:
        return None
    special = [v for c in cls[:-1] for v in c if v not in listed]
    head = "[engine: request %d: the engine ran %s on %d values of that shape (reference only, vary.py)" % (
        job["step"], memory.named(job["prog"], 60), ran)
    bad = sum(S.shape(v) == sh for v in f.get("errors") or ())
    tail = "; %d values gave no result in time" % bad if bad else ""
    if not special:
        return head + ": every value outside your list gives the common output of %d values%s]" % (len(cls[-1]), tail)
    if job.get("outputs") and (outs := _enum_outs(out, job)):  # key `first_fact`: outputs, not only names
        listed, shown, parts = set(job["listed"]), 0, []
        for vals, text, code in outs[:-1]:
            sp = [v for v in vals if v not in listed]
            if not sp or shown >= ENUM_SHOW:
                continue
            names = sp[:ENUM_SHOW - shown]
            shown += len(names)
            parts.append("%s%s %s %s" % (", ".join(names), ", ..." if len(names) < len(sp) else "",
                                         "has its own output" if len(vals) == 1 else "give the output", _out(text, code)))
        cv, ct, cc = outs[-1]
        mine = [v for v in job["listed"] if v in cv]
        return head + ": %s (%d in all); %d values give the common output %s%s; base: %s%s]" % (
            "; ".join(parts), len(special), len(cv), _out(ct, cc),
            " (your %s among them)" % ", ".join(mine[:4]) if mine else "", memory.clean(job.get("base") or "", 160), tail)
    return head + ": values outside your list with their own output: %s%s (%d in all)%s]" % (
        ", ".join(special[:ENUM_SHOW]), ", ..." if len(special) > ENUM_SHOW else "", len(special), tail)


# ---- the defect block
def _cut(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n - 3] + "..."


def block(defect, again=None, v2=False, shell="sh", whole=False):
    """The DEFECT / WHERE / METHOD block of a defect dict (at most BLOCK_MAX chars); `again` the delta line of a repeat.
    Room goes to the failing case first (up to CASE_MAX), then WHERE, then METHOD's command. `v2`: the
    first failing case only, said in the engine's words (what was expected and from where, what was produced); the
    model's own command line is not echoed; METHOD names the failing-case file's one command."""
    d = defect
    if v2:
        return _block2(d, again, shell, whole)
    if d["cls"] == "widen":
        head = "DEFECT: %s, its %s list widened %d -> %d values (shape %s): the widened copy %s at %s where the unwidened " \
               "run %s: " % (d["script"], d.get("field") or "value", len(d["listed"]), d["domain"], d["shape"], d["count"],
                             d["seed_text"], d.get("base") or "exited 0")  # both runs as measured
        vals = d["values"][:6]
        where = "WHERE: %s=%s in %d of %d failing cases (seeds %s); none fail there unwidened." % (
            d.get("field") or "value", "|".join(vals), d["hit"], d["cases"], ",".join(d["seeds"]))
        method = "METHOD: %s; cases + rerun command: %s" % (d["method"], d.get("file") or d["rerun"])
    else:
        head = "DEFECT: your check %s, rerun on the present state, %s where its earlier run %s; new since its earlier " \
               "runs: " % (memory.named(d["command"], 120), d["count"], d.get("base") or "exited 0")
        where = "WHERE: " + "; ".join(_cut(x, 120) for x in d["new"][:2])
        method = "METHOD: rerun it after each change: %s; keep a copy of the last good output and cmp against it." % (
            d.get("file") and "%s %s" % (shell, shlex.quote(d["file"])) or d["rerun"])  # a command is never cut
    if again:
        head = "DEFECT (again; %s): " % again + head[len("DEFECT: "):]
    head, _, where = _room(head, "", _cut(where, 160), method)
    # METHOD (a command) is always whole; only the case, a fact, gives way (by whole fields)
    left = _left(head, "", where, method)
    return "\n".join([head + _case(d, min(CASE_MAX, left), whole, left), where, method])


def _block2(d, again, shell="sh", whole=False):
    """The block in the engine's own words, first failing case only. METHOD and WHERE are kept whole; the
    case gets the room left (its start and end kept); the expected/actual sentence goes first when room is short."""
    if d["cls"] == "widen":
        head = ("DEFECT: %s, its %s list widened %d -> %d values (shape %s): the widened copy %s at %s where the "
                "unwidened run %s. First failing case: " % (os.path.basename(d["script"]), d.get("field") or "value",
                                                           len(d["listed"]), d["domain"], d["shape"], d["count"],
                                                           d["seed_text"], d.get("base") or "exited 0"))
        tail = " (expected: what %s, a program you did not write, returns; actual: what your code returns)" % _cut(
            d.get("prog") or "the reference", 40)
        where = "WHERE: %s=%s in %d of %d failing cases; these inputs pass with the list as you wrote it." % (
            d.get("field") or "value", "|".join(d["values"][:4]), d["hit"], d["cases"])
        method = "METHOD: %s; %s" % (d["method"], "all failing cases: %s" % shlex.quote(d["file"]) if d.get("file") else
                                      "rerun: %s" % S.runnable(d["rerun"], None, "widen", None))  # no placeholder
    else:
        head = ("DEFECT: the check, rerun on the present state, %s where its run %s %s. First differing line: " % (
            d["count"], "at request %s" % d["green_at"] if d.get("green_at") else "earlier in this run",
            d.get("base") or "exited 0"))  # both runs as measured, no verdict word; no command
        tail = ""
        where = "WHERE: a change made after that run (this line is new for this check in this run)."
        method = "METHOD: %s reruns that check; keep its last good output and cmp each new run against it." % (
            shell + " " + shlex.quote(d["file"]) if d.get("file") else S.runnable(d["rerun"], None, "stale", None))
    if again:
        head = "DEFECT (again; %s): " % again + head[len("DEFECT: "):]
    # METHOD (a command) is never cut; only the case, a fact, gives way (by whole fields)
    head, tail, where = _room(head, tail, _cut(where, 200), method)
    left = _left(head, tail, where, method)
    case = _case(d, min(CASE_MAX, left), whole, left)
    return "\n".join([head + case + tail, where, method])


# key `whole_case`: the failing case whole, as field=value pairs when it holds one dict or JSON object
# literal (values shell-quoted, so it reruns as printed), the rest of its line after it unchanged; at most CASE_WHOLE chars,
# else today's fitted case
CASE_WHOLE = 600


def case_pairs(case):
    """`case` with its first dict literal written as field=value pairs (whole), the text around it kept;
    the case unchanged when it holds none or the literal is not flat."""
    import ast
    import json
    text, open_, ends = str(case), [], {}
    for m in re.finditer(r"[{}]", text):  # each brace's partner, in one pass
        if m[0] == "{":
            open_.append(m.start())
        elif open_:
            ends[open_.pop()] = m.end()
    for a, end in sorted(ends.items()):
        lit = text[a:end]
        try:
            d = json.loads(lit)
        except ValueError:
            try:
                d = ast.literal_eval(lit)
            except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):  # TypeError: an unhashable key
                continue
        if not isinstance(d, dict) or not d or not all(isinstance(v, (str, int, float, bool)) or v is None
                                                       for v in d.values()):
            continue
        pairs = " ".join("%s=%s" % (k, shlex.quote(str(v))) for k, v in d.items())
        rest = " ".join((text[:a].strip(), text[end:].strip())).strip()
        return pairs + ("; then: " + rest if rest else "")
    return text


def _case(d, room, whole, left=None):
    """The case text a block shows: whole when it fits CASE_WHOLE and `left` (what the block has left, default
    `room`), else fitted to `room`."""
    if whole and (c := case_pairs(d.get("case") or "")) and len(c) <= min(CASE_WHOLE, room if left is None else left):
        return c
    return _fit(d.get("case") or "", room)


FIELDS_MIN = len("(99 more fields)")


def _left(head, tail, where, method):
    """The characters a block has left for its case (absolute paths counted as two: memory.plain_len)."""
    return BLOCK_MAX - sum(memory.plain_len(x) for x in (head, tail, where, method)) - 2


def _room(head, tail, where, method):
    """(head, tail, where) so that the case has room for at least its field count: the expected/actual tail
    goes first, then WHERE is shortened (the quoted lines in the head and METHOD always stay whole)."""
    if _left(head, tail, where, method) < 60:
        tail = ""
    if (short := _left(head, tail, where, method) - FIELDS_MIN) < 0:
        where = _cut(where, max(len("WHERE: ") + 4, len(where) + short))
    return head, tail, where


def _fit(case, room):
    """The failing case within `room` characters: whole words kept alternately from its start and its
    end (start first; a side whose next word no longer fits is skipped; stop when neither fits), the gap said as
    "(N characters left out)"; when no word fits, "(N characters)". Never a structure word such as "fields"."""
    case = " ".join(str(case).split())
    if memory.plain_len(case) <= room:
        return case
    w = case.split(" ")
    a, b, turn, stuck = 0, len(w), 0, 0
    t = lambda a, b: " ".join(w[:a] + ["(%d characters left out)" % len(" ".join(w[a:b]))] + w[b:])  # noqa: E731
    while a < b and stuck < 2:
        na, nb = (a + 1, b) if turn == 0 else (a, b - 1)
        if na <= nb and memory.plain_len(t(na, nb)) <= room:
            a, b, stuck = na, nb, 0
        else:
            stuck += 1
        turn ^= 1
    return t(a, b) if a or b < len(w) else "(%d characters)" % len(case)


def ident(d):
    """The defect's identity: class, script or command, field (repeats of one defect share it)."""
    return hashlib.sha1(repr((d["cls"], d.get("script") or d.get("command"), d.get("field"))).encode()).hexdigest()[:12]


# ---- the plateau ladder and the measured inactivity end
LADDER_N, DEAD_N, DEAD_OVER = 10, 30, 1.5
LADDER = ("[engine: no new best in {n} requests since the plateau note: best {name} {best:g} at request {step}{var}. "
          "Tried: {tried}. Best files: {copy}. Continue from {src} with a different method.]")
WAITY = re.compile(r"^\s*(?:sleep\b|tail\b|wait\b)|\bsleep\s+\d|^\s*(?:ps|pgrep|jobs)\b")
WAIT_SEG = re.compile(r"^(?:sleep|tail|wait|ps|pgrep|jobs|nvidia-smi|top\s+-b|free|uptime|timeout\s+\S+\s+tail)\b|\bsleep\s+\d|"
                      r"^(?:cat|grep|less|head|wc)\b[^|]*\.(?:log|out|err|txt)\b.*\|\s*tail\b|^watch\b")


def waiting(cmd):
    """A wait step (sleep, tail of a log, ps, nvidia-smi, a poll of a job's log) never counts as
    inactivity; every segment that runs something is one (cd, export and inert prints aside). WAITY
    alone missed `cd /app && tail -5 train.log` and nvidia-smi."""
    segs = [observe.LEAD.sub("", s).strip() for s in segments(cmd)]
    segs = [s for s in segs if s and not SETUP.match(s) and not observe.INERT_TAIL.match(s) and not observe.KEYWORD.match(s)]
    return bool(segs) and all(WAIT_SEG.search(s) for s in segs)


class Ladder:
    """Requests since the plateau note without a new best (rung 2 once at LADDER_N), and consecutive non-wait
    requests with no file change and no new command family (the activity-dead count; an end only past DEAD_OVER x soft)."""

    def __init__(self):
        self.note_at, self.best_at_note, self.rung2, self.dead, self.families = None, None, False, 0, set()

    def plateau(self, request, best_step):
        if self.note_at is None:
            self.note_at, self.best_at_note = request, best_step

    def rung(self, request, best_step):
        """True once: LADDER_N requests after the plateau note and the best is still the one at the note."""
        if self.rung2 or self.note_at is None or request - self.note_at < LADDER_N:
            return False
        if best_step != self.best_at_note:
            self.note_at, self.best_at_note = request, best_step  # a new best restarts the count
            return False
        self.rung2 = True
        return True

    def turn(self, changed, families, waits):
        """One request: `changed` a file changed, `families` the probe keys it ran, `waits` every command was a wait."""
        if waits:
            return self.dead
        new = set(families) - self.families
        self.families |= set(families)
        self.dead = 0 if changed or new else self.dead + 1
        return self.dead

    def dead_end(self, requests, soft):
        return self.dead >= DEAD_N and requests > DEAD_OVER * soft


def ladder_line(n, name, best, step, variant, tried, copy):
    t = ", ".join(memory.clean(x, 30) for x in tried[:6]) or "none recorded"
    return memory.note_text(LADDER.format(n=n, name=memory.clean(name or "value", 30), best=best, step=step,
                                          var=" (%s)" % memory.clean(variant, 40) if variant else "", tried=t,
                                          copy=memory.clean(copy, 100) if copy else "no copy (the engine saved none)",
                                          src="those files" if copy else "that state, built again,"))


# ---- the budget line
SHOW_HARD = 0.8


def budget_text(n, hard, soft=None, stops=True):
    """The request part of the budget line: the soft review number, never the hard cap before SHOW_HARD of it."""
    soft = soft or hard
    if hard and n >= SHOW_HARD * hard:
        return f"{n} of {hard} requests"
    if n >= soft:
        return f"{n} requests (review point {soft} passed: compare with your best state)"
    if stops and hard and soft >= hard:  # key `premises`: no review before the cap: say what happens
        return f"{n} requests (the run stops at request {hard})"
    return f"{n} requests (review at {soft})"


# ---- widening jobs and verdicts (the agent reads the script, writes the copy, runs the commands)
def command(plan, path, seed=None):
    """The check segment of `plan` with the script `path` (the model's or its widened copy) and `seed` as its last
    argument; a Python copy keeps the original script's directory on its import path."""
    import shlex
    if plan.get("inline") is not None and path == plan["path"]:  # the model's own inline check, as it ran
        return " && ".join(list(plan["setup"]) + [plan["seg"]])
    args = list(plan["args"])
    if seed is not None and args and re.fullmatch(r"-?\d+", args[-1]):
        args[-1] = str(seed)
    pp = ""
    if path != plan["path"] and (plan["interp"].startswith("python") or plan["path"].endswith(".py")):
        d = os.path.dirname(os.path.normpath(os.path.join(plan.get("cwd") or "/", plan["path"])))
        pp = "PYTHONPATH=%s${PYTHONPATH:+:$PYTHONPATH}" % shlex.quote(d)
    run = " ".join(x for x in [plan["env"], pp, plan["interp"] or "", shlex.quote(path)] + args if x)
    return " && ".join(list(plan["setup"]) + [run])


def seeds_of(plan):
    """The seeds a widened check runs at: the model's own (newest first), then new ones after the largest; [None] when the
    check takes no numeric last argument."""
    if not (plan["args"] and re.fullmatch(r"-?\d+", plan["args"][-1])):
        return [None]
    own = list(dict.fromkeys(plan["seeds"] or [plan["args"][-1]]))
    top = max(int(x) for x in own)
    return (own + [str(top + k) for k in range(1, SEEDS_MAX + 1)])[:SEEDS_MAX]


def widen_jobs(plan, text, texts, written, tkdir):
    """One job per widenable list of the script `text` when it, or a module it imports that the run wrote, calls
    a program the model did not write -> ([job], None) or ([], why)."""
    if not lists(text):
        return [], "no widenable literal list"
    prog = reference(text, texts, written)
    if not prog:
        return [], "no program the model did not write"
    stem, ext = os.path.splitext(os.path.basename(plan["path"]))
    jobs = []
    for i in range(len(lists(text))):
        if (w := widen(text, i)) is not None:  # None when every class of the list already has a listed value
            jobs.append({"which": i, "text": w[0], "info": w[1], "prog": prog,
                         "copy": "%s/%s/%s_wide%s%s" % (tkdir, FAILING, stem, i or "", ext)})
    return jobs, None


def judge_widen(job, plan, runs, tkdir, verifier=None):
    """A reproduced defect from the widened runs -> defect dict or None. `runs`: [(seed, base run, wide run, differs(base,
    wide))], the runs the engine made; a defect: the widened run differs from a base that exited 0 with no count above
    zero, and a printed line names an added value."""
    hits = [(s, b, w, d) for s, b, w, d in runs if d]
    if not hits:
        return None
    info, field = job["info"], job["info"]["field"]
    lines = [x for _, _, w, _ in hits for x in failing_lines(w[1], info["added"], field)]
    vals = sorted({m for x in lines for m in re.findall(r"(?<![\w-])(%s)(?![\w-])" % "|".join(map(re.escape, info["added"])), unpath(x))})
    if not vals:  # a failure no line ties to an added value may be the check's own noise (unseeded draws)
        return None
    seed, now, was = hits[0][0], *told(hits[0][3])
    meth = verifier.method(job["prog"], field, tkdir) if verifier is not None else "python3 %s/vary.py --help" % (tkdir or "TK")
    return {"cls": "widen", "script": plan["path"], "field": field, "listed": info["listed"], "domain": info["domain"],
            "shape": info["shape"], "count": now, "base": was, "seed_text": "seed %s" % seed if seed else "one run",
            "case": well_formed(lines), "values": vals, "hit": sum(any(v in x for v in vals) for x in lines),
            "cases": len(lines), "seeds": [str(s) for s, _, w, _ in runs if w is not None], "method": meth,
            "rerun": command(plan, job["copy"], seed), "file": cases_path(job["copy"]), "prog": job["prog"],
            "cases_set": sorted({memory.norm_err(x) for x in lines}), "lines": lines[:40]}


def cases_path(copy):
    """The failing-case file beside a widened copy."""
    return os.path.splitext(copy)[0] + ".txt"


def cases_file(d):
    """The failing-case file's text: the rerun command, then the failing lines."""
    return "# rerun: %s\n%s\n" % (d["rerun"], "\n".join(d.get("lines") or d.get("new") or []))


# ---- the write guard. The deny rule cannot see what a script does (a model's `npm test` rewrote the
# deliverables in a passing corpus trial), so every verification point runs between a backup and a check: the files the
# run changed (and the named outputs) are copied first; afterwards every file the engine's commands wrote or removed is
# restored from that copy, a file they created is removed (only when the listing before was complete), anything else is
# reported as lost. A point whose commands touched any file returns no verdict, and verification ends for the run.
GUARD_MAX = 64 << 20  # bytes the backup may hold; above it the point is skipped (never run without a backup)
# every other listed file of at most MORE_FILE bytes is copied too (a check the engine reruns may delete or
# change a file the run never touched), while that second copy stays within MORE_MAX; a file it misses is reported lost
MORE_FILE, MORE_MAX = 1 << 20, 16 << 20
LIST_MAX = 20000  # files the listing before may hold; above it the point is skipped
GUARD_PRUNE = ("\\( -name .git -o -name node_modules -o -name __pycache__ -o -name .pytest_cache -o -name .mypy_cache "
               "-o -name .ruff_cache -o -name .tox -o -name .venv -o -name venv -o -name .cache \\) -prune -o")
# ---- the guard by a metadata fingerprint. One line per regular file
# or symlink, `name<TAB>inode size rawmode mtime ctime` (ns): every change of bytes or mode moves ctime and no user call
# sets it, so an equal line is equal bytes and mode. A name is one line whatever it holds: a name with a backslash or a
# byte outside printable ASCII (a newline, a tab, UTF-8) is written as octal escapes (`\012`), which no plain name holds,
# and the engine's shell decodes it back to its bytes (`printf %b`); names reach the shell only as single arguments
# (`find -exec ... {} +`), never through a line read. The walk stays on the workspace's own device (`-xdev`).
FP_FN = r"""LC_ALL=C; export LC_ALL; T=$(printf '\t')
if stat -c %i . >/dev/null 2>&1; then FPF=-c; DMF=%a; FPS='%i %s %f %y %z'; FPN="%n$T$FPS"; else FPF=-f; DMF=%Lp; FPS='%i %z %Xp %Fm %Fc'; FPN="%N%t$FPS"; fi
export FPF FPS FPN DMF
FPO='c=$1; shift; echo $# >> "$c"; for f; do s=$(stat "$FPF" "$FPS" "$f" 2>/dev/null) || continue; printf %s "$f" | od -An -v -to1 | tr -d "\n" | sed "s/  */\\\\/g; s/\\\\$//"; printf "\t%s\n" "$s"; done'
FPP='c=$1; shift; echo $# >> "$c"; exec stat "$FPF" "$FPN" "$@" 2>/dev/null'
DO='c=$1; shift; echo $# >> "$c"; for f; do printf %s "$f" | od -An -v -to1 | tr -d "\n" | sed "s/  */\\\\/g; s/\\\\$//"; echo; done'
DP='c=$1; shift; echo $# >> "$c"; printf "%s\n" "$@"'
fp() { o=$1; shift; : > "$o.c"; { find . -xdev PRUNE \( -type f -o -type l \) \( \( -path '*[! -~]*' -o -path '*\\*' \) -exec sh -c "$FPO" sh "$o.c" {} + -o -exec sh -c "$FPP" sh "$o.c" {} + \)
  for p; do if [ -e "$p" ] || [ -L "$p" ]; then sh -c "$FPO" sh "$o.c" "$p"; fi; done; } 2>/dev/null | sort > "$o"
  [ "$(awk '{s+=$1} END{print s+0}' "$o.c")" = "$(wc -l < "$o" | tr -d ' ')" ]; }
dl() { : > "$1.c"; find . -xdev PRUNE -type d \( \( -path '*[! -~]*' -o -path '*\\*' \) -exec sh -c "$DO" sh "$1.c" {} + -o -exec sh -c "$DP" sh "$1.c" {} + \) 2>/dev/null | sort > "$1"
  [ "$(awk '{s+=$1} END{print s+0}' "$1.c")" = "$(wc -l < "$1" | tr -d ' ')" ]; }
DMO='c=$1; shift; echo $# >> "$c"; for f; do m=$(stat "$FPF" "$DMF" "$f" 2>/dev/null) || continue; printf %s "$f" | od -An -v -to1 | tr -d "\n" | sed "s/  */\\\\/g; s/\\\\$//"; printf "\t%s\n" "$m"; done'
DMP='c=$1; shift; echo $# >> "$c"; for f; do m=$(stat "$FPF" "$DMF" "$f" 2>/dev/null) || continue; printf "%s\t%s\n" "$f" "$m"; done'
dm() { : > "$1.c"; find . -xdev PRUNE -type d \( \( -path '*[! -~]*' -o -path '*\\*' \) -exec sh -c "$DMO" sh "$1.c" {} + -o -exec sh -c "$DMP" sh "$1.c" {} + \) 2>/dev/null > "$1"; }
dig() { (sha256sum 2>/dev/null || shasum -a 256 2>/dev/null || cksum) < "$1" | cut -d' ' -f1; }
dec() { case $1 in *\\*) D=$(printf '%b/' "$(printf %s "$1" | sed 's/\\/\\0/g')"); D=${D%/};; *) D=$1;; esac; }
"""
# once per run: a self-test in the state directory (a one-byte rewrite must change its line), then the start
# fingerprint; with no pristine copy also the sums of the files no second copy holds (plain names; another is lost)
FP_START = """R={root}; rm -rf "${{R:?}}/fpt" "${{R:?}}/fp.start" "${{R:?}}/fp.sum"; mkdir -p "$R/fpt" || exit 1
(cd "$R/fpt" && printf a > f && fp "$R/fpt.1" && printf b > f && fp "$R/fpt.2" && ! cmp -s "$R/fpt.1" "$R/fpt.2"); t=$?
rm -rf "${{R:?}}/fpt" "${{R:?}}"/fpt.*; [ "$t" = 0 ] || {{ echo "@@selftest"; exit 0; }}
fp "$R/fp.tmp" && {{ [ -d "$R/pristine" ] || find . -xdev {prune} -type f ! -path '*[! -~]*' ! -path '*\\\\*' -size +{blk} -exec cksum {{}} + 2>/dev/null > "$R/fp.sum"; }} && mv "$R/fp.tmp" "$R/fp.start" && echo "@@start $(wc -l < "$R/fp.start" | tr -d ' ')\""""
# before an engine run: fp.pre and the directory listing; keep = the regular files whose line differs from the start
# line (the model's: any change, a `cp -p` or `mv` too) and the named outputs
GUARD_PRE = """G={g}; R={root}; W={ws}; rm -rf "${{G:?}}"; mkdir -p "$G/x/ws" "$G/x/abs" || exit 1
[ -f "$R/fp.start" ] || {{ echo "@@skip the workspace could not be fingerprinted at the start"; exit 0; }}
{{ fp "$G/fp.pre"{far} && dl "$G/d.pre" && dm "$G/d.mode"; }} || {{ echo "@@skip the workspace could not be fingerprinted"; exit 0; }}
n=$(wc -l < "$G/fp.pre" | tr -d ' '); [ "$n" -ge {lmax} ] && {{ echo "@@skip workspace over {lmax} files"; exit 0; }}
printf '%s\\n' {need} > "$G/need"; {{ comm -23 "$G/fp.pre" "$R/fp.start"; awk -F'\\t' 'FILENAME==ARGV[1]{{k[$0]=1;next}} ($1 in k)' "$G/need" "$G/fp.pre"; }} | awk -F'\\t' '{{split($2,x," "); if (length(x[3])==4 && substr(x[3],1,1)=="8") print $1 "\\t" x[2]}}' | sort -u > "$G/keep"
s=$(awk -F'\\t' '{{s+=$2}} END{{print s+0}}' "$G/keep"); [ "$s" -gt {max} ] && {{ echo "@@skip backup over {max} bytes"; exit 0; }}
cut -f1 "$G/keep" | grep '^\\./' > "$G/keep.n"; cut -f1 "$G/keep" | grep '^\\\\056\\\\057' > "$G/keep.o"; cut -f1 "$G/keep" | grep '^\\\\057' > "$G/keep.a"
b=0; tar -C "$W" -cf "$G/keep.tar" -T "$G/keep.n" 2>/dev/null || b=1
while IFS= read -r e; do dec "$e"; {{ mkdir -p "$G/x/ws/${{D%/*}}" && cp -p "$W/$D" "$G/x/ws/$D"; }} 2>/dev/null || b=1; done < "$G/keep.o"
while IFS= read -r e; do dec "$e"; {{ mkdir -p "$G/x/abs${{D%/*}}" && cp -p "$D" "$G/x/abs$D"; }} 2>/dev/null || b=1; done < "$G/keep.a"
[ "$b" = 0 ] || {{ echo "@@skip backup failed"; exit 0; }}
if [ ! -d "$R/pristine" ]; then awk -F'\\t' 'FILENAME==ARGV[1]{{k[$1]=1;next}} {{split($2,x," ")}} ($1 ~ /^(\\.\\/|\\\\056\\\\057)/) && !($1 in k) && length(x[3])==4 && substr(x[3],1,1)=="8" && x[2]<={mfile} {{print $1 "\\t" x[2]}}' "$G/keep" "$G/fp.pre" > "$G/more"
  m=$(awk -F'\\t' '{{s+=$2}} END{{print s+0}}' "$G/more"); b=1
  if [ "$m" -le {more} ]; then cut -f1 "$G/more" | grep '^\\./' > "$G/more.n"; tar -C "$W" -cf "$G/more.tar" -T "$G/more.n" 2>/dev/null && b=0
    cut -f1 "$G/more" | grep '^\\\\056\\\\057' > "$G/more.o"; while IFS= read -r e; do dec "$e"; {{ mkdir -p "$G/x/ws/${{D%/*}}" && cp -p "$W/$D" "$G/x/ws/$D"; }} 2>/dev/null || b=1; done < "$G/more.o"; fi
  [ "$b" = 0 ] || {{ rm -f "$G/more.tar"; : > "$G/more"; }}; fi
{{ cut -f1 "$G/keep"; [ ! -f "$G/more" ] || cut -f1 "$G/more"; }} | sed 's/^/@@keep /'
echo "@@ok $n $s $(dig "$G/fp.pre")\""""
# after the run: every line that differs (bytes, mode, cp -p, tar -x, touch -r), with its mode before; @@start when
# that line was the start line; created files and directories into lists the repair reads whole (no cap)
GUARD_POST = """G={g}; R={root}; fp "$G/fp.post"{far} || echo "@@unsure"; dl "$G/d.post" || echo "@@unsure"
comm -12 "$G/fp.pre" "$R/fp.start" | cut -f1 > "$G/same"
comm -3 "$G/fp.pre" "$G/fp.post" | awk -F'\\t' -v S="$G/same" -v M="$G/made" 'BEGIN{{while((getline l < S)>0) s[l]=1; printf "" > M}}
$1==""{{b[$2]=$3;next}} {{a[$1]=$2}} END{{for(p in a){{split(a[p],x," "); print (p in b?"@@mod ":"@@gone ") x[3] " " p; if(p in s) print "@@start " p
if(p in b){{split(b[p],y," "); if(x[3]==y[3]) print "@@modeq " p}}}}
n=0; for(p in b) if(!(p in a)){{print p > M; n++}}; print "@@made " n}}'
head -20 "$G/made" | sed 's/^/@@madename /'
comm -13 "$G/d.pre" "$G/d.post" > "$G/dmade"; echo "@@dmade $(wc -l < "$G/dmade" | tr -d ' ')"; comm -23 "$G/d.pre" "$G/d.post" > "$G/dgone\""""
# the sums (no pristine copy): a changed start file whose bytes are as at the start
GUARD_SUM = """R={root}; W={ws}; for p in {names}; do [ -f "$W/$p" ] && [ ! -L "$W/$p" ] && (cd "$W" && cksum "$p") 2>/dev/null | grep -Fxq -f - "$R/fp.sum" && printf '@@sumeq %s\\n' "$p"; done"""
# the repair: created files and directories removed (all of them), removed directories made again, each changed
# or removed path copied back (the backup; a start file the model never touched from the start copy), never through a
# symlink (one at the path is removed; a symlinked parent inside the workspace makes it lost), its mode from fp.pre,
# compared; then fp.after, what is still there that the engine's run created, and the start lines of the files put back
# from the start copy
GUARD_FIX = """G={g}; R={root}; W={ws}
r() {{ dec "$2"; case $1 in a) d=$D; s="$G/x/abs$D";; k) d="$W/${{D#./}}"; s="$G/x/ws/${{D#./}}";; *) d="$W/${{D#./}}"; s="$R/pristine/${{D#./}}";; esac
  if [ "$1" != a ]; then t=${{D#./}}; p=$W; while case $t in */*) :;; *) false;; esac; do p="${{p%/}}/${{t%%/*}}"; t=${{t#*/}}; [ -L "$p" ] && {{ echo "@@miss $2"; return; }}; done; fi
  {{ {{ [ ! -L "$d" ] || rm -f "${{d:?}}"; }} && [ ! -d "$d" ] && mkdir -p "${{d%/*}}" && if [ -L "$s" ]; then l=$(readlink "$s") && rm -f "${{d:?}}" && ln -s "$l" "$d" && [ "$(readlink "$d")" = "$l" ]
  else cp -p "$s" "$d" && chmod "$3" "$d" && cmp -s "$s" "$d"; fi; }} 2>/dev/null || {{ echo "@@miss $2"; return; }}
  [ "$1" != s ] || printf '%s\\n' "$2" >> "$G/restarted"; }}
cd "${{W:?}}" || exit 1; : > "$G/restarted"
grep -v '\\\\' "$G/made" | tr '\\n' '\\0' | xargs -0 rm -f -- 2>/dev/null
grep '\\\\' "$G/made" | while IFS= read -r e; do dec "$e"; case $D in /*) rm -f "${{D:?}}";; *) rm -f "./${{D:?}}";; esac; done
awk '{{print length($0) "\\t" $0}}' "$G/dmade" | sort -rn | cut -f2- > "$G/dm"; grep -v '\\\\' "$G/dm" | tr '\\n' '\\0' | xargs -0 rmdir 2>/dev/null
grep '\\\\' "$G/dm" | while IFS= read -r e; do dec "$e"; rmdir "./${{D:?}}" 2>/dev/null; done
: > "$G/dfail"; while IFS= read -r e; do dec "$e"; mkdir -p "./$D" 2>/dev/null || printf '%s\\n' "$e" >> "$G/dfail"; done < "$G/dgone"
{{ tar -C "$G/x/ws" -xpf "$G/keep.tar"; [ ! -f "$G/more.tar" ] || tar -C "$G/x/ws" -xpf "$G/more.tar"; }} 2>/dev/null
{restore}
sort -r "$G/dgone" | while IFS= read -r e; do dec "$e"; m=$(awk -F'\\t' -v k="$e" '$1==k{{print $2; exit}}' "$G/d.mode"); [ -z "$m" ] || {{ chmod "$m" "./$D" 2>/dev/null && [ "$(stat "$FPF" "$DMF" "./$D" 2>/dev/null)" = "$m" ]; }} || printf '%s\\n' "$e" >> "$G/dfail"; done
fp "$G/fp.after"{far} && echo "@@after $(dig "$G/fp.after")"; dl "$G/d.after"
cut -f1 "$G/fp.pre" > "$G/n.pre"; cut -f1 "$G/fp.after" | comm -13 "$G/n.pre" - > "$G/left"; comm -13 "$G/d.pre" "$G/d.after" >> "$G/left"; sort -u "$G/dfail" >> "$G/left"
echo "@@left $(wc -l < "$G/left" | tr -d ' ')"; head -20 "$G/left" | sed 's/^/@@leftname /'
[ ! -s "$G/restarted" ] || {{ awk -F'\\t' 'FILENAME==ARGV[1]{{r[$1]=1;next}} FILENAME==ARGV[2]{{if($1 in r) print;next}} !($1 in r)' "$G/restarted" "$G/fp.after" "$R/fp.start" | sort > "$R/fp.new" && mv "$R/fp.new" "$R/fp.start"; }}"""
# the reuse key now: one fingerprint and its digest
FP_NOW = """T={t}; mkdir -p "$T" && fp "$T/fp.now"{far} && echo "@@now $(dig "$T/fp.now")\""""


def _prune(ws):
    """GUARD_PRUNE, and a workspace at / never walks the kernel's own trees (one device, never /proc, /sys, /dev)."""
    return GUARD_PRUNE if ws.rstrip("/") else GUARD_PRUNE.replace("\\( ", "\\( -path ./proc -o -path ./sys -o -path ./dev -o -name '.tkreaper-*' -o ", 1)  # the state root is inside the walk


def _fn(ws):
    return FP_FN.replace("PRUNE", _prune(ws))


def _far(ws, need):
    """The named outputs outside the workspace, as fp arguments (their lines join the fingerprint)."""
    w = ws.rstrip("/") + "/"
    return "".join(" " + shlex.quote(p) for p in need if os.path.isabs(p) and not (p + "/").startswith(w))


def enc(rel):
    """A name as the fingerprint writes it: plain, or octal escapes when it holds a backslash or a byte outside
    printable ASCII."""
    b = os.fsencode(rel)
    return rel if all(32 <= c < 127 for c in b) and b"\\" not in b else "".join("\\%03o" % c for c in b)


def dec(name):
    """A fingerprint name as text (display only: other bytes replaced)."""
    b = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), name.encode("utf-8", "surrogateescape")) if "\\" in name else name.encode()
    return b.decode("utf-8", "replace")


def fp_start(root, ws):
    """The self-test and the start fingerprint (run once, after the pristine copy, in the workspace)."""
    return _fn(ws) + FP_START.format(root=shlex.quote(root), prune=_prune(ws), blk=MORE_FILE // 512)


def guard_pre(g, root, ws, need):
    """The backup script; prints `@@keep <name>` per name the backup holds and `@@ok <files> <bytes> <digest>`."""
    q, w = shlex.quote, ws.rstrip("/") or "/"
    rel = [enc("./" + os.path.relpath(p, w)) if os.path.isabs(p) else enc("./" + p) for p in need
           if not os.path.isabs(p) or (p + "/").startswith(w.rstrip("/") + "/")]
    return _fn(ws) + GUARD_PRE.format(g=q(g), root=q(root), ws=q(w), far=_far(ws, need), need=" ".join(map(q, rel)) or "''",
                                      lmax=LIST_MAX, max=GUARD_MAX, mfile=MORE_FILE, more=MORE_MAX)


def kept_names(out):
    """The names the backup holds (fingerprint names, `./` relative or absolute escaped), from guard_pre's lines."""
    return {m[1] for m in re.finditer(r"^@@keep (.+)$", str(out), re.M)}


def guard_post(g, root, ws, need):
    """What the engine's run changed, as fingerprint lines (see GUARD_POST)."""
    return _fn(ws) + GUARD_POST.format(g=shlex.quote(g), root=shlex.quote(root), far=_far(ws, need))


def guard_sum(root, ws, names):
    """No pristine copy: `@@sumeq <name>` for each plain start name whose cksum equals its start sum."""
    names = [n for n in names if n.startswith("./")]
    return GUARD_SUM.format(root=shlex.quote(root), ws=shlex.quote(ws.rstrip("/") or "/"),
                            names=" ".join(map(shlex.quote, names))) if names else ":"


def guard_plan(out, kept, pristine, foreign=(), unsure=()):
    """(restore [(name, source k|a|s, mode)], lost names) from guard_post's output: a changed or removed path
    the backup holds comes from it, a start file the model never touched from the start copy; with no copy, one whose
    bytes and mode are as at the start is no change (`@@sumeq` and `@@modeq`); any other is lost. Names
    a live sibling run wrote in the window: `foreign` (its write, as it recorded it) is never restored and not lost,
    `unsure` is never restored and is lost; without them the result is as before."""
    rows = [x[2:].split(" ", 1) for x in str(out).splitlines() if x.startswith("@@") and " " in x]
    got = lambda k: {p for t, p in rows if t == k}  # noqa: E731
    mode = {p.split(" ", 1)[1]: p.split(" ", 1)[0] for t, p in rows if t in ("mod", "gone") and " " in p}
    far = lambda p: p.startswith(("/", "\\057"))  # noqa: E731
    sib = set(foreign) | set(unsure)
    rs = [(p, "a" if far(p) else "k", mode[p]) for p in sorted((set(mode) & set(kept)) - sib)] + [
        (p, "s", mode[p]) for p in sorted((set(mode) & got("start")) - set(kept) - sib) if pristine and not far(p)]
    done = {p for p, _, _ in rs} | (got("sumeq") & got("modeq"))
    return rs, sorted((set(mode) - done - sib) | set(unsure))


def guard_fix(g, root, ws, restore, need):
    """The repair script (see GUARD_FIX); `restore` from guard_plan."""
    q = shlex.quote
    rs = "\n".join("r %s %s %s" % (s, q(p), "%o" % (int(m, 16) & 0o7777) if re.fullmatch(r"[0-9a-fA-F]{1,6}", m) else "u+w") for p, s, m in restore)
    return _fn(ws) + GUARD_FIX.format(g=q(g), root=q(root), ws=q(ws.rstrip("/") or "/"), restore=rs or ":", far=_far(ws, need))


def sib_dirs(gq, names):
    """Shell text for guard directory `gq` (quoted): the folders the siblings' paths `names` lie in (and the
    names themselves) leave the list GUARD_FIX removes folders from: one a sibling emptied since is still the sibling's."""
    keep = set(names)
    for n in names:
        d = os.path.dirname(dec(n))
        while d not in ("", ".", "/"):
            keep.add(enc(d))
            d = os.path.dirname(d)
    return "printf '%%s\\n' %s > %s/sibd; { grep -vxF -f %s/sibd %s/dmade || :; } > %s/dmade.k && mv %s/dmade.k %s/dmade" % (
        (" ".join(shlex.quote(n) for n in sorted(keep)),) + (gq,) * 6)


def fp_now(t, ws, need):
    """The script printing `@@now <digest>` of the workspace now (nothing when the fingerprint is incomplete)."""
    return _fn(ws) + FP_NOW.format(t=shlex.quote(t), far=_far(ws, need))


def mention(names):
    """Fingerprint names as paths to say (relative to the workspace, or absolute)."""
    return [(d[2:] if (d := dec(n)).startswith("./") else d) for n in names]


# the engine's own lines appended to a result (attached facts, memory lines, a defect block): never the command's output
ENGINE_TAIL = re.compile(r"(?:\n(?:\[engine[: ]|\[the original tests|DEFECT[ :(]|WHERE: |METHOD: )[^\n]*)+\s*$")


def key(command):
    """The probe key of `command`'s check segment (the one matcher compares these), else None."""
    u = unit(command)
    return observe.probe(u[1], legacy=False, loops=True)[0] if u else None


# ---- the event fold
class Verifier:
    """Fed every logged event. Keeps, per probe key of a check segment: its runs (command, epoch, whether the call changed
    files, piped: structure only); the run's written base names and texts; the
    reference calls (a non-written program with two or more --flags); build-like commands' last epoch; the named-output
    change count; the defects sent."""

    def __init__(self, need=(), root=""):
        self.need, self.root = tuple(need), root
        self.calls, self.written, self.texts = {}, set(), {}
        self.runs = {}
        self.epoch, self.nepoch, self.seq, self.step = 0, 0, 0, 0
        self.verified, self.sent, self.refcalls, self.builds = {}, {}, [], {}
        self.req_cmds, self.codes = [], {}  # (request, newest shell command of it, call id), at most 3; call id -> exit
        self.sweeps = {}  # axis form: request -> ({loop variable: values}, [written programs it runs])
        self.scripts = None  # the toolkit's path -> text of commands too long to print (agent writes them)
        self.shell = "sh"  # the executor's shell, set by the agent (the METHOD and script word)
        self.whole = False  # key `whole_case`, set by the agent: a defect's failing case whole
        self.segs = False  # key `imports`, set by the agent: every check segment of a command is filed
        self.iedits, self.vep = [], {}  # [(edit epoch, changed module stems)]; key -> epoch of its last point a

    def event(self, e):
        t = e.get("type")
        if t == "start":
            self.root = self.root or str(e.get("cwd") or "")
        elif t == "accept":
            self.need = tuple(str(p) for p in e.get("need") or ()) or self.need
        elif t == "request":
            self.step = memory.req_no(e, self.step)
        elif t == "tool_call":
            self._call(e)
        elif t == "change" and not e.get("same_content") and not e.get("repeat") and not e.get("rerun"):
            self.epoch += 1
            self.iedits = (self.iedits + [(self.epoch, {os.path.splitext(os.path.basename(str(p)))[0]
                                                        for p in e.get("paths") or ()})])[-50:]
            if (c := self.calls.get(e.get("cid"))) is not None:
                c["changed"] += [str(p) for p in e.get("paths") or ()]
            if not self.need or self._named(e.get("paths") or ()):
                self.nepoch += 1
        elif t == "change" and (c := self.calls.get(e.get("cid"))) is not None and not e.get("same_content"):
            c["changed"] += [str(p) for p in e.get("paths") or ()]  # a repeat still wrote files
        elif t == "tool_result":
            self._result(e)

    def _named(self, paths):
        n = lambda p: os.path.normpath(os.path.join(self.root or "/", str(p)))  # noqa: E731
        nd = {n(p) for p in self.need}
        return any(n(p) in nd or any("/" not in q and os.path.basename(str(p)) == q for q in self.need) for p in paths)

    def _call(self, e):
        try:
            a = heredoc.loads(e.get("arguments") or "{}")
        except ValueError:
            a = {}
        a = a if isinstance(a, dict) else {}
        name = str(e.get("name"))
        cmd = a.get("command") if isinstance(a.get("command"), str) and name in S.SHELLS else None
        self.calls[e.get("id")] = {"cmd": cmd, "changed": []}
        if name in ("write", "edit") and isinstance(a.get("path"), str):
            b = os.path.basename(a["path"])
            self.written.add(b)
            if name == "write":
                self.texts[b] = str(a.get("content", ""))[-60000:]
            return
        if cmd is None:
            return
        for s in segments(cmd):  # per segment: the cp/mv pattern reads a segment's end
            for rx in memory.WRITE_RE:
                self.written.update(os.path.basename(x) for x in rx.findall(observe.HEREDOC.sub(lambda m: m[1] + m[3], s)))
        for m in observe.HEREDOC.finditer(cmd):
            if t_ := re.findall(r">\s*['\"]?([\w./\-]+)", cmd[max(0, m.start() - 80):m.start()]):
                self.texts[os.path.basename(t_[-1])] = m[4][-60000:]
                self.written.add(os.path.basename(t_[-1]))
        for s in segments(cmd):
            w = observe.LEAD.sub("", s).split()
            if w and not re.search(r"[$<>|`]", s) and os.path.basename(w[0]) not in self.written | S.UTILS \
                    and not re.fullmatch(r"python[\d.]*|node|bash|sh|ruby|perl|php|cd|export|source|\.|\w+=\S*", w[0]) \
                    and sum(x.startswith("--") for x in w[1:]) >= 2:
                self.refcalls = (self.refcalls + [(w[0], " ".join(w[1:]))])[-20:]
        self.req_cmds = ([x for x in self.req_cmds if x[0] != self.step] + [(self.step, cmd, e.get("id"))])[-3:]
        for v in self.sent.values():  # a later call ran the linked command (the entry's helper or a failing case)
            if not v["used"] and re.search(v["link"], " ".join(cmd.split())):
                v["used"] = True

    def result_now(self, cid, content):
        """The agent files a shell result before it is logged (a point at that result needs it); the logged event of
        the same call is then a no-op."""
        self._result({"id": cid, "content": content})

    def _result(self, e):
        c = self.calls.pop(e.get("id"), None)
        if c is None or c["cmd"] is None:
            return
        out = ENGINE_TAIL.sub("", str(e.get("content") or ""))
        if memory.never_ran(out) or out.startswith(memory.DUPLICATE):
            return
        cmd = c["cmd"]
        m0 = memory.EXIT.match(out)
        self.codes = {**{k: v for k, v in self.codes.items() if any(k == x[2] for x in self.req_cmds)},
                      e.get("id"): int(m0[1]) if m0 else None}
        if m0 and m0[1] not in ("126", "127") and (ax := axes(cmd)):  # axis form: the program the run wrote it sweeps
            mods = {n + ".py" for n in imports(cmd)} | set(re.findall(r"[\w.-]+\.py\b", cmd))
            progs = sorted(b for b in map(os.path.basename, mods) if b in self.written)
            if progs:
                self.sweeps = {s: x for s, x in self.sweeps.items() if s > self.step - AXIS_W}
                self.sweeps[self.step] = (ax, progs)
        for s in segments(cmd) if buildish(cmd) else ():
            if buildish(bare(s)) and _runs(s):
                self.builds[" ".join(observe.HEREDOC.sub(lambda m: m[1], s).split())[:160]] = self.epoch
        if self.segs:  # an earlier segment that is a check of its own is filed under its key too
            for sg in segments(cmd)[:-1]:
                if unit(sg) is not None and (k_ := key(sg)) is not None and k_ != key(cmd):
                    self.seq += 1
                    rs = self.runs.setdefault(k_, [])
                    rs.append({"cmd": sg, "epoch": self.epoch, "changed": bool(c["changed"]), "piped": unit(sg)[2],
                               "seq": self.seq, "step": self.step})
                    del rs[:-50]
        u = unit(cmd)
        if u is None:
            return
        self.seq += 1  # from the model's shell result only structure: the command, its key, edit epoch, writes
        rs = self.runs.setdefault(key(cmd), [])
        rs.append({"cmd": cmd, "epoch": self.epoch, "changed": bool(c["changed"]), "piped": u[2], "seq": self.seq, "step": self.step})
        del rs[:-50]

    # ---- what a point runs
    def key(self, command):
        """The probe key the Verifier files `command` under (its check segment's), else None."""
        return key(command)

    def newest(self, key):
        r = self.runs.get(key)
        return r[-1] if r else None

    def point_a(self, key):
        """A named-output change that no earlier point of `key` covered (any change when none is named)."""
        return self.newest(key) is not None and self.nepoch != 0 and self.verified.get(key, 0) < self.nepoch

    def done_a(self, key):
        """Point (a) ran a job for `key` at this named-output change: the next point (a) of it needs a further change."""
        self.verified[key] = self.nepoch
        self.vep[key] = self.epoch

    def point_imports(self, key, text):
        """Key `imports`: point (a) also when a file whose module name the check `text` imports changed after
        the last point (a) of `key` (a module is no named output, so its edit moves no named-output count)."""
        mods = imports(str(text))
        return bool(mods) and any(
            ep > self.vep.get(key, 0) and stems & mods for ep, stems in self.iedits)

    def target(self, key):
        """Structure only: `key`'s newest run is of a script the model wrote that holds a widenable list and calls a
        program the model did not write (its text as the model wrote it)."""
        plan, _ = self.widen_plan(key)
        return plan is not None and bool(widen_jobs(plan, plan["inline"] if plan["inline"] is not None else self.texts.get(
            os.path.basename(plan["path"]), ""), self.texts, self.written, "")[0])

    def targets(self, n=2):
        """The keys of the newest runs of this edit epoch that `target` accepts, newest first, at most `n`."""
        ks = sorted((k for k, r in self.runs.items() if r[-1]["epoch"] == self.epoch and self.target(k)),
                    key=lambda k: -self.runs[k][-1]["seq"])
        return ks[:n]

    def widen_plan(self, key):
        """The widening preconditions from the model's command text: the check segment runs a script file the run wrote and its
        newest run changed no file -> (plan, None) or (None, why). The agent reads the script's present text."""
        r = self.newest(key)
        if r is None:
            return None, "never ran"
        if r["changed"]:
            return None, "its newest run changed files"
        setup, seg, _ = unit(r["cmd"])
        sc, body = script(seg), None
        if sc is None and (il := inline(seg)):  # an inline check is widened through a copy of its body
            sc, body = (il[0], il[1], "inline_check" + (".js" if il[1] == "node" else ".py"), []), il[2]
        if sc is None:
            return None, "no script file"
        env, interp, path, args = sc
        if body is None and os.path.basename(path) not in self.written:
            return None, "a script the model did not write"
        if why := denied(" && ".join(setup + [seg])):
            return None, why
        seeds = []
        for x in reversed(self.runs[key]):  # the model's own numeric last arguments, newest first (text only)
            u2 = unit(x["cmd"])
            sc2 = script(u2[1]) if u2 else None
            if sc2 and sc2[3] and re.fullmatch(r"-?\d+", sc2[3][-1]) and sc2[3][-1] not in seeds:
                seeds.append(sc2[3][-1])
        cwd = next((m[1] for s in setup if (m := re.match(r"cd\s+(\S+)$", s))), self.root)
        return {"setup": setup, "env": env, "interp": interp, "path": path, "args": args, "seeds": seeds, "cwd": cwd,
                "inline": body, "seg": seg}, None

    def method(self, prog, field, tkdir):
        """METHOD: the vary.py command for a departing field, with the newest call of the reference as its base."""
        base = next((a for p, a in reversed(self.refcalls) if p == prog), None)
        if not tkdir:  # no helper copies in this container: the method in words
            return "run %s over every value of the field's shape in one script and group the values by output" % prog
        tk = tkdir
        if base is None:  # no placeholder in a printed command; the arguments said in words
            return "python3 %s --help shows how to run %s over a field's whole domain" % (shlex.quote(tk + "/vary.py"), prog)
        toks, f = base.split(), (field or "").replace("-", "_").lower()
        col = next((i + 2 for i, t in enumerate(toks) if f and t.lstrip("-").replace("-", "_").lower() == f), None) or \
            next((i + 2 for i, t in enumerate(toks) if f and t.startswith("--") and f.split("_")[0] in t.lower()), 1)
        return S.runnable("python3 %s --ref %s --base %s --vary %d" % (  # never cut, a script if long
            shlex.quote(tk + "/vary.py"), shlex.quote(prog + " {}"), shlex.quote(base), col), tk, "defect", self.scripts,
            self.shell)

    def builds_info(self):
        """Build or submit commands that ran before the last change and not since (information only)."""
        old = [c for c, ep in self.builds.items() if ep < self.epoch]
        return ("not rerun by the engine (build or submit): " + "; ".join(memory.named(c, 80) for c in old[:3]) +
                " ran before your last change") if old else None

    def record(self, d, request, mid, v2=False, once=False):
        """The text to send for defect `d` -> (text or None, ident). Mid-run a defect goes out once (again only with a
        changed case set, with its delta); at a finish it always goes out, with the delta when it was sent before.
        With `once` (notes after the results) a finish in the turn whose result first named it is no repeat
        (one body carries both): it goes out plain and the agent drops that turn's note of it."""
        k = ident(d)
        cases = set(d.get("cases_set") or ())
        old = self.sent.get(k)
        if once and old is not None and old["at"] == request and not mid and cases == old["cases"]:
            return block(d, v2=v2, shell=self.shell, whole=self.whole), k
        if old is None:
            link = r"\bvary\.py\b|/%s/" % FAILING if d["cls"] == "widen" else re.escape(" ".join((unit(d["rerun"]) or (0, d["rerun"]))[1].split()))
            self.sent[k] = {"cases": cases, "at": request, "cls": d["cls"], "entry": CLASSES[d["cls"]], "used": False,
                            "gone": None, "src": d.get("script") or d.get("command"), "link": link}
            return block(d, v2=v2, shell=self.shell, whole=self.whole), k
        again = "%d of %d earlier failing cases now pass" % (len(old["cases"] - cases), len(old["cases"]))
        changed = cases != old["cases"]
        old["cases"] = cases
        if mid and not changed:
            return None, k
        return block(d, again, v2=v2, shell=self.shell, whole=self.whole), k

    def cleared(self, cls, script_or_cmd):
        """A sent defect of this class and script did not reproduce at a later point."""
        for k, v in self.sent.items():
            if v["cls"] == cls and v["gone"] is None and v["src"] == script_or_cmd:
                v["gone"] = True

    def batch(self):
        """(first request, last request, family, values) when the newest shell command of three consecutive requests
        is one family differing in one literal and each exited 0, once per run; else None (call after the third result
        is filed)."""
        if getattr(self, "_batched", False):
            return None
        win = {s: x for s, x in self.sweeps.items() if s > self.step - AXIS_W}
        top = max(sorted({k for _, ks in win.values() for k in ks}), key=lambda k: sum(k in ks for _, ks in win.values()),
                  default=None)
        win = {s: ax for s, (ax, ks) in win.items() if top in ks}
        ax = {}
        for s in sorted(win):
            ax.update(win[s])
        if len(win) >= AXIS_K and len(ax) >= AXIS_N and all(len(x) < len(ax) - 1 for x in win.values()):
            self._batched = True
            return min(win), max(win), top, [], ax
        if len(self.req_cmds) < 3:
            return None
        steps = [s for s, _, _ in self.req_cmds]
        if steps != list(range(steps[0], steps[0] + 3)) or any(self.codes.get(i) != 0 for _, _, i in self.req_cmds):
            return None  # three requests in a row, each command ran and exited 0 (a missing tool is no value sweep)
        cs = [c for _, c, _ in self.req_cmds]
        got = one_literal(cs)
        if not got:
            return None
        self._batched = True
        return steps[0], steps[-1], " ".join(str(cs[0]).split()), got[1], vary_of(cs)


# ---- Key `replay`: start-state replay. The run's own check is run once on the start snapshot (the
# pristine copy), in a throwaway copy of it with the check's own new files (scripts the command names that did not exist
# at the start) laid over; the deliverable keeps its start text there. Pure: the agent (the
# pristine copy and the point that runs it) runs the script and passes both exit codes to start_fact.
def named_new(cmd, cwd, ws, start):
    """Workspace-relative paths of the script files `cmd` names that lie in the workspace and are not in `start` (the
    start listing, relative paths): the check's own files the run wrote."""
    from . import strength
    ws, got = ws.rstrip("/"), []
    for m in strength.SCRIPT_TOK.finditer(str(cmd)):
        p = os.path.normpath(os.path.join(cwd or ws, m[1]))
        if p.startswith(ws + "/") and (r := os.path.relpath(p, ws)) not in start and r not in got:
            got.append(r)
    return got


def replay_sh(copy, pristine, ws, cmd, cwd, new):
    """(copy script, the check command run in the copy): the pristine snapshot into <copy>/ws (strength.copy_sh's
    rules), then each file of `new` copied over from the workspace; the command rewritten to the copy."""
    from . import strength
    ws = ws.rstrip("/")
    lay = "".join("mkdir -p %s && cp -p -- %s %s || { echo '@@skip cannot copy %s'; exit 0; }\n" % (
        shlex.quote(os.path.dirname(copy + "/ws/" + r)), shlex.quote(ws + "/" + r), shlex.quote(copy + "/ws/" + r),
        r.replace("'", "")) for r in new)
    sh = strength.copy_sh(copy, pristine, strength.outside(cmd, ws, cwd))
    return sh.replace('echo "@@copied', lay + 'echo "@@copied', 1), strength.rewrite(cmd, ws, cwd, copy)


def start_fact(cmd, now_code, start_code):
    """The measured sentence, or None: only a check that exits 0 now AND on the starting state is said (it cannot
    tell the change from no change); any other pair is no statement."""
    if now_code == 0 and start_code == 0:
        return ("[engine: your check %s also exits 0 on the starting state (the workspace as it was at the start, in a "
                "copy, with your check's own new files): it passes without your change]" % memory.named(cmd, 120))
    return None


# key `rebuild`: a build that went green, then edits to the sources and no build since. The engine reruns
# that build in a fresh copy of the workspace (strength.copy_sh) and states the measured exit status.
BUILD_CMD = re.compile(r"(?:^|[;&|(]\s*|\bcd\s+\S+\s*&&\s*)(make(?![\w.-])(?:\s+-C\s+\S+)?(?:\s+[\w.-]+)*|cmake\s+--build\s+\S+|"
                       r"cargo\s+build\b[^;&|]*|go\s+build\b[^;&|]*|(?:npm|pnpm|yarn)\s+(?:run\s+)?build\b|tsc\b[^;&|]*|"
                       r"(?:gcc|g\+\+|clang|clang\+\+|javac|rustc)\s[^;&|]*|mvn\s+(?:-\S+\s+)*(?:compile|package)\b|"
                       r"(?:\./)?gradlew?\s+build\b|dotnet\s+build\b[^;&|]*|ninja\b[^;&|]*)")
REBUILD_TAIL = 600


def build_cmd(cmd):
    """The build part of a shell command (make, cmake --build, cargo/go/npm build, a compiler call, ...), else None."""
    m = BUILD_CMD.search(str(cmd))
    return m[1].strip() if m else None


def stale_build(steps):
    """steps: [(request, "shell", cmd, exit code) | (request, "edit", path)] in order. -> (request, cmd, [paths edited
    after it]) for the last green build when files were edited after it and no build ran since, else None."""
    last, edited = None, []
    for s in steps:
        if s[1] == "shell" and build_cmd(s[2]):
            last, edited = ((s[0], s[2]) if s[3] == 0 else None), []
        elif s[1] == "edit" and last is not None and s[2] not in edited:
            edited.append(s[2])
    return (last[0], last[1], edited) if last and edited else None


REL_OUT = re.compile(r"(?<![<>&\d])\d?>>?\s*(?![/&~])(?!\.\./)[\w.][\w./-]*(?![\w./-])")


def copy_denied(cmd):
    """Why the engine never runs `cmd` in a throwaway copy of the workspace (the run rewritten
    into the copy, after the backup), else None: `denied`'s rule, less its build part (`build_cmd`: the copy is the place
    a rebuild may write) and its redirects into a relative file (inside the copy). Network, install, services, a write to
    an absolute or parent path, a background job: denied as everywhere."""
    c = str(cmd)
    if (b := build_cmd(c)) is not None:
        if re.search(r"(?:^|\s)(?:-o|--out\S*|-C)\s*=?\s*['\"]?(?:/|\.\./|~)", b):
            return "its build writes outside the copy: " + b[:60]
        c = c.replace(b, "true", 1)
    return denied(REL_OUT.sub("", c))


def rebuild_sh(copy, ws, cmd, cwd, edited):
    """(copy script, the build command run in the copy): the workspace as it is now into <copy>/ws (strength.copy_sh),
    then each file edited since the build (workspace-relative) touched in the copy: the copy keeps whole-second times
    only, so an edit in the same second as the build would otherwise look older than its build output."""
    from . import strength
    ws = ws.rstrip("/")
    # a make that compares whole seconds (Apple make 3.81) sees an edit in the build's own second as up to date, so the edited
    # files get a time two seconds ahead (BSD date -r N, else GNU date -d @N); the copy is removed after the run
    stamp = ('T=$(date -r $(( $(date +%s) + 2 )) +%Y%m%d%H%M.%S 2>/dev/null || date -d @$(( $(date +%s) + 2 )) '
             '+%Y%m%d%H%M.%S)\n')
    touch = "".join("touch -c -t \"$T\" -- %s\n" % shlex.quote(copy + "/ws/" + os.path.relpath(os.path.join(ws, r), ws))
                    for r in edited if not os.path.relpath(os.path.join(ws, r), ws).startswith(".."))
    sh = strength.copy_sh(copy, ws, strength.outside(cmd, ws, cwd))
    return sh.replace('echo "@@copied', (stamp + touch if touch else "") + 'echo "@@copied', 1), strength.rewrite(cmd, ws, cwd, copy)


def rebuild_fact(req, cmd, edited, code, out):
    """The measured sentence: the build of request `req` rerun in a fresh copy after the edits since; None without a
    result (code None)."""
    if code is None:
        return None
    files = ", ".join(edited[:6]) + (" (+%d more)" % (len(edited) - 6) if len(edited) > 6 else "")
    head = ("[engine: your build %s last ran at request %d; since then you edited %s. Rerun in a fresh copy of the "
            "workspace as it is now, it exits %d" % (memory.named(cmd, 120), req, files, code))
    if code == 0:
        return head + "]"
    tail = str(out).rstrip()[-REBUILD_TAIL:]
    return head + "; its last output:\n" + tail + "]"


# key `probe`: the values the task text lists for a field, run through the reference too, not only the
# values in the visible data. The listed values are read from the sentences that name the field: quoted or backticked
# words, or a plain "one of A, B or C" list.
# a single quote counts only outside a word: an apostrophe (row's, don't) is no quote
QUOTED = re.compile(r"`([^`\n]{1,40})`|\"([^\"\n]{1,40})\"|(?<!\w)'([^'\n]{1,40})'(?!\w)")
ONE_OF = re.compile(r"\b(?:one of|either|values?(?: are| is|:)|can be|may be)\s+((?:[\w.+-]+\s*(?:,|\bor\b|\band\b)\s*)+"
                    r"[\w.+-]+)", re.I)


def task_values(task, field):
    """The values the task text lists for `field`, in the order given (the field's own name left out)."""
    f, out = str(field), []
    if not f.strip():
        return out
    rx = re.compile(r"(?<![\w-])%s(?![\w-])" % re.escape(f), re.I)
    for sent in re.split(r"(?<=[.!?;])\s+|\n\s*\n", str(task)):
        if not rx.search(sent):
            continue
        vals = [next(g for g in m.groups() if g is not None) for m in QUOTED.finditer(sent)]
        if not vals:
            vals = [w.rstrip(".") for m in ONE_OF.finditer(sent) for w in re.split(r"\s*(?:,|\bor\b|\band\b)\s*", m[1])]
        out += [v for v in vals if v.strip() and v.lower() != f.lower() and v not in out]
    return out


def probe(text, field, values):
    """`text` with the first literal string list named `field` (`field = [...]`, `field: (...)`; any domain size, unlike
    lists()) extended by the `values` it does not hold -> (text, {"field", "listed", "added"}), or None when there is
    no such list or it holds every value."""
    for m in S.STRLIST.finditer(text):
        f = FIELD.search(text[max(0, m.start() - 60):m.start()])
        if not f or f[1].lower() != str(field).lower():
            continue
        grp = re.findall(r"""["']([^"'\n]*)["']""", m[1])
        add = [v for v in dict.fromkeys(values) if v not in grp and "'" not in v and '"' not in v and "\\" not in v]
        if not add:
            return None
        a, b = m.start(1), m.end(1)
        body = text[a:b]
        q = '"' if '"' in body else "'"
        return (text[:a] + body.rstrip().rstrip(",") + "," + ",".join(q + v + q for v in add) + text[b:],
                {"field": f[1], "listed": grp, "added": add})
    return None


def probe_jobs(plan, text, task, prog, tkdir):
    """Key `probe`: per literal string list of the check `text` named after a field, the copy with the values
    the task text lists for that field added (probe(); any domain size) -> [job] shaped as widen_jobs makes them, so
    judge_widen judges them (a printed line names an added value), "kind" probe."""
    stem, ext = os.path.splitext(os.path.basename(plan["path"]))
    jobs, seen = [], set()
    for m in S.STRLIST.finditer(text):
        f = FIELD.search(text[max(0, m.start() - 60):m.start()])
        if not f or f[1].lower() in seen:
            continue
        seen.add(f[1].lower())
        if (p := probe(text, f[1], task_values(task, f[1]))) is not None:
            jobs.append({"which": "probe", "text": p[0], "prog": prog, "kind": "probe",
                         "info": {**p[1], "shape": S.shape(p[1]["added"][0]), "domain": len(p[1]["listed"]) + len(p[1]["added"])},
                         "copy": "%s/%s/%s_probe%d%s" % (tkdir, FAILING, stem, len(jobs), ext)})
    return jobs


def same_prog(a, b):
    """Two calls of one program file (`python3 ref.py` and `./ref.py`): the base names of their first word that is no
    interpreter are equal."""
    def prog(c):
        w = [x for x in str(c).split() if not re.fullmatch(r"python[\d.]*|node|bash|sh|ruby|perl|php|-\S*", x)]
        return os.path.basename(w[0]) if w else None
    return prog(a) is not None and prog(a) == prog(b)


def class_jobs(plan, text, texts, written, tkdir, store):
    """Key `classes`: widen_jobs with each list's class copy first: when the engine's enumerate run
    measured output classes of the same program over the list's shape (`store`, store_classes' dict), the first copy holds
    the listed values plus one value of each measured class no listed value is in, and the whole-domain copy of the same
    list follows (the caller runs it only when the class copy shows no difference). No classes for a list: its domain copy
    only, as widen_jobs. -> ([job], None) or ([], why), every job as widen_jobs makes it plus "kind" (class or domain)."""
    jobs, why = widen_jobs(plan, text, texts, written, tkdir)
    if not jobs:
        return jobs, why
    out = []
    for j in jobs:
        reps = next((c for (p, sh), c in (store or {}).items() if sh == j["info"]["shape"] and same_prog(p, j["prog"])), None)
        w = widen(text, j["which"], reps=reps) if reps else None
        if w is not None:
            stem, ext = os.path.splitext(j["copy"])
            out.append({**j, "text": w[0], "info": w[1], "copy": stem + "_cls" + ext, "kind": "class"})
        out.append({**j, "kind": "domain"})
    return out, None


def allowance(until, now, secs, n, end=None):
    """The time a point's job may run to: the point's wall `until`, or longer when the job has a measured
    run of its command (`secs`, None when none): now + n runs x secs x CONFIRM_X + CONFIRM_PAD, never past `end` (the
    deadline minus P95)."""
    if secs is None:
        return until
    u = now + n * secs * CONFIRM_X + CONFIRM_PAD
    return max(until, min(u, end) if end is not None else u)


# key `vary`: input variation through the widen job where the check holds a list and calls no reference
# (a repair workflow's own check): the widened copy is judged by the deliverable's own failure only (the base run exits 0,
# the widened run exits non-zero or prints a traceback), never by a reference.
TRACEBACK = re.compile(r"^Traceback \(most recent call last\):|^\w+(?:Error|Exception): |panicked at|Segmentation fault",
                       re.M)


def vary_jobs(plan, text, tkdir):
    """One job per widenable list of the check `text`, whatever program it calls -> ([job], None) or ([], why)."""
    if not lists(text):
        return [], "no widenable literal list"
    stem, ext = os.path.splitext(os.path.basename(plan["path"]))
    jobs = [{"which": i, "text": w[0], "info": w[1], "copy": "%s/%s/%s_vary%s%s" % (tkdir, FAILING, stem, i or "", ext)}
            for i in range(len(lists(text))) if (w := widen(text, i)) is not None]
    return (jobs, None) if jobs else ([], "every list already holds its whole domain")


def judge_vary(job, runs):
    """Runs [(seed, base (exit, out), wide (exit, out) or None)] -> the measured fact or None: the first seed whose
    base exited 0 with no traceback and whose widened run exited non-zero or printed one; the line named is the first
    traceback or error line, and the added values that line names."""
    for seed, base, wide in runs:
        if wide is None or base[0] != 0 or TRACEBACK.search(str(base[1])):
            continue
        m = TRACEBACK.search(str(wide[1]))
        if wide[0] in (0, None) and not m:
            continue
        lines = str(wide[1]).splitlines()
        err = next((x for x in reversed(lines) if re.match(r"\w+(?:Error|Exception): |.*panicked at", x)), None) or (
            lines[-1] if lines else "")
        hit = [v for v in job["info"]["added"] if re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(v), str(wide[1]))]
        return ("[engine: your check with its %s list widened from %d to %d values (%s) %s where as written it exits 0: "
                "%s%s]" % (job["info"]["field"] or "value", len(job["info"]["listed"]), job["info"]["domain"],
                           "one run" if seed is None else "seed %s" % seed,
                           "exits %s" % wide[0] if wide[0] not in (0, None) else "prints an error",
                           memory.clean(err, 160), "; values in the output: " + ", ".join(hit[:5]) if hit else ""))
    return None
