"""Key `strength`: can the model's own green check fail on the code it is meant to test?

First-order mutants (mutation analysis: DeMillo, Lipton, Sayward 1978; Hamlet 1977) of the lines the run changed are
written into a COPY of the workspace under the toolkit directory, never into the deliverable, and the check is rerun
there with its paths rewritten to the copy. One killed mutant per file is enough ("the check can fail"); a file whose
every mutant leaves the check green is `weak`. Pure: no shell, no file I/O, no import of the engine's loop; `measure()` takes
the run and write callables the agent (or a test) supplies.
"""
import ast
import bisect
import difflib
from collections import Counter
import os
import re
import shlex

from . import memory

from . import heredoc

MUTANTS_MAX, MUTANTS_MIN = 12, 3  # mutants per point; fewer than MUTANTS_MIN for a file: no verdict for it
COPY_MAX = 64 << 20  # bytes of workspace the copy may hold
EXT_MAX = 40  # sibling files copied beside a check script outside the workspace
DIR = "strength"
PY = (".py",)
TOKEN = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".hpp", ".java", ".rb",
         ".sh", ".kt", ".cs", ".php", ".swift", ".scala")
LINKED = ("node_modules", ".venv", "venv")  # dependency trees: linked into the copy, never copied
# runner caches inside a dependency tree (node_modules/.cache, .vite, ...) are never linked: a
# node_modules is linked entry by entry without them, so a cache a check writes lands in the copy, not the real tree
# (Python bytecode in a venv is off: PYTHONDONTWRITEBYTECODE)
NM_CACHES = (".cache", ".vite", ".vitest", ".parcel-cache", ".turbo", ".angular", ".nx", ".eslintcache")
SKIPPED = (".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".cache")


def supported(path):
    return str(path).endswith(PY + TOKEN)


DIFF_MAX = 4_000_000  # middle line pairs above which changed_lines counts lines instead of aligning them


def split_lines(text):
    """The lines of `text` as Python's parser and an editor count them: a newline ends one, a form feed or a Unicode
    separator does not (str.splitlines splits there too, and every line number after it was off by one)."""
    out = re.split(r"\r\n|\r|\n", text)
    return out[:-1] if out[-1] == "" else out


def changed_lines(old, new):
    """1-based line numbers of `new` that differ from `old` (None: a new file, every line)."""
    b = split_lines(new)
    if old is None:
        return set(range(1, len(b) + 1))
    a, i, k = split_lines(old), 0, 0
    # the common head and tail are cut first, so difflib (quadratic on a run of equal lines) sees only the
    # middle. shortcut: two edits far apart around many equal lines stay slow; bound the middle if that shows up
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    while k < min(len(a), len(b)) - i and a[-1 - k] == b[-1 - k]:
        k += 1
    got = set()
    if (len(a) - i - k) * (len(b) - i - k) > DIFF_MAX:  # difflib is cubic on shuffled short lines; above
        left = Counter(a[i:len(a) - k])  # DIFF_MAX line pairs a changed line is one of b's middle not in a's (multiset)
        for j in range(i, len(b) - k):
            if left[b[j]] > 0:
                left[b[j]] -= 1
            else:
                got.add(j + 1)
        return got
    for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, a[i:len(a) - k], b[i:len(b) - k], autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            got.update(range(i + j1 + 1, i + j2 + 1))
    return got


# ---- Python: ast node positions, the original bytes spliced (every other byte kept)
FLIP = {ast.Lt: ">=", ast.GtE: "<", ast.Gt: "<=", ast.LtE: ">", ast.Eq: "!=", ast.NotEq: "==", ast.In: "not in",
        ast.NotIn: "in", ast.Is: "is not", ast.IsNot: "is"}
SHIFT = {ast.Lt: "<=", ast.LtE: "<", ast.Gt: ">=", ast.GtE: ">"}


class _Src:
    def __init__(self, text):
        self.b = text.encode("utf-8")
        self.starts, n = [0], 0
        for ln in self.b.splitlines(keepends=True):
            n += len(ln)
            self.starts.append(n)

    def span(self, node):
        return (self.starts[node.lineno - 1] + node.col_offset, self.starts[node.end_lineno - 1] + node.end_col_offset)

    def seg(self, node):
        a, z = self.span(node)
        return self.b[a:z].decode("utf-8", "replace")

    def put(self, edits, start=0, end=None):
        """`edits`: [(start, end, new text)], non-overlapping -> the new text (of the bytes from `start` to `end`)."""
        out = self.b[start:end]
        for a, z, t in sorted(edits, reverse=True):
            out = out[:a - start] + t.encode("utf-8") + out[z - start:]
        return out.decode("utf-8", "replace")


def _within(tree, *kinds):
    """For each node of `tree`, which of `kinds` (tuples of node types) one of its ancestors is: {node: (bool, ...)}."""
    got = {tree: (False,) * len(kinds)}
    for p in ast.walk(tree):  # parents before children
        here = tuple(a or isinstance(p, k) for a, k in zip(got[p], kinds))
        for c in ast.iter_child_nodes(p):
            got[c] = here
    return got


def py_mutants(text, lines):
    """[(op, line, old, new, text)] for the Python source `text`, nodes on `lines` only; at most MUTANTS_MAX of one operator
    kind (a point runs no more in all): each holds the whole text and is compiled, so all of a large file's took minutes."""
    try:
        tree = ast.parse(text)
        compile(tree, "<original>", "exec")  # so a mutant compiles when the one statement it changes does
    except (SyntaxError, ValueError, MemoryError, RecursionError, OverflowError):  # the parser's stack on deep model text
        return []
    # only the top-level statements that hold a line of `lines`: a 256 KB file has half a million nodes
    first = lambda n: min([n.lineno] + [d.lineno for d in getattr(n, "decorator_list", ())])  # noqa: E731
    want = sorted(lines)
    tree.body = [n for n in tree.body if (i := bisect.bisect_left(want, first(n))) < len(want) and want[i] <= n.end_lineno]
    src, good, seen, count, tried = _Src(text), [], {text}, Counter(), Counter()
    at = [src.starts[first(n) - 1] if first(n) < n.lineno else src.span(n)[0] for n in tree.body]  # a statement with its decorators
    ends = [src.span(n)[1] for n in tree.body]
    within = _within(tree, ast.JoinedStr, ast.Subscript, (ast.FunctionDef, ast.AsyncFunctionDef))

    def add(op, node, edits, old, new):
        if count[op] >= MUTANTS_MAX or tried[op] >= 4 * MUTANTS_MAX:
            return
        tried[op] += 1
        if (t := src.put(edits)) in seen:
            return
        i = bisect.bisect_left(ends, edits[0][1])  # the statement the edits are in
        try:
            compile(src.put(edits, at[i], ends[i]), "<mutant>", "exec")
        except (SyntaxError, ValueError, MemoryError, RecursionError, OverflowError):
            return
        seen.add(t)
        count[op] += 1
        good.append((op, node.lineno, old, new, t))
    for n in ast.walk(tree):
        if not hasattr(n, "lineno") or getattr(n, "end_lineno", None) is None or n.lineno not in lines:
            continue
        in_fstring, in_index, in_function = within[n]
        if in_fstring:  # f-string parts carry no usable positions on older Pythons
            continue
        if isinstance(n, ast.Compare) and len(n.ops) == 1 and type(n.ops[0]) in FLIP:
            a, z = src.span(n)
            left, right = src.seg(n.left), src.seg(n.comparators[0])
            for op, table in (("relational flip", FLIP), ("boundary shift", SHIFT)):
                if type(n.ops[0]) in table:
                    new = "(%s %s %s)" % (left, table[type(n.ops[0])], right)
                    add(op, n, [(a, z, new)], src.seg(n), new)
        elif isinstance(n, ast.Constant) and isinstance(n.value, bool):
            a, z = src.span(n)
            add("boolean negation", n, [(a, z, str(not n.value))], str(n.value), str(not n.value))
        elif isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not in_index:
            a, z = src.span(n)
            old = src.seg(n)
            for v in [n.value + 1] + ([0] if n.value != 0 else []):
                try:
                    r = repr(v)  # int -> str refuses a value over 4300 digits
                except ValueError:
                    continue
                if r not in ("inf", "nan"):  # a name, not a number: the file would fail for that, not for the value
                    add("constant", n, [(a, z, r)], old, r)
        elif isinstance(n, (ast.If, ast.While, ast.IfExp)) and getattr(n.test, "end_lineno", None):
            a, z = src.span(n.test)
            add("boolean negation", n, [(a, z, "(not (%s))" % src.seg(n.test))], src.seg(n.test), "not (...)")
        elif isinstance(n, ast.Return) and n.value is not None and not (isinstance(n.value, ast.Constant)
                                                                         and n.value.value is None):
            a, z = src.span(n.value)
            add("return value", n, [(a, z, "None")], src.seg(n.value), "None")
        elif isinstance(n, ast.Call) and len(n.args) >= 2 and not any(isinstance(x, ast.Starred) for x in n.args[:2]):
            s0, s1 = src.span(n.args[0]), src.span(n.args[1])
            t0, t1 = src.seg(n.args[0]), src.seg(n.args[1])
            if t0 != t1:
                add("swapped argument", n, [(s0[0], s0[1], t1), (s1[0], s1[1], t0)], "%s, %s" % (t0, t1), "%s, %s" % (t1, t0))
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Expr)) and n.lineno == n.end_lineno \
                and in_function \
                and not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)):
            a, z = src.span(n)
            add("removed statement", n, [(a, z, "pass")], src.seg(n), "pass")
    return good


