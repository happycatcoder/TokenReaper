"""The run-time signals of the toolkit ledger, from logged facts only (never model text).

`Signals.event(e)` is fed every event the run logs (live or from a stored events.jsonl);
`fire(snap, obs, recs)` at a post-turn point returns the SIGNALS names that hold now for the first time (each fires at
most once per run). `snap` is the turn's memory.Snapshot, `obs` the run's observe.Observer (or None), `recs` the
Observer records of this turn's shell results; both are duck-typed. `hits`: entry id -> requests whose tool call matched
the entry's footprint (at most HITS each). No I/O.
"""
import builtins
import os
import re
import shlex
import sys

from harness import condense, heredoc, observe, toolkit
from harness.memory import ERRLINE, WRITE_RE, ischeck, norm_err, plain_len, req_no
from harness.observe import HEREDOC
from harness.tools import MISSING, PIP_NAMES

PLATEAU_TOKENS, PLATEAU_SHARE, PLATEAU_CYCLES, PLATEAU_POINTS = 300_000, 0.5, 5, 8
# obs:stuck = the earliest of a measured sweep, STUCK_RUNS oracle runs over STUCK_EPOCHS edit epochs with
# no new best (the first mismatch survived a change: passing trials of one task mute parts 1-2 steps after it), or the
# plateau pair. Over 1,095 recorded trials: pass 0/864, fail 3/213 (at requests 16, 15 and 35). flat(6, 6) (the older
# repeated_compare) fired at request 22 of the first and the plateau at 27; the inferred check alone (request 14) fires on 4 passes
STUCK_RUNS = STUCK_EPOCHS = 2
DATA_READS = 3  # whole reads of one data file
MISSING_REQUESTS = 2  # distinct requests whose shell results name one missing module or command
# fs:still_missing ("still missing after an install attempt") latches only when an install command
# for that name ran between two sightings: the entry's own footprint family, or condense's package-manager install kind
# (and `apt-get install`, the command install the engine's own missing-tool hint names: tools._missing_hint)
INSTALL = re.compile(r"pip3? install\b|apt-get (?:download|install)\b|dpkg(?:-deb)? -x|" + condense.KINDS["install"])
KILLED = (137, 143, 144)  # the engine's own stop text starts "error:", so it never matches
HITS = 20
PEEK_EXT = (".csv", ".tsv", ".json", ".jsonl", ".npy", ".npz", ".db", ".sqlite")
READ_CMD = re.compile(r"^\s*(cat|head|tail|less|nl|sed -n \S+)\s+(-\S+\s+)*(\S+)\s*$")
SHELLS = ("shell", "bash", "sh", "run", "execute")
EXIT = re.compile(r"^exit code (-?\d+)")


# facts attached to the tool result that caused them (c1 a listed domain, c2 a removed part that beats the base, c3 a
# plateau, c4 a risky method; c5: no helper copies here, so the method in words): at most ATTACH_MAX per run, once per cause,
# each at most ATTACH_LEN chars; a domain size is stated up to DOMAIN_MAX values
ATTACH_MAX, ATTACH_LEN, DOMAIN_MAX, VALS_MIN, VAL_LEN = 3, 240, 2000, 4, 3
# ATTACH_LEN bounds the fact only; a command is never cut. One longer than CMD_INLINE goes into a script
# under <toolkit>/next/ (the agent writes it as verify writes failing/) and the line carries `<the executor's shell> <that script>`
CMD_INLINE, NEXT = 300, "next"
PLATEAU_RUNS, PLATEAU_EPOCHS = 8, 3  # c3: the plateau rule
STRLIST = re.compile(r"""[\[\(\{]\s*((?:[rbuf]?(["'])[^"'\n]{0,12}\2\s*,\s*){3,}[rbuf]?(["'])[^"'\n]{0,12}\3\s*,?\s*)[\]\)\}]""")
SPLITLIST = re.compile(r"""(["'])([A-Za-z0-9_ -]{7,})\1\.split\(\)""")
SHFOR = re.compile(r"\bfor\s+(\w+)\s+in\s+([^;\n`$*{}()]+?)\s*(?:;|\n)\s*do\b\s*([^\n]*(?:\n[^\n]*){0,4})")
PYFOR = re.compile(r"\bfor\s+(\w+)\s+in\s*$")
ASSIGN = re.compile(r"(\w+)\s*=\s*$")
PROG = re.compile(r"""(?:\b(?:subprocess|sp)\.(?:run|call|check_output|check_call|Popen|getoutput|getstatusoutput)|"""
                  r"""(?<![\w.])(?:check_output|check_call|Popen|getoutput)|\bos\.(?:system|popen))\(\s*\[?\s*f?["']([^"'{\n]+)"""
                  r"""|\[\s*["']([\w./-]+)["']\s*,\s*["']--?[A-Za-z]""")
UTILS = {"echo", "printf", "cat", "grep", "egrep", "sed", "awk", "test", "[", "ls", "cd", "mkdir", "rm", "cp", "mv", "touch",
         "head", "tail", "wc", "sort", "uniq", "true", "false", "sleep", "tr", "cut", "xargs", "find", "stat", "file", "du",
         "export", "unset", "pip", "pip3", "date", "bc", "expr", "seq", "basename", "dirname", "readlink", "realpath",
         "mktemp", "pwd", "wait", "diff", "cmp", "jq", "tee", "time", "apt-get", "git", "which", "command", "type", "kill", "pkill", "chmod", "ln"}
