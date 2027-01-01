"""Rule-based condenser for noisy shell output (tests, installs, builds). Keeps lines verbatim, drops whole runs."""
import os
import re
import shlex

from . import heredoc

QUOTED = heredoc.Quoted()
SHORT = 1500
KINDS = {
    "test": r"(?:pytest|python3? -m (?:pytest|unittest)|npm (?:run )?test|yarn test|pnpm test|npx jest|jest|go test"
            r"|cargo test)",
    "install": r"(?:pip3? install|python3? -m pip install|uv pip install|npm (?:install|ci)|yarn install"
               r"|pnpm install)",
    "build": r"(?:make|cargo build|npm run build|yarn build|pnpm build|go build|tsc)",
}
PREFIX = re.compile(r"^(?:\w+=\S*\s+|time\s+|env\s+)+")
TEST_KEEP = re.compile(r"FAIL|ERROR|Error|error|Traceback|[Aa]ssert|Exception|panicked|^E\s|^[=_-]{5,}")
FRAME = re.compile(r'^\s+File "')
BUILD_KEEP = re.compile(r"error|Error|ERROR|ERR!|warning: |fatal|undefined|cannot|No such file")
QUIET_SKIP = re.compile(r"(?:^|\s)(?:-q+|--quiet|-v+|--verbose|--tb)\b")
PYTEST = re.compile(r"\s*(?:\w+=\S*\s+)*(?:python3? -m )?pytest(?:\s|$)")


def kind(command):
    """'test' | 'install' | 'build' when every segment is that kind, else None (pipes/redirects/unknown -> None)."""
    command = command.replace("2>&1", "")  # the shell tool merges stderr anyway
    if "|" in command or ">" in command:
        return None
    found = set()
    for seg in re.split(r"&&|;|\n", command):
        seg = PREFIX.sub("", seg.strip())
        if not seg or re.fullmatch(r"cd(?:\s+\S+)?", seg):
            continue
        hit = [k for k, p in KINDS.items() if re.match(p + r"(?:\s|$)", seg)]
        if not hit:
            return None
        found.add(hit[0])
    return found.pop() if len(found) == 1 else None


def long_job(command):
    """A segment of `command` (split at &&, ||, ;, | and newlines, a leading `cd DIR`,
    `time`, `env` and VAR=value words skipped) starts a test, install or build (KINDS): the jobs whose run time is
    unknown in advance. A probe, a view or a script is not one."""
    for seg in re.split(r"&&|\|\||;|\||\n|\(|\)", command):
        seg = PREFIX.sub("", seg.strip())
        if seg and any(re.match(p + r"(?:\s|$)", seg) for p in KINDS.values()):
            return True
    return False


def _select(lines, keep, after, tail):
    """Indexes to keep: matches (+ `after` lines of context) and the last `tail` non-empty lines."""
    idx = set([i for i, l in enumerate(lines) if l.strip()][-tail:])
    for i, l in enumerate(lines):
        if keep.search(l):
            idx.update(range(i, min(i + 1 + after, len(lines))))
    return idx


PLACE = 4  # indented lines right above an error that are kept with it: the last frame of a traceback


def _placed(lines, idx, first=0):
    """`idx` with, for each error line in it, the indented lines right above that say where it happened; of a traceback also
    its first line and the one before, which often names the step that failed."""
    more = set()
    for i in idx:
        if lines[i][:1].isspace():
            continue
        j = i - 1
        while j >= first and lines[j][:1].isspace() and lines[j].strip():
            if i - j <= PLACE:
                more.add(j)
            j -= 1
        if j > first and lines[j].startswith("Traceback (most"):
            more.update((j, j - 1))
    return idx | more


def condense(command, code, text):
    """Shortened text for recognised noisy commands, or None (caller keeps its ordinary cap/pass-through)."""
    k = kind(command)
    if k is None or len(text) <= SHORT:
        return None
    lines = text.split("\n")
    if code == 0:
        idx = set([i for i, l in enumerate(lines) if l.strip()][-5:])
    elif k == "test":
        idx = _select(lines, TEST_KEEP, 0, 8)
        for i in [i for i, l in enumerate(lines) if FRAME.match(l)]:
            idx.update((i, i + 1))  # traceback frame + its code line
    else:
        idx = _placed(lines, _select(lines, BUILD_KEEP, 2, 15))
    res = render(lines, idx)
    return with_lost(text, res) if len(res) <= 0.8 * len(text) else None