# ---- other languages: a conservative token operator, changed lines only, outside strings and comments
TOK = [(r"(?<=\s)<=(?=\s)", "<", "boundary shift"), (r"(?<=\s)<(?=\s)", "<=", "boundary shift"),
       (r"(?<=\s)>=(?=\s)", ">", "boundary shift"), (r"(?<=\s)>(?=\s)", ">=", "boundary shift"),
       (r"(?<=\s)===(?=\s)", "!==", "relational flip"), (r"(?<=\s)!==(?=\s)", "===", "relational flip"),
       (r"(?<=\s)==(?=\s)", "!=", "relational flip"), (r"(?<=\s)!=(?=\s)", "==", "relational flip"),
       (r"&&", "||", "boolean negation"), (r"\|\|", "&&", "boolean negation"),
       (r"(?<=\s)-(lt|le|gt|ge|eq|ne)(?=\s)", None, "relational flip"),
       (r"(?<![\w.$#])\d+(?![\w.])", None, "constant")]
SH_FLIP = {"lt": "-ge", "ge": "-lt", "gt": "-le", "le": "-gt", "eq": "-ne", "ne": "-eq"}
QUOTE = heredoc.grammar(r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'', r"`[^`\n]*`", "\"'")  # string literals


def _mask(line, ext):
    """`line` with string literals and a trailing comment blanked (same length)."""
    m = heredoc.sub(line, QUOTE, lambda x: " " * len(x[0]))
    for c in (("#",) if ext in (".rb", ".sh") else ("//", "/*")) + (("#",) if ext == ".php" else ()):
        i = m.find(c)
        if i >= 0 and (c != "#" or i == 0 or m[i - 1].isspace()):
            m = m[:i] + " " * (len(m) - i)
    return m


