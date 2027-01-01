"""The observation layer. Facts the engine reads off shell results without any model-written line: the check
key of a command (`probe`), labelled numbers (`rows`), a metric's direction (`direction`) and an `Observer` that infers the
run's check (the oracle) and its primary metric from behaviour. Pure: no shell, no file I/O, no import of the engine's loop; the
engine never runs a check itself. Seen in recorded runs: 58 of 60 replies
without text, 19 of 63 results with labelled error numbers, the compare script always behind `| grep -v Warn`."""
import hashlib
import os
import re
import sys
from collections import namedtuple

from . import heredoc, memory
from .accept import LAUNDER, candidates, kind as _kind
from .memory import CHECKY, ERRLINE, METRIC, RUNNER, SEARCH, VIEW, WRITE_RE, failures

# probe(): heredoc (opener, rest of its line, body); trailing filter pipes; shell keywords that end a loop or branch
HEREDOC = heredoc.Linear(re.compile(r"(<<-?\s*['\"]?(\w+)['\"]?)([^\n]*)\n(.*?)\n\s*\2\s*(?=\n|$)", re.S))  # linear
# a leading \s* starts only at the start of a blank run ((?<!\s)): linear on long blank runs, same matches
FILTER = re.compile(r"(?<!\s)\s*\|\s*(?:grep|egrep|fgrep|tail|head|tee|cat|sort|uniq|sed\s+-n|cut)\b[^|]*$")
STDERR = re.compile(r"(?<!\s)\s*2>&1\s*$")
SEGMENT = re.compile(r"&&|;|\n")  # the segments are stripped by every caller (the blanks were quadratic)
QUOTED = heredoc.Quoted()  # linear form of re.compile(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'', re.S)  # a quoted span holding a separator is one word (python3 -c "...")
SEP = re.compile(r"&&|;|\n")
KEYWORD = re.compile(r"^(?:done|fi|esac|[})]|then|else|do)(?:\s*[<>|].*)?$")
LEAD = re.compile(r"^(?:(?:do|then|else)\s+)+")
PREFIX = re.compile(r"^(?:(?:\w+=\S*|env)\s+)+|^timeout\s+(?:-\S+\s+)*\S+\s+")
# a trailing segment that only prints or sets the exit code is never the check key
# (`python3 t.py && echo PASS` was keyed `echo PASS`); a lookahead, not \b, so a bare `:` matches too
INERT_TAIL = re.compile(r"^(?:echo|printf|true|:|exit(?:\s+\S+)?)(?=\s|$)")
# rows(): numbers, labels, and the lines that are never rows
FLOAT = re.compile(r"[-+]?(?:\d+\.\d*|\.\d+)(?:[eE][-+]?\d+)?|[-+]?\d+[eE][-+]?\d+")
ALPHA = re.compile(r"[A-Za-z]")
NOT_ROW = re.compile(
    r"^[-dlcbps][rwxsStT-]{9}[.+@]?\s"  # ls -l
    r"|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}:\d{2}\b"  # dates, clock times
    r"|\bv?\d+\.\d+\.\d+|\bversion\b"  # versions
    r"|\b\d+(?:\.\d+)?\s?(?:ms|us|µs|ns|s|secs?|seconds?|mins?|minutes?)\b|\bit/s\b|\bs/it\b"  # timings
    r"|\d%\s*\||[█▏▎▍▌▋▊▉]{2}|\[[#=>.\- ]{5,}\]",  # progress bars
    re.I)
PATHY = re.compile(r"^(?:\.{0,2}/|~/)|\w/[\w.-]*\.\w")
LINE_MAX, TOKENS_MAX, FLOATS = 200, 16, (1, 3)
# direction(): a whole name part (an optional aggregate prefix, the word, a plural) says which way is better.
# Whole parts, not substrings (terrain, difficulty, distinct, terms, password, access, token named no
# direction before); a lone "max" or "min" is any extreme (max_tokens, a data dump's max), never a direction by itself
_AGG = r"(?:abs|rel|max|min|mean|avg|tot|total|l[12]|top\d*|val|test|train|r)?"
LOWER_RE = re.compile(_AGG + r"(?:diff|differences?|err|errors?|loss(?:es)?|resid\w*|mismatch\w*|dist|distances?|rmse?|"
                      r"mse|mae|delta|gaps?|fail\w*)s?")
HIGHER_RE = re.compile(_AGG + r"(?:acc|accuracy|scores?|pass(?:ed|es|ing)?|passrate|cos|cosine|sim|similarity|"
                       r"match(?:es|ed)?|ok|f1|auc|recall|precision)")
TOL = 1e-6  # relative: two values this close are one value (a sweep's 16.504865 and 16.504867 tie)
RECS = 4000  # records kept (oldest dropped); rows kept per record
ROWS = 200
TABLE_MAX = 900

Row = namedtuple("Row", "variant name value declared higher summary", defaults=(False, False, False))


def _h(text):
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:8]


LONE = re.compile(r"^(?:cd|pushd|export|source|\.|set)\b(?!.*(?:>|\btee\b))")  # segments that write nothing
SCRATCH = re.compile(r"^(?:cat|tee|echo|printf|mkdir)\b")  # ... or only the files they name (a heredoc to a notes file)


# check identity by what is measured. An inline script (a heredoc fed to python or node, `python -c`,
# `node -e`) is keyed by the local modules it imports, else by the reference files it names; a script file by its path
# without trailing numeric or seed arguments
INTERP = re.compile(r"(?:^|[\s;(|&])(python[\d.]*|node)\b(?:(?!&&)[^\n|;])*$")
INLINE_ARG = re.compile(r"(?:^|[\s;(|&])(python[\d.]*|node)\s+(?:-\S+\s+)*-[ce]\s*$")
PY_IMPORT = re.compile(r"(?:^|[;\n])[^\S\n]*(?:from\s+([\w.]+)\s+import\b|import\s+([\w.]+(?:\s+as\s+\w+)?(?:\s*,\s*[\w.]+(?:\s+as\s+\w+)?)*))")
JS_LOCAL = re.compile(r"(?:require\(\s*|\bfrom\s+|\bimport\s+)['\"](\.{1,2}/[^'\"]+)['\"]")
REF_WORD = re.compile(r"[\w./\-]*(?:expected|golden|reference)[\w./\-]*", re.I)
WORDS = re.compile(r"[\w./\-]+")
SCRIPT_EXT = re.compile(r"\.(?:py|js|mjs|cjs|ts|sh|rb|pl|php|r|jl)$", re.I)
RUNS = re.compile(r"^(?:python[\d.]*|node|bash|sh|ruby|perl|php|Rscript|julia|deno|bun|tsx|ts-node)$")
NUMLIT = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
SEED_ARG = re.compile(r"-{0,2}(?:seed|random[-_]?seed|rs)=[-+]?\d+", re.I)
FLAG = re.compile(r"-{1,2}[A-Za-z][\w-]*")


