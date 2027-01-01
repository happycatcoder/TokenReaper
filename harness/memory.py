"""The run memory graph. Event-sourced from the events the engine already logs (start, accept, oracle,
request, response, tool_call, tool_result, change, compact, usage, context_edit): the state after request r is a pure
function of the log prefix, so a restart rebuilds it from events.jsonl (`rebuild`). No model, no shell, no SQL, no file
I/O but that one log read: nothing here can write the workspace or run project code. Values shown pass `clean`.
Typed nodes: Run, File, Section, Check, Test, Metric, Experiment (inferred), Error, Output. Workspace writes come from `change` events only (parsed writes:
precision 0.98, recall 0.46, so they count only outside the workspace and never support "unchanged")."""
import dataclasses
import hashlib
import json
import os
import re
import sys
import types
from array import array
from collections import Counter, namedtuple

from . import heredoc

CAP, NODES, HIST, CASES, RAW, SCAN = 1400, 5000, 200, 40, 200, 65536  # bounds
FULL_EVERY = 50  # requests between full status blocks (agent); deltas in between
LINES_KEPT, RESULTS_KEPT = 400, 300  # line hashes per result, results kept for containment (superseding, regret)
VAL, LINE = 120, 240
HEAD = ("[Memory at request {r}: engine observations, each with the request it came from (rN). Full text of any old "
        "result: sed -n on its spill path, or re-run it.]")
SAME_ERR = "[engine status: same error at {at}: {raw}]"  # marked as engine status
RERUN = "[engine status: this command exited 0 at r{n}; nothing changed since]"
FLAKE = "result changed with nothing recorded written (possible flake, or a write the engine did not see)"
INJECT = re.compile(r"prompt[- ]injection|injected (?:text|instructions?)|looks like an injection", re.I)
# key `same_result`: one output line's numbers (4 significant digits; the line holds a measured value,
# MEASURED) printed again by SIG_RUNS results from distinct requests over SIG_EPOCHS or more edit epochs, in the last
# SIG_LINES output lines of a non-view command; NOT_OUT: engine lines, never output. Measured on 1,103 recorded trials: one
# family's whole-output signature never fires on one task's sweep trials (each run is a sweep whose other rows differ; inline
# scripts get a new family per body), the line signature fires on 0 of 865 passing and 21 of 219 failing trials
# one output line's measured numbers (decimal or integer, 4 significant digits, none written in the
# command; time and duration lines never count) and its label (its words without numbers and without the command's
# loop values) equal in SIG_RUNS results from distinct requests over SIG_EPOCHS or more edit epochs, while
# no line of those results with a label of its own that reads as a score (observe.direction) changed; the text says only
# what was measured (the line, its requests, the commands and the file edits between them); at most SAME_MAX lines per run
SAME_RES = ("[engine status: requests {at} {ran}printed the same line{line} ({c}; {k} file edits between the first and "
            "the last)]")  # {line} is ' "<the line, whole>"' or empty (_quoted)
# numbers compare as printed (never rounded); "the same line" only for lines equal after trimming;
# lines that differ (in loop words) are said by their numbers and label; a command is named only when the same one ran
SAME_NUMS = ("[engine status: requests {at} {ran}each printed the numbers {nums} on one line{where} ({c}; {k} file edits "
             "between the first and the last)]")  # {where} quotes the newest line whole, or is empty
SIG_LINES, SIG_RUNS, SIG_EPOCHS, SAME_MAX = 20, 3, 2, 3
CASECOUNT = re.compile(r"\b\d+\s+(?:of\s+\d+\s+)?(?:pass|passed|passes|passing|fail|failed|fails|failing|failures?|errors?|"
                       r"tests?|cases?|checks?|ok)\b", re.I)
SHLOOP = re.compile(r"\bfor\s+\w+\s+in\s+([^;\n]{1,400}?)\s*;\s*do\b")  # every shell loop's list (nested ones too)
TIMEISH = re.compile(r"\b(?:time|times|timing|elapsed|duration|took|wall|secs?|seconds?|ms|msec|minutes?|mins?|hours?|"
                     r"sec|it/s|eta|date)\b|\d\s*(?:s|ms|sec)\b", re.I)
NUM = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
MEASURED = re.compile(r"(?<![\w.])[-+]?\d*\.\d+(?:[eE][-+]?\d+)?(?![\w.])")  # a decimal value, not a version or a name
NOT_OUT = ("[engine", "[output cut", "[result not shown", "[still running", "[binary output")
OWN = ("[engine status: same error at", "[engine status: this command exited 0 at", "[engine status: requests ",
       "[engine status: this check exited 0 at")  # the engine's own attachment lines: never parsed as output (the last: older logs)

HEREDOC = heredoc.Linear(re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)\n\s*\1\s*(?=\n|$)", re.S))  # linear
SPLIT = re.compile(r"&&|\|\||;|\n")  # parse_cmd strips each part (the blanks were quadratic)
VIEW = re.compile(r"^(cat|nl|head|tail|sed\s+-n|xxd|hexdump|od|strings|less|more)\b")
SEARCH = re.compile(r"^(grep|rg|find|ls|tree|wc|file|stat|du)\b")
WRITE_RE = [re.compile(r"(?:cat|tee)\s*(?:-a\s*)?>{1,2}\s*['\"]?([\w./\-]+)"), re.compile(r"\btee\s+(?:-a\s+)?([\w./\-]+)"),
            re.compile(r"sed\s+-i\S*\s+(?:-e\s+)?(?:'[^']*'|\"[^\"]*\"|\S+)\s+([\w./\-]+)"),
            re.compile(r"(?<![<>&\d])>{1,2}\s*([\w./\-]+\.\w+)"), re.compile(r"open\(['\"]([\w./\-]+)['\"]\s*,\s*['\"][wa]"),
            re.compile(r"\b(?:cp|mv)\s+(?:-\S+\s+)*\S+\s+([\w./\-]+)\s*$")]
WRITE_IF = list(zip(((">",), ("tee",), ("sed",), (">",), ("open(",), ("cp", "mv")), WRITE_RE))  # a literal each match holds
CD = re.compile(r"cd\s+(\S+)$")
CATOUT = re.compile(r"(?:cat|tee)\s*>")
REDIRECT = re.compile(r"(?<![<>&\d])>{1,2}\s*[\w./]")
SEDRANGE = re.compile(r"sed\s+-n\s+['\"]?(\d+),(\d+)p")
HEADN = re.compile(r"head\s+(?:-n\s*)?-?(\d+)")
FILTERED = re.compile(r"\|\s*(head|tail|sed|grep|cut|awk)\b")
SCRIPT = re.compile(r"(?:timeout\s+\S+\s+)?(?:python3?|node|bash|sh|ruby|perl)\s+(?:-u\s+)?([\w./\-]+\.\w+)")
FILEARG = re.compile(r"(?:^|\s)((?:/|\./|\.\./)?[\w.\-]+(?:/[\w.\-]+)*\.[A-Za-z0-9]{1,6}|/(?:[\w.\-]+/)+[\w.\-]+)(?=\s|$)")
RUNNER = re.compile(r"\b(pytest|py\.test|unittest|npm\s+(?:run\s+)?test|npx\s+(?:vitest|jest)|vitest|jest|yarn\s+test|"
                    r"pnpm\s+test|cargo\s+test|go\s+test|make\s+(?:test|check)|ctest|mvn\s+test|gradle\w*\s+test|bats)\b")
CHECKWORD = re.compile(r"check|verify|compare|cmp|diff|validate|score|eval")  # what CHECKY needs
CHECKY = re.compile(r"(?:^|[\s/])(?:check|verify|compare|cmp|diff|validate|score|eval)\w*(?:\.\w+)?(?:\s|$)")
EXIT = re.compile(r"^exit code (-?\d+)")
SPILL = re.compile(r"(?:full (?:output|text):|saved at)\s+(/\S+?)(?=[\]\s(;]|$)")
METRIC = re.compile(r"^METRIC\s+(?:([A-Za-z_][\w.-]*)\s+)?([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)(\s+higher)?\s*$", re.M)
CASE = re.compile(r"^\s*([A-Za-z][\w\-+.]*(?:[ _][\w\-+.]+){0,2})(?:\s*[:=]\s+|\s+)([-+]?\d+\.\d+(?:[eE][-+]?\d+)?)\s*$")
# `\S+::\S+` was quadratic on one long word; the id is a whole token, `::` checked in it (_test_id)
TESTS = [(re.compile(r"^(\S+)\s+(PASSED|FAILED|ERROR|SKIPPED)", re.M), 1, 2),
         (re.compile(r"^(FAILED|ERROR)\s+(\S+)", re.M), 2, 1),
         (re.compile(r"^test (\S+) \.\.\. (ok|FAILED|ignored)", re.M), 1, 2),
         (re.compile(r"^--- (PASS|FAIL): (\S+)", re.M), 2, 1),
         (re.compile(r"^[^\S\n]*([✓✔×✗✘])[^\S\n]+(.+?)(?:[^\S\n]+\d+ms)?[^\S\n]*$", re.M), 2, 1)]
SUMMARY = re.compile(r"(?<!\d)\d+ passed|(?<!\d)\d+ failed|Tests?:?\s+(?:\d+ failed, )?\d+ passed|test result: (?:ok|FAILED)\. \d+ passed|"
                     r"Ran \d+ tests?")
