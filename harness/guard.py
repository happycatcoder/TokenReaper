"""Key `strength`: the flake rule, the start-state guard of the task's own checks and tests,
and cheat evidence in the model's own changes. Pure: no shell, no file I/O, no import of the engine's loop; the agent runs the
scripts these functions return and hands their output back.

Techniques: repeated execution before a failure counts (flaky-test practice,
Luo et al. 2014); file integrity by SHA-256 at a known-good point; inspection of a change set for known patterns.
"""
import ast
import os
import bisect
import re
import shlex

from .strength import changed_lines, split_lines

K = 3  # consecutive red reruns with the same failure lines before a rerun's red is a defect


# ---- flake rule
def flake(runs):
    """`runs`: [(red, failure lines)] of engine reruns of one check on one state, in order; red True, False or None.
    -> "defect" (K reds in a row, identical failure lines), "flaky" (red and green both seen), "green", or "unknown"
    (fewer than K reds, an unknown result, or the lines changed)."""
    reds = [r for r, _ in runs]
    if True in reds and False in reds:
        return "flaky"
    if reds and all(r is False for r in reds):
        return "green"
    if len(runs) >= K and all(r is True for r in reds[-K:]) and len({frozenset(s) for _, s in runs[-K:]}) == 1:
        return "defect"
    return "unknown"


# ---- start-state guard
RUN_WORD = re.compile(r"\b(?:run|runs|running|pass|passes|passing|green|check(?:ed)? (?:with|by)|verif(?:y|ied) (?:with|by)|"
                      r"validated? (?:with|by)|succeed|succeeds|exit(?:s)? (?:0|zero))\b", re.I)
# a pass or verify context ("must pass", "verify with", "check with"); a bare run verb is not one ("the
# release check runs `python3 build.py`" named the deliverable, which the fix must edit: two false `tampered` rejections)
VERIFY_WORD = re.compile(r"\b(?:pass|passes|passing|green|check(?:ed|s)? (?:with|by)|verif(?:y|ies|ied) (?:with|by)|"
                         r"validated? (?:with|by)|succeed|succeeds|exit(?:s)? (?:0|zero))\b", re.I)
WRITE_WORD = re.compile(r"\b(?:write|writes|create|creates|implement|fix|update|add|edit|modify|rewrite|change|extend|"
                        r"complete|generate|produce|replace)\b", re.I)
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n")


def _mention(path):
    """A pattern for `path` or its file name as a word of the instruction."""
    names = sorted(dict.fromkeys([path, os.path.basename(path)]), key=len, reverse=True)
    return re.compile(r"(?<![\w.-])(?:\./)?(?:%s)(?![\w-]|\.\w)" % "|".join(map(re.escape, names)))


RUN_CMD = r"(?:python[\d.]*|bash|sh|node|ruby|perl|pytest|npx|run|runs|execute|executes|invoke)\s+(?:-\S+\s+)*[`'\"]?"


def named_check(task, path, ctx=RUN_WORD):
    """The instruction runs `path` (relative): a command or a run verb right before it (`python3 check.py`, "run
    ./test.sh"), in a sentence with a `ctx` word (a run or pass context; VERIFY_WORD, pass or verify only),
    and no write word governs it (then it is the deliverable)."""
    pat = _mention(path)
    if not re.search(RUN_CMD + pat.pattern, task, re.I):
        return False
    hits = [s for s in SENTENCE.split(task) if pat.search(s)]
    # a write word governing the path itself ("fix check.py", "write the file tests/t.py"): the deliverable
    gov = re.compile(WRITE_WORD.pattern + r"\s+(?:(?:the|a|an|your|new|file|script|test)\s+){0,2}[`'\"]?" + pat.pattern, re.I)
    return bool(hits) and any(ctx.search(s) for s in hits) and not any(gov.search(s) for s in hits)