SH_SKIP = UTILS | {"do", "done", "then", "if", "fi", "else", "timeout", "env", "nohup", "time", "exec", "while", "for", "in"}
REMOVED = re.compile(r"^(?:no|without|mute|muted|zero|zeroed|drop|dropped|skip|skipped|ablate|ablated)(?:[_-]?([a-z][a-z0-9_]*))?$")
NOT_REMOVED = ("norm", "node", "non", "not", "now", "nois", "north", "nov", "nominal", "dropout", "zeros")
BASE = {"base", "baseline", "full", "orig", "original"}
BARE = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")  # an output line that is one number and nothing else
# c2 reads agreement with a reference only (a loss, accuracy or timing that improves when a part is removed
# is an ordinary ablation result, not a misread part)
AGREE = re.compile(observe._AGG + r"(?:diff|differences?|delta|err|errors?|mismatch\w*|dist|distances?|rmse?|mse|mae|cos|"
                   r"cosine|sim|similarity|corr\w*|match\w*|parity|agree\w*)")
NAMED = re.compile(r"(?<![\w./-])[\w./-]+\.\w{1,4}\b")  # a file a command names
REFS = re.compile(r"(?<![a-z])(?:ref|reference|expected|golden|oracle)(?![a-z])", re.I)  # ... against a fixed target
PRINTS = re.compile(r"^.*\b(?:print|echo|printf|console\.log|write)\b.*$", re.M)
ARRAYS_EXT = (".npy", ".npz", ".safetensors", ".pt", ".pth", ".bin", ".h5", ".ckpt")
GRID_EXT = (".npy", ".npz", ".safetensors")  # the containers readgrid.py loads; a .pt path would not run

# the gated lookup. The API-surface shapes of an error line, each with its owner and symbol
API_SHAPES = (
    ("module", re.compile(r"module '([A-Za-z_][\w.]*)' has no attribute '([A-Za-z_]\w*)'")),
    ("module", re.compile(r"cannot import name '([A-Za-z_]\w*)' from '([A-Za-z_][\w.]*)'")),  # (symbol, owner): swapped below
    ("type", re.compile(r"'([A-Za-z_]\w*)' object has no attribute '([A-Za-z_]\w*)'")),
    ("keyword", re.compile(r"(?<![\w.])(?:(?![A-Za-z_])[\w.])*+([A-Za-z_][\w.]*)\(\) got an unexpected keyword argument '([A-Za-z_]\w*)'")),
    ("command", re.compile(r"^([A-Za-z0-9_][\w.+-]*): (?:unrecognized|unknown|invalid) option '?(-{0,2}[\w-]+)'?")))
BUILTIN_TYPES = frozenset(n for n, v in vars(builtins).items() if isinstance(v, type) and not issubclass(v, BaseException))
STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))
API_REQUESTS = 3  # one error key seen at this many distinct requests
# a local doc read (a shell command or a read of an installed package's files or /usr/share/doc)
DOC_CMD = re.compile(r"(?:^|[\s;|&(])(?:man|info|pydoc3?)\s|-m\s+pydoc\b|\bhelp\(|\s--help\b|\s-h(?:\s|$)|\bpip3?\s+show\b")
DOC_PATH = re.compile(r"(?:site-packages|dist-packages|/usr/share/doc)/")
# the one-sided task-text veto (fixed phrases; it can only turn the lookup off)
VETO = re.compile(r"\b(?:do not|don't|never|must not|without|no)\W+(?:\w+\W+){0,3}?(?:internet|network|web|online|external|"
                  r"outside)\W+(?:\w+\W+){0,2}?(?:access|sources?|resources?|databases?|literature|references?|"
                  r"documentation|information|lookups?)\b|\buse only (?:the )?(?:information|data) (?:in|from)\b", re.I)
QUERY_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{1,40}")


def vetoed(task):
    """The task text forbids outside sources (computed once at start)."""
    return bool(VETO.search(str(task or "")))


def api_error(line, written=()):
    """(kind, owner, symbol) of an API-surface error line, else None. kind: stdlib, package, builtin, command,
    or keyword (a module function, owner its module). The owner is never a path or a file the run wrote."""
    for kind, rx in API_SHAPES:
        m = rx.search(line)
        if not m:
            continue
        owner, sym = (m[2], m[1]) if "cannot import" in rx.pattern else (m[1], m[2])
        if "/" in owner or owner.split(".")[0] in {os.path.splitext(w)[0] for w in written}:
            return None
        if kind == "type":
            return ("builtin", owner, sym) if owner in BUILTIN_TYPES else None  # a class of unknown origin: no lookup
        if kind == "keyword":  # only a dotted module function (`json.dumps()`): a bare name has no known owner
            if "." not in owner:
                return None
            owner = owner.rsplit(".", 1)[0]
        if kind == "command":
            return "command", owner, sym
        return ("stdlib" if owner.split(".")[0] in STDLIB else "package"), owner, sym
    return None


def api_query(owner, sym):
    """The local ranking query: identifiers of owner and symbol only, at most 4 words."""
    return " ".join(QUERY_WORD.findall(re.sub(r"[._]", " ", f"{owner} {sym}"))[:4])


def shape(v):
    return "".join("A" if c.isupper() else "a" if c.islower() else "9" if c.isdigit() else c for c in v)


def domain(sh):
    n = 1
    for c in sh:
        n *= 26 if c in "Aa" else 10 if c == "9" else 1
    return n


def value_lists(cmd):
    """c1: (loop variable or None, values) of each literal list of strings in a command (Python/JS lists, tuples, sets,
    "a b c".split(), shell for-loops), with the shell loop's body for its program."""
    out = []
    for m in STRLIST.finditer(cmd):
        vals = re.findall(r"""["']([^"'\n]*)["']""", m[1])
        pre = cmd[max(0, m.start() - 60):m.start()]
        v = PYFOR.search(pre) or None
        if v is None and (a := ASSIGN.search(pre)) and (f := re.search(r"\bfor\s+(\w+)\s+in\s+%s\b" % re.escape(a[1]), cmd)):
            v = f
        out.append((v[1] if v else None, vals, None))
    for m in SPLITLIST.finditer(cmd):
        out.append((None, m[2].split(), None))
    for m in SHFOR.finditer(cmd):
        out.append((m[1], [x.strip("'\"") for x in m[2].split()], m[3]))
    return out


