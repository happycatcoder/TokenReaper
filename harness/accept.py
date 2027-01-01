"""Acceptance facts for a terminal-mode finish: the output files the task text names. Pure helpers, called
only in terminal mode. Every check fails open: a broken check must never trap a run."""
import os
import re
import shlex

from .condense import VIEW, doc_path
from . import heredoc, tools
from .tools import SKIP_DIRS

EXT = re.compile(r"[\w./-]*[\w-]\.(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{1,6}")  # a stem, then a 1-6 char extension with a letter (not v1.2)
# words that change nothing and prove nothing, besides condense.VIEW's viewers
INERT = re.compile(r"\s*(?:\w+=\S*\s+)*(?:cd|echo|pwd|true|test|\[|which|file|wc|stat|diff)(?:\s|$)")
# a bare name is a file only with a 1-5 char extension and no other dot (an ML task: a tensor file name with dots)
BARE = re.compile(r"[^./]+\.(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{1,5}")
MAX = 12  # paths kept from one task text: more is a listing, not a list of outputs
OPTIONAL = re.compile(r"\boptional(?:ly)?\b", re.I)
# an absolute path without extension and with a parent (`/app/some-tool`, not `/app`) names an output only in
# backticks or right after a making verb; outputs() then drops it if it already exists (/usr/bin, /tmp/x)
NOEXT = re.compile(r"/[\w.-]+(?:/[\w.-]+)+")
MAKE = {"implement", "write", "create", "build", "produce"}
DOC = re.compile(r"\.(?:md|txt|toml|json|ya?ml)$", re.I)
# in a sentence with a making verb a path counts whatever its name looks like
MAKING = re.compile(r"\b(?:implement|write|create|build|produce|save|output|generate)(?:s|d|ed)?\b", re.I)
# shortcut: a relative path needs ./, a digit, '_', '-' or '.' in it, or three parts (and/or, input/output are words);
# upgrade if a task names a plain two-word relative output
SLASHED = re.compile(r"(?:\./)?[\w.-]+(?:/[\w.-]+)+")
PLAIN = re.compile(r"[A-Za-z]+/[A-Za-z]+")
# a stub, a refusal or an emptied value is no result
COMMENT = re.compile(r"^\s*(?:#|//|--|;|/\*|\*|<!--)")
# case-sensitive markers of a placeholder line (code files only) and open proof steps (proof files only)
PLACEHOLDER = re.compile(r"^\s*(?:pass|\.\.\.|todo!\(\);?|unimplemented!\(.*\);?|raise\s+NotImplementedError\b.*|"
                         r"return(?:\s+(?:None|null))?;?)\s*$|^\s*(?:#|//|--|/\*|\*).*\bTODO\b")
PROOF = re.compile(r"\b(?:Admitted|admit|sorry|oops|Axiom|postulate)\b")
CODE_EXT = (".py", ".js", ".ts", ".rs", ".go", ".c", ".h", ".cc", ".cpp", ".java", ".rb", ".sh", ".v", ".lean", ".thy", ".agda")
PROOF_EXT = (".v", ".lean", ".thy", ".agda")
REFUSAL = re.compile(r"\b(?:I(?:'m| am) sorry|I can(?:no|')t (?:help|assist|provide|do|comply)|I(?:'m| am) (?:unable|not able) "
                     r"to|I won't|As an AI)\b", re.I)
REMOVE = re.compile(r"\b(?:delete|remove|empty|clear|truncate)\b", re.I)
EMPTY_OK = ("__init__.py", ".gitkeep", ".keep")  # empty by design
# `x || true`, `x; true`, `x || echo ...`, `x || exit 0`: the exit code is laundered (a rejected finish was
# bypassed by re-running the failing check with `|| true`)
LAUNDER = re.compile(r"(?:\|\||;|\n)\s*(?:true|:|exit\s+0|echo\b[^;&|\n]*)\s*;?\s*$")
ERRLINE = re.compile(r"Traceback|Error|FAIL|error|assert|failed|mismatch|expected|Exception", re.I)
EXCERPT = 1500  # chars of a failing check kept pinned: a 12,198-char result re-sent cost 14-18% of a run's input