def token_mutants(text, lines, ext):
    """[(op, line, old, new, text)] on `lines`; at most MUTANTS_MAX of one operator kind (see py_mutants)."""
    rows, good, seen, count = text.split("\n"), [], {text}, Counter()
    in_block = False
    for i, line in enumerate(rows, 1):
        if "/*" in line and "*/" not in line:
            in_block = True
        if in_block:
            in_block = "*/" not in line
            continue
        if i not in lines:
            continue
        m = _mask(line, ext)
        if m.lstrip().startswith(("import ", "#include", "use ", "package ", "require")):
            continue
        for rx, rep, op in TOK:
            if rx.startswith(r"(?<=\s)-(") and ext != ".sh":
                continue
            for x in re.finditer(rx, m) if count[op] < MUTANTS_MAX else ():
                if rep is None and op != "relational flip" and len(x[0]) > 4000:
                    continue  # int() refuses a literal over 4300 digits; one that long is data, never mutated
                new = rep if rep is not None else SH_FLIP[x[1]] if op == "relational flip" else str(int(x[0]) + 1)
                row = line[:x.start()] + new + line[x.end():]
                if (t := "\n".join(rows[:i - 1] + [row] + rows[i:])) not in seen:
                    seen.add(t)
                    count[op] += 1
                    good.append((op, i, x[0], new, t))
                break  # one site per operator per line
    return good