NOISE = re.compile(r"modules transformed|built in|^\d+ (passed|failed)")
ERRLINE = re.compile(r"^(?:\w+(?:\.\w+)*(?:Error|Exception|Interrupt)\b.*|error(?:\[\w+\])?:.*|.*: command not found|"
                     r".*: not found|.*No such file or directory.*|.*Segmentation fault.*|Killed\b.*|panicked at.*|"
                     r"AssertionError.*|.*Permission denied.*|.*timed out.*|.*: (?:unrecognized|unknown|invalid) option.*)$", re.M)
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]|[\x00-\x08\x0b-\x1f\x7f]")
# a shell command that writes a file
WRITES = re.compile(r"<<|\btee\b|\bsed\s+-i|(?:^|[^>&0-9])>>?\s*(?!/dev/null\b)[^\s&|;>]")
STILL = re.compile(r"(?m)^\[still running from this call: ([^\]]+)\]")  # tools: processes a command left running, on a line of its own
# the engine's own texts for a shell call that never ran (tools.UNCLOSED, tools.NOT_STARTED,
# the disabled shell, "only finish is accepted now" (in older logs), an unknown tool); a model command's output always starts "exit code"
NEVER_RAN = re.compile(r"(?:error: heredoc `[^`\n]*` is not closed \(the command was cut\)\. Nothing was run\.|error: not run: "
                       r"|error: shell tool is disabled|only finish is accepted now$|error: unknown tool )")


# a printed failure count. A word of the fail lexicon before or after an integer (`bad 250`, `3 failed`,
# `failures=1`) or the bare word FAILED, on any line of at most VERDICT_MAX chars without a quote (no window)
_FW = r"(?:bad|fail(?:s|ed|ures?)?|mismatch(?:es|ed)?|differ(?:s|ences?)?|errors?|wrong)"
# a count followed by its total ("failures: 21 of 52", "3/10 failed") is a count too (a recorded exit-zero check printed it)
FAIL_A = re.compile(r"\b" + _FW + r"\b\s*[:=]?\s*(\d+)(?=\s*(?:$|[,;)\]|/]|of\s+\d))", re.I)  # a separator or a total after
# a count before the word: a plural or past form (`3 failed`, `2 errors`), the singular only after 1 (`April 2026
# failure` is prose, `1 error` a summary)
FAIL_B = re.compile(r"(?<![\w.\-=:/])(?:(\d+)(?:\s*(?:of|/)\s*\d+)?\s+(?:bad|fail(?:s|ed|ures)|mismatch(?:es|ed)|differ(?:s|ences)?|errors|wrong)|"
                    r"(1)\s+(?:failure|mismatch|difference|error))\b", re.I)
FAIL_C = re.compile(r"\bFAILED\b")
VERDICT_MAX = 160


def unwrap(cmd):
    """Wrapping backticks or quotes removed until none is left; only when none is inside."""
    c = cmd.strip()
    k = min(len(c) - len(c.lstrip(c[:1])), len(c) - len(c.rstrip(c[:1]))) if len(c) > 1 and c[0] in "`'\"" else 0
    return unwrap(c[k:len(c) - k]) if k and c[0] not in c[k:len(c) - k] else c


PARENS = {")": "(", "）": "（"}  # the pairs a remark may end with
OPREV = re.compile(r"\s*((?:\|\||&&|&\||[|;&])(?=(?:\\\\)*(?!\\)))?\s*")  # reversed: an operator no odd \ run escapes


def _ctl(s):
    """True when `s` (the inside of a group) holds a control operator (`;`, `&`, `|`) of its own as
    the shell reads it: outside a nested group, not in single or double quotes, not escaped by a backslash (a backslash
    escapes the next character outside quotes and inside double quotes, never inside single quotes). A quote left open
    quotes the rest of the group (the shell reads no operator in it), so such a group is a remark, not a subshell."""
    q, d, i = "", 0, 0
    while i < len(s):
        c = s[i]
        if c == "\\" and q != "'":
            i += 1  # the next character is a word character, whatever it is
        elif q:
            q = "" if c == q else q
        elif c in "'\"":
            q = c
        elif c in "()":
            d += 1 if c == "(" else -1
        elif c in ";&|" and d == 0:
            return True
        i += 1
    return False


def checkcmd(text):
    """The one parse of a named check where it enters, one backward scan: unwrap, then
    drop a remark: the group (ASCII or fullwidth parentheses, matched by depth) ending the text with whitespace before it,
    and an unescaped operator before it; repeated; kept whole when nothing would remain. "" for no check (also one group
    around a no-check word). A group is a subshell, kept with everything before it, when the shell would
    read it as one whatever its words are: ASCII parentheses in command position (an operator before it) holding a control
    operator of its own (`;`, `&`, `|`, outside a nested group, quotes and escapes: _ctl), so `make test && (cd web && npm test)`
    runs whole. A group of one simple command (`&& (make check)`, `&& (make sure it passes)`) has no such mark and is still a remark: running a
    remark's words is the worse error (p_pure: `yes` ran to the bound)."""
    t = unwrap(str(text or ""))
    r, e, w = t[::-1], len(t), None
    while e and (o := PARENS.get(t[e - 1])):
        d, i = 1, e - 1
        while d and i:
            i, d = i - 1, d + (t[i - 1] == t[e - 1]) - (t[i - 1] == o)
        m = None if d or i and not t[i - 1].isspace() else OPREV.match(r, len(t) - i)
        if m is None or not (k := i - m.end() + len(t) - i) or o == "(" and m[1] and _ctl(t[i + 1:e - 1]):  # a subshell ends the scan
            w = None if d or i else unwrap(t[1:e - 1])  # the whole text is one group: its inside may name no check
            break
        e = k
        if t[e - 1] in "`'\"" and (u := unwrap(t[:e])) != t[:e]:  # at most once per kind of wrapper: linear
            t, r, e = u, u[::-1], len(u)
    t, w = t[:e], w or t[:e]
    n = w.rstrip(".,;:!? \t\n")
    return "" if n in ("", "-") or re.fullmatch(r"<[^>]*>", w) or re.match(
        r"(?i)(?:none|n/a|nothing|not testable)\b|no(?:$|\s+(?:checks?|tests?)\b)", n) else t


def failnum(x):
    """The failure number of a line: the sum of the counts the one reader finds in it (FAILED alone counts none)."""
    return sum(int(m[1]) for m in FAIL_A.finditer(x)) + sum(int(m[1] or m[2]) for m in FAIL_B.finditer(x))


def counts(content):
    """The one reader of printed counts: [(line, above)] of the output's count lines in order (a line holding
    FAILED or a failure count, zero ones too, stripped), `above` True for FAILED or a count above zero."""
    out = []
    for x in _verdict_lines(content):
        n = failnum(x)
        if FAIL_C.search(x) or FAIL_A.search(x) or FAIL_B.search(x):
            out.append((x.strip(), bool(FAIL_C.search(x)) or n > 0))
    return out


def failures(content):
    """True when the output holds a failure count above zero (or FAILED) on any line, False when it reports
    only zero counts (`bad 0`, `0 failed`, `errors: 0`), None when it reports no count (the exit code alone decides).
    Every line is read by the one reader (counts), no window, no label and no line that decides
    over another; the agent reads True on an exit-0 result as "unclear" (no verdict), never as passed."""
    got = counts(content)
    return any(up for _, up in got) if got else None


def ischeck(cmd, named):
    """The one matcher: `cmd` has the probe key (verify.key, the check segment's) of one of the commands the run
    named as its check (`named`: an ORACLE line or a finish field, the shipped one among them). For timing and exemptions
    only, never for a check fact."""
    from .verify import key  # at call time: verify imports this module
    return (k := key(cmd)) is not None and any(k == key(c) for c in named)


def _verdict_lines(content):
    """The lines failures() reads: no exit-code line, no engine line, at most VERDICT_MAX chars, no quote mark (a JSON
    record or printed source text is no summary)."""
    return [x for x in str(content).split("\n") if x.strip() and not EXIT.match(x) and not x.startswith(OWN)
            and len(x) <= VERDICT_MAX and "'" not in x and '"' not in x]




def ran_after(*a, **kw):
    """harness.verify.ran_after (imported at call time: verify imports this module)."""
    from .verify import ran_after as f
    return f(*a, **kw)


def never_ran(content):
    """The result is the engine's answer to a call that never ran (no check ran after the last change)."""
    return bool(NEVER_RAN.match(str(content)))


STATUS_MAX = 6  # notes one engine-status block carries
ES = "[engine status: "


def engine_status(note):
    """One engine note, bracketed and prefixed as engine status (Sonnet 5.5 may read unmarked harness text
    as an injection)."""
    note = note.strip()
    return note if note.startswith(ES[:-1]) else ES + (note[1:] if note.startswith("[") else note + "]")


def req_no(e, prev):
    """The request number of a `request` event, the one every model-facing text names: its `request`
    field (the status line's count: sends that failed unbilled are not counted), else (older logs) its send_id, else the
    previous number plus one."""
    for k in ("request", "send_id"):
        if k in e:
            return int(e[k])  # a malformed number raises, as int(send_id) did: the caller counts a bad event
    return prev + 1


def clean(v, n=VAL):
    """One shown value: ANSI and control characters out, newlines to spaces, backticks to quotes, brackets to
    parentheses (no fake engine header can form), at most n chars. Nothing is evaluated."""
    s = ANSI.sub("", str(v).replace("\n", " ").replace("\r", " ")).replace("`", "'").replace("[", "(").replace("]", ")")
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n - 3] + "..."


def clean_cut(v, n=VAL):
    """clean() for text taken from the task or from output, never cut silently: past n chars it ends
    with "(cut at n of M characters)", M the cleaned text's length."""
    s = clean(v, 10 ** 9)
    return s if len(s) <= n else "%s (cut at %d of %d characters)" % (s[:n], n, len(s))


