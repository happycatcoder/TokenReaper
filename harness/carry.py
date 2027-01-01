"""Tool output carried forward. Every request re-sends the whole conversation, so a tool result costs its size
once per later request. Three pure pieces the agent calls (each behind its own controller key, so an arm can turn it off):

- outline (key `outline`): a short map of a spilled text (headings, definitions, numbered sections, each with its line
  number), so the model reads the part it needs with `sed -n` instead of paging the whole file (a nemotron trial spent
  130k tokens, 45% of its input, paging a spilled POLICY.md).
- Lines (key `lines`): per path, which lines a read showed, with the call that showed them. A later read of lines still
  shown verbatim above comes back as a pointer to them ("already shown, lines X-Y"); only new or changed lines are sent.
- near (key `neardup`): a listing or dump that differs from one still shown above in a few lines comes back as those
  lines only (a gemini trial spent 61% of its input on 4 near-identical listings).

Nothing here runs a command or reads a file: the agent passes the texts and says which earlier results are still in view.
"""
import difflib
from collections import Counter
import os
import re
import shlex

# ---- outline --------------------------------------------------------------------------------------------------------
OUTLINE_MIN = 60  # lines: a shorter text needs no map
OUTLINE_MAX = 24  # entries
OUTLINE_CHARS = 1200
HEAD = re.compile(r"^(#{1,6})\s+\S")  # markdown heading
UNDER = re.compile(r"^(=+|-+)\s*$")  # setext underline (the line above is the heading)
DEF = re.compile(r"^(?:async\s+def|def|class|function|func|fn|pub\s+fn|interface|struct|impl|module)\s+[\w.]+")
SECTION = re.compile(r"^(?:(?:section|article|part|chapter|rule|policy)\s+[\dIVX]+[.:)]?|\d+(?:\.\d+)*[.)]\s+[A-Z])\S*", re.I)


def outline(text):
    """`text` -> "[outline of N lines: L1 # Title | L40 ## Rules | ...]" or None. Entries: markdown headings (setext too),
    top-level definitions, numbered section lines; each clipped to 60 chars, at most OUTLINE_MAX of them, the deepest
    level dropped first when they do not fit. None for a short text or one with fewer than 2 entries."""
    lines = text.split("\n")
    if len(lines) < OUTLINE_MIN:
        return None
    hits = []  # (line number, depth, text)
    for i, l in enumerate(lines):
        s = l.rstrip()
        if m := HEAD.match(s):
            hits.append((i + 1, len(m[1]), s))
        elif i and UNDER.match(s) and lines[i - 1].strip() and not HEAD.match(lines[i - 1]) and len(s) >= 3:
            hits.append((i, 1 if s[0] == "=" else 2, lines[i - 1].strip()))
        elif DEF.match(s) or SECTION.match(s):
            hits.append((i + 1, 3, s))
    for depth in (6, 5, 4, 3, 2):
        if len(hits) <= OUTLINE_MAX:
            break
        if sum(d < depth for _, d, _ in hits) >= 2:
            hits = [h for h in hits if h[1] < depth]
    if len(hits) < 2:
        return None
    out, used = [], 0
    for n, _, s in hits[:OUTLINE_MAX]:
        item = f"L{n} " + s[:60].replace("[", "(").replace("]", ")")  # file text never closes or opens an engine marker
        if used + len(item) > OUTLINE_CHARS:
            break
        out.append(item)
        used += len(item) + 3
    more = len(hits) - len(out)
    return (f"[outline of {len(lines)} lines (read a part with sed -n 'A,Bp'): " + " | ".join(out)
            + (f" | +{more} more" if more else "") + "]")


# ---- lines already shown --------------------------------------------------------------------------------------------
SHOWN = "[already shown: {path} lines {a}-{b} (request {n}); the text is above, unchanged]"
SHOWN_PART = "[lines {a}-{b} of {path}: already shown (request {n}), unchanged; the text is above]"
FOLD_MIN = 3  # lines: a shorter run of already-shown lines stays whole
NUMBERED = re.compile(r"^(\d+)\t(.*)$")
SED = re.compile(r"^(\d+)(?:,(\d+))?p$")