SPAN = re.compile(r"`([^`\n]+)`")  # every backticked span, paired in order (a span holding no space is no command)
RUNNER = {"python", "python3", "sage", "node", "bash", "sh", "ruby", "perl", "java", "deno", "bun", "npx", "ts-node"}
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n")
STRIP = "`'\"([{<.,;:!?)]}>"


def _same(a, b):
    """Two path words name one file: equal, or one is the other's base name (`solve.sage` and `/app/solve.sage`)."""
    return a == b or os.path.basename(a) == b or a == os.path.basename(b)


def _own_runs(task):
    """(span, script, args) for each backticked command whose program is an interpreter (RUNNER) running a script the
    task names outside its commands: the task's own script, the one the model writes. Its args stop at a redirection or
    the next command; a grader's script (`python3 /tests/check.py /app/out.json`) is named nowhere else and is not one."""
    runs = []  # (span, the segment's words) of every interpreter command in backticks
    for m in SPAN.finditer(task):
        for seg in re.split(r"&&|\|\||;|\|", m[1]):
            w = [x for x in seg.split() if not re.fullmatch(r"\w+=\S*", x)]
            if len(w) >= 2 and w[0].rsplit("/", 1)[-1] in RUNNER:
                runs.append((m.span(), w))
    text = list(task)  # the text with those commands blanked (a mispaired span of prose stays: its words still name files)
    for (a, b), _ in runs:
        text[a:b] = " " * (b - a)
    named = {x.strip(STRIP) for x in "".join(text).split()} - {""}
    out = []
    for span, w in runs:
        i = next((i for i in range(1, len(w)) if not w[i].startswith("-")), None)
        if i is None or not any(_same(w[i].strip(STRIP), n) for n in named):
            continue
        args = []
        for a in w[i + 1:]:
            if re.match(r"\d*[<>]|&", a):  # a redirection or a background &: what follows is no input
                break
            if not a.startswith("-"):
                args.append(a.strip("`'\""))
        out.append((span, w[i], args))
    return out


LIST = {"and", "or", "&", "plus"}  # words that join the objects of one making verb (`writes a.json and b.csv`)
# words that end the search for a making verb's object: what follows is what the made thing reads (`Write a script that
# reads in.txt`, `Generate the report from data.csv`)
CLAUSE = {"that", "which", "who", "from", "reads", "read", "reading", "using", "uses", "use", "with", "given", "takes",
          "taking", "parses", "parse", "loads", "load", "processes", "process"}


def _pathy(w):
    return bool(EXT.fullmatch(w) or NOEXT.fullmatch(w) or SLASHED.fullmatch(w) and not PLAIN.fullmatch(w))


def _made(task, spans):
    """The paths the task says are made: in a sentence (outside the commands in `spans`), the first path after a making
    verb (write, create, save, output...) and the paths joined to it by and/or/commas: `writes /app/result.json`, `Save
    the totals to a.csv and b.csv`. A path before the verb (`file_1.bin - plaintext generated randomly`), after the
    verb's object (`Create solve.py to process data.csv`) or after a clause word (CLAUSE) is not made."""
    text = list(task)
    for a, b in spans:
        text[a:b] = " " * (b - a)
    made = set()
    for x in SENTENCE.split("".join(text)):
        for v in MAKING.finditer(x):
            got = False
            for raw in x[v.end():].split():
                w = raw.strip(STRIP)
                if _pathy(w):
                    made.add(w)
                    got = True
                elif got and w.lower() not in LIST or not got and w.lower() in CLAUSE:
                    break
    return made


