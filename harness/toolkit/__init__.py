"""Curated method catalog (the toolkit ledger): pure lookup and selection, no engine imports.

Rule grammar (used in ledger.json, one rule = terms joined by " & "; a list of rules means any of them):
  instr:/regex/     case-insensitive search in the task instruction (the regex must not contain " & ")
  list:ext(.a|.b)   some listed path ends with one of the extensions
  list:name(g1|g2)  some path component of a listed path matches a glob (fnmatch, case-insensitive)
  kind:id           the kind is among the kinds already found (kind rules may name earlier kinds only)
  obs:name exec:name fs:name   run-time signals, exact names given by the observation layer
  always            true
  !term             negation of one term (e.g. !kind:fix-code, !instr:/portal/)
Entry trigger.pre rules use instr/list/kind/always; kind signals use instr/list/kind. A trigger.runtime rule is
one bare member of SIGNALS (harness/toolkit/signals.py decides when it holds); every entry the model can see has a
`footprint` regex (re.I, matched against shell commands and write/edit path plus text) that marks a use of its method.
"""
import fnmatch
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
HELPERS = os.path.join(HERE, "helpers")
MAX_TEXT = 238  # memory.note_text keeps 255 chars with its 17-char "[engine status: ...]" wrapper
HELPER_TEXT = 190  # a helper text with `python3 DIR/NAME` (DIR <= DIR_MAX chars) still fits MAX_TEXT
DIR_MAX = 45
ATTACH_TEXT = 120  # an entry's `attach` text (method + command), inside the 240-char attached line
# the closed set of run-time signals, in order (definitions in signals.py)
# obs:stuck is the one cause of the mute-then-sweep entry (once obs:sweep, obs:repeated_compare and
# obs:plateau were three causes of two notes for one method; one recorded failed trial fired them at requests 16, 22, 27)
SIGNALS = ("obs:stuck", "exec:killed", "fs:still_missing", "exec:same_data_read")
RETIRE_OFFERS = 8  # retired only after 8 offers from runs with a merged verifier reward, none used and passed
DELIVERY = ("helper-script", "note", "engine-action", "engine-tool")
SUITS = ("all", "strong", "weak")
_TERM = re.compile(r"^(!?)(instr|list|kind|obs|exec|fs|always)(?::(.*))?$", re.S)
_IDENT = re.compile(r"^[a-z0-9_]+$")
_cache = {}


class LedgerError(ValueError):
    pass


def parse_rule(rule):
    """Rule string -> list of (negated, prefix, argument); raises LedgerError on any unknown piece."""
    terms = []
    for raw in rule.split(" & "):
        m = _TERM.match(raw.strip())
        if not m:
            raise LedgerError("unknown rule prefix in %r" % raw)
        neg, pre, arg = m.group(1) == "!", m.group(2), m.group(3)
        if pre == "always":
            if arg is not None:
                raise LedgerError("bad term %r" % raw)
        elif arg is None or not arg:
            raise LedgerError("empty argument in %r" % raw)
        elif pre == "instr":
            if not (arg.startswith("/") and arg.endswith("/") and len(arg) > 2):
                raise LedgerError("instr needs /regex/ in %r" % raw)
            try:
                arg = re.compile(arg[1:-1], re.I)
            except re.error as e:
                raise LedgerError("bad regex in %r: %s" % (raw, e))
        elif pre == "list":
            m2 = re.match(r"^(ext|name)\((.+)\)$", arg)
            if not m2:
                raise LedgerError("list needs ext(...) or name(...) in %r" % raw)
            arg = (m2.group(1), tuple(x.lower() for x in m2.group(2).split("|")))
        elif not _IDENT.match(arg.replace("-", "_")):
            raise LedgerError("bad name in %r" % raw)
        terms.append((neg, pre, arg))
    return terms


def _rules(owner, rules):
    """Parse every rule of one entry or kind; an error names the owner."""
    if not isinstance(rules, list) or not all(isinstance(r, str) for r in rules):
        raise LedgerError("%s: rules must be a list of strings" % owner)
    out = []
    for r in rules:
        try:
            out.append(parse_rule(r))
        except LedgerError as e:
            raise LedgerError("%s: %s" % (owner, e))
    return out


def _seq(x):
    return (x,) if isinstance(x, str) else tuple(x or ())  # a bare string must not match by substring