def view_span(name, args):
    """(path, first line, last line or None) of a read the call makes, or None. `read` with offset/limit (whole: 1..None);
    a shell command that is exactly one of `sed -n 'A,Bp' F`, `sed -n 'Ap' F`, `head -n N F`, `head -N F`, `cat F`,
    `tail -n +A F`, `nl -ba F` (no pipe, redirect, chain or substitution: the output is exactly those lines)."""
    if name == "read":
        if args.get("symbol") or not isinstance(args.get("path"), str):
            return None
        try:
            o = max(1, int(args.get("offset") or 1))
            n = int(args["limit"]) if args.get("limit") is not None else None
        except (TypeError, ValueError):
            return None
        return args["path"], o, (o + n - 1 if n else None)
    cmd = str(args.get("command", "")) if name == "shell" else ""
    if not cmd or re.search(r"[|;&\n<>`$*?]", cmd):
        return None
    try:
        w = shlex.split(cmd)
    except ValueError:
        return None
    if len(w) == 2 and w[0] == "cat" and not w[1].startswith("-"):
        return w[1], 1, None
    if len(w) == 3 and w[:2] == ["nl", "-ba"]:
        return None  # numbered by nl: the agent's line check below would not match; never folded
    if len(w) == 4 and w[:2] == ["sed", "-n"] and (m := SED.match(w[2])):
        a = int(m[1])
        return (w[3], a, int(m[2] or a)) if a >= 1 and int(m[2] or a) >= a else None
    if len(w) == 4 and w[0] == "head" and w[1] == "-n" and w[2].isdigit() and int(w[2]) >= 1:
        return w[3], 1, int(w[2])
    if len(w) == 3 and w[0] == "head" and re.fullmatch(r"-\d+", w[1]) and int(w[1][1:]) >= 1:
        return w[2], 1, int(w[1][1:])
    if len(w) == 4 and w[:2] == ["tail", "-n"] and re.fullmatch(r"\+\d+", w[2]) and int(w[2][1:]) >= 1:
        return w[3], int(w[2][1:]), None
    return None


def shown_lines(name, res, first, text=None):
    """[(line number, line text)] a result shows, or None when it cannot be mapped exactly. `read`: its numbered lines
    (the engine's notes after them are not file lines). Shell: the body after the `exit code 0` line, mapped only when it
    equals lines first.. of `text` (the file's current text, which the caller read): a condensed, cut or annotated
    output never maps."""
    if name == "read":
        got = []
        for l in res.split("\n"):
            m = NUMBERED.match(l)
            if not m:
                break
            if got and int(m[1]) != got[-1][0] + 1:
                return None
            got.append((int(m[1]), m[2]))
        return got if got and got[0][0] == first else None
    if text is None or not res.startswith("exit code 0\n"):
        return None
    body = res.split("\n", 1)[1]
    flines = text.split("\n")
    flines = flines[:-1] if flines and flines[-1] == "" else flines
    got = body[:-1].split("\n") if body.endswith("\n") else body.split("\n")
    if not body or flines[first - 1:first - 1 + len(got)] != got:
        return None
    return list(enumerate(got, first))


class Lines:
    """Key `lines`: path -> {line number: (line text hash, call id, request, numbered)}, the newest show of each line;
    `numbered`: that call showed it as `N<TAB>text` (a read), else bare (a shell view)."""

    def __init__(self):
        self.paths = {}

    def clear(self):
        self.paths.clear()

    def record(self, path, lines, cid, req, numbered):
        d = self.paths.setdefault(path, {})
        for n, t in lines:
            d[n] = (hash(t), cid, req, bool(numbered))

    def fold(self, path, lines, alive, numbered):
        """(text, {call ids pointed to}, {line numbers folded}) for `lines` with each run of FOLD_MIN or more lines already shown, unchanged, by
        a call `alive(cid, [texts])` says still holds them verbatim, replaced by one marker; None when nothing folds.
        `numbered`: this result renders lines as `N<TAB>text` (a read), else as bare text; `alive` gets each earlier
        call's lines as that call rendered them."""
        d = self.paths.get(path) or {}
        show = (lambda n, t: f"{n}\t{t}") if numbered else (lambda n, t: t)  # noqa: E731
        same = {n: d[n] for n, t in lines if n in d and d[n][0] == hash(t)}  # shown before, unchanged
        ok = {c: alive(c, _blocks([(n, f"{n}\t{t}" if same[n][3] else t) for n, t in lines if n in same and same[n][1] == c]))
              for c in {v[1] for v in same.values()}}
        out, used, run, folded = [], set(), [], set()  # run: [(line number, text, call id, request)]

        def flush():
            if len(run) >= FOLD_MIN:
                out.append(SHOWN_PART.format(a=run[0][0], b=run[-1][0], path=path, n=run[-1][3]))
                used.add(run[0][2])
                folded.update(r[0] for r in run)
            else:
                out.extend(show(n, t) for n, t, _, _ in run)
            run.clear()
        for n, t in lines:
            hit = same.get(n)
            if hit and ok[hit[1]]:
                if run and run[-1][2] != hit[1]:
                    flush()
                run.append((n, t, hit[1], hit[2]))
                continue
            flush()
            out.append(show(n, t))
        flush()
        if not used:
            return None
        if len(out) == 1 and out[0].startswith("[lines "):
            m = re.match(r"\[lines (\d+)-(\d+) of .*?\(request (\d+)\)", out[0])
            out = [SHOWN.format(path=path, a=m[1], b=m[2], n=m[3])]
        return "\n".join(out), used, folded