def command_args(task):
    """The args of an interpreter command running the task's own
    script (`sage solve.sage file_1.bin target.dec`): what the grader runs it with, inputs and not files to create. The
    args of any other command (`cat /app/answer.txt`, a grader's script) are not, nor is a path the task says is made."""
    runs = _own_runs(task)
    if not runs:
        return set()
    made = _made(task, [s for s, _, _ in runs])
    return {a for _, _, args in runs for a in args if not any(_same(a, m) for m in made)}


def candidates(task, wide=False):
    """File paths the task text names: absolute, relative with '/', or a bare name in backticks or quotes; an absolute
    path without extension in backticks or after implement/write/create/build/produce. `wide`: also any
    path, absolute or relative with '/', in a sentence with a making verb, whatever its name looks like."""
    out, prev, args = [], "", command_args(task)
    making = {w for x in re.split(r"(?<=[.!?])\s+|\n", task) if MAKING.search(x) for w in x.split()} if wide else set()
    for raw in task.split():
        made, prev = prev in MAKE, raw.lower().strip("`'\"([{<.,;:!?)]}>")
        if "://" in raw or raw.startswith("www."):  # a URL is not a file in the workspace
            continue
        t = raw.lstrip("([{<")
        quoted, tick = t[:1] in "`'\"", t[:1] == "`"
        t = t.strip("`'\"").rstrip(".,;:!?)]}>`'\"")
        bare = (made or tick) and NOEXT.fullmatch(t) or raw in making and not raw.rstrip(".,;:!?)]}>`'\"").endswith("/") \
            and (NOEXT.fullmatch(t) or SLASHED.fullmatch(t) and not PLAIN.fullmatch(t))
        if (bare or EXT.fullmatch(t) and ("/" in t or quoted and BARE.fullmatch(t))) and t not in out and t not in args:
            out.append(t)
    return out[:MAX]


def docs(task, root=""):
    """Exact normalised paths whose reads hold the run's facts: the files the task text names (.md/.txt/.toml/.json/
    .yaml; relative ones under `root`, the workspace). Paths, never base names."""
    return {doc_path(c, root) for c in candidates(task) if DOC.search(c)}


def _anchor(p):
    """The directory that must exist for `p` to count as an output: its own directory; for an absolute path below a top
    directory, that top directory (/app/output/flag.txt was named while /app/output did not
    exist yet, so need stayed empty and the gate accepted a run that never wrote it). A path under a root this machine
    lacks (another machine's path in the text) still names no output."""
    if os.path.isabs(p) and p.strip("/").count("/"):
        return "/" + p.strip("/").split("/")[0]
    return os.path.dirname(p) or "."


def _absent(paths, cwd, ex, parent):
    """Those of `paths` that do not exist (with `parent`: and whose _anchor directory does), by one shell call; [] on
    failure."""
    if not paths:
        return []
    if own := getattr(ex, "exists", None):  # the plugin: the files are on this machine
        return [p for p in paths if not own(p, cwd) and (not parent or own(_anchor(p), cwd, True))]
    test = lambda i, p: (f"[ -e {shlex.quote(p)} ] || " + (f"{{ [ -d {shlex.quote(_anchor(p))} ] && echo {i}; }}"
                                                          if parent else f"echo {i}"))
    hit, i0 = set(), 0
    for part in tools.batches(paths):  # bounded command length
        try:
            _, out, _ = ex.run("; ".join(test(i0 + i, p) for i, p in enumerate(part)) + "; true", cwd, 20)
        except Exception:
            return []
        hit |= {int(l) for l in out.split() if l.isdigit()}
        i0 += len(part)
    return [p for i, p in enumerate(paths) if i in hit]


def _optional(task, path):
    """`path` is named in a sentence that calls something optional."""
    return any(path in x and OPTIONAL.search(x) for x in re.split(r"(?<=[.!?])\s+|\n", task))