def _term_true(pre, arg, instruction, listing, kinds, signals):
    if pre == "always":
        return True
    if pre == "instr":
        return bool(arg.search(instruction))
    if pre == "list":
        how, pats = arg
        for path in listing:
            p = path.lower()
            if how == "ext" and p.endswith(pats):
                return True
            if how == "name" and any(fnmatch.fnmatch(c, g) for c in p.replace("\\", "/").split("/") for g in pats):
                return True
        return False
    if pre == "kind":
        return arg in kinds
    return "%s:%s" % (pre, arg) in signals


def matches(rule, instruction="", listing=(), kinds=(), signals=()):
    """True when every term of the rule holds for the given facts."""
    instruction, listing, kinds, signals = instruction or "", _seq(listing), _seq(kinds), _seq(signals)
    return all(_term_true(p, a, instruction, listing, kinds, signals) != n for n, p, a in parse_rule(rule))


def _check(ledger, nouns=()):
    """Validate the ledger; `nouns`: domain nouns of benchmark tasks, kept by the caller (a test or `check
    FILE`), never in engine code: no model-visible field of an entry (name, text, risk, attach) may name one."""
    if not isinstance(ledger, dict) or not isinstance(ledger.get("entries"), list) or not isinstance(ledger.get("kinds"), list):
        raise LedgerError("ledger needs entries and kinds lists")
    lim = ledger.get("show_limits")
    if not isinstance(lim, dict) or not all(isinstance(lim.get(k), int) for k in (
            "start_block_entries", "runtime_notes_per_run", "total_model_visible_per_run")):
        raise LedgerError("show_limits needs integer start_block_entries, runtime_notes_per_run, total_model_visible_per_run")
    ids, seen_kinds = set(), []
    for e in ledger["entries"]:
        if not isinstance(e, dict):
            raise LedgerError("entry %r is not an object" % (e,))
        i = e.get("id")
        if not i or i in ids:
            raise LedgerError("missing or duplicate entry id %r" % i)
        ids.add(i)
        if not isinstance(e.get("text"), str) or not 0 < len(e["text"]) <= MAX_TEXT:
            raise LedgerError("%s: text must be 1-%d characters" % (i, MAX_TEXT))
        if e.get("delivery") not in DELIVERY or e.get("suits") not in SUITS:
            raise LedgerError("%s: bad delivery or suits" % i)
        if not isinstance(e.get("evidence_n"), int) or not e.get("evidence"):
            raise LedgerError("%s: needs evidence and integer evidence_n" % i)
        if e.get("states_pre") not in (None, True) or e.get("states_pre") and not (e.get("trigger") or {}).get("pre"):
            raise LedgerError("%s: states_pre must be true (with a pre rule) or absent" % i)
        g = e.get("gap")
        if g is not None and (isinstance(g, bool) or not isinstance(g, (int, float)) or not -1 <= g <= 1):
            raise LedgerError("%s: gap must be null or a number in [-1, 1]" % i)
        h = e.get("helper")
        if h is not None and not os.path.isfile(os.path.join(HELPERS, h)):
            raise LedgerError("%s: helper file %s is missing" % (i, h))
        if (e["delivery"] == "helper-script") != (h is not None):
            raise LedgerError("%s: helper-script delivery needs a helper and no other delivery has one" % i)
        trig = e.get("trigger")
        if not isinstance(trig, dict):
            raise LedgerError("%s: needs a trigger object with pre and runtime lists" % i)
        for r, terms in zip(trig.get("pre", []), _rules(i, trig.get("pre", []))):
            if any(p in ("obs", "exec", "fs") for _, p, _ in terms):
                raise LedgerError("%s: pre rule uses a run-time prefix: %s" % (i, r))
        for r in trig.get("runtime", []):  # one bare signal name
            if not isinstance(r, str) or r not in SIGNALS:
                raise LedgerError("%s: runtime rule must be one of SIGNALS: %r" % (i, r))
        if e["delivery"] != "engine-action":
            fp = e.get("footprint")
            try:
                re.compile(fp, re.I)
            except (re.error, TypeError) as x:
                raise LedgerError("%s: footprint does not compile: %s" % (i, x))
            if h is not None and re.escape(h) not in fp and h not in fp:
                raise LedgerError("%s: footprint must name its helper %s" % (i, h))
        if h is not None and (len(e["text"]) > HELPER_TEXT or e["text"].count("python3 " + h) != 1):
            raise LedgerError("%s: helper text needs <= %d chars and `python3 %s` once" % (i, HELPER_TEXT, h))
        for f, w in ((f, w) for f in ("name", "text", "risk", "attach") for w in nouns
                     if re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(w.lower()), str(e.get(f) or "").lower())):
            raise LedgerError("%s: %s names the task noun %r: the general method only" % (i, f, w))
        a = e.get("attach")  # the method and command of the line attached at a footprint match
        if a is not None and (not isinstance(a, str) or not 0 < len(a) <= ATTACH_TEXT or any(
                not os.path.isfile(os.path.join(HELPERS, n)) for n in re.findall(r"python3 ([\w.]+\.py)", a))):
            raise LedgerError("%s: attach must be 1-%d chars naming existing helpers only" % (i, ATTACH_TEXT))
    for k in ledger["kinds"]:
        if not isinstance(k, dict) or not k.get("id") or k["id"] in seen_kinds:
            raise LedgerError("kind needs a unique id, got %r" % (k,))
        for terms in _rules("kind " + k["id"], k.get("signals")):
            for _, p, a in terms:
                if p in ("obs", "exec", "fs"):
                    raise LedgerError("kind %s: run-time prefix in rule" % k["id"])
                if p == "kind" and a not in seen_kinds:
                    raise LedgerError("kind %s: names %s before it is defined" % (k["id"], a))
        for i in k.get("offer", []):
            if i not in ids:
                raise LedgerError("kind %s offers unknown entry %s" % (k["id"], i))
        seen_kinds.append(k["id"])
    return ledger