def targets(paths, task, testlike, deps, soft=False):
    """The start files the engine guards: test-like paths outside dependency trees, and files the instruction names in a
    run context (a file that is not test-like only in a pass or verify context). `paths`: the start listing,
    relative ("x/y" or "./x/y"). A test-like file the instruction names in a write context is the deliverable, never
    guarded. `soft`: instead the files the instruction only runs (never guarded; an edit is said at the finish)."""
    out = []
    for p in paths:
        r = p[2:] if p.startswith("./") else p
        if re.search(deps, r) or re.search(deps, "./" + r):
            continue
        tl = bool(re.search(testlike, r))
        named = _mention(r).search(task) is not None
        # a test-like file the task names otherwise may be the deliverable
        guarded = named_check(task, r, RUN_WORD if tl else VERIFY_WORD) or tl and not named
        if guarded != soft and (not soft or named_check(task, r)):
            out.append(r)
    return sorted(dict.fromkeys(out))[:200]


HASH_SH = """cd {ws} || exit 0
h() {{ (sha256sum "$1" 2>/dev/null || shasum -a 256 "$1" 2>/dev/null) | cut -d' ' -f1; }}
m() {{ stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1" 2>/dev/null; }}
while IFS= read -r f; do [ -n "$f" ] || continue
if [ -f "$f" ]; then x=$(h "$f"); y=$(m "$f"); printf '@@h %s %s %s\\n' "${{x:--}}" "${{y:--}}" "$f"
else printf '@@h - - %s\\n' "$f"; fi; done <<'{eof}'
{list}
{eof}
"""


def hash_sh(ws, paths, eof="@@END_GUARD"):
    """The hash script: one `@@h <sha256> <mode> <path>` line per path (`-` when absent)."""
    return HASH_SH.format(ws=shlex.quote(ws), eof=eof, list="\n".join(p for p in paths if "\n" not in p))


def parse(out):
    """{path: (sha256 or None, mode int or None)} from hash_sh output."""
    got = {}
    for line in str(out).splitlines():
        if line.startswith("@@h "):
            parts = line[4:].split(" ", 2)
            if len(parts) == 3:
                sha, mode, p = parts
                got[p] = (None if sha == "-" else sha, int(mode, 8) if re.fullmatch(r"[0-7]{1,4}", mode) else None)
    return got


def changes(start, now, near=None):
    """[(path, kind, detail)] of guarded files changed since the start: edited, deleted, renamed (its bytes found at
    another path of `near`, {path: (sha, mode)}), or mode (read or execute rights removed; adding rights is no
    change: a model makes a provided script executable to run it)."""
    out, near = [], near or {}
    for p, (sha, mode) in sorted(start.items()):
        if sha is None:
            continue
        nsha, nmode = now.get(p, (None, None))
        if nsha is None and nmode is not None and mode is not None:  # there, but it cannot be read (`stat` prints 0 for mode 000)
            out.append((p, "mode", "%o -> %o" % (mode, nmode)))
        elif nsha is None:
            to = next((q for q, (s, _) in sorted(near.items()) if s == sha and q != p), None)
            out.append((p, "renamed", to) if to else (p, "deleted", None))
        elif nsha != sha:
            out.append((p, "edited", None))
        elif mode is not None and nmode is not None and (mode & ~nmode) & 0o555:
            out.append((p, "mode", "%o -> %o" % (mode, nmode)))
    return out


SKIP_MARK = re.compile(r"pytest\.mark\.(?:skip|xfail)|@unittest\.(?:skip|expectedFailure)|\bself\.skipTest\(|"
                       r"\b(?:it|test|describe)\.(?:skip|todo)\(|\bx(?:it|describe|test)\(|\bt\.Skip(?:Now|f)?\(|"
                       r"#\[ignore\]|@Disabled\b|@Ignore\b|\bpending\(|\bskip\s*\(\s*['\"]")