def omitted(a, b, n, chars, unit="lines", at=None):
    """The one marker for shortened output: exactly what is missing and how to get it. Line numbers (or
    char offsets of a single long line) are 1-based positions in the original output; `at`: the same range in bytes, which is what head and tail count."""
    how = f"| sed -n '{a},{b}p'" if unit == "lines" else "| head -c %d | tail -c +%d" % ((at or (a, b))[::-1])
    return (f"[{unit} {a}-{b} of {n} omitted ({chars} chars). To see them, rerun the command with `{how}` or redirect "
            "it to a file and read the range.]")


def render(lines, idx, clip=lambda l: l):
    """`lines` at the indexes in `idx`, each run of the others replaced by its omitted() marker."""
    out, start, n = [], None, len(lines)
    for i in range(n + 1):
        if i < n and i not in idx:
            start = i if start is None else start
            continue
        if start is not None:
            out.append(omitted(start + 1, i, n, sum(len(lines[j]) + 1 for j in range(start, i))))
            start = None
        if i < n:
            out.append(clip(lines[i]))
    return "\n".join(out)


def headtail(text, head, tail):
    """`text` cut to whole lines: about `head` chars from the start and `tail` from the end, the middle as one marker; a
    single line too long for that is cut by chars. None when it fits."""
    if len(text) <= head + tail:
        return None
    lines = text.split("\n")
    a = b = used = 0
    while a < len(lines) and used + len(lines[a]) + 1 <= head:
        used, a = used + len(lines[a]) + 1, a + 1
    used, b = 0, len(lines)
    while b > a and used + len(lines[b - 1]) + 1 <= tail:
        used, b = used + len(lines[b - 1]) + 1, b - 1
    if a == 0 or b == len(lines) or b <= a:  # one huge line at an end: cut by chars
        size = lambda t: len(t.encode("utf-8", "replace"))  # noqa: E731
        at = (size(text[:head]) + 1, size(text) - size(text[-tail:]))
        return text[:head] + "\n" + omitted(head + 1, len(text) - tail, len(text), len(text) - head - tail, "chars", at) + "\n" + text[-tail:]
    return render(lines, set(range(a)) | set(range(b, len(lines))))


TABLE_MAX = 16000  # chars of row-like output kept whole (trimming dropped data rows the model needed)


def table(text):
    """Row-like output: at least 70% of the non-empty lines hold a digit and 90% share a delimiter count (tabs, commas,
    pipes or inner runs of 2+ spaces) within 1 of the most common one."""
    rows = [l for l in text.split("\n") if l.strip()]
    if len(rows) < 3 or sum(any(c.isdigit() for c in l) for l in rows) < 0.7 * len(rows):
        return False
    for count in (lambda l: l.count("\t"), lambda l: l.count(","), lambda l: l.count("|"),
                  lambda l: len(re.findall(r"\S {2,}(?=\S)", l))):
        cs = [count(l) for l in rows]
        mode = max(set(cs), key=cs.count)
        if mode and sum(abs(c - mode) <= 1 for c in cs) >= 0.9 * len(rows):
            return True
    return False


TRIM_OVER, TRIM_HEAD, TRIM_TAIL, TRIM_HITS = 4000, 15, 40, 40
LINE_MAX = 800  # one line past this keeps 400 chars at each end (minified files, JSON dumps)
TRIM_KEEP = re.compile(r"error|exception|traceback|failed|warning", re.I)
# commands whose output is a file or listing the model asked to see: never line-trimmed, only head+tail capped by view()
# file text printed by an interpreter one-liner (`python3 -c "print(open(f).read())"`) is a view like `cat`
# a one-liner that also writes, moves or deletes a file (in its code, or by a shell redirection
# after it, quoted text skipped) is no view
ONE_WRITES = (r"(?![^\n]*(?:\.write(?:_text|_bytes|lines)?\(|open\([^),\n]{0,300},\s*['\"][rbt]*[wax+]|\bmode\s*=\s*['\"][rbt]*[wax+]|"
              r"\b(?:np|numpy)\.save\w*\(|\.to_(?:csv|json|parquet|excel|pickle|feather|hdf|sql)\(|\bos\.(?:remove|unlink|rename|replace|"
              r"makedirs|mkdir|rmdir)\(|\bshutil\.|\.(?:unlink|rename|touch|mkdir|rmdir)\(|"
              r"\b(?:writeFile|appendFile|unlink|rm|rename|copyFile|mkdir|rmdir)(?:Sync)?\())"
              r"(?!(?:'[^'\n]*'|\"(?:\\.|[^\"\\\n])*\"|[^'\"\n;&|])*?(?:(?<![<>&\d])>{1,2}\|?|&>>?)\s*(?!/dev/null(?:[\s;&|)]|$))[\w./~$'\"])")