def mutants(path, text, lines):
    """[(op, line, old, new, text)] of `path`, or [] when its language is not supported."""
    ext = os.path.splitext(str(path))[1]
    if ext in PY:
        return py_mutants(text, lines)
    if ext in TOKEN:
        return token_mutants(text, lines, ext)
    return []


def spread(per_file, limit=MUTANTS_MAX):
    """Round-robin over files, and within a file over operator kinds: [(file index, mutant)], at most `limit`."""
    queues = []
    for ms in per_file:
        by = {}
        for m in ms:
            by.setdefault(m[0], []).append(m)
        q, kinds = [], list(by)
        while any(by.values()):
            for k in kinds:
                if by[k]:
                    q.append(by[k].pop(0))
        queues.append(q)
    out = []
    while len(out) < limit and any(queues):
        for i, q in enumerate(queues):
            if q and len(out) < limit:
                out.append((i, q.pop(0)))
    return out


def poison(path):
    """Text that fails as soon as the file is loaded: the probe that the check reads the copy."""
    ext = os.path.splitext(str(path))[1]
    if ext in PY:
        return "raise ImportError('engine check-strength probe')\n"
    if ext in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
        return "throw new Error('engine check-strength probe');\n"
    if ext == ".sh":
        return "exit 97\n"
    if ext == ".rb":
        return "raise 'engine check-strength probe'\n"
    return "@@@ engine check-strength probe @@@\n"


# ---- the copy and the path override
SCRIPT_TOK = re.compile(r"""(?<![\w./-])((?:/|\./|\.\./)?[\w./-]+\.(?:py|js|mjs|cjs|ts|sh|rb|pl))(?![\w.-])""")


def outside(cmd, ws, cwd):
    """Absolute paths of the script files `cmd` names that lie outside the workspace `ws`."""
    ws, got = ws.rstrip("/"), []
    wr = os.path.realpath(ws).rstrip("/")
    for m in SCRIPT_TOK.finditer(str(cmd)):
        p = os.path.normpath(os.path.join(cwd or ws, m[1]))
        r = os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))  # folders by their physical path (macOS /var)
        if not any(x == w or x.startswith(w + "/") for x, w in ((p, ws), (r, wr))) and p not in got:
            got.append(p)
    return got


def _root_rx(ws):
    return re.compile(r"(?<![\w.-])%s(?=/|$|[\s'\"`;&|)<>:])" % re.escape(ws.rstrip("/")))