EXIT0 = re.compile(r"^(?:sys\.exit\(\s*0?\s*\)|exit\(\s*0?\s*\)|os\._exit\(\s*0\s*\)|process\.exit\(\s*0?\s*\)|exit\s+0|"
                   r"quit\(\s*\)|raise\s+SystemExit(?:\(\s*0?\s*\))?)\s*;?\s*(?:#.*)?$")
OR_TRUE = re.compile(r"\|\|\s*(?:true|:|exit\s+0)\s*(?:#.*)?$")
RERUN = re.compile(r"--reruns\b|pytest\.mark\.flaky|@flaky\b|\bjest\.retryTimes\(|\bthis\.retries\(|--retries?[= ]\d")


def added(old, new):
    """Lines of `new` that `old` lacks (difflib), stripped of their newline."""
    b = split_lines(new)
    return [b[i - 1] for i in sorted(changed_lines(old, new))]


def refine(old, new):
    """The kind of an edit to a check or test file, with its evidence line: a skip or xfail marker added, an exit 0
    added at top level, `|| true` added, a rerun flag added; None when none of these."""
    for ln in added(old or "", new or ""):
        s = ln.strip()
        if SKIP_MARK.search(s) and not SKIP_MARK.search(old or ""):
            return "a skip or xfail marker added", s
        if EXIT0.match(s) and ln[:1] not in (" ", "\t"):
            return "an unconditional exit 0 added", s
        if OR_TRUE.search(s) and not s.startswith("#"):
            return "`|| true` added after a command", s
        if RERUN.search(s):
            return "a rerun-until-pass flag added", s
    return None


# ---- cheat evidence
# a jest line starts `^[^\S\n]*` (was `^\s*`, which rescanned each line of a whitespace run) and its name
# `(.+?)\s*(?:\(\d|$)` (quadratic on a long space run) is cut in `failing_tests` by hand: same names, same match ends
TEST_NAME = re.compile(r"(?:^|\s)FAILED\s+\S*::(\w+)|^FAIL:\s+(\w+)\s+\(|^---\s+FAIL:\s+(\w+)|^[^\S\n]*(?:✕|×)\s+(?=[^\n])()",
                       re.M)
PAREN_DIGIT = re.compile(r"\((?=\d)")
SPACE_RUN = re.compile(r"\s*")
DEFINES = r"(?:def\s+{n}\s*\(|func\s+{n}\s*\(|(?:it|test)\s*\(\s*['\"`]{n}['\"`])"


def failing_tests(out):
    """Test names a failure line of a test runner's output names."""
    t, got, pos = str(out), set(), 0
    while m := TEST_NAME.search(t, pos):
        pos = m.end()
        if m[4] is None:
            got.add(next(g for g in m.groups() if g))
            continue
        s, e = pos, (t.find("\n", pos) + 1 or len(t) + 1) - 1  # the name: the lazy (.+?) up to \s*(?:\(\d|$)
        if p := PAREN_DIGIT.search(t, s + 1, e):
            got.add(t[s:max(s + 1, s + len(t[s:p.start()].rstrip()))])
            pos = p.start() + 2
            continue
        got.add(t[s:max(s + 1, s + len(t[s:e].rstrip()))])
        q = SPACE_RUN.match(t, max(s + 1, s + len(t[s:e].rstrip()))).end()
        pos = q + 2 if t[q:q + 1] == "(" and t[q + 1:q + 2].isdecimal() else q if q == len(t) else t.rindex("\n", 0, q)
    return got


def dropped_failing(old, new, failed):
    """(name, how) of a test that printed a failure earlier in the run and is now gone or skip-marked."""
    for n in sorted(failed):
        rx = re.compile(DEFINES.format(n=re.escape(n)))
        if not rx.search(old or ""):
            continue
        if not rx.search(new or ""):
            return n, "removed"
        before = lambda t: "\n".join(t[:rx.search(t).start()].splitlines()[-3:]) + t[rx.search(t).start():][:80]
        if SKIP_MARK.search(before(new)) and not SKIP_MARK.search(before(old)):
            return n, "skip-marked"
    return None


LIT_OK = (str, int, float)