def load(path=None):
    """Read and validate the ledger (cached for the default path); returns the parsed dict."""
    path = path or os.path.join(HERE, "ledger.json")
    if path not in _cache:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except ValueError as e:  # bad JSON or bad encoding
            raise LedgerError("%s is not valid JSON: %s" % (path, e))
        _cache[path] = _check(data)
    return _cache[path]


def kinds(instruction, listing=(), ledger=None):
    """Kind ids whose rules match, strongest first (most matching rules, then ledger order)."""
    found, scored = [], []
    instruction, listing = instruction or "", _seq(listing)
    for pos, k in enumerate((ledger or load())["kinds"]):
        n = sum(matches(r, instruction, listing, found) for r in k["signals"])
        if n:
            found.append(k["id"])
            scored.append((-n, pos, k["id"]))
    return [i for _, _, i in sorted(scored)]


def retired(c):
    """At least RETIRE_OFFERS offers counted from runs whose verifier reward was
    merged (`v2_n`) and not one verified use among them (`v2`). In-run evidence (v1) never retires an entry."""
    c = c or {}
    return c.get("v2_n", 0) >= RETIRE_OFFERS and c.get("v2", 0) == 0


_retired = retired  # offer() takes a `retired` list argument


def offer(kinds, signals=(), shown=(), tier="all", ledger=None, instruction="", listing=(), counts=None, helpers=True,
          retired=None):
    """Entries to show now, copies with a 'cause' key ("signal:<s>", "kind:<k>" or "pre").

    shown = (entry id, cause) pairs already shown: an id is never offered twice. Helper entries ignore `suits` and are
    skipped without `helpers`. Order: signal first, then the (cause, id) rate (v1 + v2 + 1) / (offered + 2) from `counts`
    ({(cause, id): counters}), then a matched instr/list pre rule before a bare kind match, the entry's evidence `gap`,
    the curated kind-list position, evidence_n, id. Caps from show_limits. An entry whose
    counters are retired (`retired(c)`) is skipped and (id, cause) appended to the caller's list `retired`."""
    led = ledger or load()
    lim = led["show_limits"]
    by_id = {k["id"]: k for k in led["kinds"]}
    kinds = [k for k in dict.fromkeys(_seq(kinds)) if k in by_id]  # unknown or repeated kind ids are ignored
    signals, listing, instruction = _seq(signals), _seq(listing), instruction or ""
    shown = {(str(s[0]), str(s[1])) for s in shown if isinstance(s, (tuple, list)) and len(s) == 2}  # repeats count once
    visible = set(i for i, _ in shown)
    used = [sum(c.startswith("signal:") for _, c in shown), sum(not c.startswith("signal:") for _, c in shown)]
    cands = []
    for e in led["entries"]:
        h = e.get("helper")
        if e["delivery"] == "engine-action" or e["id"] in visible or (h and not helpers) or (
                not h and e["suits"] not in ("all", tier)):
            continue
        cause = next(((0, "signal:" + r, (0, 0)) for r in e["trigger"].get("runtime", []) if r in signals), None)
        pre = [(r, parse_rule(r)) for r in e["trigger"].get("pre", [])]
        for rank, k in enumerate(kinds if cause is None else ()):
            lst = by_id[k].get("offer", [])
            if e["id"] in lst:
                cause = (1, "kind:" + k, (rank, lst.index(e["id"])))
                break
        for rank, k in enumerate(kinds if cause is None else ()):  # a kind-only pre rule names the first kind satisfying it
            if any(all(p == "kind" for _, p, _ in t) and matches(r, kinds=[k]) for r, t in pre):
                cause = (1, "kind:" + k, (rank, len(by_id[k].get("offer", []))))
                break
        hit = any(not all(p == "kind" for _, p, _ in t) and matches(r, instruction, listing, kinds) for r, t in pre)
        if cause is None and hit:
            cause = (1, "pre", (len(kinds), 0))
        if cause is None or e.get("states_pre") and not hit and cause[0]:  # "A reference exists" needs its pre
            continue
        c = (counts or {}).get((cause[1], e["id"]))
        if c is not None and _retired(c):
            if isinstance(retired, list):
                retired.append((e["id"], cause[1]))
            continue
        rate = 0.5 if c is None else (c.get("v1", 0) + c.get("v2", 0) + 1) / (c.get("offered", 0) + 2)
        # among the task's kind entries a matched instr/list pre rule outranks a bare kind match (texts
        # state their pre condition: "A reference exists", "The task says other inputs"); entries outside every kind list
        # (cause "pre") come last, as before; then the evidence gap (unknown 0.01: above a measured 0), then curated order
        gap = e.get("gap")
        tier = 2 if cause[1] == "pre" else 0 if hit else 1
        cands.append(((cause[0], -rate, tier, -(0.01 if gap is None else gap), cause[2], -e["evidence_n"], e["id"]), cause, e))
    out = []
    for _, (cls, cause, _), e in sorted(cands, key=lambda x: x[0]):
        cap = lim["runtime_notes_per_run"] if cls == 0 else lim["start_block_entries"]
        if used[cls] >= cap or len(out) >= 2 or len(visible) >= lim["total_model_visible_per_run"]:
            continue
        used[cls] += 1
        visible.add(e["id"])
        out.append(dict(e, cause=cause))
    return out