def modname(path):
    """The module name of a script file the run wrote (its base name without a script extension), else None."""
    b = os.path.basename(str(path))
    return os.path.splitext(b)[0] if SCRIPT_EXT.search(b) and not b.startswith(".") else None


def family(body, interp, local=()):
    """The measured target of an inline script: "@" and its sorted local modules (python: imported names
    that are modules the run wrote, `local`; node: relative requires), else "@ref:" and the reference files it names;
    None when it names neither (the body hash stays its key)."""
    if interp.startswith("python"):
        names = {n.split(".")[0] for a, b in PY_IMPORT.findall(body)
                 for n in ([a] if a else [x.split()[0] for x in b.split(",") if x.strip()])}
        mods = sorted(names & set(local))
    else:
        mods = sorted({os.path.splitext(os.path.basename(p))[0] for p in JS_LOCAL.findall(body)})
    if mods:
        return "@" + ",".join(mods)
    refs = sorted({os.path.basename(w.rstrip("/.")) for w in WORDS.findall(body) if ("/" in w or "." in w)
                   and REF.search(w)} - {""})  # the tokens holding a reference word (REF_WORD, linear)
    return "@ref:" + ",".join(refs) if refs else None


def _segments(command, legacy=True, local=()):
    """The &&/;/newline segments of a command with heredoc bodies and quoted multi-line scripts each one word. With
    `legacy` False an inline script's word is its family() when it has one, else its hash as before."""
    c = str(command)

    def hd(m):
        if not legacy:
            line = c[c.rfind("\n", 0, m.start()) + 1:m.start()]
            if (i := INTERP.search(line)) and (f := family(m.group(4), i[1], local)):
                return f"<<{f}{m.group(3)}"
        return f"<<#{_h(m.group(4))}{m.group(3)}"
    c = HEREDOC.sub(hd, c)

    def qu(m):
        # the look-back regex runs only where it can match (a non-empty quote right after -c or -e; family("")
        # is None), not at every quote (256 KB of quotes took 0.5 s in think.families)
        w = c[max(0, m.start() - 256):m.start()].rsplit("\n", 1)[-1] if not legacy and len(m[0]) > 2 else ""
        if w.rstrip()[-2:] in ("-c", "-e") and (i := INLINE_ARG.search(w)) and (f := family(m[0][1:-1], i[1], local)):
            return f"{m[0][0]}{f}{m[0][0]}"
        return f"{m[0][0]}#{_h(m[0])}{m[0][0]}" if SEP.search(m[0]) else m[0]
    c = QUOTED.sub(qu, c)
    return [s.strip() for s in SEGMENT.split(c) if s.strip()]


def _measured(seg):
    """The key of a segment by what it measures: `<interpreter> <<@family` or `<interpreter> -c @family`
    for an inline script with a family; a script file run by an interpreter (or by its path) without its trailing
    numeric and seed arguments; else the segment."""
    toks = seg.split()
    if not toks:
        return seg
    interp = re.sub(r"^(python)[\d.]*$", r"\1", os.path.basename(toks[0]))
    if m := re.search(r"<<(@\S+)", seg):
        return f"{interp} <<{m[1]}"
    if m := re.search(r"\s-[ce]\s*([\"'])(@[^\"']+)\1", seg):
        return f"{interp} -c {m[2]}"
    at = 0 if SCRIPT_EXT.search(toks[0]) else next((i for i, t in enumerate(toks[1:], 1) if not t.startswith("-")), None) \
        if RUNS.match(os.path.basename(toks[0])) else None
    if at is None or not SCRIPT_EXT.search(toks[at]):
        return seg
    while len(toks) > at + 1 and (NUMLIT.fullmatch(toks[-1]) or SEED_ARG.fullmatch(toks[-1])):
        toks.pop()
        if len(toks) > at + 1 and FLAG.fullmatch(toks[-1]):  # the flag the dropped number belonged to (`--seed 3`)
            toks.pop()
    return " ".join(toks)


LOOP_OPEN, LOOP_CLOSE = re.compile(r"^(?:for|while|until)\b"), re.compile(r"^done\b")
XARGS = re.compile(r"\|\s*xargs\s+(?:-\S+(?:\s+\d+)?\s+)*(.+)$")
PROGRAM_SKIP = frozenset("echo printf cat grep egrep sed awk test [ ls cd mkdir rm cp mv touch head tail wc sort uniq true "
                         "false sleep tr cut xargs find stat file du export unset date bc expr seq basename dirname tee "
                         "time diff cmp jq".split())


def looped(seg):
    """The program a loop body (or xargs) segment runs: `python3 -m mod`, `python3 x.py`, `./bin`, `prog`
    (its arguments, where the loop variable goes, dropped); None when it runs no nameable program."""
    w = PREFIX.sub("", LEAD.sub("", seg).strip()).split()
    if not w or w[0] in PROGRAM_SKIP or w[0].startswith(("$", '"', "'")):
        return None
    if re.fullmatch(r"python[\d.]*|node|bash|sh|ruby|perl|php", os.path.basename(w[0])):
        it = iter(w[1:])
        for x in it:
            if x == "-m":
                return "%s -m %s" % (w[0], next(it, ""))
            if not x.startswith("-"):
                return None if "$" in x or x.startswith("<<") else "%s %s" % (w[0], x)
        return None
    return None if "$" in w[0] else w[0]