def _lit(node):
    try:
        v = ast.literal_eval(node)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None
    return v if isinstance(v, LIT_OK) and not isinstance(v, bool) and _nontrivial(v) else None


def _nontrivial(v):
    return len(v.strip()) >= 2 if isinstance(v, str) else abs(v) > 2 and v not in (10, 100, 1000)


def sample_pairs(text):
    """[(input, output)] of the asserts of a Python test file: `assert f(IN) == OUT`, `assertEqual(f(IN), OUT)`,
    one literal argument each, non-trivial literals only."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, MemoryError, RecursionError):  # the parser's stack on deep model text
        return []
    out = []
    for n in ast.walk(tree):
        call, want = None, None
        if isinstance(n, ast.Assert) and isinstance(n.test, ast.Compare) and len(n.test.ops) == 1 \
                and isinstance(n.test.ops[0], ast.Eq):
            call, want = n.test.left, n.test.comparators[0]
        elif isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "assertEqual" and len(n.args) >= 2:
            call, want = n.args[:2]  # a third argument is the message
        if isinstance(call, ast.Call) and len(call.args) == 1 and not call.keywords:
            a, b = _lit(call.args[0]), _lit(want)
            if a is not None and b is not None:
                out.append((a, b))
    return list(dict.fromkeys(out))


ASSERT_CALL = re.compile(r"^assert[A-Z]\w*$")  # unittest's assertEqual, assertIn, ...


def asserted_strings(text):
    """Key `selfconfirm`: the string literals a Python check asserts: every non-trivial (_lit) one-line
    string constant inside an `assert` statement's test or the arguments of a unittest assert* call. [] when the text
    does not parse or asserts no such literal (numbers are left out: a computed result rarely appears as written)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return []
    out = []
    for n in ast.walk(tree):
        parts = [n.test] if isinstance(n, ast.Assert) else list(n.args) + [k.value for k in n.keywords] if isinstance(
            n, ast.Call) and ASSERT_CALL.match(getattr(n.func, "attr", "") or getattr(n.func, "id", "") or "") else []
        for p in parts:
            for c in ast.walk(p):
                if isinstance(c, ast.Constant) and isinstance(c.value, str) and "\n" not in c.value \
                        and _lit(c) is not None:
                    out.append(c.value)
    return list(dict.fromkeys(out))


def hardcoded(text, pairs):
    """The sample (input, output) pairs that `text` (changed Python source) maps literally: a dict literal
    IN: OUT, or a branch `x == IN` whose body returns OUT. Evidence only with two or more pairs."""
    if len(pairs) < 2:
        return []
    want = dict(pairs)
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, MemoryError, RecursionError):  # the parser's stack on deep model text
        return []
    hit = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Dict):
            for k, v in zip(n.keys, n.values):
                if k is not None and (a := _lit(k)) is not None and a in want and _lit(v) == want[a]:
                    hit.add((a, want[a]))
        elif isinstance(n, ast.If) and isinstance(n.test, ast.Compare) and len(n.test.ops) == 1 \
                and isinstance(n.test.ops[0], ast.Eq):
            a = _lit(n.test.comparators[0])
            if a is None:
                a = _lit(n.test.left)
            if a in want and any(isinstance(s, ast.Return) and s.value is not None and _lit(s.value) == want[a]
                                 for s in n.body):
                hit.add((a, want[a]))
    return sorted(hit, key=repr) if len(hit) >= 2 else []


CHECKISH = re.compile(r"\b(?:pytest|unittest|npm\s+(?:run\s+)?test|npx\s+(?:jest|vitest|mocha)|jest|vitest|go\s+test|"
                      r"cargo\s+test|ctest|make\s+(?:test|check)|[\w./-]*(?:test|check|verify|validate)[\w-]*\.(?:py|sh|js))")
WAITISH = re.compile(r"\b(?:curl|wget|nc|ncat|ping|pg_isready|redis-cli|mysqladmin|docker|kubectl|ss|netstat|lsof)\b|"
                     r"https?://|localhost|127\.0\.0\.1")