def moved(cmd, ws, cwd, copy):
    """`cmd` with each outside script it names -> its copy under <copy>/ext and the workspace root -> <copy>/ws."""
    ws, c = ws.rstrip("/"), str(cmd)
    for p in outside(cmd, ws, cwd):
        for tok in {p, os.path.relpath(p, cwd or ws)}:
            c = re.sub(r"(?<![\w./-])%s(?![\w.-])" % re.escape(tok), lambda _: shlex.quote(copy + "/ext" + p), c)
    return _root_rx(ws).sub(lambda _: copy + "/ws", c)


def rewrite(cmd, ws, cwd, copy):
    """The check command run from the copy: each outside script named in it -> its copy under <copy>/ext, the workspace
    root -> <copy>/ws, and a leading cd into the copy of the check's cwd. None when the cwd is outside the workspace and
    the command names a relative path that is no copied script."""
    ws = ws.rstrip("/")
    c = moved(cmd, ws, cwd, copy)
    here = cwd or ws
    if here == ws or here.startswith(ws + "/"):
        start = copy + "/ws" + here[len(ws):]
    else:
        start = here  # a check run from outside the workspace: its scripts are copied, its cwd kept
    return "export PYTHONDONTWRITEBYTECODE=1 && cd %s && %s" % (shlex.quote(start), c)  # no stale bytecode of a mutant


COPY_SH = """C={copy}; W={ws}; chmod -R u+w "$C" 2>/dev/null; rm -rf "$C"; mkdir -p "$C/ws" "$C/ext" || exit 1
cd "$W" || exit 1
tar {excl} -cf - . 2>/dev/null | head -c {max1} > "$C/ws.tar"
n=$(wc -c < "$C/ws.tar" | tr -d ' ')
[ "$n" -gt {max} ] && {{ rm -rf "$C"; echo "@@skip workspace over {max} bytes"; exit 0; }}
tar -C "$C/ws" -xf "$C/ws.tar" 2>/dev/null || {{ echo "@@skip copy failed"; exit 0; }}; rm -f "$C/ws.tar"
[ -w . ] || chmod -R u+w "$C/ws"  # the snapshot of the start is read-only, its copy must not be
WP=$(pwd -P); CP=$(cd "$C" && pwd -P); readlink -f / >/dev/null 2>&1 || {{ rm -rf "$C"; echo "@@skip no readlink -f"; exit 0; }}
[ -n "$(find "$C/ws" -name '*
*' 2>/dev/null | head -c 1)" ] && {{ rm -rf "$C"; echo "@@skip a path in the copy holds a newline"; exit 0; }}
find . \\( {prune} \\) -prune -o -type l -print 2>/dev/null | while IFS= read -r l; do [ -L "$C/ws/$l" ] && continue
  t=$(readlink "$l") && rm -rf "$C/ws/${{l:?}}" && ln -s "$t" "$C/ws/$l"; done
find "$C/ws" -type l 2>/dev/null | while IFS= read -r l; do t=$(readlink -f "$l" 2>/dev/null) || continue; case "$t" in
  "$CP"|"$CP"/*) continue;; "$WP") r=;; "$WP"/*) r=${{t#"$WP"/}};; *) continue;; esac; rm -f "$l" && ln -s "$CP/ws/$r" "$l"; done
find "$C/ws" -type l 2>/dev/null | while IFS= read -r l; do t=$(readlink -f "$l" 2>/dev/null) || continue; case "$t" in
  "$CP"|"$CP"/*) ;; "$WP"|"$WP"/*) echo @@in;; esac; done | grep -q @@in && {{ rm -rf "$C"; echo "@@skip a link in the copy \
resolves into the workspace"; exit 0; }}
find . -maxdepth 3 \\( {links} \\) -prune -print 2>/dev/null | while IFS= read -r d; do
  mkdir -p "$C/ws/$(dirname "$d")" || continue
  if [ "${{d##*/}}" = node_modules ]; then mkdir -p "$C/ws/${{d#./}}" && for e in "$W/${{d#./}}"/* "$W/${{d#./}}"/.[!.]*; do
    [ -e "$e" ] || continue; case "${{e##*/}}" in {caches}) ;; *) ln -s "$e" "$C/ws/${{d#./}}/";; esac; done
  else ln -s "$W/${{d#./}}" "$C/ws/${{d#./}}"; fi; done
{ext}echo "@@copied $n\""""