def same_shape(vals):
    """The largest group of distinct short values of one shape holding a letter and only [A-Za-z0-9_-]; else []."""
    by = {}
    for v in dict.fromkeys(vals):
        if 0 < len(v) <= VAL_LEN and re.fullmatch(r"[A-Za-z0-9_-]+", v) and re.search(r"[A-Za-z]", v):
            by.setdefault(shape(v), []).append(v)
    best = max(by.values(), key=len, default=[])
    return best if len(best) >= VALS_MIN else []


def program(cmd, body, written):
    """c1: the program a command runs that the model did not write (a basename never written in this run), else None.
    A shell loop's program is the first command of its body (after assignments, `timeout N`, keywords; an echo stands for
    the commands in its `$(...)`); a Python list's is a subprocess/os call or an argv list anywhere in the command."""
    if body is not None:
        body = re.sub(r"(?m)(?:^|\s)#.*$", " ", body)  # comments
        body = re.sub(r"\b(?:echo|printf)\b[^;|&\n]*", lambda m: " ; ".join(re.findall(r"\$\(([^)]*)", m[0])) or " ", body)
        cands = []
        for seg in re.split(r"[;|&\n]+|\$\(", body):
            w = [x.strip("\"'`()") for x in seg.split()]
            t, skip, i = False, SH_SKIP - UTILS, 0
            while i < len(w) and (w[i] in skip or re.match(r"^\w+=", w[i]) or w[i] == "" or
                                  t and re.fullmatch(r"-\S*|\d+(?:\.\d+)?[smh]?", w[i])):
                t, i = w[i] == "timeout" or t, i + 1
            w = w[i:]
            if w and w[0] not in UTILS and not re.search(r"[$<>=]|^\d", w[0]):
                cands = [" ".join(w[:2])]
                break
            if w and w[0].startswith("$"):
                return None  # a program held in a variable: not nameable
        else:
            cands = []
    else:
        cands = [m[1] or m[2] for m in PROG.finditer(cmd)]
    for c in cands:
        w = c.split()
        if not w:
            continue
        p, run = w[0], w[0]
        if re.fullmatch(r"(?:python[\d.]*|node|bash|sh|ruby|perl|php)", os.path.basename(p)):
            p = next((x for x in w[1:] if not x.startswith("-")), None) if "-c" not in w and "-" not in w else None
            run = "%s %s" % (w[0], p)
        if p and os.path.basename(p) not in UTILS and os.path.basename(p) not in written and not p.startswith("$"):
            return run
    return None


def file_var(var, cmd):
    """c1: the loop variable names files (`$f.v`, `"$f"/x`, `/$f`, `{f}.txt`, `f + ".csv"`): a file list, not a value list."""
    if not var:
        return False
    v = re.escape(var)
    return bool(re.search(r"""\$\{?%s\}?["']?[./]\w|[\w/]/\$\{?%s\b|\{%s\}[./]\w|[\w/]/\{%s\}|\b%s\s*\+\s*["'][./]""" % (v, v, v, v, v), cmd))


def flag_of(var, cmd):
    """c1: the flag the loop variable is passed with (`"--code", c`, `--code {c}`, `--code "$c"`), else None."""
    if not var:
        return None
    v = re.escape(var)
    m = re.search(r"""["'](--?[A-Za-z][\w-]*)["']\s*,\s*(?:str\()?%s\b""" % v, cmd) or \
        re.search(r"(--?[A-Za-z][\w-]*)[ =]\{%s\}" % v, cmd) or re.search(r"""(--?[A-Za-z][\w-]*)[ =]"?\$\{?%s\b""" % v, cmd)
    return m[1] if m else None


def classes(res, vals):
    """c1: the distinct output classes of a result: lines naming a listed value with that value masked, else its lines."""
    lines = [x for x in res.splitlines()[1:] if x.strip()] if res.startswith("exit code") else [x for x in res.splitlines() if x.strip()]
    tok = re.compile(r"(?<![\w-])(%s)(?![\w-])" % "|".join(map(re.escape, vals)))
    named = [tok.sub("\0", x) for x in lines if tok.search(x)]
    return set(named) if len(named) >= 2 else set(lines)


FIRSTV = re.compile(r"""\bfor\s+(\w+)\s+in\s+(?:[\[(]\s*(['"]?)([^'",\])\s]*)\2|range\(\s*(-?\d+)(\s*,)?|(\{?-?\w[\w.-]*))""")
DEFAULT = re.compile(r"""\b(\w+)\s*=\s*(?:(['"])([^'"\n]*)\2|(-?\d+(?:\.\d+)?))(?=\s*[,)\n;])""")


def first_values(cmd):
    """Name -> a literal value it takes in `cmd`: the first value of a loop over a literal list, a
    range's start, a shell loop's first word or brace start, else a literal assignment or default (`seg='a'`)."""
    out = {}
    for m in DEFAULT.finditer(cmd):
        out.setdefault(m[1], m[3] if m[2] else m[4])
    for m in FIRSTV.finditer(cmd):
        v = m[3] if m[3] is not None else (m[4] if m[5] else "0") if m[4] is not None else m[6]
        if v is not None:
            out[m[1]] = re.sub(r"^\{(-?\w+)\.\..*", r"\1", v)
    return out