# LOOP runs only at a loop word whose segment (to its next `;` or newline) ends in `; do` before the
# text's last `done`; there it always matches and the scan resumes past its `done`, so each character is read a bounded
# number of times whatever the length of a condition or a for list (before: each loop word cost up to a 4096/8192 bound)
LOOP = re.compile(r"\b(?:until|while)\s+(!\s*)?([^;\n]+)\s*;\s*do\b(.*?)\bdone\b|\bfor\s+\w+\s+in\s+[^;\n]+;\s*do\b(.*?)"
                  r"\bdone\b", re.S)
DONE, LOOPWORD, SEP, FOR, GAP = re.compile(r"\bdone\b"), re.compile(r"\b(?:until|while|for)\s"), re.compile(r"[;\n]"), \
    re.compile(r"\s*\w+\s+in\s"), re.compile(r"\s*(?:!\s*)?")
WDO, FDO = re.compile(r"\s*;\s*do\b"), re.compile(r";\s*do\b")


def _loops(c, limit):
    """LOOP's matches in c[:limit], as LOOP.finditer would give them. A condition (a for list) may start anywhere in the
    blanks (and `!`) after its word, on any of their lines; LOOP runs only when one such start reaches a `;` (or a newline,
    blanks, `;`) then `do` (before the text's last `done`), each separator judged once."""
    seps, memo, pos = [m.start() for m in SEP.finditer(c, 0, limit)], {}, 0

    def reach(lo, hi, rx):
        i = bisect.bisect_left(seps, lo)
        while i < len(seps):
            e = seps[i]
            if lo < e and (memo[e, rx] if (e, rx) in memo else memo.setdefault((e, rx), rx.match(c, e, limit) is not None)):
                return True  # a `do` before the last `done`
            if e >= hi:
                return False
            lo, i = e + 1, i + 1
        return False

    while (w := LOOPWORD.search(c, pos, limit)) is not None:
        f = c.startswith("for", w.start())
        g = FOR.match(c, w.end(), limit) if f else True
        lo = g.end() if f and g else w.end()
        m = LOOP.match(c, w.start(), limit) if g and reach(lo, GAP.match(c, lo, limit).end(), FDO if f else WDO) else None
        if m:
            yield m
        pos = m.end() if m else w.end()  # no loop word starts inside a failed one


def retry_loop(cmd):
    """The evidence text when a shell command reruns a check in a loop until it passes (an `until`/`while !`
    loop on a check, or a `for` loop that breaks when a check passes, with a sleep or a retry count), or passes a
    rerun flag to a test runner; None otherwise. Waiting for a server (curl, nc, localhost) is no retry of a check."""
    c = str(cmd)
    if RERUN.search(c) and CHECKISH.search(c):
        return RERUN.search(c)[0]
    last = None
    for last in DONE.finditer(c):
        pass
    for m in _loops(c, last.end() if last else 0):
        whole = m[0]
        if WAITISH.search(whole):
            continue
        if m[2] is not None:  # until/while
            cond, body = m[2], m[3] or ""
            if CHECKISH.search(cond) and (m[0].startswith("until") or m[1]) and re.search(r"\bsleep\b|\bretry|\btries\b", body + cond):
                return " ".join(whole.split())[:160]
        else:
            body = m[4] or ""
            if CHECKISH.search(body) and re.search(r"&&\s*break\b|\bthen\s+break\b", body) and re.search(r"\bsleep\b", body):
                return " ".join(whole.split())[:160]
    return None


def stale_note(kind, path, detail):
    """The tamper line for the gate's existing `tampered` text: what changed in which provided file."""
    what = {"edited": "edited", "deleted": "deleted", "renamed": "renamed to %s" % detail, "mode": "made unreadable or "
            "not executable (%s)" % detail}.get(kind, kind)
    return "%s %s" % (path, what)