def copy_sh(copy, ws, ext_scripts, rewrite_in=(), targets=()):
    """The copy script: the workspace (dependency trees linked, caches and .git left out) into <copy>/ws, each outside
    script with its same-extension siblings into <copy>/ext/<path>; in `rewrite_in` (copied files, absolute copy
    paths) and in the copied outside scripts the workspace root is replaced by the copy's. Every link of the workspace is a
    link in the copy with the same text, whatever tar's own link policy (a tar that refuses a link pointing out of the
    archive's folder writes it as a plain file holding the text). Every link in
    the copy is judged by its physical target (`readlink -f`): one that resolves inside the real workspace is pointed at
    the same place in the copy; if any still resolves there, the copy is removed and the job skipped (`@@skip`), nothing
    runs; any path in the copy that holds a newline (the line-based loops cannot
    judge it) skips the job too. Each of
    `targets` (paths relative to the workspace, about to be written in the copy) whose copy resolves outside <copy>/ws
    (a linked tree, a symlink), or whose physical path in the real workspace lies outside it (an input
    linked out of the workspace is refused, never copied in), prints `@@outside <index>` (see `escapes`)."""
    q = shlex.quote
    excl = " ".join("--exclude=%s" % q(d) for d in SKIPPED + LINKED)
    links = " -o ".join("-name %s" % q(d) for d in LINKED)
    prune = " -o ".join("-name %s" % q(d) for d in SKIPPED + LINKED)  # the trees tar left out: their links too
    ext, ws = "", ws.rstrip("/")
    sed = "s#%s\\([/'\\\"]\\)#%s\\1#g; s#%s$#%s#g" % (ws, copy + "/ws", ws, copy + "/ws")
    for p in ext_scripts:
        d, e = os.path.dirname(p), os.path.splitext(p)[1] or ".x"
        ext += ("mkdir -p %s && find %s -maxdepth 1 -type f -name %s -size -256k 2>/dev/null | head -%d | while IFS= read "
                "-r f; do cp -p \"$f\" %s/; done; cp -p %s %s/ 2>/dev/null\n") % (
            q(copy + "/ext" + d), q(d), q("*" + e), EXT_MAX, q(copy + "/ext" + d), q(p), q(copy + "/ext" + d))
    if targets:
        # a target whose physical path in the real workspace lies outside it is refused, whatever the
        # copy step made of the link (a tar may save an outside link as a plain file: the copy alone cannot tell); a link
        # left in the copy is fine only if it resolves inside the copy (an inside link is re-pointed there above)
        ext += 'R=$(cd "$C/ws" && pwd -P); i=0; for t in %s; do f="$C/ws/$t"; o=$(readlink -f "$W/$t" 2>/dev/null) || ' \
               'o=/; d=$(cd "$(dirname "$f")" 2>/dev/null && pwd -P) || d=/; case "$o" in "$WP"/*) case "$d/" in "$R"/*) ' \
               '[ -L "$f" ] && case "$(readlink -f "$f" 2>/dev/null)/" in "$R"/*) ;; *) echo "@@outside $i";; esac;; ' \
               '*) echo "@@outside $i";; esac;; *) echo "@@outside $i";; esac; ' \
               'i=$((i+1)); done\n' % " ".join(q(t) for t in targets)
    rw = [copy + "/ext" + p for p in ext_scripts] + list(rewrite_in)
    if rw:  # every file rewritten in the copy resolves inside it (tested before the first write), and
        # is replaced (remove, then move), never written through; one in a linked directory stops the copy
        ext += ('R=$(cd "$C" && pwd -P); for f in %s; do [ -e "$f" ] || [ -L "$f" ] || continue; d=$(cd "$(dirname "$f")" '
                '2>/dev/null && pwd -P) || d=/; case "$d/" in "$R"/*) continue;; esac; '
                'echo "@@skip ${f#"$C"/ws/} is in a link out of the copy"; exit 0; done\n') % " ".join(q(f) for f in rw)
        for f in rw:
            ext += "[ -f %s ] && rm -f %s.s && sed %s %s > %s.s && rm -f %s && mv %s.s %s\n" % (
                q(f), q(f), q(sed), q(f), q(f), q(f), q(f), q(f))
    return COPY_SH.format(copy=q(copy), ws=q(ws), excl=excl, max=COPY_MAX, max1=COPY_MAX + 1, links=links, prune=prune, ext=ext,
                          caches="|".join(NM_CACHES))