def label(cmd, n=100):
    """A command's display label, one closed line: its first line (heredoc bodies out); a multi-line or
    over-long command gets an ellipsis mark, its open quotes closed and the short hash of its whole text (two scripts
    that share a first line never share a label). Shown as a name, never as runnable; brackets are kept, backticks
    become quotes (the label sits in a backtick span), control characters go."""
    full = ANSI.sub("", str(cmd)).strip()
    one = " ".join(_first(full).replace("`", "'").split())
    if one == " ".join(full.replace("`", "'").split()) and len(one) <= n:
        return one
    one = one[:max(8, n - 14)].rstrip() + "..."
    for q in ("'", '"'):
        if one.count(q) % 2:
            one += q
    return "%s #%s" % (one, hashlib.sha1(full.encode("utf-8", "replace")).hexdigest()[:8])


def named(cmd, n=100):
    """A command as engine text shows it. Whole and on one line, its label equal to the command
    byte for byte, it is printed in a backtick span (it runs as printed); else it is its closed label, said as a name ("the command #hash that starts ...") and never in
    a backtick span, so nothing shortened is ever formatted as something to run."""
    lab = label(cmd, n)
    if lab == str(cmd).strip():  # byte for byte; no whitespace collapse or character change
        return "`%s`" % lab
    h = hashlib.sha1(ANSI.sub("", str(cmd)).strip().encode("utf-8", "replace")).hexdigest()[:8]
    # the label's tail is taken off only when label() added it (the command's own hash), never a
    # hash-shaped comment of the model's text
    one = lab[:-10] if lab.endswith(" #" + h) else lab
    return "the command #%s that starts %s" % (h, one)


WORKING_MAX = 3  # command kinds the compaction marker carries


def kind_of(cmd):
    """A command's kind: its first two non-blank lines with every number made N (one script rewritten
    under a new number, `python3 -c` bodies that start alike: one kind; a different first code line: another)."""
    return re.sub(r"\d+", "N", " ".join([x.strip() for x in str(cmd).split("\n") if x.strip()][:2]))


def working(events, n=WORKING_MAX):
    """The newest shell command of each kind the model ran, newest kind first, at most `n`:
    [(request, command, exit code or None)]. Views (every segment only shows or searches) and calls that never ran are
    left out. Pure: fed the run's events, in order."""
    from .think import trivial  # at call time: think imports this module
    calls, out, req = {}, {}, 0
    for e in events:
        t = e.get("type")
        if t == "request":
            req = req_no(e, req)
        elif t == "tool_call" and e.get("agent", "main") == "main":
            try:
                a = heredoc.loads(e.get("arguments") or "{}")
            except ValueError:
                continue
            if isinstance(a, dict) and isinstance(a.get("command"), str) and (e.get("name") == "shell" or e.get("name") in SHELL_NAMES):
                calls[e.get("id")] = (req, a["command"])
        elif t == "tool_result" and e.get("id") in calls:
            r, cmd = calls.pop(e.get("id"))
            content = str(e.get("content") or "")
            if cmd.strip() and not never_ran(content) and not content.startswith(DUPLICATE) and not trivial(cmd):
                m = EXIT.match(content)
                k = kind_of(cmd)
                out.pop(k, None)
                out[k] = (r, cmd, int(m[1]) if m else None)
    return list(reversed(out.values()))[:n]


def norm_err(line):
    s = re.sub(r"0x[0-9a-fA-F]+|\d+(\.\d+)?", "N", line.strip())
    s = re.sub(r"(['\"]).*?\1", "'S'", s)
    return re.sub(r"(/[\w.\-]+)+", "/P", s)[:120]


INTERP = re.compile(r"(?:python[\d.]*|node|bash|sh|ruby|perl)$")


def _fed(seg):
    """The text before a `<<` ends with an interpreter and only its flags: the heredoc is code that runs. Read from the
    end back to the first word that is neither (the flags of one heredoc are read once: linear)."""
    words = seg.split()
    if words and not seg[-1:].isspace() and words.pop() != "-":
        return False
    for w in reversed(words):
        if INTERP.search(w):
            return True
        if w[0] != "-":
            return False
    return False


def _hd(cmd):
    """(the command with heredoc bodies cut out, the bodies, the bodies fed to an interpreter): one pass of HEREDOC."""
    if "<<" not in cmd:
        return cmd, [], []
    out, bodies, ran, prev, back = [], [], [], 0, 0
    for m in HEREDOC.finditer(cmd):
        i, body = m.start(), m.group(2)
        bodies.append(body)
        if _fed(cmd[back:i]):
            ran.append(body)
        out += [cmd[prev:i], "<<BODY\n"]
        prev, back = m.end(), m.end(2)
    return "".join(out) + cmd[prev:], bodies, ran


def _p(p, cur):
    p = p.strip("'\"")
    return os.path.normpath(p if p.startswith("/") or not cur else os.path.join(cur, p))


def _check_key(first):
    """The check a segment runs: without VAR= and timeout prefixes and the usual redirects, at most 120 characters."""
    key = re.sub(r"^(?:\w+=\S*\s+)*(?:timeout\s+\S+\s+)?", "", first)
    return re.sub(r"(?<!\s)\s*(?:2>&1|>\s*/dev/null|2>/dev/null)", "", key).strip()[:120]


def parse_cmd(cmd, oracle=None):
    """-> dict(views=[(path, rng)], writes=set (parsed), scripts, bodies, check, runner, ckey, viewish). A heredoc body
    fed to an interpreter is code that ran; one fed to `cat >` is file content; a pipe into a filter makes a view partial;
    a redirect makes it no view; the check key is the check segment, never inside a for-list or echo."""
    head, bodies, ran = _hd(cmd)
    out = dict(views=[], searches=0, writes=set(), scripts=[], bodies=bodies, check=False, runner=None, ckey=None)
    cur = ""
    # a pattern the whole head lacks is in no segment, and a write pattern needs its literal: most segments run few regexes
    runs, checks = RUNNER.search(head), CHECKWORD.search(head)
    writes = [(need, rx) for need, rx in WRITE_IF if any(n in head for n in need)]
    for s in filter(None, map(str.strip, SPLIT.split(head))):
        if s.startswith("cd") and (m := CD.match(s)):
            cur = _p(m.group(1), cur)
            continue
        first = s.split("|", 1)[0].strip()
        view = VIEW.match(first)
        if view and not CATOUT.match(first) and not (">" in s and REDIRECT.search(s)):
            rng = None
            if m := SEDRANGE.match(first):
                rng = (int(m.group(1)), int(m.group(2)))
            elif m := HEADN.match(first):
                rng = (1, int(m.group(1)))
            elif first.startswith("tail"):
                rng = ("tail",)
            if "|" in s and FILTERED.search(s):
                rng = ("partial",)
            out["views"] += [(_p(p, cur), rng) for p in FILEARG.findall(first)]
        elif SEARCH.match(first):
            out["searches"] += 1
        if m := SCRIPT.match(first):
            out["scripts"].append(_p(m.group(1), cur))
        if oracle and oracle in s:
            out["check"], out["ckey"] = True, out["ckey"] or oracle[:120]
        elif runs and (m := RUNNER.search(s)):
            out["check"], out["runner"] = True, m.group(1)
            out["ckey"] = out["ckey"] or _check_key(first)
        elif checks and not view and CHECKY.search(" " + " ".join(first.split(None, 3)[:3]) + " ") and not SEARCH.match(first) \
                and not first.startswith(("for ", "while ", "echo ", "printf ")) and not CATOUT.match(first):
            out["check"], out["ckey"] = True, out["ckey"] or _check_key(first)
        for need, rx in writes:
            if any(n in s for n in need):
                out["writes"] |= {_p(p, cur) for p in rx.findall(s) if p and not p.startswith("/dev/") and p not in ("&1", "&2")}
    for b in ran:  # files opened for writing by inline scripts that ran
        out["writes"] |= {_p(p, cur) for p in WRITE_RE[4].findall(b)}
    out["viewish"] = bool(out["views"] or out["searches"]) and not out["scripts"] and not out["bodies"]
    return out


def cases_of(body):
    """Labelled variant scores: three or more `label value` lines (label at most 3 words, decimal value), labels distinct,
    at least half the non-empty lines (a table, not a listing). Marked inferred wherever shown."""
    lines = [x for x in body.split("\n") if x.strip()]
    cs = [(m.group(1).strip(), float(m.group(2))) for x in lines if (m := CASE.match(x))]
    return cs if len(cs) >= 3 and len({c[0] for c in cs}) == len(cs) and len(cs) * 2 >= len(lines) else []


def _test_id(tok):
    """A test node id: `::` with text on both sides (the old non-blank, `::`, non-blank pattern)."""
    i = tok.find("::", 1)
    return i != -1 and i + 2 < len(tok)


def parse_result(content, runner=False, viewish=False):
    c = str(content).replace("\x00", "")
    c = c if len(c) <= 2 * SCAN else c[:SCAN] + "\n" + c[-SCAN:]  # regexes see at most the first and last 64 KB
    c = "\n".join(x for x in c.split("\n") if not x.startswith(OWN))
    ex = EXIT.match(c)
    body = (c.split("\n", 1)[1] if "\n" in c else "") if ex else c
    tests = {}
    for rx, gi, gs in TESTS if runner else ():  # per-test lines only under a test runner
        for m in rx.finditer(body):
            if rx in (TESTS[0][0], TESTS[1][0]) and not _test_id(m.group(gi)):
                continue
            if not NOISE.search(m.group(gi)) and m.group(gs) not in ("SKIPPED", "ignored"):
                tests[m.group(gi).strip()[:120]] = m.group(gs) in ("PASSED", "ok", "PASS", "✓", "✔")
    summ = SUMMARY.search(body) if runner else None
    lines = [x.strip() for x in body.split("\n") if x.strip()]
    errs = [x.strip() for x in ERRLINE.findall(body)][:3]
    return dict(code=int(ex.group(1)) if ex else None, body=body, tests=tests, summary=summ.group(0) if summ else None,
                metrics=[(n or "", float(v), bool(h)) for n, v, h in METRIC.findall(body)],
                cases=[] if viewish else cases_of(body), errs=errs, spill=(SPILL.findall(c) or [None])[-1],
                ohash=hashlib.sha1(body.encode("utf-8", "replace")).hexdigest()[:12],
                lines=frozenset(hash(x) for x in lines[:LINES_KEPT]), first=errs[0] if errs else (lines[0] if lines else ""))