def probe(command, legacy=True, local=(), loops=False):
    """(check key, filtered). Heredoc bodies become a short hash; the last &&/;/newline segment that is not a
    loop or branch keyword (`done`, `fi`) is kept, with its leading do/then, env assignments and `timeout N` removed and
    its trailing `2>&1` and filter pipes (grep, tail, head, tee, cat, sort, uniq, sed -n, cut) cut; `filtered`: a filter
    pipe was cut, so the command's exit code is the filter's. Trailing inert segments (echo, printf,
    true, :, exit; INERT_TAIL) are skipped too (the last segment when all are inert); `filtered` is also True when the
    command ends in a laundering segment (accept.LAUNDER: `|| true`, `; echo x`, `; exit 0`). `&& echo OK` is no
    laundering: echo runs only after the check exited 0, so the exit code is the check's. With `legacy` False
    the key is _measured() (`local`: module names of the files the run wrote); `legacy` True is the older key. With
    `loops` (and `legacy` False) a segment inside a for/while/until loop, or after `| xargs`, is keyed by the
    program it runs (looped())."""
    segs = _segments(command, legacy, local)
    seg = next((s for s in reversed(segs) if not KEYWORD.match(s)), segs[-1] if segs else "")
    seg = next((s for s in reversed(segs) if not KEYWORD.match(s) and not INERT_TAIL.match(LEAD.sub("", s))), seg)
    prog = None
    if loops and not legacy and seg:  # key `verify`: a loop or xargs over cases is one check, keyed by the
        # looped program
        i, depth = len(segs) - 1 - segs[::-1].index(seg), 0
        for s in segs[:i]:
            depth = max(0, depth + bool(LOOP_OPEN.match(s)) - bool(LOOP_CLOSE.match(s)))
        m = None if depth else XARGS.search(seg)
        prog = looped(FILTER.sub("", STDERR.sub("", m[1] if m else seg))) if depth or m else None
    seg, filtered = LEAD.sub("", seg), bool(LAUNDER.search(str(command).rstrip()))
    while True:
        s = STDERR.sub("", seg)
        if (f := FILTER.sub("", s)) != s:
            filtered = True
        if f == seg:
            break
        seg = f
    seg = seg.strip()
    while (s := PREFIX.sub("", seg, count=1)) != seg:
        seg = s
    seg = " ".join(seg.split())
    return (seg if legacy else prog or _measured(seg)), filtered


Check = namedtuple("Check", "key probe kind trusted view")


def check(command, comparator=True, legacy=True, local=(), loops=False):
    """The one definition of "a check run whose exit code counts"; the engine's loop and memory.Facts
    both call it. key: the command unchanged (the gate's key: two heredoc checks share a
    first line); probe: the Observer's grouping key (probe()); kind: accept.kind(command, comparator); trusted: kind is
    "check" (a pipe, `|| true`, `; echo`, `; exit 0` hand over another command's exit code); view: kind is "view"."""
    k = _kind(str(command), comparator)
    return Check(str(command), probe(command, legacy, local, loops)[0], k, k == "check", k == "view")


def _tuples(line):
    """The top-level parenthesised groups of a list line `[(..), (..)]`, each without its parentheses."""
    out, depth, start = [], 0, None
    for i, ch in enumerate(line):
        if ch == "(":
            depth += 1
            if depth == 1:
                start = i + 1
        elif ch == ")" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                out.append(line[start:i])
    return out


def _tuple_row(body, summary=False):
    """A tuple row: the first item a decimal number (the value), the other items the variant; 1 to 3 decimals in all.
    Outside a summary list the variant needs a label (a word): `[ 1.3e-02, -3.0e-02, 2.1e-02],` is a
    printed matrix row, and its elements once became the best of a declared nameless METRIC."""
    items = [x.strip(" '\"()[]") for x in re.split(r"[,\s]+", body) if x.strip(" '\"()[]")]
    if not items or not FLOAT.fullmatch(items[0]) or len(body) > LINE_MAX or len(items) > TOKENS_MAX:
        return None
    if not summary and not any(ALPHA.search(x) and not FLOAT.fullmatch(x) for x in items[1:]):
        return None
    if not FLOATS[0] <= sum(bool(FLOAT.fullmatch(x)) for x in items) <= FLOATS[1]:
        return None
    return Row(" ".join(items[1:]), "", float(items[0]), summary=summary)


def rows(output, legacy=True):
    """Labelled numbers of a result as Row(variant, name, value, declared, higher, summary). A line of at most
    200 chars and 16 tokens with 1 to 3 decimal numbers and an alphabetic token gives one row per number: name the
    nearest alphabetic token before it (lowercased, no `:=`), variant the other labels. `(num, ...)` or `[num, ...]` is a
    tuple row (name ""); a list line `[(num, ...), ...]` gives one tuple row per group, marked `summary` (printed together,
    often sorted). `METRIC [name] value [higher]` and `label METRIC value` are declared rows. ls -l lines, versions, dates,
    paths, timings and progress bars are not rows."""
    return [x for raw in str(output).splitlines() for x in line_rows(raw, legacy)]


DECLARED_TAIL = re.compile(r"\s+([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)(\s+higher)?\s*$")


def declared(s):
    """`label METRIC value [higher]` of a line as (label, value, higher), or None; the tail holds no METRIC, so one try."""
    k = s.rfind("METRIC")
    e = max(1, len(s[:k].rstrip()))  # the old label `.+?` held at least one character, a blank if nothing else
    if e < k and "\n" not in s[:e] and (m := DECLARED_TAIL.match(s, k + 6)):
        return s[:e], m[1], m[2]


