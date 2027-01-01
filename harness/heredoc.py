"""The heredoc regexes in linear time. A heredoc pattern (`<<WORD ... body ... WORD`) scans the rest of the
text for each header whose terminator never comes, so a command of many unterminated `<<X` headers was quadratic (a
64 KB one stalled every command parser for seconds). `Linear` wraps such a compiled pattern: a header whose word has no
terminator line after it can never match, so its `<<` is masked (length kept) before the pattern runs; matches are
handed back on the original text. Same matches, same results, as the wrapped pattern."""
import json
import re
from collections import deque
from itertools import chain, filterfalse


# the deepest nesting loads accepts. Measured at the top of a fresh stack (recursion limit 1000):
# copy.deepcopy of a nested list or dict raises RecursionError from 500 levels (about 2 frames a level), json.dumps and
# repr pass 999. The provider deepcopies reply blocks some frames down, so 200 levels (400 frames) leaves more than half the
# stack; real tool inputs and replies nest below 20.
DEPTH_MAX = 200


def grammar(strings, plain, lone, flags=0):
    """One source, four regexes: `g[0]` reads a text, a quote it cannot read (one of `lone`) matching with the rest of the text (so the
    C iterator stops there); `g[1]` finds only quotes (group 1) and `plain` spans; `g[2]` is `g[0]` without the lone quote; `g[3]`
    accepts a text `g[2]` leaves no quote in (possessive, one pass)."""
    whole = "|".join(filter(None, (strings, plain)))
    return tuple(re.compile(p, flags) for p in ("%s|[%s][\\s\\S]*" % (whole, lone), "|".join(filter(None, (plain, "([%s])" % lone))),
                                              whole, "(?:[^%s]++|%s|[^%s])*+" % (lone + plain[:1], whole, lone)))


SPECIAL = grammar(r'"(?:[^"\\]|\\.)*"', r"[\[\]{}]", '"')  # g[2] is the old TOKEN: strings and brackets
SPAN = re.compile(".*", re.S)
QUOTES = ("\"", "'")  # every `lone` of a grammar is a quote


def closes(text, quote='"', dotall=False, start=0):
    """end[j - start] for j >= start: the index of the `quote` closing a string body read from j, else -1; a backslash escapes the next
    character (a newline only if `dotall`). Only the text from `start` is read (the scan only moves on)."""
    t = text[start:]
    end = [-1] * (len(t) + 2)
    for x in range(len(t) - 1, -1, -1):
        c = t[x]
        if c == "\\":
            end[x] = end[x + 2] if dotall or t[x + 1:x + 2] != "\n" else -1
        else:
            end[x] = start + x if c == quote else end[x + 1]
    return end


def tokens(text, g, dotall=False, strings=False, keep=True):
    """The matches of grammar `g` (their texts if `strings`) in linear time, iterated by C: `g[0]` to the first quote it cannot read
    (one failed attempt), again from there to the second (only a second makes the regex quadratic), then `g[1]` and `closes`. Each of
    those two quotes stays in as a match to the end of the text (no bracket, no key: the bracket readers pass over it) unless
    `strings` or not `keep`. The last match of a C phase is kept by `deque.append` (C, returns None), so no Python line runs per match."""
    last = deque(maxlen=1)

    def phases():
        pos = 0
        for _ in range(2):
            if strings:
                ms = g[0].findall(text, pos)
                s = ms[-1] if ms else ""
            else:
                it = filterfalse(last.append, g[0].finditer(text, pos))
                yield it if keep else (m for m in it if m.end() < len(text) or not lone(text, g, m[0]))
                s = last.pop()[0] if last else ""
            j, cut = len(text) - len(s), lone(text, g, s)
            if strings:
                del ms[len(ms) - cut:]  # its own match is no text of the grammar
                yield ms
            if not cut:
                return
            pos = j + 1
        yield (m[0] for m in table(text, g, dotall, j)) if strings else table(text, g, dotall, j)
    return chain.from_iterable(phases())


def lone(text, g, s):
    """Whether `s`, the last match of a C pass of `g[0]`, is a quote `g[0]` could not read, matched with the rest of the text: it starts
    with a quote and runs to the end. A match of `g[2]` that starts with a quote ends with it, so only then is `g[2]` asked."""
    return s[:1] in QUOTES and text.endswith(s) and (len(s) == 1 or s[-1] != s[0] or not g[2].match(text, len(text) - len(s)))