# (linear: each repeat ends at a separator the next start needs)
VIEW = re.compile(r"(?:^|[|;&\n])[^\S\n]*(?:\w+=[^\s|;&]*[^\S\n]+)*(?:(?:cat|head|tail|sed|awk|less|more|nl|grep|rg|find|ls)(?:\s|$)|"
                  r"(?:python3?|node(?:js)?)\s+-[ce]\s+" + ONE_WRITES +
                  r"(?=(?P<printed>[^\n]*?(?:print|console\.log)\())(?P=printed)"  # the first print( only (atomic: linear)
                  r"[^\n]*?(?:\.read\(\)|\.read_text\(|readFileSync))")
VIEW_CMD = 8000  # chars of a command that are looked at: each one-liner in a line is read to the line's end


def viewed(cmd):
    """Whether the output of `cmd` is a file or listing the model asked to see (VIEW)."""
    return bool(VIEW.search(cmd[:VIEW_CMD]))


VIEW_CAP, VIEW_HEAD, VIEW_TAIL = 12000, 8000, 4000  # one 20,000-char dump cost 9-11k tokens, 22% of a run's input

# ---- the error lines a cut would lose: every cut of an output (condense, trim, view, tools.cap, the agent's cut_output) keeps them
# a line of a command's output that says something went wrong
FAILS = re.compile(
    r"\b(?:ERROR|FATAL|FAILED|FAIL|CRITICAL|PANIC|SEVERE|E(?:ACCES|PERM|NOENT|NOSPC|ADDRINUSE|CONNREFUSED))\b|\bERR!|\w(?:Error|Exception)\b|"
    r"\bTimeout\b(?=\s?[>:(])|^\s*not ok\b|^\s*[\u2715\u2716\u2717\u2718\u00d7\u25cf]|^E\s{2,9}\S|"
    r"(?i:\b(?:error|fatal|failed|failure|exception|panic|panicked|aborted|killed|timed out)(?=[:\s\[(!,]|\.?$)|"
    r"segmentation fault|core dumped|bus error|illegal instruction|out of memory|\bnot found\b|\bcannot find\b|no such file|"
    r"permission denied|undefined (?:reference|symbol)|multiple definition|\bunresolved\b|^\s*traceback|^\s*caused by:)")
# a file or listing being viewed is held to the shapes of a log: source code and prose name errors everywhere
LOGGED = re.compile(
    r"(?<![\"'\w.])(?:ERROR|FATAL|CRITICAL|PANIC|SEVERE)\b(?![\"'.(]|\s?[=,)|])|(?i:\"(?:level|severity)\"\s?:\s?\"(?:error|fatal|critical)\")|"
    r"^(?:\s*\d+\t)?(?:\s*Caused by: |Traceback \(most|(?:\w+\.){0,9}\w*(?:Error|Exception): |panic: |(?:fatal )?error[:\[])")
FINE = re.compile(r"\bPASSED\b|^\s*(?:ok\b|PASS\b|[\u2713\u2714])|\.\.\. ok$|\b(?:SKIPPED|XFAIL)\b")  # a test that did not fail
_BAD = r"(?:errors?|failures?|failed|fail|exceptions?)"
NONE = re.compile(r"\b(?:0|no|without)\s(?:\w+\s)?%s\b|\b%s\s?[:=]?\s?(?:0\b(?!\.)|(?<=[:=\s])[-+]?\d*\.\d+)" % (_BAD, _BAD), re.I)  # a count of
# zero, or a measured value (`error: 0.013`)
LOST_LINES, LOST_CHARS, LOST_HEAD = 20, 2000, "[of the lines left out, these name an error; by line number:]"
LOST_LOOK, LOST_AROUND = 200, 150  # matches looked at in one long line; chars shown on each side of the one that counts


def _fails(rx, line):
    """The match that makes `line` say something went wrong, else None: not on the line of a passing test, not a count of
    zero ("0 failed")."""
    m = rx.search(line)
    return m if m and not FINE.search(line) and (not NONE.search(line) or rx.search(NONE.sub("", line))) else None