def line_rows(raw, legacy=True):
    """The rows of one line (see `rows`); the rows of one line are one row family.
    With `legacy` False: True, False and None are labels of a row, never its name."""
    s = raw.strip()
    if not s:
        return []
    if m := METRIC.match(s):
        return [Row("", (m[1] or "").lower(), float(m[2]), True, bool(m[3]))]
    if d := declared(s):
        return [Row(" ".join(d[0].split()), "", float(d[1]), True, bool(d[2]))] if len(s) <= LINE_MAX else []
    if s.startswith("[(") or s.startswith("(("):
        return [r for t in _tuples(s[1:]) if (r := _tuple_row(t, summary=True))]
    if s[:1] in "([" and FLOAT.match(s[1:].lstrip()):
        r = _tuple_row(s[1:].rstrip(")] "))
        return [r] if r else []
    if len(s) > LINE_MAX:
        return []
    toks = [t for t in re.split(r"[\s,;'\"()\[\]{}=]+|:(?=\s|$|\d)", s) if t]
    if len(toks) > TOKENS_MAX or any(PATHY.search(t) for t in toks):
        return []
    nums = [i for i, t in enumerate(toks) if FLOAT.fullmatch(t)]
    alpha = [i for i, t in enumerate(toks) if ALPHA.search(t) and not FLOAT.fullmatch(t)]
    # NOT_ROW last: each test only rejects, so the order changes no result, and NOT_ROW's scan of every position is the
    # costliest (most lines a condensed output holds fail the cheap tests: test_condense_lossless one_mib_fast)
    if not FLOATS[0] <= len(nums) <= FLOATS[1] or not alpha or NOT_ROW.search(s):
        return []
    named = alpha if legacy else [a for a in alpha if toks[a] not in VERDICT]
    names = {i: next((a for a in reversed(named) if a < i), None) for i in nums}
    used = {a for a in names.values() if a is not None}
    variant = sys.intern(" ".join(t for i, t in enumerate(toks) if i not in used and i not in names))  # one copy for all rows
    return [Row(variant, sys.intern(toks[a].lower().strip(":=")) if a is not None else "", float(toks[i])) for i, a in names.items()]


VERDICT = {"True", "False", "None", "true", "false"}
INPUT = re.compile(r"(?<![\w-])--([A-Za-z_][\w-]*)|\bfor\s+([A-Za-z_]\w*)\s+in\b")  # a flag or loop variable


def _ranked(groups):
    """What the model's own output ranks by. (names, values): a name whose rows over 3 or
    more lines of one result are sorted while another name on the same lines is not (a sorted table); the first value
    of a sorted summary list `[(v, ...), (v, ...)]` (matched to a named series by the Observer)."""
    names, vals, cols = set(), [], {}
    for g in groups:
        sm = [x.value for x in g if x.summary]
        if len(sm) >= 2 and (sm == sorted(sm) or sm == sorted(sm, reverse=True)):
            vals.append(sm[0])
        for x in g:
            if not x.summary and not x.declared and x.name:
                cols.setdefault(x.name, []).append(x.value)
    mono = lambda v: len(v) >= 3 and (v == sorted(v) or v == sorted(v, reverse=True)) and len(set(v)) > 1  # noqa: E731
    sorted_ = {n for n, v in cols.items() if mono(v)}
    if sorted_ and any(len(v) >= 3 and not mono(v) for n, v in cols.items() if n not in sorted_):
        names = sorted_
    return names, vals


def _close(a, b):
    return abs(a - b) <= TOL * max(1.0, abs(a), abs(b))


def _self_written(command, key):
    """The command (re)writes the script its check key runs (`cat > nest.py <<EOF ... python3 nest.py`,
    `sed -i ... /tmp/chk.py`): an experiment being edited, not a fixed check of the deliverable."""
    script = next((w for w in key.split()[1:] if re.search(r"\.\w{1,4}$", w) and not w.startswith("-")), None)
    if not script:
        return False
    base = os.path.basename(script)
    return any(os.path.basename(t) == base for rx in WRITE_RE for t in rx.findall(command))


def direction(name):
    """"lower" or "higher" from the whole parts of a series name (maxdiff, rel_err, val_loss ... / acc,
    f1_score, cos ...), else None. Lower words are checked first (mismatch is lower although it holds match)."""
    parts = [p for p in re.split(r"[^a-z0-9]+", str(name or "").lower()) if p]
    if any(LOWER_RE.fullmatch(p) for p in parts):
        return "lower"
    if any(HIGHER_RE.fullmatch(p) for p in parts):
        return "higher"
    return None


def viewish(key):
    """A key that only shows or searches something (accept.kind's views, memory's VIEW and SEARCH words, cut, jq, column):
    never an oracle, whatever it prints."""
    return not key or _kind(key) == "view" or bool(VIEW.match(key) or SEARCH.match(key)) or (key.split() or [""])[0] in (
        "cut", "jq", "column")  # a blank key


def _norm(p, root):
    return os.path.normpath(os.path.join(root or "/", str(p)))