def _elsewhere(paths, cwd, ex, dirs=()):
    """Those of `paths` given as a bare file name that exist as files anywhere under cwd (and under `dirs`) outside
    dependency directories (one find, depth 6); empty on failure. An explicit path names the output itself."""
    names = {p for p in paths if "/" not in p}
    if not names:
        return set()
    expr = " -o ".join(f"-name {shlex.quote(n)}" for n in sorted(names))
    prune = " -o ".join(f"-name {shlex.quote(d)}" for d in sorted(SKIP_DIRS))
    roots = " ".join(shlex.quote(d) for d in (".", *dirs))
    try:
        _, out, _ = ex.run(f"find {roots} -maxdepth 6 \\( {prune} \\) -prune -o -type f \\( {expr} \\) -print 2>/dev/null "
                           "| head -200", cwd, 20)
    except Exception:
        return set()
    return names & {os.path.basename(l.strip()) for l in out.splitlines()}


def outputs(task, cwd, ex, wide=False):
    """The named files absent at run start whose directory exists (an absolute path: whose top directory exists): the
    files the task expects to be created. A file
    the task calls optional, or whose name exists elsewhere in the workspace (an input), is not demanded (a data-analysis task
    copied an input into /app to pass the gate)."""
    gone = _absent([c for c in candidates(task, wide) if not _optional(task, c)], cwd, ex, True)
    seen = _elsewhere(gone, cwd, ex)
    return [p for p in gone if p not in seen]


def named_dirs(task):
    """The absolute directories the task text names: each absolute path's directory (the path itself when it
    has no extension); never the root."""
    out = []
    for t in re.findall(r"(?<![\w.~-])/[\w.-]+(?:/[\w.-]+)*", task):
        d = os.path.dirname(t) if EXT.fullmatch(os.path.basename(t)) else t
        if d not in ("", "/") and d not in out:
            out.append(d)
    return out[:MAX]


def missing(need, cwd, ex, task=""):
    """Those of `need` still absent. A bare file name counts as present when a file of that name exists anywhere
    under cwd or under a directory the task names (one probe task wrote its named outputs below the root; two false
    rejections); found once or more means present."""
    gone = _absent(need, cwd, ex, False)
    seen = _elsewhere(gone, cwd, ex, named_dirs(task))
    return [p for p in gone if p not in seen]


COMPARATOR = re.compile(r"\s*(?:diff|cmp|grep\s+(?:-\w*q\w*|--quiet)|test|\[)\s")  # its exit is the verdict


SEPARATOR = re.compile(r"&&|\|\||;|\n")
QUOTED = heredoc.Quoted()  # linear; a re.sub here rescanned to the end from every unclosed `"` (77 s on 256 KB)


def _masked(command):
    """`command` with each quoted span blanked, every offset kept: what the shell itself reads as syntax. One linear pass."""
    if not ("'" in command or '"' in command):
        return command
    return QUOTED.sub(lambda m: "_" * len(m[0]), command)


def _segments(command, masked=None):
    """The &&/||/;/newline segments of a shell command, split outside quotes only (the `;` in
    `python3 -c 'import p; print(p.read())'` is the script's, not the shell's). `masked`: its _masked() text, when the caller has it."""
    if not SEPARATOR.search(command):  # one segment, nothing to mask (the common single command)
        return [command]
    masked = _masked(command) if masked is None else masked
    out, i = [], 0
    for m in SEPARATOR.finditer(masked):
        out.append(command[i:m.start()])
        i = m.end()
    return out + [command[i:]]


def kind(command, comparator=False):
    """"view": every &&/||/;/newline segment starts with a word that only shows something; "piped": not a view and has a
    single | (the exit code is the last command's, without pipefail) or ends in a laundering `|| true`-like segment;
    "check": anything else, its exit code counts. `comparator`: a pipe whose last segment is a
    comparator (diff, cmp, grep -q, test, [) is a check."""
    # a | or ; inside quotes (`pytest -k "a|b"`) is the program's; without either character there is nothing to mask
    bare = _masked(command) if "|" in command or SEPARATOR.search(command) else command
    segs = [x for x in _segments(command, bare) if x.strip()]
    # a comparator segment (`test "$(cat f)" = 6`, `diff a b`) is a check, not a view (the gate once
    # counted no check in seven scenarios though the model's comparator passed)
    if segs and all(VIEW.match(x) or INERT.match(x) for x in segs) and not (
            comparator and any(COMPARATOR.match(x + " ") for x in segs)):
        return "view"
    if LAUNDER.search(bare.rstrip()):
        return "piped"
    if pipes := [m.end() for m in re.finditer(r"(?<!\|)\|(?!\|)", bare)]:
        return "check" if comparator and COMPARATOR.match(command[pipes[-1]:] + " ") else "piped"
    return "check"