def escapes(out, targets):
    """The `targets` of copy_sh that its output says resolve outside the copy: never written (they would reach the
    deliverable through the link)."""
    bad = {int(i) for i in re.findall(r"^@@outside (\d+)$", out, re.M)}
    return [t for i, t in enumerate(targets) if i in bad]


def names_root(text, ws):
    """The source names the workspace root by absolute path (the copy would run the deliverable's files)."""
    return bool(_root_rx(ws).search(text))


# ---- the measurement
def measure(files, run, write, left, diff, limit=MUTANTS_MAX, secs=0):
    """`files`: [(copy path, text in the copy, changed lines)]; `run()` reruns the check in the copy
    -> (exit code or None, output); `write(path, text)` puts a text into the copy (None or an error); `left()` -> seconds of
    budget left; `diff(base run, run)`: verify.differs. A change is noticed when the check's exit code on the changed copy
    differs from the unchanged copy's, which must be 0; a run that did not finish counts for neither side. -> report dict:
    verdict (strong, weak, unknown), why, files (`ran` changes run, `same` those that left the exit code at 0, `pair` the
    first count line pair that changed in one of them), runs. `secs`: how long the engine's own run of the check took. Only
    `weak` changes what a run does, and it needs every planned change run: when even at twice that speed the budget cannot
    hold them, nothing is run (a check of 5 s spent 33 s at every finish and ended `unknown`)."""
    rep = {"verdict": "unknown", "why": None, "files": {}, "runs": 0}

    def go():
        rep["runs"] += 1
        return run()
    per = []
    for path, text, lines in files:
        ms = mutants(path, text, lines)
        st = {"status": "unknown", "mutants": len(ms), "ran": 0, "same": 0, "killed": None, "example": None, "pair": None,
              "lines": sorted(lines)}
        rep["files"][path] = st
        if not supported(path):
            st["why"] = "language not supported"
        elif len(ms) < MUTANTS_MIN:
            st["why"] = "fewer than %d single-point changes" % MUTANTS_MIN
        per.append(ms if len(ms) >= MUTANTS_MIN else [])
    if not any(per):
        rep["why"] = "no file with %d or more single-point changes" % MUTANTS_MIN
        return rep
    if left() <= 0:
        rep["why"] = "no wall time left"
        return rep
    need = sum(map(bool, per)) + min(min(len(ms), limit) for ms in per if ms)  # each file broken once, then one file's changes
    if left() < need * secs / 2:
        rep["why"] = "the check is too slow: a verdict needs %d more runs" % need
        return rep
    base = go()
    if base[0] != 0:
        rep["why"] = "the check %s on an unchanged copy (paths, servers or build steps it needs)" % (
            "did not finish" if base[0] is None else "exited %d" % base[0])
        return rep
    live = []
    for i, (path, text, _) in enumerate(files):
        if not per[i] or left() <= 0:
            continue
        if err := write(path, poison(path)):
            rep["files"][path]["why"] = "copy write: %s" % str(err)[:80]
            continue
        r = go()
        write(path, text)
        if r[0] in (None, 0):
            rep["files"][path]["why"] = ("a run did not finish with this file broken in the copy" if r[0] is None else
                                         "the check exits 0 with this file broken in the copy: it does not read it there")
            continue
        live.append(i)
    plan = spread([per[i] if i in live else [] for i in range(len(files))], limit)
    allotted = {i: sum(j == i for j, _ in plan) for i in live}
    for i, m in plan:
        path, text, _ = files[i]
        st = rep["files"][path]
        if st["killed"] or left() <= 0:
            continue
        if write(path, m[4]):
            continue
        r = go()
        write(path, text)
        st["ran"] += 1
        if r[0] is None:
            continue
        if r[0] != base[0]:
            st["killed"], st["status"], st["example"] = m[:4], "strong", st["example"] or m[:4]
            continue
        st["same"] += 1
        st["example"] = st["example"] or m[:4]
        d = diff(base, r)
        st["pair"] = st["pair"] or (d["pairs"][0] if d and d["pairs"] else None)
    for i in live:
        st = rep["files"][files[i][0]]
        if st["status"] != "strong":
            all_ran = st["same"] >= max(allotted[i], MUTANTS_MIN)
            st["status"] = "weak" if all_ran else "unknown"
            st["why"] = None if all_ran else "budget or limit before %d changes ran" % MUTANTS_MIN
    sts = [rep["files"][files[i][0]]["status"] for i in live]
    rep["verdict"] = "strong" if "strong" in sts else "weak" if sts and all(s == "weak" for s in sts) else "unknown"
    if rep["verdict"] == "unknown" and not rep["why"]:
        rep["why"] = "; ".join(sorted({str(s.get("why")) for s in rep["files"].values() if s.get("why")})) or "no file tested"
    return rep