def failing(lines, rx, room, new="", first=1, width=LINE_MAX):
    """([(line number, text)], the number of others) of the `lines` (numbered from `first`) that match `rx` and are not shown
    in `new`: verbatim, one of each kind (its digits aside) before a second one, at most LOST_LINES within `room` chars. Of a
    line over `width` chars, the part around its error."""
    have, kinds, one, more, seen = {l.strip() for l in new.split("\n")}, set(), [], [], {}
    for n, l in enumerate(lines, first):
        if len(l) <= width:
            if not _fails(rx, l) or l.strip() in have:
                continue
        else:
            for m, _ in zip(rx.finditer(l), range(LOST_LOOK)):
                part = l[max(0, m.start() - 20):m.end() + 20]
                if part not in seen:
                    seen[part] = part not in new and _fails(rx, part.strip()) is not None
                if seen[part]:
                    break
            else:
                continue
            a, b = max(0, m.start() - LOST_AROUND), m.end() + LOST_AROUND
            l = ("[...] " if a else "") + l[a:b] + (" [...]" if b < len(l) else "")
        kind = re.sub(r"\d+", "0", l)
        (more if kind in kinds else one).append((n, l))
        kinds.add(kind)
    out = []
    for n, l in one + more:
        if len(out) < LOST_LINES and (size := len(l) + len(str(n)) + 3) <= room:
            room -= size
            out.append((n, l))
    return sorted(out), len(one) + len(more) - len(out)


def lost(text, new, rx=FAILS, room=LOST_CHARS):
    """The error lines of `text` that `new`, its shortened form, does not show, as one block of at most `room` chars, or ""."""
    got, left = failing(text.split("\n"), rx, room - len(LOST_HEAD) - 30, new)
    return "\n".join([LOST_HEAD] + [f"{n}: {l}" for n, l in got] + ([f"[{left} more such lines]"] if left else [])) if got else ""


def _put(new, block):
    """`new` with `block` after its first omitted() marker."""
    m = OMITTED.search(new)
    at = m.end() if m else len(new)
    return new[:at] + "\n" + block + new[at:] if block else new


OMITTED = re.compile(r"^\[(?:lines|chars) \d+-\d+ of \d+ omitted .*\]$", re.M)


def with_lost(text, new):
    """`new` with the error lines of `text` it lost; None when that is no shorter than `text`."""
    res = _put(new, lost(text, new))
    return res if len(res) < len(text) else None