def _trim(lst):
    """At most HIST entries: the first ten and the newest kept, the oldest middle dropped."""
    if len(lst) > HIST:
        del lst[10:len(lst) - HIST + 10]


# here and not in the engine's loop, which imports this module
SOURCE_EXT = (".py", ".js", ".ts", ".rs", ".go", ".c", ".java", ".cpp", ".h", ".rb", ".hs", ".ml")
SHELL_NAMES = ("bash", "sh", "run", "execute", "exec")  # a call by one of these names that carries a command is a shell call
DUPLICATE = "duplicate of the previous call: not run again"  # a repeated call in one reply never runs
Repeat = namedtuple("Repeat", "kind at cid line")
Metric = namedtuple("Metric", "name direction best best_step current current_step copy variant", defaults=("",))


def observed(obs):
    """(metric, table) of an observe.Observer, read only through primary(), direction(), best(), current(), table(12)
    and copied; None gives (None, ""). The best row's variant too (the status block's metric line)."""
    if obs is None:
        return None, ""
    b, cur = obs.best(), obs.current()
    return (Metric(obs.primary(), obs.direction(), b and b["value"], b and b["step"], cur and cur["value"],
                   cur and cur["step"], obs.copied, (b or {}).get("variant") or ""), obs.table(12) or "")


@dataclasses.dataclass(frozen=True)
class Snapshot:
    """One immutable view of the run facts (tuples, frozensets, MappingProxyType); two
    snapshots of one fold are equal (no wall clock inside)."""
    step: int
    epoch: int
    wrote: bool
    wrote_at: object
    last_change: tuple
    files: tuple  # (path, step), newest first
    ran_at: object
    oracle: object
    outputs: object  # display only: the gate never reads it
    metric: object
    table: str
    tokens_since_gain: object
    edit_check_cycles: int
    budget: object
    healthy: bool
    # the write epoch, the newest shell result's still-running names, the workspace root
    wepoch: int = 0
    leftover: tuple = ()
    root: str = ""
    metric_points: int = 0  # the dominant metric name's count of values (the plateau signal)
    engine: tuple = ()  # the engine's check runs (`check_run` events), newest last: the only check facts


class Facts:
    """The one fact store, a fold over the events the run logs. No try/except and no node
    limit (it keeps per key only the newest run, plus sets): any exception is the caller's, which then decides
    from its own closure facts for the rest of the run. The rules reproduce those of the caller's verdict,
    write/edit block and gate: only a trusted exit code of a
    call that raised no edit epoch counts as a check run; an unknown exit code (a stopped run) never counts."""
    HANDLERS = frozenset(("start", "request", "accept", "usage", "tool_call", "change", "state_lost", "tool_result", "oracle",
                          "metric", "outputs", "check_run", "gone"))

    def __init__(self, gate=True, observe=False, verify=False):
        self.gate, self.verify = bool(gate), bool(verify)  # key `verify`: a write-then-run call is a run
        # key `observe`: probe keys by what is measured (`local`: module names of the files the run changed)
        self.observe, self.local = bool(observe), set()
        self.root, self.step, self.need, self.epoch, self.wrote, self.wrote_at = "", 0, (), 0, False, None
        self.last_change, self.files, self.ran_at = (), {}, None
        self.declared, self.inferred, self.outputs, self.calls, self.last_call = None, None, None, {}, None
        self.tok, self.mcount, self.mbest, self.mhigh, self.gain_tok, self.armed, self.cycles = 0, {}, {}, {}, None, False, 0
        self.wepoch, self.leftover = 0, ()
        self.engine = []  # the only check facts are the engine's own runs (`check_run` events, newest last)

    def feed(self, e):
        if (t := e.get("type")) in self.HANDLERS:
            getattr(self, "_" + t)(e)

    def norm(self, p):
        return os.path.normpath(os.path.join(self.root, str(p)))

    def _start(self, e):
        self.root = os.path.normpath(str(e.get("cwd") or ""))

    def _request(self, e):
        self.step = req_no(e, self.step)

    def _accept(self, e):
        self.need = tuple(str(p) for p in e.get("need") or ())

    def _usage(self, e):
        self.tok += int(e.get("input") or 0)

    def _gone(self, e):
        """Changed files the agent found absent (a shell `rm`, a move): they leave the
        files fact. No epoch change: the gate's own existence test (a `change` event, deleted) keeps that rule."""
        for p in e.get("paths") or ():
            self.files.pop(self.norm(p), None)

    def _tool_call(self, e):
        name = str(e.get("name"))
        try:
            a = heredoc.loads(e.get("arguments") or "{}")
        except ValueError:  # model text, not a store failure; the agent runs no such call (args None: skipped)
            a = None
        a = a if isinstance(a, dict) else None
        if a is not None and name in SHELL_NAMES and isinstance(a.get("command"), str):
            name = "shell"  # as the agent normalises it
        self.calls[e.get("id")] = {"name": name, "args": a, "changed": [], "raised": False, "repeat": True, "lost": False}
        self.last_call = e.get("id")

    def _change(self, e):
        if e.get("same_content"):
            return
        cid = e["cid"] if "cid" in e else self.last_call  # older logs: the newest tool_call
        paths = [self.norm(p) for p in e.get("paths") or ()]
        self.wrote, self.wrote_at = True, self.step
        if self.observe:  # a module the run wrote is local
            from .observe import modname  # at call time: observe imports this module
            self.local.update(m for p in paths if (m := modname(p)))
        for p in paths:
            self.files.pop(p, None)
            if not e.get("deleted"):  # a deleted file leaves the "Changed files" line (it was listed as newest)
                self.files[p] = self.step
        c = self.calls.get(cid) if cid is not None else None  # the gate's vanished test carries cid None: no call
        if c is not None:
            c["changed"] += paths
        if e.get("repeat") or e.get("rerun"):  # `repeat` (the Observer's) or `rerun`: a check rewriting its
            return  # own outputs raises no epoch
        self.epoch += 1
        self.last_change = tuple(str(p) for p in e.get("paths") or ())
        if c is not None:
            c["raised"], c["repeat"] = True, False
        else:  # an epoch rise tied to no call (the gate's vanished test) is a write epoch too
            self.wepoch += 1
        self.armed = True

    def _state_lost(self, e):
        self.epoch += 1
        self.wepoch += 1
        if (c := self.calls.get(self.last_call)) is not None:
            c["lost"] = True

    def writes(self, c, content):
        """The one write-epoch definition: the call `c` (a `calls` entry) with result `content`
        shows a write: it raised the edit epoch, a write/edit that did not fail, or a shell command matching WRITES or
        whose parse holds writes or heredoc bodies (a /tmp script too)."""
        if c["raised"]:
            return True
        if c["name"] in ("write", "edit"):
            return not str(content).startswith("error")
        if c["name"] != "shell":
            return False
        cmd = str(c["args"].get("command", ""))
        return bool(WRITES.search(cmd)) or bool((p := parse_cmd(cmd))["writes"] or p["bodies"])

    def _tool_result(self, e):
        c = self.calls.pop(e.get("id"), None)
        if c is None or c["args"] is None:
            return
        content = str(e.get("content") or "")
        if content.startswith(DUPLICATE):  # never ran (the agent skips the call's verdict and write block)
            return
        self.wepoch += self.writes(c, content)  # once per call
        if c["name"] == "shell" and (left := STILL.findall(content)):  # every survivor (the
            # status block at 80% of the wall time is the deadline-safety report), newest last, at most 10
            self.leftover = tuple(dict.fromkeys(self.leftover + tuple(left)))[-10:]
        if c["name"] in ("write", "edit") and not content.startswith("error"):
            self.wrote, self.wrote_at = True, self.step
        if c["name"] == "read":
            self.cycles, self.armed = 0, False
        if c["name"] != "shell":
            return
        from .observe import check  # at call time: observe imports this module
        cmd = str(c["args"].get("command", ""))
        ck = check(cmd, self.gate, legacy=not self.observe, local=self.local, loops=self.verify)
        if c["lost"]:
            return
        if ck.view:
            self.cycles, self.armed = 0, False
            return
        m = EXIT.match(content)
        code = int(m[1]) if m else None
        if never_ran(content):  # a call that never ran is no run after the last change
            return
        if self.armed:  # any non-view shell run completes an edit-check pair, trusted or
            self.cycles, self.armed = self.cycles + 1, False  # not (the stall signal counts build and check steps alike)
        # a run after the change, nothing more: a result of the model's own command is no check fact
        if not c["raised"] or self.verify and ran_after(cmd, c["changed"], self.need, self.root, self.okeys()):
            self.ran_at = self.epoch  # a call whose change came before (or from) its own last run counts

    def okeys(self):
        """The probe keys of the declared and the inferred check."""
        from .observe import probe  # at call time: observe imports this module
        return [k for k in ((probe(str(self.declared[1]), legacy=False)[0]
                             if self.declared and self.declared[1] else None),
                            self.inferred[1] if self.inferred else None) if k]

    def _oracle(self, e):
        if e.get("kind") == "none" or e.get("source") == "task":  # older logs' engine-chosen check: none
            return
        o = (e.get("kind"), e.get("command"))
        if e.get("source") == "behaviour":
            self.inferred = o  # a metric series, never the check (Facts.okeys: the verifier's ran_after)
        else:
            self.declared = o

    def _check_run(self, e):
        """One engine run of the check (or why it did not run), newest last, the last 20 kept."""
        self.engine = (self.engine + [types.MappingProxyType({k: e.get(k) for k in (
            "cmd", "src", "epoch", "request", "exit", "timed_out", "timeout_s", "line", "skipped", "again")})])[-20:]

    def _metric(self, e):
        """The input tokens at the newest gain, a value of the dominant
        metric name that beats that name's best by more than 1 percent of |best| (the first value is a gain). A name keeps
        the direction of its first event (`higher`; absent: lower is better)."""
        name = str(e.get("name") or "")
        hi = self.mhigh.setdefault(name, bool(e.get("higher")))
        for v in e.get("values") or [e.get("value")]:
            v = float(v)
            self.mcount[name] = self.mcount.get(name, 0) + 1
            b = self.mbest.get(name)
            if b is None or (v - b if hi else b - v) > 0.01 * abs(b):
                self.mbest[name] = v
                if name == max(self.mcount, key=self.mcount.get):
                    self.gain_tok = self.tok

    def _outputs(self, e):
        gone = set(e.get("missing") or ())
        self.outputs = tuple((p, "missing" if p in gone else "present") for p in self.need)

    def snapshot(self, obs=None, budget=None, healthy=True, seen=None):
        """The facts now as a frozen Snapshot. `obs`: the run's observe.Observer (observed()); `seen`: its (metric,
        table) read beforehand by the caller (the agent, so an Observer fault turns the observation layer off, not
        the store)."""
        metric, table = seen if seen is not None else observed(obs)
        # files: newest first, a tie by path (the paths arrive in the file system's order)
        return Snapshot(
            step=self.step, epoch=self.epoch, wrote=self.wrote, wrote_at=self.wrote_at, last_change=tuple(self.last_change),
            files=tuple(sorted(self.files.items(), key=lambda kv: (-kv[1], kv[0]))), ran_at=self.ran_at, outputs=self.outputs, metric=metric,
            oracle=self.declared,  # never inferred; the engine's own run says a check cannot run
            table=table, tokens_since_gain=None if self.gain_tok is None else self.tok - self.gain_tok,
            edit_check_cycles=self.cycles, budget=budget, healthy=bool(healthy), wepoch=self.wepoch,
            leftover=self.leftover, root=self.root, metric_points=max(self.mcount.values(), default=0),
            engine=tuple(self.engine))