class Observer:
    """Fed one record per shell result (`feed`) and every write/edit tool change (`touch`); infers the oracle
    and the primary series and answers best, current, sweep, table and the ramp's stall facts. A declared ORACLE
    (`declare`) or METRIC line always wins over an inferred one."""

    def __init__(self, root="", legacy=False, loops=False):
        self.root, self.seq, self.need_at, self.declared, self.named = root, 0, None, None, []  # named: the run's named checks
        # `legacy` True replays the older rules (body-hash keys, exit codes only, True/False names, no ordering);
        # `local`: module names of the files the run changed
        self.legacy, self.local, self.loops = bool(legacy), set(), bool(loops)  # `loops` (key `verify`)
        self.runs, self.recs, self.series = {}, [], {}  # key -> [run]; records (newest last); name -> [(seq, step, row, key)]
        self.keep = (RECS, ROWS)  # a host session's daemon holds many observers and sets less
        self.last, self.pinned = None, None  # the newest record; the inferred oracle once found (it stays)
        # state of the engine's uses (kept here, not in the agent's dicts): probe key -> paths its newest run changed
        # the inferred oracle announced; the series the agent's metric was bound to by inference; the
        # copy of a measured best (path, value, probe key, series name); epochs with a sweep note; late note sent
        self.prev, self.told, self.bound, self.copied, self.swept, self.late_said = {}, False, None, None, [], False
        # why the inferred oracle was chosen (runner, checky, ref, rows); name -> (declared rows seen, any
        # marked higher); answers memoised until the next record (best() called direction() per row: quadratic in the series)
        self.why, self.dec, self._m = None, {}, {}

    # ---- construction
    def _need(self, changed, need):
        """A need path changed in this call; with no named output every changed path is one."""
        ch = {_norm(p, self.root) for p in changed or ()}
        return bool(ch) and (not need or bool(ch & {_norm(p, self.root) for p in need}))

    def _local(self, paths):
        self.local.update(m for p in paths or () if (m := modname(p)))

    def probe(self, command):
        """probe() of `command` with this Observer's rules and local modules."""
        return probe(command, self.legacy, () if self.legacy else self.local, self.loops)

    def touch(self, paths, need=()):
        """A write or edit tool changed `paths`: no result, but it may move the deliverable."""
        self.seq += 1
        self._m.clear()
        self._local(paths)
        if self._need(paths, need):
            self.need_at = self.seq

    def declare(self, command):
        """A declared ORACLE line: its probe key is the oracle from now on."""
        c = str(command or "").strip()
        c = c[1:-1].strip() if len(c) > 1 and c[0] == c[-1] and c[0] in "`'\"" else c
        # `cmd (what it compares)`, as memory reads it: cut at the first ` (` whose `)` ends the line (or is missing)
        if m := re.compile(r"\s\(").search(c, c.rfind(")", 0, max(0, len(c) - 1)) + 1):
            c = c[:m.start()].rstrip()
        c = c.strip("` ")
        self.declared = self.probe(c)[0] if c else None
        self._m.clear()

    def _memo(self, k, fn):
        if k not in self._m:
            self._m[k] = fn()
        return self._m[k]

    def feed(self, rec):
        """One shell result: rec has step, epoch, command, output, exit_ok, changed_paths, need_paths, reference_paths.
        Returns the stored record (key, filtered, rows, need_changed, ...) for `sweep`."""
        self.seq += 1
        self._m.clear()
        cmd, out = str(rec.get("command") or ""), str(rec.get("output") or "")
        self._local(rec.get("changed_paths"))
        key, filtered = self.probe(cmd)
        refs = [str(p) for p in rec.get("reference_paths") or () if p]
        groups = [g for g in (line_rows(x, self.legacy) for x in out.splitlines()) if g]
        hay = key if self.legacy else cmd  # the ref rule reads the whole command, heredoc bodies too
        names, vals = _ranked(groups)
        r = {"seq": self.seq, "step": rec.get("step"), "epoch": rec.get("epoch"), "key": key, "command": cmd,
             "filtered": filtered, "exit_ok": None if filtered else rec.get("exit_ok"), "rows": [x for g in groups for x in g][:self.keep[1]],
             "changed": [str(p) for p in rec.get("changed_paths") or ()], "ranked": names, "rank_vals": vals,
             "self": _self_written(cmd, key), "red": not self.legacy and failures(out) is True,
             "err": bool(ERRLINE.search(out)), "need_changed": self._need(rec.get("changed_paths"), rec.get("need_paths")),
             "ref": any(p in hay or len(os.path.basename(p)) >= 4 and os.path.basename(p) in hay for p in refs)}
        if r["need_changed"]:
            self.need_at = self.seq
        self.runs.setdefault(key, []).append(r)
        self.recs.append(r)
        for x in r["rows"]:
            if not x.summary:
                self.series.setdefault(x.name, []).append((self.seq, r["step"], x, key))
            if x.declared:
                d = self.dec.get(x.name, (False, False))
                self.dec[x.name] = (True, d[1] or x.higher)
        if len(self.recs) > self.keep[0]:  # shortcut: old records leave the list and their key's runs; upgrade if runs pass 4000
            old = self.recs.pop(0)
            self.runs[old["key"]].remove(old)
            for xs in self.series.values():
                while xs and xs[0][0] <= old["seq"]:
                    xs.pop(0)
            if self.keep[0] < RECS:  # no empty entry stays for every command and name once seen
                self.series = {k: v for k, v in self.series.items() if v}
                if not self.runs[old["key"]]:
                    del self.runs[old["key"]]
        self.last = r
        return r

    # ---- inference
    def oracle(self):
        """The declared check's key, else the key seen in at least 3 distinct steps and 2 distinct edit epochs
        that is a runner or checker command (memory.RUNNER, memory.CHECKY), mentions a reference path, or printed rows in
        every run without an error line; never a view. Most runs wins, ties go to the earliest; None until then."""
        if self.declared:
            return self.declared
        if self.pinned:
            return self.pinned
        got, n, why = None, 0, None
        for key, rs in self.runs.items():  # insertion order: the earliest first
            # a test runner is the check by what it runs, from its first run (a script needs repeats)
            few = len({x["step"] for x in rs}) < 3 or len({x["epoch"] for x in rs}) < 2
            if few and (self.legacy or not RUNNER.search(key)) or viewish(key) or len(rs) <= n:
                continue
            clean = [x for x in rs if not x["err"]]
            # by rows alone only when the numbers move (a data file printed again is no check) and most
            # runs leave the script alone (a script rewritten before each run is an experiment, not a check)
            w = ("runner" if RUNNER.search(key) else "checky" if CHECKY.search(" " + key + " ") else
                 "ref" if any(x["ref"] for x in rs) else
                 "rows" if clean and all(x["rows"] for x in clean) and len({tuple(y.value for y in x["rows"]) for x in clean}) > 1
                 and 2 * sum(x["self"] for x in rs) < len(rs) else None)
            if w:
                got, n, why = key, len(rs), w
        self.pinned, self.why = got, why
        return got

    def trusted(self):
        """The oracle's exit code may be read as pass or fail (declared, a test runner or checker, or it
        names a reference file); an oracle inferred from printed rows alone (an experiment script that exits 0 whatever
        it prints) is not, so no engine note calls it passing."""
        return bool(self.declared) or self.oracle() is not None and self.why in ("runner", "checky", "ref")

    def inferred(self):
        """The inferred oracle's key the first time it exists while none is declared (announce it once); else None."""
        if self.told or self.declared or not (k := self.oracle()):
            return None
        self.told = True
        return k

    def repeat(self, command, changed, need=()):
        """The call changed exactly the paths the newest run of the same check key changed and no named
        output is among them (a check rewriting its own outputs); records this call's paths for the next one.
        Only a command that is the check alone (before it at most `cd`, `export`, `source`, or cat/echo
        writes to files outside the change set); `sed -i ... src.py; python3 chk.py` edits source each time with the same
        change set, and counting that as no change kept an older green check current."""
        key, ch = self.probe(command)[0], {_norm(p, self.root) for p in changed or ()}
        alone = all(LONE.match(s) or SCRATCH.match(s) and not {_norm(t, self.root) for rx in WRITE_RE for t in rx.findall(s)} & ch
                    for s in _segments(str(command), self.legacy, self.local)[:-1])
        hit = alone and bool(ch) and ch == self.prev.get(key) and not ch & {_norm(p, self.root) for p in need or ()}
        self.prev[key] = ch
        return hit

    def verified(self):
        """A run of the oracle (declared or inferred) with a trusted exit code passed at or after the last
        change of a named output, or the current single measurement is the best one (known direction)."""
        o = self.oracle()
        if o and any(r["exit_ok"] and not r["filtered"] and not r.get("red") and (self.need_at is None or r["seq"] >= self.need_at)
                     for r in self.runs.get(o, ())):
            return True
        b, c = self.best(), self.current()
        return bool(b and c) and not self.better(b["value"], c["value"])

    def _meas(self):
        """The seqs of the records that measure: runs of the oracle and commands that run it (a grid
        script calling the check); a `mean` printed by a weight dump is no measurement of the deliverable."""
        return self._memo("meas", lambda: {r["seq"] for r in self.recs if self.oracle() and (
            r["key"] == self.oracle() or self.runs_oracle(r["command"]))})

    def _pts(self, name):
        """The measured points (seq, step, row, key) of a series: a declared name's declared rows; else its rows in the
        records that measure."""
        if self.dec.get(name, (False,))[0]:
            return [p for p in self.series.get(name, ()) if p[2].declared]
        meas = self._meas()
        return [p for p in self.series.get(name, ()) if p[0] in meas]

    def primary(self):
        """A declared METRIC name (the one in most steps) always wins; else, among the names with a direction,
        the one the model's own output ranks by (a sorted table, or a sorted summary list whose first value is one of
        the name's values), else the series name in most distinct steps among runs of the oracle (an
        unnamed series only when no named one); None without either."""
        return self._memo("primary", self._primary)

    def _primary(self):
        dec = {}
        for name, xs in self.series.items():
            if any(x.declared for _, _, x, _ in xs):
                dec[name] = len({st for _, st, x, _ in xs if x.declared})
        if dec:
            return max(dec, key=lambda k: dec[k])  # max keeps the first of equals: the earliest seen
        o = self.oracle()
        if not o:
            return None
        cnt = {}
        for r in self.runs.get(o, ()):
            for name in dict.fromkeys(x.name for x in r["rows"] if not x.summary):  # in print order: ties go to the first
                cnt.setdefault(name, set()).add(r["step"])
        named = {k: len(v) for k, v in cnt.items() if k}
        votes, meas = {}, self._meas()
        # a name that reads as a score (its own lexicon direction, not set by the command's flags or loop) beats
        # a sorted column without one: `variant 0: alpha=1.45 train_mse=8.07` sorts alpha because the loop sets it (an
        # input). A sorted summary list the model printed (its explicit ranking) still names the series it holds
        sets = {n.lower().replace("-", "_") for r in self.runs.get(o, ()) for m in INPUT.finditer(r["command"]) for n in m.groups() if n}
        own = {k for k in named if direction(k) and k not in sets}
        known = {}  # value -> named series printed by a measuring record (to name a summary list's values)
        for name, xs in self.series.items():
            for seq, _, x, _ in xs:
                if name and seq in meas:
                    known.setdefault(round(x.value, 6), set()).add(name)
        for r in self.recs:
            if r["seq"] in meas:
                for n_ in r["ranked"]:
                    if not own or n_ in own:
                        votes[n_] = votes.get(n_, 0) + 1
                for v in r["rank_vals"]:
                    for n_ in known.get(round(v, 6), ()):
                        votes[n_] = votes.get(n_, 0) + 1
        votes = {k: v for k, v in votes.items() if self.direction(k)}
        if votes:
            return max(votes, key=lambda k: (votes[k], named.get(k, 0)))
        named = {k: v for k, v in named.items() if k in own} if own else named
        pool = named or {k: len(v) for k, v in cnt.items()}
        return max(pool, key=lambda k: pool[k]) if pool else None

    def direction(self, name=None):
        """The primary's (or `name`'s) direction: a declared series carries its own (`higher` marks it), else by name
        (the lexicon of `direction()`), else None (never from a command's text or a line's neighbours)."""
        name = self.primary() if name is None else name
        if name is None:
            return None
        if self.dec.get(name, (False,))[0]:
            return "higher" if self.dec[name][1] else "lower"
        return direction(name)

    def better(self, a, b, name=None):
        """`a` is strictly better than `b` (beyond TOL) in the series' direction; False when it is unknown."""
        d = self.direction(name)
        if d is None or b is None or _close(a, b):
            return d is not None and b is None
        return a < b if d == "lower" else a > b

    def best(self, name=None):
        """The best measured row of the primary series (or `name`'s) as dict(value, step, variant, key, seq);
        None when the direction is unknown or nothing was measured."""
        name = self.primary() if name is None else name
        return self._memo(("best", name), lambda: self._best(name))

    def _best(self, name):
        if name is None or (d := self.direction(name)) is None:
            return None
        got = None
        for seq, step, x, key in self._pts(name):
            if got is None or not _close(x.value, got["value"]) and (x.value < got["value"]) == (d == "lower"):
                got = {"value": x.value, "step": step, "variant": x.variant, "key": key, "seq": seq}
        return got

    def current(self, name=None):
        """The value of the newest result holding exactly one measured row of the primary series (or `name`'s)
        that ran at or after the last change of a need path, as dict(value, step, variant, key, seq); None when the
        direction is unknown or no such single measurement exists since that change. A result that also
        changed a need path counts only when the check is its last command (`python3 cmp.py; python3 make.py b` measured
        the state before its own change)."""
        name = self.primary() if name is None else name
        return self._memo(("current", name), lambda: self._current(name))

    def _current(self, name):
        if name is None or self.direction(name) is None:
            return None
        pts = {}
        for p in self._pts(name):
            pts.setdefault(p[0], []).append(p[2])
        for r in reversed(self.recs):
            if self.need_at is not None and r["seq"] < self.need_at:
                return None
            mine = pts.get(r["seq"], ())
            if len(mine) == 1:
                if r["need_changed"] and r["key"] != self.oracle():
                    return None
                return {"value": mine[0].value, "step": r["step"], "variant": mine[0].variant, "key": r["key"], "seq": r["seq"]}
        return None

    def measures(self, rec):
        """The record measures (a run of the oracle, or a command that runs it)."""
        return bool(rec) and rec["seq"] in self._meas()

    def runs_oracle(self, command):
        """The command runs the oracle: its key, or one of its path-like words, appears in the text (heredoc bodies too);
        also a path word's file name (`python /app/check.py` declared, `cd /app; python check.py` run), never
        in a command that only shows or searches something."""
        o = self.oracle()
        if not o or all(viewish(self.probe(seg)[0]) for seg in _segments(command, self.legacy, self.local)):
            return False
        words = [w for w in o.split()[1:] if len(w) >= 4 and ("/" in w or "." in w)]
        words += [b for w in words if "/" in w and len(b := os.path.basename(w)) >= 6 and "." in b]
        return o in command or any(w in command for w in words)

    def sweep(self, rec):
        """(True, last row, best row) when the result `rec` (as `feed` returned it) measures, holds 3 or more
        measured rows of the primary series and a need path changed in that call; unnamed rows count when one of them
        is a value the series already had (they are that series, not another one printed beside it); the
        last row is the last one printed on its own line when any, else the last; (False, None, None) otherwise."""
        name = self.primary()
        decl = name is not None and self.dec.get(name, (False,))[0]  # declared rows are measurements whatever printed them
        if not rec or name is None or self.direction(name) is None or not rec.get("need_changed") or not (
                decl or self.measures(rec)):
            return False, None, None
        mine = [x for x in rec["rows"] if x.name == name and (x.declared or not decl)]
        if name and not decl:
            had = {round(x.value, 6) for _, _, x, _ in self._pts(name)}
            un = [x for x in rec["rows"] if x.name == "" and not x.declared]
            if any(round(x.value, 6) in had for x in un):
                mine = [x for x in rec["rows"] if x in mine or x in un]
        if len(mine) < 3:
            return False, None, None
        last = next((x for x in reversed(mine) if not x.summary), mine[-1])
        best = mine[0]
        for x in mine[1:]:
            if self.better(x.value, best.value, name):
                best = x
        return True, last, best

    def sweep_note(self, rec, path):
        """The sweep note for `rec` when its sweep's last row is not its best row:
        at most two per run, the second only 10 or more requests after the first; else None."""
        hit, last, best = self.sweep(rec)
        st = rec.get("step") or 0 if rec else 0
        if not hit or not self.better(best.value, last.value) or len(self.swept) >= 2 or self.swept and st - self.swept[-1] < 10:
            return None
        if re.search(r"\bbest\b", last.variant, re.I):  # the output calls this row best; never name another
            return None
        self.swept.append(st)
        return sweep_note(path, last.name, last, best)

    def late(self, left, ws, away=()):
        """The late note (once) when `left` requests or fewer than 4 remain, a measured best exists and the
        deliverable measures worse than it or is unmeasured since its last change; else None. With a copy of the best
        the note says how to restore it; without one (the best was a sweep row) it names the best
        and its variant; `away`: named outputs outside the workspace `ws` (the copy holds them by their full path)."""
        if self.late_said or left > 3:
            return None
        b = self.best()
        if self.copied:
            path, val, _, name = self.copied
        elif b:
            path, val, name = None, b["value"], self.primary()
        else:
            return None
        held = None  # (the value of) a copy that is not of the best: a better row was measured and never copied (a sweep row)
        if path and (n := self.best(name)) and self.better(n["value"], val, name):
            held, val = val, n["value"]
        c = self.current(name)
        if c is not None and not self.better(val, c["value"], name):
            return None
        self.late_said = True
        hit = b if b and _close(b["value"], val) else {}
        return late_note(left, c, {"value": val, "variant": hit.get("variant", ""), "step": hit.get("step")}, path, ws, away, held)

    def flat(self, n=8, epochs=3):
        """No new best of the primary series in the last `n` runs of the oracle, spanning at least `epochs` edit
        epochs; False without a best."""
        b, o = self.best(), self.oracle()
        if not b or not o:
            return False
        after = [r for r in self.runs.get(o, ()) if r["seq"] > b["seq"]]
        return len(after) >= n and len({r["epoch"] for r in after}) >= epochs

    def stalls(self):
        """The edit epochs at which a filtered run of the oracle measured the primary series worse than or equal
        to its previous run (its exit code is unknown, its numbers are not)."""
        name, o = self.primary(), self.oracle()
        if not name or not o or self.direction(name) is None:
            return set()
        out, prev = set(), None
        for r in self.runs.get(o, ()):
            vals = [x.value for x in r["rows"] if x.name == name and not x.summary]
            if not vals:
                continue
            v = vals[0]
            for x in vals[1:]:
                v = x if self.better(x, v, name) else v
            if r["filtered"] and prev is not None and not self.better(v, prev, name):
                out.add(r["epoch"])
            prev = v
        return out

    def table(self, n=12):
        """The experiment table for the compaction marker: the oracle key, current vs best, then best-first rows
        `variant: value` of the primary series (one per variant); "" without rows; at most TABLE_MAX chars."""
        name = self.primary()
        xs = self._pts(name) if name is not None else ()  # measured rows only
        if not xs:
            return ""
        per = {}
        for seq, _, x, _ in xs:
            v = x.variant or "(no label)"
            if v not in per or self.better(x.value, per[v][0], name):
                per[v] = (x.value, seq)
        d = self.direction(name)
        order = sorted(per.items(), key=lambda kv: (kv[1][0] if d == "lower" else -kv[1][0]) if d else -kv[1][1])
        b, c = self.best(), self.current()
        fmt = lambda x: f"{x['value']:g}" if x else "unknown"  # noqa: E731
        head = (f"Experiments (engine-observed, series {name or '(unnamed)'}, {d or 'direction unknown'} is better; check "
                f"{memory.named(self.oracle(), 120) if self.oracle() else 'none'}): current {fmt(c)} vs best {fmt(b)}")
        text = head
        for v, (val, _) in order[:n]:
            line = f"\n{v[:60]}: {val:g}"
            if len(text) + len(line) > TABLE_MAX:
                break
            text += line
        return text[:TABLE_MAX]