def excerpt(res):
    """A failing check result cut to what a fix needs: exit line, the first 12 error lines (or first 12 lines), the
    last 3 lines and how many were left out; at most EXCERPT chars."""
    if len(res) <= EXCERPT:
        return res
    lines = res.splitlines()
    body = lines[1:]
    hits = [i for i, l in enumerate(body) if ERRLINE.search(l)][:12] or list(range(min(12, len(body))))
    keep = sorted(set(hits) | set(range(max(0, len(body) - 3), len(body))))
    show = lambda: "\n".join([lines[0][:200]] + [body[i][:200] for i in keep] + [f"[{len(body) - len(keep)} lines omitted]"])  # noqa: E731
    while len(show()) > EXCERPT and len(keep) > 3:  # the last lines hold the summary: the error lines before them go first
        del keep[-4]
    return show()


def stub(path, text, task="", old=None, named=False):
    """Why `text` (the content of `path`) is no result, or None. `old`: its text at run start (None for a
    new file); `named`: the task names it as an output. Every rule is relative to the start: empty (a named output or an
    emptied start file), a placeholder body (code files, more markers than at the start), more open proof steps than at
    the start (proof files), a leading refusal absent from the task and the start, or lost most of its start content."""
    if not text.strip():
        if (named or old is not None) and (old is None or old.strip()) and os.path.basename(path) not in EMPTY_OK \
                and not REMOVE.search(task):
            return "is empty"
        return None
    body = [l for l in text.splitlines() if l.strip() and not COMMENT.match(l)]
    marks = lambda t: sum(bool(PLACEHOLDER.match(l)) for l in (t or "").splitlines())
    hollow = path.endswith(CODE_EXT) and not path.endswith(".pyi") and len(body) <= 3 and marks(text) > marks(old)
    if hollow:
        return "holds only a placeholder body"
    if path.endswith(PROOF_EXT) and (n := len(PROOF.findall(text))) > len(PROOF.findall(old or "")):
        return f"holds more open proof steps than at the start ({n})"
    t = text.strip()
    if len(t) < 400 and (m := REFUSAL.search(t[:200])) and m[0].lower() not in task.lower() and m[0] not in (old or ""):
        return "holds a refusal instead of a result"
    if old and len(text.encode()) < len(old.encode()) / 5 and len(body) <= 5 and not REMOVE.search(task):
        return "lost most of its original content"
    return None


# the task-text checklist helpers
QUOTE = 6  # consecutive task words a drop field's reason must quote


def _words(text):
    """Lower-case words, punctuation at their edges removed."""
    return [w for w in (re.sub(r"^\W+|\W+$", "", x) for x in text.lower().split()) if w]


def _grams(task, n=QUOTE):
    t = _words(task)
    return {tuple(t[k:k + n]) for k in range(len(t) - n + 1)}


def _quotes(text, grams, n=QUOTE):
    """`text` holds `n` consecutive words of the task whose word runs are `grams`."""
    r = _words(text)
    return any(tuple(r[k:k + n]) in grams for k in range(len(r) - n + 1))


# a sentence that states a requirement: a modal or imperative marker, a backticked name, or a path or file name
REQUIRES = re.compile(r"\b(?:must|should|shall|needs?|ensure|requires?|required|never|do not|don't|only|exactly|at least|"
                      r"at most)\b|`[^`]+`|(?:^|[\s(\"'])\.{0,2}/\w[\w.-]*|\b[A-Za-z_][\w-]*\.[a-z]{2,4}\b", re.I)