# the one status block after the tool results and in the compaction marker
STATUS_CAP, STATUS_LINE, STATUS_NOTE = 1200, 240, 240  # fact lines in all, one fact line, one note (its "[...]" text)
FIELDS = ("check", "metric", "outputs", "table", "files", "budget", "leftover")  # priority order
# the list accumulates, so it never claims a process still runs
SURVIVORS = "Left running by your commands, never stopped by the engine (some may have ended since): {}."
# a field shown before that has nothing to say now is closed in words, never left standing
CLOSED = {"metric": "Metric: no longer tracked by the engine", "outputs": "Named outputs: none named",
          "table": "Experiments: no longer tracked by the engine",
          "leftover": "Left running by your commands: none reported"}
OFF = ("Run facts: no longer tracked (an engine error); the status lines above may be out of date: check what you rely "
       "on yourself.")


def _first(cmd):
    """The command's first line without a heredoc body (the shown name of a check)."""
    return HEREDOC.sub("<<BODY", str(cmd)).split("\n", 1)[0].strip()


def _quoted(fmt, line, room=None):
    """fmt(' "<line>"') with a printed line whole and unchanged; when the line
    holds a control character (a tab is none) or is longer than `room` (the chars a cut text has left), no quote:
    fmt(', a line of N characters')."""
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f]", line) or room is not None and len(line) > room:
        return fmt(", a line of %d characters" % len(line))
    return fmt(' "%s"' % line)


ABSPATH = re.compile(r"(?<![\w.~])/[\w.\-]+(?:/[\w.\-]*)+")  # an absolute path of two or more parts


def plain_len(t):
    """The length of a text with every absolute path counted as two characters: a bound on prose, so which
    form of a note goes out never depends on where the workspace or the state directory lies."""
    return len(ABSPATH.sub("/P", str(t)))


def note_text(t):
    """One engine note as the block shows it: engine_status() of the note cut to STATUS_NOTE chars (the prefix not
    counted, nor the length of its absolute paths: a 240-char observe note, the late note with its `cp`, is never cut).
    Idempotent."""
    e = engine_status(str(t))
    over = plain_len(e) - (STATUS_NOTE + len(ES) - 1)
    return e if over <= 0 else e[:len(e) - over - 1] + "]"


def _tok(n):
    return f"{n / 1e6:.1f}M".replace(".0M", "M") if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(int(n))


def _fact_lines(snap, base, wall, stops=True):
    """Field name -> line for the facts the snapshot holds now (a field with nothing to say has no entry)."""
    out, r = {}, snap.budget[0] if snap.budget else snap.step
    o = snap.oracle
    out["check"] = _engine_line(snap, o)  # only the engine's own runs of the check (no syntax probe)
    m = snap.metric
    if m is not None and m.name is not None and (m.best is not None or m.current is not None):
        best = "best: none" if m.best is None else f"best {m.best:g} at r{m.best_step}" + (
            f" ({clean(m.variant, 40)})" if m.variant else "")
        cur = "" if m.current is None else f"; current {m.current:g} at r{m.current_step}"
        held = m.copy and m.best is not None and abs(m.copy[1] - m.best) > 1e-6 * max(1.0, abs(m.copy[1]), abs(m.best))
        copy = f"none ({clean(m.copy[0], 10 ** 9)} holds a state that measured {m.copy[1]:g})" if held else \
            clean(m.copy[0], 10 ** 9) if m.copy else "none"  # a path is never cut
        out["metric"] = (f"Metric {clean(m.name, 40) or '(unnamed)'} ({m.direction + ' is better' if m.direction else 'direction unknown'}"
                         f"): {best}{cur}; best copy: {copy}")
    if snap.outputs:
        out["outputs"] = "Named outputs: " + "; ".join(f"{clean(p, 60)} {s}" for p, s in snap.outputs[:6])
    rows = [" ".join(x.rsplit(": ", 1)) for x in str(snap.table or "").split("\n")[1:5] if x.strip()]
    if rows and m is not None and m.direction:  # a ranking needs a direction
        out["table"] = "Experiments, best first: " + " | ".join(clean(x, 60) for x in rows)
    rel = lambda p: os.path.relpath(p, snap.root) if snap.root and p.startswith(snap.root.rstrip("/") + "/") else p  # noqa: E731
    if snap.files:  # built from the list of paths, so no path text is ever split to count files
        shown = [f"{clean(rel(p), 60)} r{s}" for p, s in snap.files[:6]]
        line = lambda k: ("Changed files, newest first: " + ", ".join(shown[:k])  # noqa: E731
                          + (f" (+{len(snap.files) - k} more)" if k < len(snap.files) else ""))
        out["files"] = line(next((k for k in range(len(shown), 1, -1) if plain_len(line(k)) <= STATUS_LINE), 1))  # whole items
    else:
        out["files"] = f"Changed files: none yet after {r} requests"
    if snap.budget:
        n, mx, i, mi = snap.budget[:4]
        if len(snap.budget) > 4 and snap.budget[4] is not None:  # key `verify`: the soft review number,
            from .verify import budget_text  # the hard cap only from 80 percent
            req = budget_text(n, mx, snap.budget[4], stops=stops)
        else:
            req = f"{n} of {mx} requests"
        if len(snap.budget) > 5 and snap.budget[5]:  # replies and failed sends apart (both count toward the cap)
            req = f"{n - snap.budget[5]} replies and {snap.budget[5]} failed sends, {req}"
        out["budget"] = (f"Budget: {req}, {_tok(i)}" + ("" if mi in (None, float("inf")) else f" of {_tok(mi)}")
                         + " input tokens" + (f", {wall[0]} of {wall[1]} minutes" if wall else ""))
    if snap.leftover:
        out["leftover"] = SURVIVORS.format(clean(", ".join(dict.fromkeys(snap.leftover)), 200))
    return {k: _whole_items(v) for k, v in out.items()}


CHECK_NONE = "Check: none named (an ORACLE line or the finish call's check field names one)"


def _engine_line(snap, o):
    """The check line, from the engine's own runs of the named check only: the newest run
    that ran (exit code, the line it printed quoted whole), then a later skip and why; no model result."""
    if not o:
        return CHECK_NONE
    cmd = str(o[1])
    head = "Check (declared): " + (cmd if "`" in cmd and "\n" not in cmd else named(cmd, 120))  # as written
    xs = [x for x in snap.engine if x["cmd"] == cmd]
    x, sk = next((x for x in reversed(xs) if not x["skipped"]), None), xs[-1] if xs and xs[-1]["skipped"] else None
    skip = "; not run by the engine at r%s: %s" % (sk["request"], clean(sk["skipped"], 120)) if sk else ""
    if x is None:
        return head + (skip or "; not run by the engine yet")
    st = ("; the engine's run at r%s did not finish in %s s" % (x["request"], x["timeout_s"]) if x["timed_out"] else
          "; the engine's run at r%s: exit %s" % (x["request"], "unknown" if x["exit"] is None else x["exit"]))
    tail = ("" if x["epoch"] == snap.epoch else "; files changed since") + skip
    if x["line"]:
        st = _quoted(lambda q: st + ", printed" + (q if q.startswith(' "') else " a line of %d characters" % len(
            x["line"])), x["line"], STATUS_LINE - len(head + st + tail) - 12)
    return head + st + tail