# the two notes (no engine write); each at most NOTE_MAX chars
NOTE_MAX = 240
SWEEP = ("[{path} now holds {name}{last} ({lv}); the best of that run of variants was {best} ({bv}). Keep variants out "
         "of the deliverable path; leave it at the best before you stop.]")
LATE_HEAD = "[{left} requests left: the deliverable {cur} against the best {best}{lab}"
LATE_CP = ". A copy of that best state: cp -a {copy}/. {ws}/]"
LATE_AWAY = ". A copy of that best state is at {copy}: the workspace files by their path under {ws}/, {away}]"
LATE_HELD = ". No copy of that state exists; {copy} holds one that measured {held:g}.]"
LATE_NONE = ", measured at request {step}. No copy of that state exists: rebuild it before you stop.]"


def sweep_note(path, name, last, best):
    """The sweep note for Row `last` and Row `best` of a call that wrote `path`, at most NOTE_MAX chars."""
    for n in (40, 16, 0):
        t = SWEEP.format(path=str(path)[-60:], name=f"{name} " if name else "", last=f"{last.value:g}",
                         lv=last.variant[:n] or "-", best=f"{best.value:g}", bv=best.variant[:n] or "-")
        if len(t) <= NOTE_MAX:
            return t
    return t[:NOTE_MAX - 1] + "]"