TICKS = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$", re.M)


def fenced(task):
    """The bodies of the task's fenced blocks: from the line after a fence to the next line that starts with as many of its
    marks (a longer fence that nothing closes counts as the longest one that something closes). As the pattern
    `^[ \\t]*(`{3,}|~{3,})[^\\n]*\\n(.*?)^[ \\t]*\\1` finds them, in one pass (every unclosed fence read to the end)."""
    marks = [(m.end() + 1, m.start(), m[1][0], len(m[1])) for m in TICKS.finditer(task)]
    top, best = [], {}  # per fence: the longest one of its kind after it
    for _, _, c, n in reversed(marks):
        top.append(best.get(c, 0))
        best[c] = max(best.get(c, 0), n)
    top.reverse()
    out, i = [], 0
    while i < len(marks):
        at, _, c, n = marks[i]
        need, i = min(n, top[i]), i + 1
        if need < 3:
            continue
        while marks[i][2] != c or marks[i][3] < need:
            i += 1
        out.append(task[at:marks[i][1]])
        i += 1
    return out


UNIT_MAX = 600  # characters of one requirement unit, cut at a line boundary (one long line stays whole)
MORE = "[engine: the task states {} more requirement(s) not listed here]"  # never a numbered item


def requirements(task, n=30):
    """The checklist of a run whose contract stages wrote nothing: the task's requirements in order, at most `n`,
    and how many more the task holds; under 3 requirements, its first `n` passages instead. Whole source
    lines, unchanged, never joined or cut. A requirement runs from the line that holds a requirement
    word (REQUIRES) to the next blank line, list marker or heading; every line in between is kept, each whole. A table
    row is sent with its table's header row. Returns (requirements, more)."""
    lines, item, fence, inside = task.splitlines(), re.compile(r"\s*(?:[-*+]|\d+[.)])\s"), False, []
    for x in lines:  # the lines of a code fence (its fence lines too): no line there ends a unit
        inside.append(fence or x.lstrip().startswith("```"))
        fence ^= x.lstrip().startswith("```")
    stop = lambda x: not x.strip() or bool(item.match(x)) or x.lstrip().startswith("#")  # noqa: E731

    def end(i):  # the index of the last line of the requirement or passage starting at line i
        j = i
        while j + 1 < len(lines) and (inside[j + 1] or not stop(lines[j + 1])):
            j += 1
        return j

    def head(i):  # a table row's header row (the first row of its table), else None
        k = i
        while k > 0 and lines[k - 1].lstrip().startswith("|"):
            k -= 1
        return lines[k] if k < i and lines[i].lstrip().startswith("|") else None

    def units(want):
        out, i = [], 0
        while i < len(lines):
            if lines[i].strip() and want(lines[i]):
                j = end(i)
                u = ([h] if (h := head(i)) else []) + lines[i:j + 1]
                k, size = 1, len(u[0])  # cut at a line boundary, never inside a line
                while k < len(u) and size + 1 + len(u[k]) <= UNIT_MAX:
                    k, size = k + 1, size + 1 + len(u[k])
                out.append("\n".join(u[:k] + (["(first %d of %d lines)" % (k, len(u))] if k < len(u) else [])))
                i = j + 1
            else:
                i += 1
        return out
    keep = units(REQUIRES.search)
    got = keep if len(keep) >= 3 else units(lambda x: True)
    return got[:n], max(0, len(got) - n)