def _whole_items(v):
    """A fact line over STATUS_LINE loses whole items from its end ("+N more"); a line of one item (a
    quote, a "(cut at N of M characters)" marker) stays whole: nothing is cut inside an item. The bound
    counts prose (plain_len), so which items show never depends on where the workspace lies."""
    if plain_len(v) <= STATUS_LINE:
        return v
    head, sep, body = v.partition(": ")
    for d in ("; ", " | ", ", "):
        items = body.split(d)
        if len(items) > 1:
            n = max(0, len(items) - STATUS_LINE)  # more never fit: each has a separator of 2 characters
            del items[len(items) - n:]
            while len(items) > 1 and plain_len(head + sep + d.join(items) + " (+%d more)" % n) > STATUS_LINE:
                items.pop()
                n += 1
            return head + sep + d.join(items) + (" (+%d more)" % n if n else "")
    return v


def _same(f, a, b):
    """Delta test: the "none yet after N requests" clock alone is no change of the files fact."""
    k = lambda v: re.sub(r" after \d+ requests$", "", v) if f == "files" and v else v  # noqa: E731
    return k(a) == k(b)


def status(snap, base, full, notes, wall=None, at=None, force=(), stops=True):
    """Pure. -> (text or None, fields). `base`: the fields of the newest block or marker;
    `full`: every fact line, else only lines whose value differs from `base` (a value that became "none" too); `notes`:
    the pending engine notes [(cause, text)], oldest first, shown first and outside the cap: a late note leads, then
    newest first, at most STATUS_MAX, each note_text(); `wall`: (minutes used, of minutes) or None; `at`: the request
    when `snap` is None. Fact lines only from a healthy snapshot, in FIELDS order, at most STATUS_CAP chars in all: whole
    lines drop from the end of the order and keep their old base value (shown again when room allows). `fields`: the
    next base: field -> line, plus "request" (this block's) and "shown" (the field names it shows). A
    field shown before with nothing to say now gets its CLOSED line (every field has one); `force`: fields shown even
    when unchanged (the 80%-of-wall block's survivors); with facts shown before and no healthy snapshot now, one OFF
    line (the earlier lines may be stale) and the base forgets them."""
    base = base or {}
    r = snap.budget[0] if snap is not None and snap.budget else at
    fields = dict(base)
    shown, lines = [], {}
    if snap is not None and snap.healthy:
        lines = _fact_lines(snap, base, wall, stops)
        for f in FIELDS:
            if f not in lines and base.get(f) and base[f] != CLOSED.get(f):
                lines[f] = CLOSED.get(f, f"{f}: none")
            if f not in lines:
                fields.pop(f, None)  # nothing to say now, nothing standing: a later value is new again
            elif full or f in force or not _same(f, lines[f], base.get(f)):
                shown.append(f)
        while shown and sum(plain_len(lines[f]) + 1 for f in shown) > STATUS_CAP:  # prose, not path length
            shown.pop()
        fields.update((f, lines[f]) for f in shown)
    elif any(base.get(f) for f in FIELDS):
        lines, shown = {"off": OFF}, ["off"]
        for f in FIELDS:
            fields.pop(f, None)
    late = [t for c, t in notes if c == "late"]
    pick = list(dict.fromkeys(note_text(t) for t in late + [t for c, t in reversed(notes) if c != "late"]))[:STATUS_MAX]
    fields.update(request=r, shown=tuple(shown))
    if not pick and not shown:
        return None, fields
    b = base.get("request")
    head = f"[engine status at request {r}:]" if full or b is None else f"[engine status at request {r}, changed since request {b}:]"
    return "\n".join([head] + pick + [lines[f] for f in shown]), fields