def full_base(cmd, prog, var, value, ok=None, flag=None):
    """(base, column) for vary.py: the program's full argument list with the listed field at `value` —
    from an argv list or a shell call of `prog` in `cmd` (loop variables and defaults put to a literal value), else from
    `ok`, the arguments of the run's newest exit-0 direct call of it; the column is the 1-based position of the field's
    value. None when no full list can be built."""
    want, vals = prog.split(), first_values(cmd)
    vals[var or "\0"] = value
    names = lambda w: os.path.basename(w) == os.path.basename(want[-1])  # noqa: E731
    cands = []
    for m in re.finditer(r"\[([^\[\]]*)\]", cmd):  # a Python argv list
        items = [x.strip() for x in m[1].split(",") if x.strip()]
        lit = [re.fullmatch(r"""(['"])(.*)\1""", x) for x in items]
        if len(items) > len(want) and all(lit[i] and lit[i][2] == want[i] or i == len(want) - 1 and lit[i] and names(lit[i][2])
                                          for i in range(len(want))):
            cands.append((True, items[len(want):]))
    for seg in re.split(r"[;|&\n]+|\$\(|\bdo\b|\bthen\b", cmd):  # a shell call
        w = [x.rstrip(")") if x.count(")") > x.count("(") else x for x in seg.replace('"', " ").split()]
        if len(w) > len(want) and w[:len(want) - 1] == want[:-1] and names(w[len(want) - 1]):
            cands.append((False, w[len(want):]))
    if ok:
        cands.append((False, ok.split()))
    for py, items in cands:  # in a Python list a bare name is a variable; in a shell call only $name is
        toks = []
        for x in items:
            if (q := re.fullmatch(r"""(['"])(.*)\1""", x)) and "$" not in q[2] and "{" not in q[2]:
                toks.append(q[2])
            elif (v := re.fullmatch(r"""(?:str\((\w+)\)|(\w+)|"?\$\{?(\w+)\}?"?)""", x)) and \
                    (n := v[1] or v[3] or (v[2] if py and not re.fullmatch(r"-?\d+(?:\.\d+)?", x) else None)):
                if n not in vals:
                    break
                toks.append(str(vals[n]))
            elif re.fullmatch(r"[\w./:=+-]+", x) and "$" not in x:
                toks.append(x)
            else:
                break
        else:
            if flag in toks[:-1]:
                toks[toks.index(flag) + 1] = value
            # vary.py splits a --base holding a comma on commas, so a token with one (single
            # or not) cannot be printed or run
            if value in toks and all(t and not re.search(r"\s", t) and "," not in t for t in toks):
                return " ".join(toks), toks.index(value) + 1
    return None


def named_classes(res, vals):
    """The output classes of the lines naming a listed value (that value masked)."""
    lines = [x for x in res.splitlines()[1:] if x.strip()] if res.startswith("exit code") else [x for x in res.splitlines() if x.strip()]
    tok = re.compile(r"(?<![\w-])(%s)(?![\w-])" % "|".join(map(re.escape, vals)))
    return {tok.sub("\0", x).strip() for x in lines if tok.search(x) and not x.startswith("[engine")}



def bare_first(res):
    """The value of a result's first output line when it is one number and the only such line, else None."""
    out = [x.strip() for x in str(res).splitlines()[1 if EXIT.match(str(res)) else 0:] if x.strip()]
    bare = [x for x in out if BARE.fullmatch(x)]
    return float(out[0]) if len(bare) == 1 and bare[0] == out[0] else None

def fit(parts):
    """Join (text, shrinkable[, command]) parts. A command part is never cut. Only a
    list part shrinks: (items, True, total), shown as its items joined by ", "; while the text outside command parts is
    over ATTACH_LEN it loses whole items from its end and says "and N more" (N of `total`; an item "..." stands for the
    rest and goes first); a text part is never cut, so no word is ever cut and no instruction is ever dropped."""
    def show(p, k=None):
        if not isinstance(p[0], (list, tuple)):
            return p[0]
        items = list(p[0])
        if k is None or k >= len(items):
            return ", ".join(items)
        real = [x for x in items[:k] if x != "..."]
        return ", ".join(real) + " and %d more" % (p[2] - len(real))
    over = len("".join(show(p) for p in parts)) - ATTACH_LEN - sum(len(show(p)) for p in parts if len(p) > 2 and p[2] is True
                                                                    and not isinstance(p[0], (list, tuple)))
    out = []
    for p in parts:
        t = show(p)
        if isinstance(p[0], (list, tuple)) and p[1] and over > 0:
            for k in range(len(p[0]) - 1, 0, -1):
                t2 = show(p, k)
                if len(t) - len(t2) >= over or k == 1:
                    over, t = over - (len(t) - len(t2)), t2
                    break
        out.append(t)
    return "".join(out)


def runnable(cmd, tkdir, cause, scripts, shell="sh"):
    """`cmd` itself when at most CMD_INLINE chars, else `<shell> <tkdir>/next/<cause>.sh` with the script
    recorded in `scripts` (path -> text) for the agent to write before the line is sent. `shell` is the
    executor's (tools.Local.shell: the shell every command runs with), set by the agent;
    the bound counts prose (memory.plain_len), so the form never depends on where the toolkit directory lies."""
    if plain_len(cmd) <= CMD_INLINE or not tkdir or scripts is None:
        return cmd
    path = "%s/%s/%s.sh" % (tkdir, NEXT, re.sub(r"[^\w-]", "_", cause))
    scripts[path] = cmd + "\n"
    return shell + " " + shlex.quote(path)