# requirements coverage (key `reqcover`): the requirements the task text names, as a checklist of items with
# key tokens. General rules only, from the task text alone (never a file the task did not name):
# - output: a path candidates() finds (not called optional); the engine keeps those absent at the run start
# - reference: a named file whose base name says it holds expected results (REFWORD); the engine keeps those present at
#   the start: it is the oracle a check compares the deliverable against
# - value: a number with a unit (UNIT), each number of an `a x b x c unit` chain, or a named parameter `name = 5`/`name: 5`
# - identifier: a backticked span that is one (dotted) identifier
# - literal: a double-quoted string
# - format: a file format word (two or more capitals) before file/format/export/output, or a lone `.ext` mention
COVER_MAX = 40  # items kept from one task text
UNIT = (r"(?:mm|cm|km|m|inch(?:es)?|ft|°|deg(?:rees?)?|rad(?:ians?)?|%|ms|s|sec(?:onds?)?|min(?:utes?)?|h|hours?|kg|mg|"
        r"g|Nm|kPa|MPa|Pa|kN|MB|KB|kB|GB|bytes?|bits?|px|pt|Hz|kHz|MHz|mA|kW|mL|ml)")
NUM = r"-?\d+(?:\.\d+)?"
CHAIN = re.compile(r"(?<![\w.])(%s(?:\s*(?:x|×|by)\s*%s){0,9})\s?%s(?![\w])" % (NUM, NUM, UNIT))
PARAM = re.compile(r"\b([A-Za-z_]\w*)\s*(?:=|:)\s*(%s)(?![\d:])" % NUM)
IDENT = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
DQUOTE = re.compile(r"\"([^\"\n]{1,60})\"|“([^”\n]{1,60})”")
FMT = re.compile(r"\b([A-Z][A-Za-z0-9]{1,5})\s+(?:files?|format|export|output)\b")
DOTEXT = re.compile(r"(?:^|[\s(`'\"])\.([A-Za-z][A-Za-z0-9]{1,5})\b")
REFWORD = re.compile(r"expected|reference|golden|parity|baseline|oracle|snapshot|truth", re.I)


def _num(v):
    """A number as a key: '5.0' -> '5', '2.50' -> '2.5'."""
    if "." in v:
        v = v.rstrip("0").rstrip(".")
    return v or "0"


def checklist(task):
    """[{"kind", "label", "keys"}] of the task text's named requirements, in order of appearance,
    one per key (a later item with a key already listed is dropped), at most COVER_MAX. Pure: no file is read."""
    found, cands = [], candidates(task)  # (position, kind, label, keys)
    for c in cands:
        if _optional(task, c):
            continue
        kind = "reference" if REFWORD.search(os.path.basename(c)) else "output"
        found.append((task.find(c), kind, c, (c, os.path.basename(c))))
    for m in re.finditer(r"\S+", task):  # a reference named bare (no slash, no quotes): candidates() leaves it out
        t = m[0].strip("`'\"([{<").rstrip(".,;:!?)]}>`'\"")
        if t not in cands and EXT.fullmatch(t) and REFWORD.search(os.path.basename(t)) and "://" not in t:
            found.append((m.start(), "reference", t, (t, os.path.basename(t))))
    for m in CHAIN.finditer(task):
        for n in re.findall(NUM, m[1]):
            found.append((m.start(), "value", m[0].strip(), (_num(n),)))
    for m in PARAM.finditer(task):
        found.append((m.start(), "value", "%s = %s" % (m[1], m[2]), (_num(m[2]),)))
    for m in SPAN.finditer(task):
        s = m[1].strip()
        if len(s) >= 2 and IDENT.fullmatch(s) and s not in cands:
            found.append((m.start(), "identifier", s, (s,)))
    for m in DQUOTE.finditer(task):
        s = (m[1] or m[2]).strip()
        if s and s not in cands:
            found.append((m.start(), "literal", s, (s,)))
    for m in FMT.finditer(task):
        if sum(ch.isupper() for ch in m[1]) >= 2:
            found.append((m.start(), "format", m[1], (m[1].lower(),)))
    for m in DOTEXT.finditer(task):
        found.append((m.start(), "format", "." + m[1], (m[1].lower(),)))
    out, seen = [], set()
    for _, kind, label, keys in sorted(found, key=lambda x: x[0]):
        k = (kind in ("output", "reference"), keys[0] if kind != "format" else keys[0].lower())
        if k in seen:
            continue
        seen.add(k)
        out.append({"kind": kind, "label": label, "keys": keys})
    return out[:COVER_MAX]