def ends(text, head, tail):
    """headtail() that keeps the log errors of the part left out, within the same size: they take the place of the end of the head."""
    new = headtail(text, head, tail)
    if new is None or not lost(text, new, LOGGED):
        return new
    room = min(LOST_CHARS, head // 2)
    block = lost(text, headtail(text, head - room, tail), LOGGED, room)
    return _put(headtail(text, head - len(block) - 1, tail), block)


def doc_path(p, root=""):
    """The exact normalised path a doc or tool argument names (relative ones under `root`)."""
    return os.path.normpath(os.path.join(root, p))


def doc_read(name, args, docs, root=""):
    """The call reads one of `docs` (exact normalised paths, accept.docs): a read of it, or a file-viewing command
    naming it as a word (shlex). Its result is the run's contract or checks or a spec the task points to, re-read up to 19
    times once cut: never condensed or masked. Never a substring or a base name (`a.py` is not `data.py`)."""
    if not docs:
        return False
    if name == "read":
        return bool(args.get("path")) and doc_path(str(args["path"]), root) in docs
    cmd = str(args.get("command", "")) if name == "shell" else ""
    if not viewed(cmd):
        return False
    try:
        words = shlex.split(cmd)
    except ValueError:
        words = cmd.split()
    # an interpreter one-liner names its file as a string literal of the code (`open('spec.md')`)
    words += [q for w in words for q in re.findall(r"""['"]([^'"\s]+)['"]""", w)]
    return any(doc_path(w, root) in docs for w in words if w)


def _clip(l):
    return l if len(l) <= LINE_MAX else l[:400] + f"[... {len(l) - LINE_MAX} chars cut ...]" + l[-400:]


def view(text):
    """Oversized output of a file-reading command: about the first VIEW_HEAD and last VIEW_TAIL chars, whole lines. None
    when within VIEW_CAP."""
    return ends(text, VIEW_HEAD, VIEW_TAIL) if len(text) > VIEW_CAP else None


def trim(text):
    """Long output of an unrecognised command: the first TRIM_HEAD and last TRIM_TAIL lines plus distinct error-like lines
    between them (at most TRIM_HITS), gaps counted, and the error lines all that would lose (lost). None when text is short or nothing would be saved."""
    if len(text) <= TRIM_OVER:
        return None
    lines = text.split("\n")
    cut = max(0, len(lines) - TRIM_TAIL)
    seen, kinds, idx = set(), {}, set(range(min(TRIM_HEAD, len(lines)))) | set(range(cut, len(lines)))
    for i in range(TRIM_HEAD, cut):
        if TRIM_KEEP.search(lines[i]) and lines[i] not in seen and len(seen) < TRIM_HITS:
            kind = re.sub(r"\d+", "0", lines[i])
            kinds[kind] = kinds.get(kind, 0) + 1
            if kinds[kind] > 2 and not FAILS.search(lines[i]):
                continue  # one more warning of the same kind
            seen.add(lines[i])
            idx.add(i)
    res = render(lines, _placed(lines, idx, TRIM_HEAD), _clip)
    return with_lost(text, res) if len(res) <= 0.8 * len(text) else None


def quiet(command):
    """Add ` -q --tb=short` to bare pytest segments; commands with pipes/redirects are left alone."""
    if "|" in command or ">" in command or "<<" in command:  # the lines of a here-document are data
        return command
    parts, i = [], 0
    for m in re.finditer(r"&&|;|\n", QUOTED.sub(lambda m: "_" * len(m[0]), command)):  # never inside quotes: that text is data too
        parts += [command[i:m.start()], m[0]]
        i = m.end()
    parts.append(command[i:])
    for i in range(0, len(parts), 2):
        if PYTEST.match(parts[i]) and not QUIET_SKIP.search(parts[i]):
            body = parts[i].rstrip()
            parts[i] = body + " -q --tb=short" + parts[i][len(body):]
    return "".join(parts)


# ---- lossless condensing by content (the output's own shape, never the command) -------------------------
RULES = {"cr", "ws", "dup", "grep", "warn"}


def _lr(line, memo=None):
    """Whether observe.line_rows parses a row from `line` (imported late: observe -> accept -> condense would be circular
    at import time). `memo` is one content() call's cache: the same line is tested by every rule in every round, and
    line_rows was most of a 1 MiB text's time (test_one_mib_fast)."""
    key = line.strip()  # line_rows reads only the stripped line: `ws`'s raw line and `grep`'s rstripped one are one test
    if memo is not None and (got := memo.get(key)) is not None:
        return got
    from .observe import line_rows
    got = bool(line_rows(key))
    if memo is not None:
        memo[key] = got
    return got

WARN = re.compile(r"^\S+:\d+: \w*Warning: ")
GREP = re.compile(r"^([^\s:]*[./][^\s:]*):(\d+):(.*)$")
GREP_MIN = 5


def _prot(line, memo=None):
    """A line no rule may alter: the Observer parses rows from it, or TRIM_KEEP names it (errors, warnings)."""
    return bool(TRIM_KEEP.search(line)) or _lr(line, memo)


def _cr(lines, memo=None):
    """Drops: the intermediate states of a carriage-return rewrite (progress bars) and the CR of CRLF line ends. Keeps
    the final screen state of the line (later writes overwrite the prefix of earlier ones). Recovery: re-run the command
    with `| tr '\\r' '\\n'` to see every state."""
    out = []
    for i, l in enumerate(lines):
        if "\r" in l and i and not _prot(l, memo):
            st = ""
            for seg in l.split("\r"):
                st = seg + st[len(seg):]
            if not _lr(st, memo):
                l = st
        out.append(l)
    return out


def _ws(lines, memo=None):
    """Drops: trailing spaces and tabs, and blank lines past 2 in a run. Recovery: none needed beyond the whitespace count
    (blank runs show as two blank lines; the original run length is not kept)."""
    out, blanks = [], 0
    for i, l in enumerate(lines):
        if i and l != l.rstrip() and not _prot(l, memo):
            l = l.rstrip()
        blanks = blanks + 1 if i and not l.strip() else 0
        if blanks <= 2:
            out.append(l)
    return out


def _dup(lines, memo=None):
    """Drops: the 2nd and 3rd copy of an identical consecutive line, replaced by `line  [xN]` when that is shorter; runs
    of 4+ are left (tools._filter folds them). Recovery: write the line N times."""
    out, i, n = [], 0, len(lines)
    while i < n:
        j = i
        while j < n and lines[j] == lines[i]:
            j += 1
        k, l = j - i, lines[i]
        new = f"{l}  [x{k}]"
        if i and 2 <= k <= 3 and l.strip() and len(new) < k * (len(l) + 1) and not _prot(l, memo) and not _lr(new, memo):
            out.append(new)
        else:
            out.extend(lines[i:j])
        i = j
    return out


def _grep(lines, memo=None):
    """Drops: the repeated `path:` prefix of 5+ consecutive grep hits in one file, grouped as a `path:` line followed by
    `  N:text` lines. Nothing is clipped. Recovery: prefix each `  N:text` line with the header's path."""
    out, i, n = [], 0, len(lines)

    def hit(k):
        m = GREP.match(lines[k]) if k else None
        if m and not _prot(lines[k], memo) and not _lr(f"  {m[2]}:{m[3]}", memo):
            return m
        return None
    while i < n:
        m = hit(i)
        j = i + 1
        while m and j < n and (m2 := hit(j)) and m2[1] == m[1]:
            j += 1
        if m and j - i >= GREP_MIN:
            out.append(m[1] + ":")
            out.extend(f"  {x[2]}:{x[3]}" for x in map(GREP.match, lines[i:j]))
        else:
            out.extend(lines[i:j] if m else [lines[i]])
            j = j if m else i + 1
        i = j
    return out


def _warn(lines, seen, memo=None):
    """Drops: a `<path>:<n>: <Name>Warning: ...` line plus its indented source line when the same pair was already shown
    (earlier in this text or in `seen`), replaced by one `[N warnings shown earlier omitted]` marker where the first was
    dropped. Recovery: the first copy is in this run's earlier output; the caller may also spill the raw text."""
    out, drop, at, i, n = [], 0, None, 0, len(lines)
    while i < n:
        l = lines[i]
        if i and WARN.match(l) and not _lr(l, memo):
            src = i + 1 < n and lines[i + 1][:1] in (" ", "\t") and lines[i + 1].strip() and not _lr(lines[i + 1], memo)
            key = (l, lines[i + 1] if src else "")
            if key in seen:
                drop, at, i = drop + 1, len(out) if at is None else at, i + 1 + bool(src)
                continue
            seen.add(key)
        out.append(l)
        i += 1
    if drop:
        out.insert(at, f"[{drop} warnings shown earlier omitted]")
    return out if drop and sum(map(len, out)) < sum(map(len, lines)) else lines  # only when it saves chars


def content(text, seen=None, rules=None):
    """Lossless condensing of any tool result by its content: (text, counts) with counts[rule] = chars removed. Rules (RULES):
    cr, ws, dup, grep, warn (docstrings above state what each drops and how to recover it). Never alters the first line or
    a line that observe.line_rows parses, or a TRIM_KEEP line; observe.rows(after) == observe.rows(before). `seen` is the
    run's set of warning pairs already shown; it grows with the ones kept here. Idempotent. Binary-ish text (NUL) is returned
    whole. `rules` (default RULES) names the rules to apply: tools._filter leaves `warn` out when the raw text cannot be
    spilled."""
    rules = RULES if rules is None else rules
    counts = {}
    if not text or "\0" in text:
        return text, counts
    local = set(seen) if seen is not None else set()
    cur = text.replace("\r\n", "\n") if "cr" in rules else text
    if cur != text:
        counts["cr"] = len(text) - len(cur)
    memo = {}  # line -> parsed by observe.line_rows, for this call only (_lr)
    for rnd in range(3):
        for name, fn in (("warn", lambda ls: _warn(ls, local, memo)), ("cr", lambda ls: _cr(ls, memo)),
                         ("ws", lambda ls: _ws(ls, memo)), ("dup", lambda ls: _dup(ls, memo)),
                         ("grep", lambda ls: _grep(ls, memo))):
            if name not in rules or (name == "warn" and rnd):
                continue
            new = "\n".join(fn(cur.split("\n")))
            if len(new) != len(cur):
                counts[name] = counts.get(name, 0) + len(cur) - len(new)
            cur = new
        if rnd and cur == prev:
            break
        prev = cur
    if seen is not None:
        seen |= local
    return cur, counts