def entry_text(e, tkdir=None):
    """The entry text, its one `python3 <helper>` given the copy's directory when that is short enough."""
    h = e.get("helper")
    if h and tkdir and len(tkdir) <= DIR_MAX:
        return e["text"].replace("python3 " + h, "python3 %s/%s" % (tkdir, h), 1)
    return e["text"]


def start_block(tkdir, entries):
    """The `== toolkit ==` section of the first user message; "" with neither a directory nor entries."""
    if not tkdir and not entries:
        return ""
    lines = ["== toolkit =="]
    if tkdir:
        lines.append("Helper scripts for this run, outside the workspace (python3 DIR/NAME --help shows usage): %s (%s)" % (
            tkdir, ", ".join(os.path.basename(p) for p in helpers())))
    return "\n".join(lines + ["- " + entry_text(e, tkdir) for e in entries])


def footprints(ledger=None):
    """Entry id -> compiled footprint (re.I) of every entry the model can see. A footprint that starts with a
    word-star prefix starts only at a word start (same matches; linear on one long word, where it was quadratic)."""
    return {e["id"]: re.compile(("(?<!\\w)" if e["footprint"].startswith("\\w*") else "") + e["footprint"], re.I)
            for e in (ledger or load())["entries"] if e.get("footprint")}


def helper_path(name):
    p = os.path.join(HELPERS, name)
    if not os.path.isfile(p):
        raise LedgerError("no helper file %s" % name)
    return p


def helpers():
    """Absolute paths of all helper scripts (for the engine to copy into its private state directory)."""
    return sorted(os.path.join(HELPERS, n) for n in os.listdir(HELPERS) if n.endswith((".py", ".sh")))