def mentions(item, text):
    """`text` (a check command and the scripts it runs) names one of the item's keys: a path or base
    name as a substring; a number not inside a longer number (5 matches 5, 5.0, r=5mm; not 15 or 5.5); an identifier or
    literal as written, an identifier as a whole word; a format word in any case, as a whole word."""
    for k in item["keys"]:
        if item["kind"] in ("output", "reference", "literal"):
            hit = k in text
        elif item["kind"] == "value":
            i, _, f = k.lstrip("-").partition(".")
            num = ("-?" if not k.startswith("-") else "-") + re.escape(i) + (r"\." + re.escape(f) + "0*" if f else r"(?:\.0*)?")
            hit = re.search(r"(?<![\w.])%s(?!\.?\d)" % num, text)
        elif item["kind"] == "identifier":
            hit = re.search(r"(?<![\w])%s(?![\w])" % re.escape(k), text)
        else:
            hit = re.search(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(k), text, re.I)
        if hit:
            return True
    return False


# a backticked command the task names as a build or entry point (BUILDING in its sentence, or a
# build tool as its program): it must have run to exit 0 on the final files before a finish counts
BUILDING = re.compile(r"\b(?:re)?build|\bcompil|\bentry[ -]?point|\brelease\b|\bgenerat|\bassembl|\bpackag", re.I)
BUILD_TOOLS = {"make", "cmake", "ninja", "cargo", "npm", "yarn", "pnpm", "go", "mvn", "gradle", "dotnet", "bazel"}


def entries(task):
    """[command] the task text names in backticks as a build or entry point: a span of a program (RUNNER, a build tool,
    a ./path or a /full/path.sh) in a sentence with a BUILDING word, or a build tool's span anywhere; in order, without repeats."""
    out = []
    for sent in re.split(r"(?<=[.!?])\s+|\n", task):
        for m in SPAN.finditer(sent):
            w = m[1].split()
            prog = w[0].rsplit("/", 1)[-1] if w else ""
            runs = prog in BUILD_TOOLS or (prog in RUNNER and len(w) > 1) or w[0].startswith("./") \
                or w[0].startswith("/") and prog.endswith(".sh") if w else False
            if runs and (prog in BUILD_TOOLS or BUILDING.search(sent)) and m[1].strip() not in out:
                out.append(m[1].strip())
    return out[:MAX]


# a probe printed several candidate values under one label (`key: a`, `key: b`), one per line
LABELED = re.compile(r"^[^\S\n]*(?:[-*]\s*)?([A-Za-z][A-Za-z _-]{0,30}?)\s*(?:(?:#\s*)?\d{1,3}\s*)?[:=]\s*(\S.{2,79}?)\s*$", re.M)
VARIANTS_MAX = 8  # values of one label: more is a table, not a set of candidates


def variant_groups(results, delivered):
    """[(label, [values])] of the labels one shell result (`results`: their texts) printed with 2 to VARIANTS_MAX distinct
    values of 4 or more characters, of which some but not all occur in a deliverable's text (`delivered`): the run chose
    one reading among several it printed. In order, one per label."""
    out, seen = [], set()
    for r in results:
        groups = {}
        for m in LABELED.finditer(str(r)):
            v = m[2].strip().strip("'\"")
            if len(v) >= 4:
                groups.setdefault(" ".join(m[1].lower().split()), []).append(v)
        for label, vals in groups.items():
            vals = list(dict.fromkeys(vals))
            used = [v for v in vals if any(v in d for d in delivered)]
            if label not in seen and 2 <= len(vals) <= VARIANTS_MAX and used and len(used) < len(vals):
                seen.add(label)
                out.append((label, vals))
    return out