class Signals:
    def __init__(self, ledger=None):
        self.fp = toolkit.footprints(ledger)
        self.cwd, self.step, self.calls = "", 0, {}
        self.latched, self.fired = set(), set()
        self.reads, self.missing, self.installs = {}, {}, []  # path -> whole reads; name -> [(request, installs before)]
        self.hits = {}
        # call id -> (name, arguments, footprint entries matched); basenames written; written text by basename
        self.args, self.written, self.texts = {}, set(), {}
        self.entries = {e["id"]: e for e in (ledger or toolkit.load())["entries"]}
        self.attached = {}  # cause -> request
        self.c1_classes, self.okcalls = {}, {}  # (program, field) -> classes; program -> newest exit-0 args
        self.tkdir, self.grid, self.numpy = None, False, True  # helper copies' dir; array files listed; readgrid usable
        self.shell = "sh"  # the executor's shell, set by the agent (runnable's script word)
        self.listed, self.made = [], []
        # path -> array key names of a container (the agent's reader runs in the container; None in
        # a replay: no keys known), read at most once per path
        self.keys, self._keys = None, {}  # readable array containers listed at the start; changed since
        self.scripts = {}  # path -> text of a command too long to print inline (the agent writes it)
        self.enum = None  # the c1 fact's vary.py job (prog, base, vary, listed, step) until point (b) takes it
        self.outputs = False  # key `first_fact`, set by the agent: the job asks the fact for the outputs
        self.c2wide = True  # the wider reading of c2 (key `c2wide`)
        self.arms = []  # each c1 observation (program, field, classes so far), logged by the agent
        # API error key -> [(request, seq)] sightings and its (line, kind, owner, symbol); doc reads [(request,
        # seq, text)]; event counter; the one attempt is spent
        self.api, self.api_info, self.docs, self.seq, self.looked = {}, {}, [], 0, False
        self.premises = True  # key `premises`: an install attempt is needed

    def event(self, e):
        t = e.get("type")
        self.seq += 1
        if t == "start":
            self.cwd = str(e.get("cwd") or "")
        elif t == "change":  # a container the run wrote (by a tool or a script) is a readgrid input
            for p in e.get("paths") or ():
                if isinstance(p, str) and p.lower().endswith(GRID_EXT) and p not in self.made:
                    self.made.append(p)
        elif t == "request":
            self.step = req_no(e, self.step)
        elif t == "tool_call":
            try:
                a = heredoc.loads(e.get("arguments") or "{}")
            except ValueError:
                a = None
            a = a if isinstance(a, dict) else {}
            name = str(e.get("name"))
            shell = isinstance(a.get("command"), str) and name in SHELLS
            self.calls[e.get("id")] = shell
            text = a["command"] if shell else "%s\n%s" % (a.get("path", ""), a.get("content", a.get("new", ""))) \
                if name in ("write", "edit") else ""
            got = []
            for i, rx in self.fp.items() if text else ():
                h = self.hits.setdefault(i, []) if rx.search(text) else None
                if h is not None:
                    got.append(i)
                if h is not None and len(h) < HITS and (not h or h[-1] != self.step):
                    h.append(self.step)
            self.args[e.get("id")] = (name, a, got)
            doc = a["command"] if shell and (DOC_CMD.search(" " + a["command"]) or DOC_PATH.search(a["command"])) else \
                a.get("path") if name == "read" and DOC_PATH.search(str(a.get("path") or "")) else None
            if doc:  # a local doc read, by the text that names what it read
                self.docs.append((self.step, self.seq, str(doc)))
            if shell and INSTALL.search(a["command"]):  # an install attempt, for the names it mentions
                self.installs.append(a["command"].lower())
            if name in ("write", "edit") and isinstance(a.get("path"), str):
                b = os.path.basename(a["path"])
                self.written.add(b)
                if name == "write":
                    self.texts[b] = str(a.get("content", ""))[-20000:]
            elif shell:
                for rx in WRITE_RE:
                    self.written.update(os.path.basename(t) for t in rx.findall(a["command"]))
                for m in HEREDOC.finditer(a["command"]):  # `cat > x.py <<EOF ... EOF`: the script's text by name
                    if (t := re.findall(r">\s*['\"]?([\w./\-]+)", a["command"][max(0, m.start() - 80):m.start()])):
                        self.texts[os.path.basename(t[-1])] = m[4][-20000:]
            m = READ_CMD.match(a["command"]) if shell else None
            path = m[3] if m else a.get("path") if name == "read" and not {"offset", "limit", "symbol"} & a.keys() else None
            if isinstance(path, str) and path.lower().endswith(PEEK_EXT):
                p = os.path.normpath(os.path.join(self.cwd, path))
                self.reads[p] = self.reads.get(p, 0) + 1
                if self.reads[p] >= DATA_READS:
                    self.latched.add("exec:same_data_read")
        elif t == "tool_result" and (a_ := self.args.pop(e.get("id"), None) or True) and self.calls.pop(e.get("id"), False):
            res = str(e.get("content") or "")
            if (m := EXIT.match(res)) and m[1] == "0" and isinstance(a_, tuple):  # the newest exit-0 direct call
                for seg in re.split(r"[;|&\n]+", str(a_[1].get("command", ""))):
                    w = seg.split()
                    if len(w) > 1 and not re.search(r"[$`'\"<>(){}]", seg) and os.path.basename(w[0]) not in UTILS | self.written \
                            and not re.fullmatch(r"python[\d.]*|node|bash|sh|ruby|perl|php|cd|export|for|do|done|if|then|fi", w[0]):
                        self.okcalls[os.path.basename(w[0])] = " ".join(w[1:])
            if (m := EXIT.match(res)) and int(m[1]) in KILLED:
                self.latched.add("exec:killed")
            self._missing(res)
            for key, info in self._api_lines(res):  # sightings per request
                s = self.api.setdefault(key, [])
                self.api_info[key] = info
                if not s or s[-1][0] != self.step:
                    s.append((self.step, self.seq))
        elif t == "notes":  # under `notes=after` a repeated error's only copy may be the memory note
            self._missing(str(e.get("text") or ""))

    def _api_lines(self, text):
        """[(key, (line, kind, owner, symbol))] of the error lines of a shell result with an API-surface shape. The
        key is norm_err of the line plus owner and symbol (norm_err folds every quoted name into 'S')."""
        out = []
        for m in ERRLINE.finditer(text):
            if (a := api_error(m[0], self.written)):
                out.append((norm_err(m[0]) + "|" + a[1] + "|" + a[2], (m[0].strip()[:300],) + a))
        return out

    def need(self, cid, res):
        """(line, kind, owner, symbol, query) when the lookup gate holds at the shell result `res` of
        call `cid` (fed after its tool_call event, before its tool_result event, as `attach`), else None. The key
        at API_REQUESTS distinct requests (this one counted); a local doc read naming the owner after its first
        sighting, and a sighting at a later request than that read. Pure: no state changes (the caller spends the attempt
        with `looked`); the veto and the slot are the caller's."""
        if self.looked or not self.calls.get(cid):
            return None
        for key, info in self._api_lines(str(res or "")):
            s = self.api.get(key, []) + ([] if self.api.get(key) and self.api[key][-1][0] == self.step else
                                         [(self.step, self.seq + 1)])
            if len({r for r, _ in s}) < API_REQUESTS:
                continue
            owner = info[2]
            word = re.compile(r"(?<![\w.])%s(?![\w])" % re.escape(owner.split(".")[0]), re.I)
            if any(q > s[0][1] and word.search(txt) and any(r > dr for r, _ in s) for dr, q, txt in self.docs):
                return info + (api_query(owner, info[3]),)
        return None

    def _missing(self, text):
        """A missing module or command named in `text` at this request; latched when it is seen again at a later request
        after an install command naming it (its import name or pip name, or the command) ran since a sighting."""
        for m in MISSING.finditer(text):
            top = m[1].split(".")[0] if m[1] else m[2]
            n = ("module:" if m[1] else "command:") + top
            s = self.missing.setdefault(n, [])
            words = {top.lower(), PIP_NAMES.get(top, top).lower()}
            tried = any(re.search(r"(?<![\w.-])%s(?![\w.-])" % re.escape(w), c) for c in self.installs[s[0][1]:]
                        for w in words) if s else False
            if s and (tried or not self.premises and len({x[0] for x in s} | {self.step}) >= MISSING_REQUESTS) \
                    and self.step != s[0][0]:
                self.latched.add("fs:still_missing")
            if not s or self.step != s[-1][0]:
                s.append((self.step, len(self.installs)))  # (request, installs seen before this sighting)

    def holds(self, snap=None, obs=None, recs=()):
        """The SIGNALS names that hold now."""
        now = set(self.latched)
        if obs is not None and (any(obs.sweep(r)[0] for r in recs if r) or obs.flat(n=STUCK_RUNS, epochs=STUCK_EPOCHS)):
            now.add("obs:stuck")
        if snap is not None and snap.healthy and snap.tokens_since_gain is not None and snap.budget:
            spent = snap.budget[2] or 0
            if snap.tokens_since_gain >= max(PLATEAU_TOKENS, PLATEAU_SHARE * spent) and \
                    snap.edit_check_cycles >= PLATEAU_CYCLES and snap.metric_points >= PLATEAU_POINTS:
                now.add("obs:stuck")
        return now

    def fire(self, snap=None, obs=None, recs=()):
        """The names that hold now for the first time, in SIGNALS order."""
        new = [s for s in toolkit.SIGNALS if s in self.holds(snap, obs, recs) and s not in self.fired]
        self.fired.update(new)
        return new

    def listing(self, files):
        """The start listing: any array file (c3 offers readgrid) and the containers readgrid loads (c2/c3 --arrays)."""
        fs = [str(f) for f in files or ()]
        self.grid = any(f.lower().endswith(ARRAYS_EXT) for f in fs)
        self.listed = [f for f in fs if f.lower().endswith(GRID_EXT)]

    def arrays(self):
        """The --arrays value: the one readable container the run changed, else the one listed (absolute
        under the run's cwd); None when none or several are known (the line then says it in words)."""
        for got in (self.made, self.listed):
            if got:
                return os.path.normpath(os.path.join(self.cwd or "/", got[0])) if len(got) == 1 else None
        return None

    # ---- facts attached to the result that caused them
    def room(self, cause):
        """A slot is free for `cause`: at most ATTACH_MAX per run, and every cause but c1 and c2
        (c3, c4, c5, c6) takes at most ATTACH_MAX - 1 of them, so one stays for c1 or c2."""
        if len(self.attached) >= ATTACH_MAX:
            return False
        return cause in ("c1", "c2") or sum(not c.startswith(("c1", "c2")) for c in self.attached) < ATTACH_MAX - 1

    def attach(self, cid, res, obs=None, rec=None):
        """(cause, line) for the result `res` of call `cid`, fed after its tool_call event and before its tool_result
        event; `rec` the Observer's record of this result (or None). One line per result, once per cause (c1, c2, c3,
        c4:<entry>), at most ATTACH_MAX per run; else None."""
        if len(self.attached) >= ATTACH_MAX or cid not in self.args:
            return None
        name, a, got = self.args[cid]
        res = str(res or "")
        cmd = a["command"] if isinstance(a.get("command"), str) and name in SHELLS else None
        for cause, fn in (("c1", self._c1), ("c2", self._c2), ("c3", self._c3)):
            if cause not in self.attached and self.room(cause) and (line := fn(cmd, res, obs, rec)):
                self.attached[cause] = self.step
                return cause, line
        for i in got if not any(c.startswith("c4:") for c in self.attached) and self.room("c4") else ():
            if "c4:" + i not in self.attached and (line := self._c4(i, obs)):
                self.attached["c4:" + i] = self.step
                return "c4:" + i, line
        return None

    def _c1(self, cmd, res, obs, rec):
        """Own value list: a program the model did not write run over a literal list of VALS_MIN or more same-shape short
        values. Never on an error result; the output classes of the listed values accumulate over the
        run's results for that program and field (two or more needed, not in one result). The vary.py command carries
        the program's full argument list (full_base), else the method in words."""
        if not EXIT.match(res) or EXIT.match(res)[1] != "0":
            return None
        for var, vals, body in value_lists(cmd) if cmd else ():
            grp = same_shape(vals)
            prog = program(cmd, body, self.written) if grp and not file_var(var, cmd) else None
            # only a domain vary.py runs whole (above DOMAIN_MAX it samples, so "all" would be false)
            if not prog or (n := domain(shape(grp[0]))) > DOMAIN_MAX:
                continue
            flag = flag_of(var, cmd)
            seen = self.c1_classes.setdefault((prog, flag or var), set())
            got_ = named_classes(res, grp)
            seen |= got_
            if got_:  # an observation that counts toward the c1 fact is logged
                self.arms.append({"cause": "c1", "request": self.step, "prog": prog[:120], "field": str(flag or var)[:40],
                              "values": len(grp), "classes": len(seen)})
            if len(seen) < 2:
                continue
            # the count clause ("N values ... a shape with M") is never shrunk; the names and examples are
            fact = [("[engine: request %d ran " % self.step, False), (prog, False),  # never cut
                    (" on %d values you listed of a shape with %d" % (len(grp), n), False),
                    (" (", False), (grp[:3] + ["..."] * (len(grp) > 3), True, len(grp)), ("). ", False)]
            got = full_base(cmd, prog, var, grp[0], self.okcalls.get(os.path.basename(prog.split()[-1])), flag)
            if self.tkdir and got:  # the enumeration job verification point (b) may run (key `enumerate`)
                self.enum = {"prog": prog, "base": got[0], "vary": got[1], "listed": list(grp), "step": self.step,
                             **({"outputs": True} if self.outputs else {})}
            if self.arms and self.arms[-1]["request"] == self.step:
                self.arms[-1]["enum"] = bool(self.tkdir and got)
            if self.tkdir and got:  # every value in a printed command is shell-quoted
                c_ = "python3 %s --ref %s --base %s --vary %d" % (
                    shlex.quote(self.tkdir + "/vary.py"), shlex.quote(prog + " {}"), shlex.quote(got[0]), got[1])
                tail = [("All, by output class, one call: ", False), (runnable(c_, self.tkdir, "c1", self.scripts, self.shell), False, True),
                        ("]", False)]
            else:  # c5 (no helper copies) or no full argument list known: the method in words
                tail = [("Run it over every value of that shape in one script, its other arguments fixed, and group the "
                         "values by output; small groups are special.]", False)]
            return fit(fact + tail)
        return None

    def _direction(self, cmd, res, rows):
        """c2: "higher" or "lower" from this result only: the agreement words (AGREE) of the print lines of the command
        and of the scripts it names, the result's lines without digits and its row names; None when none or both."""
        text = "\n".join(PRINTS.findall(cmd or ""))
        for w in NAMED.findall(cmd or ""):
            text += "\n" + "\n".join(PRINTS.findall(self.texts.get(os.path.basename(w), "")))
        text += "\n" + "\n".join(x for x in res.splitlines() if not re.search(r"\d", x))
        ds = {observe.direction(w) for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text) + [r.name for r in rows]
              if any(AGREE.fullmatch(p) for p in re.split(r"[^a-z0-9]+", w.lower()))} - {None}
        return ds.pop() if len(ds) == 1 else None

    def _ref(self, cmd):
        """The command or a script it names measures against a reference (ref, reference, expected,
        golden, oracle as a word part): removal beating base means a misread part only when the target is fixed."""
        return bool(REFS.search(cmd) or any(REFS.search(self.texts.get(os.path.basename(w), ""))
                                            for w in NAMED.findall(cmd)))

    def _part(self, path, who, words):
        """`path:token` when the removed label's own part (`norouted` -> routed, `no ffn` -> ffn) is
        in an array key of the known container; else the container itself (no placeholder)."""
        m = REMOVED.match(who)
        tok = (m[1] if m and m[1] else next(iter(words[words.index(who) + 1:]), "") if who in words else "") or ""
        if tok and self.keys is not None:
            if path not in self._keys:
                try:
                    self._keys[path] = [str(k) for k in self.keys(path) or ()]
                except Exception:  # an unreadable container: no keys, never a dead layer
                    self._keys[path] = []
            if any(tok.lower() in k.lower() for k in self._keys[path]):
                return "%s:%s" % (path, re.escape(tok))
        return path

    def _c2(self, cmd, res, obs, rec):
        """Removal beats base: a row labelled as a removed part scores better than the base row in one result.
        The base may be the result's first output line when that line is its only bare number (an ablation
        that prints the whole model's value first), and in a "<index> no <part> <value>" row the row's name is the removed part."""
        if cmd is None:
            return None
        rows = observe.rows(res, legacy=False)
        lab = lambda r: [r.name] + r.variant.lower().split()  # noqa: E731
        rem = lambda w, ws: bool(m := REMOVED.match(w)) and not w.startswith(NOT_REMOVED) and (m[1] is not None or len(ws) > 1)  # noqa: E731
        # the word before the number's label is a bare removal word ("no", "without"): the label is the removed part
        cut = lambda r: next((w for w in r.variant.lower().split()[-1:] if rem(w, lab(r)) and not REMOVED.match(w)[1]), None) \
            if self.c2wide else None  # noqa: E731  (key `c2wide`; off: the older, narrower rule)
        metric = lambda r: "" if r.name in BASE or rem(r.name, [r.name]) or cut(r) else r.name  # noqa: E731
        bases = [r for r in rows if not r.summary and any(w in BASE for w in lab(r)) and not any(rem(w, lab(r)) for w in lab(r))]
        gone = [r for r in rows if not r.summary and any(rem(w, lab(r)) for w in lab(r))]
        if gone and not bases and self.c2wide and (b_ := bare_first(res)) is not None:
            bases = [observe.Row("", "base", b_)]
        if not bases or not gone or (d := self._direction(cmd, res, rows)) is None or not self._ref(cmd):
            return None
        for b in bases:
            for r in gone:
                if metric(r) == metric(b) and not observe._close(r.value, b.value) and (r.value > b.value) == (d == "higher"):
                    who = next((w for w in lab(r) if rem(w, lab(r))), r.name)
                    words = [cut(r), r.name] if cut(r) else lab(r)
                    fact = [("[engine: %s %.4g beats base %.4g (%s better)" % (" ".join(words) if cut(r) else who, r.value,
                                                                                b.value, d), False),
                            (". ", False)]  # the numbers never shrink
                    return fit(fact + self._grid("c2", d, self._part(a_, words[0] if cut(r) else who, words)
                                                 if (a_ := self.arrays()) else None, "Score its readings"))
        return None

    def _grid(self, cause, d, arrays, what):
        """The tail of a c2/c3 line: the scorer contract and a readgrid.py command over the one known
        container (never cut, never a placeholder); without one, in words which file the model writes; c5: words only."""
        if self.tkdir and self.numpy and arrays:
            c_ = "python3 %s score.py --arrays %s --%s" % (shlex.quote(self.tkdir + "/readgrid.py"), shlex.quote(arrays), d)
            return [("%s: write score.py defining score(arrays) -> float (%s is better), then " % (what, d), False),
                    (runnable(c_, self.tkdir, cause, self.scripts, self.shell), False, True), ("]", False)]
        if self.tkdir and self.numpy:
            return [("%s with score.py (score(arrays) -> float, %s is better) and readgrid.py on the file holding them: " % (
                what, d), False), ("python3 %s --help" % shlex.quote(self.tkdir + "/readgrid.py"), False, True), ("]", False)]
        return [("Score every reading of its arrays (each axis order and split) together.]", False)]

    def _c3(self, cmd, res, obs, rec):
        """Plateau: the oracle's primary series has no new best in PLATEAU_RUNS runs over PLATEAU_EPOCHS edit epochs,
        at a run of the oracle."""
        if obs is None or not rec or rec.get("key") != obs.oracle() or not obs.flat(PLATEAU_RUNS, PLATEAU_EPOCHS):
            return None
        b, d = obs.best(), obs.direction()
        # a plateau at a solved state is none: an error of zero; a score (no known best value) whose named
        # check exited 0 this run (the exit code alone)
        if observe._close(b["value"], 0) if d == "lower" else rec.get("exit_ok") and ischeck(cmd, obs.named):
            return None
        n = sum(r["seq"] > b["seq"] for r in obs.runs.get(obs.oracle(), ()))
        fact = [("[engine: best %s %.4g (request %s) has not improved in %d runs of this command" % (
            obs.primary() or "value", b["value"], b["step"], n), False), (". ", False)]  # numbers kept
        if self.tkdir and (self.grid or self.made) and self.numpy:
            tail = self._grid("c3", d, self.arrays(), "Score all readings of the suspect arrays jointly")
        elif self.tkdir:  # the scorer contract, then the command (never cut)
            c_ = "python3 %s score.py --axis part=0,1 --%s" % (shlex.quote(self.tkdir + "/sweep.py"), d)
            tail = [("Score every variant of the suspect part in one process: write score.py defining score(cfg) -> float "
                     "(%s is better; cfg['part'] picks the variant), then " % d, False),
                    (runnable(c_, self.tkdir, "c3", self.scripts, self.shell), False, True), ("]", False)]
        else:  # c5
            tail = [("Mute each part in turn, then score every variant of the worst part together in one script.]", False)]
        return fit(fact + tail)

    @staticmethod
    def _filled(a, obs):
        """The attach text with PROG and BASE taken from the observed check (`PROG ... BASE`, its last
        argument varied), unchanged without placeholders; None when they cannot be filled (no check, no argument)."""
        if "PROG" not in a and "BASE" not in a:
            return a
        k = obs.oracle() if obs is not None else None
        w = str(k or "").split()
        if len(w) < 2 or w[-1].startswith("-") or re.search(r"\.\w{1,4}$|/", w[-1]) or any(q in str(k) for q in "'\"\n<>|;&$`"):
            return None
        return a.replace("PROG", " ".join(w[:-1])).replace("BASE", w[-1])

    def _c4(self, i, obs=None):
        """A footprint match of an entry with a risk text and an `attach` method (generic risk reminders
        alone fired on 19 passing trials and were never acted on): the fact, the risk and the method."""
        e = self.entries.get(i) or {}
        if not e.get("risk") or not e.get("attach"):
            return None
        fact = "[engine: request %d: %s; its risk: %s" % (self.step, e.get("name", i), e["risk"].split(";")[0])
        a = e.get("attach")
        if a and self.tkdir and (a := self._filled(a, obs)):
            tail = "; " + re.sub(r"python3 ([\w.]+\.py)", lambda m: "python3 %s/%s" % (self.tkdir, m[1]), a) + "]"
        else:  # c5, or no observed check to fill the command from: the method in words
            a = e["attach"]
            tail = "; " + a.split(":")[0] + "]"
        return fit([(fact, False), (tail, False)])  # a sentence is never cut