def scan(text, g, dotall=False):
    """The matches of grammar `g` in one linear pass: `tokens` without the matches of the quotes it cannot read."""
    return tokens(text, g, dotall, keep=False)


def table(text, g, dotall, i):
    """The matches of `g` from `i`, the second quote the C regex cannot read: `g[1]` finds quotes and plain spans, `closes` reads a string."""
    end = {}  # quote: (the index its table starts at, the table)
    while m := g[1].search(text, i):
        j, i = m.span()
        if m.lastindex:
            c = m[0]
            if c not in end:
                end[c] = i, closes(text, c, dotall, i)
            at, tab = end[c]
            if (k := tab[i - at]) < 0:
                continue
            m, i = SPAN.fullmatch(text, j, k + 1), k + 1
        yield m


def sub(text, g, fn, dotall=False):
    """`text` with fn(match) for each match of `g`: the C regex `g[2]` alone, or the matches of `scan` when `g[3]` finds a quote it cannot read."""
    if g[3].fullmatch(text):
        return g[2].sub(fn, text)
    out, i = [], 0
    for m in scan(text, g, dotall):
        out += [text[i:m.start()], fn(m)]
        i = m.end()
    return "".join(out) + text[i:]


def depth(text):
    """The deepest bracket nesting of a JSON text outside its strings (linear; brackets are counted only when there are
    more than DEPTH_MAX of them)."""
    if text.count("[") + text.count("{") <= DEPTH_MAX:
        return 0
    d = top = 0
    for c in "".join(filter("[]{}".__contains__, tokens(text, SPECIAL, strings=True))):  # the brackets outside strings, in C
        d += 1 if c in "[{" else -1
        top = max(top, d)
    return top


# the value `capped` puts where a provider envelope nested deeper than DEPTH_MAX (a NUL never starts
# text a model writes); a model value holding it is refused by loads() as nested too deep
NESTED = "\0nested deeper than %d levels" % DEPTH_MAX


def capped(text):
    """The JSON text with every value nested deeper than DEPTH_MAX replaced by the string NESTED (one
    linear pass, brackets inside strings ignored). Used only on a provider envelope json itself could not parse."""
    t = text.decode("utf-8", "replace") if isinstance(text, (bytes, bytearray)) else str(text)
    out, d, start, cut = [], 0, 0, None
    for m in tokens(t, SPECIAL):
        c = m[0]
        if c in "[{":
            d += 1
            if d == DEPTH_MAX + 1:
                cut = m.start()
        elif c in "]}":
            d -= 1
            if d == DEPTH_MAX and cut is not None:
                out += [t[start:cut], json.dumps(NESTED)]
                start, cut = m.end(), None
    return "".join(out) + t[start:]


class Quoted:
    QUOTE = grammar(r'"(?:[^"\\]|\\.)*"', r"'[^']*'", '"', re.S)

    def findall(self, text):
        return list(tokens(text, self.QUOTE, True, True))

    def sub(self, repl, text):  # a string repl is literal: none of ours holds a backslash
        if '"' not in text:  # no `"`: only `'...'` spans, the regex alone
            return self.QUOTE[0].sub(repl, text)
        return sub(text, self.QUOTE, repl if callable(repl) else lambda m: repl, True)


def loads(text, bound=True, notes=None):
    """json.loads for untrusted text (provider bytes, model arguments). Deep nesting (about 10,000 levels)
    raises RecursionError and a huge value MemoryError; both become ValueError, the error every caller already handles.
    Nesting over DEPTH_MAX is refused the same way (later consumers such as deepcopy recurse).
    `bound` only where model-written values are read (tool arguments); a provider's envelope is
    parsed with bound=False, as before the round (its usage must be read whatever a field nests)."""
    t = text.decode("utf-8", "replace") if isinstance(text, (bytes, bytearray)) else text
    if bound and isinstance(t, str) and ((deep := depth(t) > DEPTH_MAX) or json.dumps(NESTED)[1:-1] in t):
        msg = "JSON nested deeper than %d levels" % DEPTH_MAX if deep else "JSON holds the reserved text of a cut value"
        notes is None or notes.append("a reply was not read: " + msg)  # a reader turning the refusal into "unsure" says why
        raise ValueError(msg)
    try:
        return json.loads(text)
    except (RecursionError, MemoryError) as e:
        raise ValueError("JSON nested too deeply or too large (%s)" % type(e).__name__) from None