def late_note(left, cur, best, copy, ws, away=(), held=None):
    """The late note: `cur`, `best` dicts as Observer.current/best give them (cur may be None; best may carry
    its variant and request), the copy path (None: no copy) and the workspace root, at most NOTE_MAX chars.
    `away`, named outputs outside the workspace, are stored in the copy by their full path without the leading /,
    so `cp -a <copy>/. <ws>/` would put them inside the workspace: then the note names where each file is instead; a
    text that does not fit is never cut (a cut command is a wrong one): the variant goes first, then the paths;
    the bound counts prose, not path length (memory.plain_len). `held`: the copy is of a state that measured this
    value, not of the best."""
    ws = str(ws).rstrip("/") or "/"
    cur_t, bv = f"measures {cur['value']:g}" if cur else "is unmeasured since its last change", f"{best['value']:g}"
    far = ", ".join(f"{p} as {copy}/{str(p).lstrip('/')}" for p in away)
    tail = (LATE_NONE.format(step=best.get("step") or "?") if not copy else
            LATE_AWAY.format(copy=copy, ws=ws, away=far) if away else LATE_CP.format(copy=copy, ws=ws))
    short = (LATE_NONE.format(step=best.get("step") or "?") if not copy else
             f". A copy of that best state is at {copy}" + (" (outside outputs by full path)" if away else "") + ".]")
    if copy and held is not None:
        tail = short = LATE_HELD.format(copy=copy, held=held)
    for n, t_ in ((40, tail), (0, tail), (40, short), (0, short)):
        lab = f" ({best.get('variant', '')[:n]})" if n and best.get("variant") else ""
        if memory.plain_len(t := LATE_HEAD.format(left=left, cur=cur_t, best=bv, lab=lab) + t_) <= NOTE_MAX:
            return t
    return LATE_HEAD.format(left=left, cur=cur_t, best=bv, lab="") + ".]"