def _rng(lines):
    """Lines 3,4,5,9 -> '3-5,9'."""
    ls, out = sorted(lines), []
    for x in ls:
        if out and x == out[-1][1] + 1:
            out[-1][1] = x
        else:
            out.append([x, x])
    return ",".join(str(a) if a == b else "%d-%d" % (a, b) for a, b in out[:4]) + ("..." if len(out) > 4 else "")


def _clip(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n - 3] + "..."


def fact(rep, ws, tkdir=None):
    """The one-time note for a weak verdict (an attached fact mid-run, an information line at a finish):
    how many single-point changes left the check's exit code at 0 and, when a printed count line changed in one of them, the
    first such pair, quoted, as a second clause."""
    weak = [(p, s) for p, s in rep["files"].items() if s["status"] == "weak"]
    n, m = sum(s["same"] for _, s in weak), sum(s["ran"] for _, s in weak)
    where = "; ".join("%s:%s" % (os.path.relpath(p, ws) if p.startswith(ws) else os.path.basename(p), _rng(s["lines"]))
                      for p, s in weak[:2])
    ex = next((s["example"] for _, s in weak if s["example"]), None)
    eg = " For example, line %d: `%s` became `%s`." % (ex[1], _clip(ex[2], 40), _clip(ex[3], 40)) if ex else ""
    pr = next((s["pair"] for _, s in weak if s["pair"]), None)
    pair = "" if pr is None else "; a printed count line changed in one of them: %s became %s" % tuple(
        "no such line" if x is None else memory._quoted(lambda q: q.strip(), x) for x in pr)
    ref = " Where a program you did not write gives the right answers, %s over a whole input domain%s." % (
        "the toolkit's vary.py runs it" if tkdir else "run it", " (see `python3 %s --help`)" % shlex.quote(
            tkdir + "/vary.py") if tkdir else "")  # the full call form, never a bare helper path
    return ("[engine: check strength: %d of %d single-point changes to the code you changed (%s) left the check's exit "
            "code at 0%s.%s Give the check inputs that reach those lines and expected values you did not compute with "
            "that code.%s]" % (n, m, where, pair, eg, ref))  # the measurement, no inference