def _blocks(items):
    """[(line number, rendered line)] -> the runs of consecutive line numbers, each joined by newlines: an earlier
    result holds them as whole blocks (a single short line such as `}` proves nothing)."""
    out, prev = [], None
    for n, t in items:
        if prev is not None and n == prev + 1:
            out[-1] += "\n" + t
        else:
            out.append(t)
        prev = n
    return out


def norm_path(root, p):
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(root, p))


# ---- near-duplicate listings and dumps ----------------------------------------------------------------------------------
NEAR_MIN = 12  # lines: a shorter output is cheap to send again
NEAR_RATIO = 0.75  # lines the two outputs share, over the longer one
DIFF_PAIRS = 100_000  # equal line pairs above which two texts are not aligned (difflib: seconds on thousands of repeated lines)
NEAR_KEPT = 30  # earlier results remembered
LIKE = "[as the output of request {n} above ({k} lines) except the {d} lines below (- there, + here):]"


def costly(a, b):
    """Whether aligning the line lists `a` and `b` takes too long: difflib visits every pair of equal lines, repeatedly."""
    left = Counter(a)
    return sum(left[x] * n for x, n in Counter(b).items()) > DIFF_PAIRS


def near(lines, prev):
    """The changed lines of `lines` against `prev` (both lists, first line excluded by the caller) as `- old` / `+ new`
    lines, or None when they share less than NEAR_RATIO of the longer one's lines."""
    if len(lines) < NEAR_MIN or len(prev) < NEAR_MIN:
        return None
    need = NEAR_RATIO * max(len(lines), len(prev))
    if sum((Counter(prev) & Counter(lines)).values()) < need:  # upper bound of the matched lines: no diff can reach it
        return None
    if costly(prev, lines):  # sent whole
        return None
    sm = difflib.SequenceMatcher(None, prev, lines, autojunk=False)
    same = sum(b.size for b in sm.get_matching_blocks())
    if same < need or same == len(lines) == len(prev):
        return None
    out = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op != "equal":
            out += [f"- {x}" for x in prev[i1:i2]] + [f"+ {x}" for x in lines[j1:j2]]
    return out


class Near:
    """Key `neardup`: earlier shell and search results [(call id, request, body lines)], newest last."""

    def __init__(self):
        self.kept = []

    def clear(self):
        self.kept.clear()

    def fold(self, cid, req, res, alive):
        """`res` as its first line, the LIKE marker and the changed lines against the most similar earlier result that
        `alive(cid, body)` says is still shown verbatim, when that is shorter by half; else None. Records `res` either
        way. The first line (the exit code) and the last line with text (often the verdict) always stay whole."""
        head, _, body = res.partition("\n")
        lines = body.split("\n")
        best = None
        for c, r, prev in reversed(self.kept):
            if (d := near(lines, prev)) is not None and (best is None or len(d) < len(best[2])) and alive(c, "\n".join(prev)):
                best = (c, r, d)
        self.kept.append((cid, req, lines))
        del self.kept[:-NEAR_KEPT]
        if best is None:
            return None
        last = next((x for x in reversed(lines) if x.strip()), "")
        out = "\n".join([head, LIKE.format(n=best[1], k=len(lines), d=len(best[2]))] + best[2]
                        + ([f"[last line: {last}]"] if last and f"+ {last}" not in best[2] else []))
        return (out, best[0]) if len(out) <= 0.5 * len(res) else None