def unbracket(text):
    """Tool arguments with exactly one stray `]` where the decoder expected a `,` (gpt-oss writes
    `{"command": "..."]}`): the text without that one character, when it then reads as a JSON object; None otherwise
    (valid JSON, any other error, or a repair that does not give an object)."""
    if not isinstance(text, str):
        return None
    try:
        json.loads(text)
        return None
    except json.JSONDecodeError as e:
        if e.msg != "Expecting ',' delimiter" or text[e.pos:e.pos + 1] != "]":
            return None
        fixed = text[:e.pos] + text[e.pos + 1:]
    except Exception:
        return None
    try:
        return fixed if isinstance(loads(fixed), dict) else None
    except ValueError:
        return None


HEADER = re.compile(r"<<-?\s*['\"]?(\w+)")  # a header ends at the first newline after its word
WORD = re.compile(r"\w+")


class _Match:
    """A match of the masked text read on the original (spans are equal: masking keeps lengths)."""

    def __init__(self, m, text):
        self.m, self.text = m, text

    def group(self, *g):
        if len(g) > 1:
            return tuple(self.group(x) for x in g)
        a, b = self.m.span(*g)
        return None if a < 0 else self.text[a:b]

    __getitem__ = group

    def groups(self):
        return tuple(self.group(i) for i in range(1, self.m.re.groups + 1))

    def start(self, *g):
        return self.m.start(*g)

    def end(self, *g):
        return self.m.end(*g)

    def span(self, *g):
        return self.m.span(*g)


class Linear:
    def __init__(self, rx):
        self.rx, self.pattern, self.flags = rx, rx.pattern, rx.flags

    def _masked(self, text):
        """(masked text, mask char or None): each `<<` whose word has no terminator line after it gets a mask char."""
        if "<<" not in text:
            return text, None
        last, pos = {}, 0
        for line in text.split("\n"):
            s = line.strip()
            if s and WORD.fullmatch(s):
                last[s] = pos
            pos += len(line) + 1
        top = max(map(len, last), default=0)
        # every `<<` is asked, several on one line too, and one with no newline after it is dead: each such `<<` left in made
        # the pattern read to the end of the text again (a `<<EOF\\n` typed with a literal backslash, 32 KB: 2 s)
        # the pattern's word may be any prefix of the header's word (`(\w+)` backtracks); a long one is kept, never masked
        dead, end = [], 0
        for m in HEADER.finditer(text):
            if 0 < end <= m.end():  # past the newline found for the last header (0: no newline is left)
                end = 0
            if not end:
                end = text.find("\n", m.end()) + 1 or len(text) + 1
            if end > len(text) or min(len(m[1]), top) <= 64 and all(
                    last.get(m[1][:k], -1) < end for k in range(1, min(len(m[1]), top) + 1)):
                dead.append(m.start())
        if not dead:
            return text, None
        mark = next(ch for ch in map(chr, range(0xE000, 0xF900)) if ch not in text)
        out, prev = [], 0
        for i in dead:
            out += [text[prev:i], mark]
            prev = i + 1
        out.append(text[prev:])
        return "".join(out), mark

    def finditer(self, text):
        masked, mark = self._masked(text)
        for m in self.rx.finditer(masked):
            yield _Match(m, text) if mark else m

    def search(self, text):
        return next(iter(self.finditer(text)), None)

    def findall(self, text):
        return [m.groups() if self.rx.groups > 1 else m.group(self.rx.groups) for m in self.finditer(text)]

    def sub(self, repl, text, count=0):
        masked, mark = self._masked(text)
        if mark is None:
            return self.rx.sub(repl, text, count)
        out, prev, n = [], 0, 0
        for m in self.rx.finditer(masked):
            if count and n >= count:
                break
            out.append(text[prev:m.start()])
            out.append(repl(_Match(m, text)) if callable(repl) else m.expand(repl).replace(mark, "<"))
            prev, n = m.end(), n + 1
        out.append(text[prev:])
        return "".join(out)