REF = re.compile(r"expected|golden|reference", re.I)


class Feed:
    """The one place that turns logged events into Observer records, for the agent (fed by its log, with
    each shell result handed over before it is logged) and for replays (fed a stored events.jsonl). Steps from
    `request` events, edit epochs from `change` events (same_content and repeat ones excluded), named outputs from
    `accept`, reference paths (expected, golden, reference) from the task in `start`, the `look` and the named outputs."""

    def __init__(self, observer):
        self.ob, self.need, self.refs, self.step, self.epoch = observer, [], [], 0, 0
        self.pending, self.last_call = {}, None  # call id -> [name, args, changed paths, the tool logged its own change]

    def _ref(self, paths):
        self.refs = list(dict.fromkeys(self.refs + [str(p) for p in paths if REF.search(str(p))]))[:50]

    def inside(self, p):
        root = self.ob.root.rstrip("/") + "/"
        return _norm(p, self.ob.root).startswith(root) or _norm(p, self.ob.root) in {_norm(n, self.ob.root) for n in self.need}

    def event(self, e):
        """One event; the Observer record of a shell result, else None."""
        t = e.get("type")
        if t == "start":
            msgs = e.get("messages") or []
            self._ref(candidates(str((msgs[1] if len(msgs) > 1 else {}).get("content") or "").split("\n\n[start-of-run look]")[0]))
        elif t == "look":
            self._ref([k[len("named file "):] for k in e.get("sections") or {} if str(k).startswith("named file ")]
                      + list(e.get("named_read") or ()))
        elif t == "accept":
            self.need = [str(p) for p in e.get("need") or ()]
            self._ref(self.need)
        elif t == "request":
            self.step = memory.req_no(e, self.step)
        elif t == "oracle" and e.get("source") in ("reply", "finish") and e.get("kind") != "none":
            self.ob.named = (self.ob.named + [str(e.get("command") or "")])[-20:]
            if e.get("source") == "reply":
                self.ob.declare(str(e.get("command") or ""))
        elif t == "tool_call":
            try:
                a = heredoc.loads(e.get("arguments") or "{}")
            except ValueError:
                a = {}
            self.pending[e.get("id")] = [e.get("name"), a if isinstance(a, dict) else {}, [], False]
            self.last_call = e.get("id")
        elif t == "change" and not e.get("same_content"):
            self.epoch += not e.get("repeat")
            if (c := self.pending.get(self.last_call)) is not None:
                c[2] += [str(p) for p in e.get("paths") or ()]
                if e.get("source") == "tool":
                    c[3] = True
                    self.ob.touch(e.get("paths") or (), self.need)
        elif t == "tool_result" and e.get("id") in self.pending:
            name, a, got, told = self.pending.pop(e["id"])
            res = str(e.get("content") or "")
            if name in ("write", "edit"):
                if not told and not res.startswith("error") and self.inside(a.get("path", "")):
                    self.epoch += 1  # a log without the tool's own change event (an older one)
                    self.ob.touch([str(a.get("path", ""))], self.need)
                return None
            if not isinstance(a.get("command"), str):
                return None
            return self.ob.feed({"step": self.step, "epoch": self.epoch, "command": a["command"], "output": res,
                                 "exit_ok": res.startswith("exit code 0"), "changed_paths": got, "need_paths": self.need,
                                 "reference_paths": self.refs})
        return None