class RunMemory:
    """feed(event) for every event the run logs; digest(step) the whole digest; attach(...) the one line for a
    detected repeat; stub(cid, path) a one-line graph stub; superseded(cid) by containment; summary() the counters."""

    def __init__(self, clear=None, facts=None):
        self.clear = clear  # (trigger tokens, keep tool uses, clear_at_least tokens) of server clearing, for the mirror
        self.gate = None  # clear_at_least the next request sent, when the engine raised it (clear_gate)
        # the edit epoch is the fact store's; without one given (rebuild, tests) memory folds its own
        self.facts, self.own = (Facts(), True) if facts is None else (facts, False)
        self.root, self.step, self.need, self.oracle, self.named = "", 0, [], None, []  # named: the checks the run named
        self.calls, self.runs, self.files, self.views, self.checks, self.tests = {}, {}, {}, Counter(), {}, {}
        self.metrics, self.exps, self.nexp, self.errors, self.res, self.gone = {}, [], 0, {}, {}, {}
        self.spills, self.mirror = {}, set()
        self.outs, self.oruns = {}, {}  # result hash -> (step, state, cid); check key -> newest run
        # (key `same_result`, set by the agent): line signature -> [(step, epoch, family)]; signatures said
        self.same_result, self.fams, self.said = False, {}, set()
        self.n = Counter()  # bad events, nodes dropped, regret, spill reads, attach, injection words
        self.kept = RESULTS_KEPT  # a host session's daemon holds many memories and sets less
        self.families = NODES  # result lines followed for repeats; a host session's daemon sets less
        self.observe = False  # metric values from observe.rows and the agent's inferred `metric` events

    def nodes(self):
        return (len(self.runs) + len(self.files) + len(self.views) + len(self.checks) + len(self.tests) + len(self.metrics)
                + len(self.exps) + len(self.errors) + len(self.need))

    def room(self):
        if self.nodes() < NODES:
            return True
        self.n["dropped"] += 1
        return False

    @property
    def epoch(self):
        return self.facts.epoch

    @property
    def wepoch(self):
        """The write epoch is the fact store's (one definition)."""
        return self.facts.wepoch

    # ---- construction
    def feed(self, e):
        """One event; a malformed one is skipped and counted (any other exception is the caller's: memory goes off).
        Its own fact store (none given: rebuild, tests) is fed first; a malformed event is skipped there as here
        (the run's own store, given by the agent, is fed by the agent with no swallow at all)."""
        if self.own:
            try:
                self.facts.feed(e)
            except (KeyError, TypeError, ValueError, AttributeError, IndexError):
                pass
        try:
            getattr(self, "_" + str(e.get("type")), lambda e: None)(e)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            self.n["bad"] += 1

    def _start(self, e):
        self.root = os.path.normpath(str(e["cwd"]))

    def _accept(self, e):
        self.need = [str(p) for p in e.get("need") or []][:50]

    def _oracle(self, e):
        self.oracle = str(e.get("command") or "") or None  # whole: a cut one matches no run of itself
        if e.get("source") in ("reply", "finish") and e.get("kind") != "none" and self.oracle:
            self.named = (self.named + [self.oracle])[-20:]

    def _request(self, e):
        self.step = req_no(e, self.step)
        self.gate = None  # a clear_gate belongs to its own send (logged after its request, before its usage)

    def _response(self, e):
        if INJECT.search(str((e.get("message") or {}).get("content") or "")):
            self.n["injection_words"] += 1

    def _change(self, e):
        # a check rewriting its own outputs is no edit. The agent now flags every repeat
        # (reruns too, for the fact store); memory skips it only with `observe`, as before
        if e.get("same_content") or e.get("repeat") and self.observe:
            return
        for p in e["paths"]:  # the write epoch moved to the fact store
            if (p := os.path.normpath(str(p))) in self.files or self.room():
                f = self.files.setdefault(p, {"changed": [], "written": []})
                f["changed"].append((self.step, self.epoch))
                _trim(f["changed"])

    def _compact(self, e):
        self.gone.update({k: v for k, v in self.res.items() if v[0] < self.step})  # left the view (approximate: pins too)

    def _usage(self, e):
        """The clearing mirror: above the trigger, every result but the newest `keep` (reads excluded) leaves, when at
        least `clear_at_least` tokens would go (len // 3 per result)."""
        least, self.gate = (self.gate or (self.clear or (0, 0, 0))[2]), None  # this request's own value
        if not self.clear or int(e.get("input", 0)) <= self.clear[0]:
            return
        old = [k for k, v in self.res.items() if v[2] != "read" and k not in self.mirror]
        old = old[:max(0, len(old) - self.clear[1])]
        if old and sum(self.res[k][3] for k in old) >= least:
            self.mirror |= set(old)
            self.gone.update({k: self.res[k] for k in old})

    def _clear_gate(self, e):
        """The request's body raised clear_at_least; the next usage uses it."""
        self.gate = int(e.get("at_least") or 0) or None

    def _context_edit(self, e):
        """The server's report of applied clearing against the mirror: the difference is counted, never acted on."""
        got = sum(int(x.get("cleared_tool_uses") or 0) for x in e.get("applied") or () if "tool_uses" in str(x.get("type")))
        if got:
            self.n["mirror_diff"] += abs(got - (len(self.mirror) - self.n["mirror_seen"]))
            self.n["mirror_seen"] = len(self.mirror)

    def _notes(self, e):
        """With `notes=after`: the attach counters from the turn's note block (inline: the tool results)."""
        rest = [re.sub(r"^\[engine note on request \d+: ", "", x) for x in str(e.get("text") or "").split("\n")]
        self.n["attach"] += sum(x.startswith(tuple(o[len(ES):] for o in OWN)) for x in rest)
        self.n["attach_rerun"] += sum(x.startswith(OWN[1][len(ES):]) for x in rest)

    def _tool_call(self, e):
        try:
            a = heredoc.loads(e.get("arguments") or "{}")
        except ValueError:
            a = {}
        self.calls[e["id"]] = (str(e["name"]), a if isinstance(a, dict) else {}, self.step)
        if len(self.calls) > NODES:
            self.calls.pop(next(iter(self.calls)))

    def _tool_result(self, e):
        cid = e["id"]
        if cid not in self.calls:
            return
        name, a, st = self.calls[cid]
        content = str(e.get("content", ""))
        own = [x for x in content.split("\n") if x.startswith(OWN)]
        self.n["attach"] += len(own)
        self.n["attach_rerun"] += sum(1 for x in own if x.startswith(OWN[1]))
        cmd = str(a.get("command") or "") if name in ("shell", "bash") else ""
        for path, at in list(self.spills.items()):  # a spill path read within 2 requests of the result that named it
            if cmd and path in cmd and 0 < st - at <= 2:
                self.n["spill_reads_after_stub"] += 1
                self.spills.pop(path)
        if name == "read":
            pc = dict(views=[(_p(str(a.get("path", "")), ""), None)], writes=set(), scripts=[], bodies=[], check=False,
                      runner=None, ckey=None, viewish=True)
        elif name in ("write", "edit"):
            pc = dict(views=[], writes={_p(str(a.get("path", "")), "")}, scripts=[], bodies=[str(a.get("content", ""))],
                      check=False, runner=None, ckey=None, viewish=False)
        elif cmd:
            pc = parse_cmd(cmd, self.oracle)
        else:
            return
        r = parse_result(content, runner=bool(pc["runner"]), viewish=pc["viewish"])
        if r["spill"]:
            self.spills[r["spill"]] = st
            if len(self.spills) > 50:
                self.spills.pop(next(iter(self.spills)))
        if len(r["lines"]) >= 5:  # regret: a new result 90 percent inside one content that left the view; once per item
            for k, g in list(self.gone.items()):
                if len(r["lines"].intersection(g[1])) >= 0.9 * len(r["lines"]):
                    self.n["regret"] += 1
                    self.gone.pop(k)
                    break
        self.res[cid] = (st, array("q", r["lines"]), name, len(content) // 3)
        if len(self.res) > self.kept:
            self.res.pop(next(iter(self.res)))
        if self.room():
            self.runs[cid] = dict(step=st, head=clean((cmd or f"{name} {a.get('path', '')}").split("\n")[0], 60),
                                  exit=r["code"], chars=len(content), first=clean(r["first"], 80), spill=r["spill"],
                                  metrics=[v for _, v, _ in r["metrics"]][:4], cases=r["cases"][:6], summary=r["summary"])
        for p, rng in pc["views"]:
            self.views[p] += 1
        for w in pc["writes"]:
            if w.startswith("/") and not w.startswith(self.root + os.sep) and (w in self.files or self.room()):
                self.files.setdefault(w, {"changed": [], "written": []})["written"].append(st)
                _trim(self.files[w]["written"])
        if (pc["check"] or r["tests"]) and r["code"] is not None and (pc["ckey"] or pc["runner"]):
            key = (pc["ckey"] or cmd)[:160]
            if key in self.checks or self.room():
                c = self.checks.setdefault(key, {"runner": pc["runner"], "hist": []})
                c["hist"].append((st, self.epoch, self.wepoch, r["code"] == 0, r["summary"], r["ohash"], cid))
                _trim(c["hist"])
        if cmd and pc["check"] and r["code"] is not None:  # the rerun rule on observe.check keys
            from .observe import check  # at call time: observe imports this module
            if (ck := check(cmd, self.facts.gate)).trusted:
                self.oruns.pop(ck.key, None)
                self.oruns[ck.key] = (st, self.epoch, self.wepoch, r["code"] == 0, cid)
                if len(self.oruns) > NODES:
                    self.oruns.pop(next(iter(self.oruns)))
        for tid, ok in r["tests"].items():
            if tid in self.tests or self.room():
                self.tests.setdefault(tid, []).append((st, self.epoch, ok))
                _trim(self.tests[tid])
        for nm, v, hi in self._declared(content) if self.observe else r["metrics"]:
            if nm in self.metrics or self.room():
                m = self.metrics.setdefault(nm, {"vals": [], "higher": hi})
                m["vals"].append((st, v, self.epoch))
                m["higher"] = m["higher"] or hi
                _trim(m["vals"])
        if r["cases"]:
            self.nexp += 1
            self.exps = (self.exps + [(st, r["cases"][:CASES])])[-2:]
        for x in r["errs"]:
            k = norm_err(x)
            if k in self.errors or self.room():
                er = self.errors.setdefault(k, {"raw": x[:RAW], "seen": []})
                er["seen"].append(st)
                _trim(er["seen"])

    def _declared(self, content):
        """The declared rows of a result as the agent reads them (observe.rows: every value, also
        `label METRIC value`), so memory and agent agree on "best"."""
        from .observe import rows  # at call time: observe imports this module
        c = "\n".join(x for x in str(content).replace("\x00", "").split("\n") if not x.startswith(OWN))
        return [(x.name, x.value, x.higher) for x in rows(c) if x.declared]

    def _metric(self, e):
        """Values of the inferred primary series the agent logged (`metric` events marked inferred)."""
        if not self.observe or not e.get("inferred"):
            return
        nm = str(e.get("name") or "")
        if nm in self.metrics or self.room():
            m = self.metrics.setdefault(nm, {"vals": [], "higher": bool(e.get("higher"))})
            for v in e.get("values") or [e["value"]]:
                m["vals"].append((self.step, float(v), self.epoch))
            _trim(m["vals"])

    # ---- use
    def repeat(self, name, args, content, kept=None, cid=None):
        """The one repeat detector, computed before the result is fed; a list of
        Repeat(kind, at, cid, line), `line` the text to attach ("" for a fact only). Kinds: same_output (a shell, read or
        search result byte-identical to an earlier one at the same (epoch, write epoch), this call's own write counted:
        the earlier request and call; recorded here), then _rep()'s same_error, rerun and reread. `cid`: this call
        (default the store's newest call)."""
        out, f = [], self.facts
        if name in ("shell", "read", "search"):
            c = f.calls.get(f.last_call)
            state = (f.epoch, f.wepoch + bool(c is not None and c["args"] is not None and f.writes(c, content)))
            h = hash(str(content))
            if (old := self.outs.get(h)) is not None and old[1] == state:
                out.append(Repeat("same_output", old[0], old[2], ""))
            else:
                self.outs.pop(h, None)
                self.outs[h] = (self.step, state, f.last_call if cid is None else cid)
                if len(self.outs) > self.kept:
                    self.outs.pop(next(iter(self.outs)))
        rep = self._rep(name, args, content, kept)
        if self.same_result and name == "shell" and (x := self._same_result(args, content)) and \
                not any(y.kind == "same_error" for y in rep):  # the same error has its own line
            out.append(x)
        return out + rep

    def _same_result(self, args, content):
        """Repeat("same_result") when one line of this result (its numbers at 4 significant digits,
        the line holding a decimal value) was printed by SIG_RUNS results from distinct requests over SIG_EPOCHS or more
        edit epochs; once per line signature, recorded here. View commands and a named check that exited 0 (the
        rerun line's case) are skipped; a result with no decimal value records nothing."""
        from .observe import check, probe  # at call time: observe imports this module
        cmd = str((args or {}).get("command") or "")
        ck = check(cmd, self.facts.gate) if cmd else None
        r = parse_result(content)
        if ck is None or ck.view or r["code"] == 0 and ischeck(cmd, self.named):  # a named check that exited 0: the rerun case
            return None
        fam, hit = probe(cmd, legacy=False)[0], None
        lines = [x for x in r["body"].split("\n") if x.strip() and not x.startswith(NOT_OUT)][-SIG_LINES:]
        ent, score = self._measured(cmd, lines)
        from .verify import FAILWORD  # at call time: verify imports this module
        for lab, nums, line in ent:
            sig = (lab, nums)
            runs = [x for x in self.fams.pop(sig, []) if x[0] != self.step][-(SIG_RUNS - 1):] + [
                (self.step, self.epoch, fam, score, hash(cmd), line.strip(), cmd)]
            self.fams[sig] = runs
            if len(self.fams) > self.families:
                self.fams.pop(next(iter(self.fams)))
            # changed actions: file edits between the runs, or another command text (an inline script rewritten) when
            # the line is a failure line (verify.FAILWORD); a view of unchanged data through new commands is no change
            moved = len({x[1] for x in runs}) >= SIG_EPOCHS or len({(x[1], x[4]) for x in runs}) >= SIG_EPOCHS and \
                bool(FAILWORD.search(line))
            if hit is None and len(runs) >= SIG_RUNS and moved and \
                    sig not in self.said and len(self.said) < SAME_MAX and all(
                        len({x[3][k] for x in runs}) == 1 for k in set.intersection(*(set(x[3]) for x in runs)) - {lab}):
                self.said.add(sig)
                hit = (sig, runs, line)
        if hit is None:
            return None
        sig, runs, line = hit
        one = len({x[4] for x in runs}) == 1  # named only when the same command ran each time, as memory.named shows it
        ran = "ran %s and " % named(runs[-1][6], 120) if one else ""
        kw = dict(at=", ".join(str(x[0]) for x in runs), ran=ran, k=runs[-1][1] - runs[0][1],
                  c="one command" if one else "%d different commands" % len({x[4] for x in runs}))
        if len({x[5] for x in runs}) == 1:
            return Repeat("same_result", tuple(x[0] for x in runs), None, _quoted(
                lambda q: SAME_RES.format(line=q, **kw), line.strip()))
        return Repeat("same_result", tuple(x[0] for x in runs), None, _quoted(  # the newest line, not a label
            lambda q: SAME_NUMS.format(nums=", ".join(sig[1]), where=", the newest" + q if q.startswith(' "') else q, **kw),
            runs[-1][5]))

    @staticmethod
    def _measured(cmd, lines):
        """([(label, measured numbers, line)] of the result's lines holding a number the command
        does not write, time and duration lines left out; {label: numbers} of those whose label is the result's only one
        of its kind and reads as a score). A label: the line's words, its numbers and the command's loop values taken out."""
        from .observe import direction  # at call time: observe imports this module
        from .toolkit.signals import value_lists
        cw = {v.lower() for _, vals, _ in value_lists(cmd) for v in vals} | {  # the loops' values: the row names they echo
            v.strip("'\"").lower() for m in SHLOOP.finditer(cmd) for v in m[1].split()}
        given = {v for v in NUM.findall(cmd) if v.strip("+-.eE")}  # as printed, never rounded
        ent = []
        for x in lines:
            if TIMEISH.search(x):
                continue
            nums = tuple(v for v in NUM.findall(x) if v.strip("+-.eE") and v not in given)  # as printed
            lab = sys.intern(" ".join(w for w in re.findall(r"[a-z_][\w-]*", NUM.sub(" ", x).lower()) if w not in cw))
            # a decimal value (never a version or a name), or integers under a label that reads as a score and is no
            # test count ("8 passed", "33 of 34 pass": a count of cases)
            if nums and (MEASURED.search(x) or any(direction(w) for w in lab.split()) and not CASECOUNT.search(x)):
                ent.append((lab, nums, x))
        n = Counter(lab for lab, _, _ in ent)
        score = {lab: nums for lab, nums, _ in ent if n[lab] == 1 and any(direction(w) for w in lab.split())}
        return list({(lab, nums): (lab, nums, x) for lab, nums, x in reversed(ent)}.values())[::-1], score

    def _rep(self, name, args, content, kept=None):
        """Pure: same_error (an error key seen before in the run: up to 3 requests), rerun (a trusted check re-run that
        writes nothing, whose newest run by observe.check key exited 0 at the same (epoch, write epoch) and
        is `kept(call id)`: not one the server may have cleared), reread (the result's lines at least 90 percent inside
        one result that left the view: the regret test; no line)."""
        cmd = str((args or {}).get("command") or "") if name == "shell" else ""
        pc = parse_cmd(cmd, self.oracle) if cmd else None
        r = parse_result(content, runner=bool(pc and pc["runner"]), viewish=bool(pc and pc["viewish"]))
        out = []
        for x in r["errs"] if cmd else ():
            if (er := self.errors.get(norm_err(x))) and er["seen"]:
                at = tuple(sorted(set(er["seen"]))[-3:])
                out.append(Repeat("same_error", at, None, SAME_ERR.format(at=", ".join(f"r{s}" for s in at), raw=clean_cut(er["raw"]))))
                break
        if cmd and pc["check"] and not pc["writes"] and not pc["bodies"]:
            from .observe import check  # at call time: observe imports this module
            ck = check(cmd, self.facts.gate)
            h = self.oruns.get(ck.key) if ck.trusted else None
            if h and h[3] and h[1] == self.epoch and h[2] == self.wepoch and (kept is None or kept(h[4])):
                out.append(Repeat("rerun", h[0], h[4], RERUN.format(n=h[0])))
        if len(r["lines"]) >= 5:
            if k := next((k for k, g in self.gone.items() if len(r["lines"].intersection(g[1])) >= 0.9 * len(r["lines"])), None):
                out.append(Repeat("reread", self.gone[k][0], k, ""))
        return out

    def attach(self, name, args, content, kept=None):
        """The added lines at a detected repeat (a wrapper over the repeat
        detector): the same_error and rerun lines, "" otherwise."""
        return "\n".join(x.line for x in self._rep(name, args, content, kept) if x.kind in ("same_error", "rerun"))

    def lines(self):
        out = []
        last = lambda p: max([s for s, _ in self.files.get(p, {}).get("changed", [])] or [0])  # noqa: E731
        if self.need:
            got = []
            for p in self.need[:6]:
                n = os.path.normpath(p)
                hit = [q for q in self.files if self.files[q]["changed"] and (q == n or q.endswith(os.sep + os.path.basename(n))
                                                                               or os.path.join(self.root, q) == n)]
                got.append(f"{clean(p, 60)} " + (f"written (last r{max(last(q) for q in hit)})" if hit else
                                                 "not written in this run"))
            out.append("Outputs: " + "; ".join(got))
        for nm, m in list(self.metrics.items())[:3]:
            v = m["vals"]
            best = (max if m["higher"] else min)(v, key=lambda x: x[1])
            out.append(f"Metric {clean(nm, 30) or '(unnamed)'}: first {v[0][1]:.4g} r{v[0][0]}, best {best[1]:.4g} r{best[0]}, "
                       f"last {v[-1][1]:.4g} r{v[-1][0]}; files changed since best: {'yes' if self.epoch != best[2] else 'no'}")
        for key, c in sorted(self.checks.items(), key=lambda kv: -kv[1]["hist"][-1][0])[:3]:
            h = c["hist"]
            st, ep, wep, ok, summ, *_ = h[-1]
            line = (f"Check '{clean(key, 60)}': {len(h)} runs, last r{st} exit {'0' if ok else 'nonzero'}"
                    + (f" ({clean(summ, 40)})" if summ else "") + f", {len({x[5] for x in h})} distinct outputs")
            green = [x for x in h if x[3]]
            if green and not ok:
                g = green[-1]
                since = [clean(p, 40) for p, f in self.files.items() if any(g[0] <= s and e_ > g[1] for s, e_ in f["changed"])]
                line += f"; last exit 0 at r{g[0]}, workspace edits since: {ep - g[1]}" + (f" ({', '.join(since[:4])})" if since else "")
            elif not green:
                line += "; never exited 0"
            if len(h) > 1 and h[-2][3] != ok:
                if h[-2][1] == ep and h[-2][2] == wep:
                    line += "; " + FLAKE
                else:
                    mid = [clean(p, 40) for p, f in self.files.items() if any(h[-2][0] <= s <= st for s, _ in f["changed"])]
                    line += f"; result changed since r{h[-2][0]}" + (f", files changed between: {', '.join(mid[:4])}" if mid else "")
            out.append(line)
        if self.tests:
            never = [t for t, hh in self.tests.items() if not any(x[2] for x in hh)]
            flips = sum(1 for hh in self.tests.values() if len({x[2] for x in hh}) > 1)
            out.append(f"Tests seen {len(self.tests)}: with no ok line in this run {len(never)}"
                       + (f" ({', '.join(clean(t, 50) for t in never[:4])}" + (f" +{len(never) - 4}" if len(never) > 4 else "") + ")"
                          if never else "") + (f"; result changed: {flips}" if flips else ""))
        if self.exps:
            out.append(f"Labelled cases (inferred): {self.nexp} multi-case runs")
            for st, cs in self.exps[::-1]:
                out.append(f"  r{st}: " + " | ".join(f"{clean(a, 20)} {v:.4g}" for a, v in cs[:5]))
        errs = sorted(self.errors.values(), key=lambda x: (-len(set(x["seen"])), -x["seen"][-1]))[:3]
        if errs:
            out.append("Errors: " + "; ".join(f"{clean(x['raw'], 70)} (" + ", ".join(f"r{s}" for s in sorted(set(x['seen']))[-3:])
                                              + ")" for x in errs))
        files = sorted((p for p in self.files if self.files[p]["changed"] or self.files[p]["written"]),
                       key=lambda p: (-max([s for s, _ in self.files[p]["changed"]] + self.files[p]["written"]), p))
        if files:
            out.append("Files written (newest first): " + ", ".join(
                f"{clean(p, 50)} r{max([s for s, _ in self.files[p]['changed']] + self.files[p]['written'])}" for p in files[:8]))
        if self.views:
            out.append("Viewed most: " + ", ".join(f"{clean(p, 50)} x{c}" for p, c in self.views.most_common(5)))
        return [x[:LINE] for x in out]

    def digest(self, step):
        """The whole digest at `step`, at most CAP chars, never a line cut in half."""
        text = HEAD.format(r=step)
        for x in self.lines():
            if len(text) + len(x) + 1 > CAP:
                break
            text += "\n" + x
        return text

    def summary(self):
        return {"graph_nodes": self.nodes(), "regret": self.n["regret"], "spill_reads_after_stub": self.n["spill_reads_after_stub"],
                "attach": self.n["attach"],
                "injection_words": self.n["injection_words"], "bad_events": self.n["bad"], "dropped_nodes": self.n["dropped"],
                "mirror_cleared": len(self.mirror), "mirror_diff": self.n["mirror_diff"]}


def rebuild(path, upto=None, clear=None):
    """The memory after request `upto` from a stored events.jsonl; a torn or bad line is skipped; a missing log gives an
    empty memory (the run then behaves as without memory until new events arrive)."""
    m = RunMemory(clear)
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return m
    with f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                m.n["bad"] += 1
                continue
            if upto is not None and e.get("type") == "request" and req_no(e, m.step) > upto:
                break
            if isinstance(e, dict):
                m.feed(e)
    return m
