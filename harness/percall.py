"""Less in per request on Sonnet. Every request re-sends the
whole conversation, so the cached volume is about (requests x context): fewer requests and smaller results on insertion both
cut it. Four pure pieces, each behind its own controller key, off by default.

- `firstcut`: on a provider with a prompt cache, a new tool result is cut at FIRST_CUT chars when it enters the conversation
  (never later: a result cut after it was acted on changes an earlier message and re-writes the cache after it). Measured by
  replay of recorded runs: -12% of carried tokens on two tasks (upper bound: re-reads not counted).
- `parcue`: Sonnet sends one call per reply (28 of 31 replies in one long run, 47 of 48 and 33 of 33 in two others) though parallel tool use is on and the system
  text says to batch: the cue that moves it comes at the moment it applies. After two replies in a row that each sent one
  read-only probe, one short engine note rides on the newest result (the tail of the conversation, so no cached part
  changes). The cue is paid for only while it works: at most CUE_MAX per run, and none after CUE_IDLE cues in a row that
  were not followed by a reply with two or more calls.
- `pardesc`: the shell tool's description states that independent commands go together in one reply (a fixed text in the
  tool definitions: part of the cached prefix, paid once per request; measured against the cue on free traps).
- `famcue` : after 3 requests on one hypothesis family (one variant per request: 11 requests in one run, 27
  in another), one note on the tail asks for the open hypotheses as one bounded probe (one script, one table row per variant).
"""
from harness import heredoc
import bisect
import re

PROBE_MAX = 4000  # chars: a longer command is no look (the patterns below take time in its square)
FIRST_CUT = 6000  # chars: a new tool result on a provider with a prompt cache (on insertion only)

# A read-only probe: a command that only looks (no write, no redirect into a file, no build or test run). Conservative: a
# command this does not recognise is not a probe, so no cue fires on it.
_PROBE = re.compile(r"(?:cat|ls|grep|rg|egrep|fgrep|sed\s+-n|head|tail|wc|find|file|stat|tree|nl|less|du|df|pwd|which|type|"
                    r"awk|sort|uniq|cut|tr|xxd|od|hexdump|strings|jq|column|diff|cmp|md5sum|sha256sum|basename|dirname|"
                    r"realpath|readlink|echo|printf|xargs\s+(?:ls|cat|wc|head|file|stat|grep)|python3?\s+-c|"
                    r"git\s+(?:status|log|diff|show|ls-files|grep|branch|rev-parse))(?:\s|$)")
_WRITE = re.compile(r">|\btee\b|\bsed\s+-i\b|\brm\b|\bmv\b|\bcp\b|\bmkdir\b|\btouch\b|\bchmod\b|\bfind\b.*\s-(?:delete|exec|execdir|ok|okdir)\b|"
                    r"\brg\b.*\s--pre\b")
_QUIET = re.compile(r"\d?>&\d|&?\d?>\s*/dev/null")
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")  # shell quoting: the operators to split on are outside it
# a command the shell runs inside a look (command or process substitution, live in double quotes too; `$((` is arithmetic)
_INNER = re.compile(r"(?<!\\)(?:\$\((?!\()|`)|[<>]\(")
# inside a quoted program: a python -c that writes, deletes, saves or runs something; an awk that redirects or runs
_PYWRITE = re.compile(r"""open\([^)]*,\s*['"]?[wax]|\.write\w*\(|\b(?:os|shutil|subprocess|pathlib)\.|\.(?:unlink|mkdir|touch|"""
                      r"""rename|replace|save\w*|to_\w+|dump)\(|\bsystem\(|\bexec\(|__import__""")
_AWKWRITE = re.compile(r">(?!=)|\bsystem\s*\(|\|\s*\"|\bprint[^;}]*\|")
# A command that looks by default but can write: an output operand or a write action makes it not a look (a class, not a list
# of commands). Checked on each part with its quotes blanked; sed's quoted script is checked apart.
# a long option may be cut short (--outp); awk's -f and -i, git's --ext-diff and grep -O run what the command does not show
_OUTOPT = re.compile(r"\s--ou\w*|^awk\b.*\s-(?:[a-zA-Z]*[fi]\b|-(?:fi|inc|inp))|^file\b.*\s-(?:[a-zA-Z]*C|-com)|"
                     r"^git\b.*\s(?:--ext-diff|-O|--open)|^find\b.*\s-(?:fprint0?|fprintf|fls)\b|^sort\b.*\s-[a-zA-Z]*o|^(?:tree|less)\b.*\s-[oO]\b")
_SEDW = re.compile(r"""(?:^|[;{}\s\d$'"])[wWe]\s*\S""")  # the w FILE (or e CMD) command: FILE may touch the letter
# s<d>pattern<d>replacement<d>FLAGS: flags are read after the third delimiter; a w flag takes the rest as a file, e runs it
_SEDSF = re.compile(r"\bs(.)(?:\\.|(?!\1).)*\1(?:\\.|(?!\1).)*\1([a-zA-Z0-9]*)")
_BRANCH_LOOK = {"-a", "-r", "-v", "-vv", "--all", "--remotes", "--verbose", "--show-current", "--column", "--no-column",
                "--color", "--no-color", "-i", "--ignore-case", "--abbrev", "--no-abbrev", "--omit-empty"}
_BRANCH_LIST = {"-l", "--list"}  # name operands are patterns
_BRANCH_VAL = {"--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort", "--format"}  # flag + a value


def _sed_writes(q):
    """Whether one quoted sed script writes: a w/e command, or an s command with a w or e flag."""
    return bool(_SEDW.search(q)) or any(set(f) & set("we") for _, f in _SEDSF.findall(q))


def _branch_writes(rest):
    """`git branch ...`: only the listing forms look; a bare name creates, and -d -D -m -M -c -C -u -f --set-upstream-to
    --unset-upstream --edit-description (any flag not known to list) change refs."""
    names, listing, i = 0, False, 0
    while i < len(rest):
        t, i = rest[i], i + 1
        f = t.split("=", 1)[0]
        if not t.startswith("-"):
            names += 1
        elif f in _BRANCH_VAL:
            listing = True
            if "=" not in t and i < len(rest) and (f in ("--sort", "--format") or not rest[i].startswith("-")):
                i += 1  # its value
        elif f in _BRANCH_LIST:
            listing = True
        elif f not in _BRANCH_LOOK:
            return True
    return bool(names) and not listing


def _writes(part):
    """Whether one command part has an output operand or a write action (see _OUTOPT)."""
    if _OUTOPT.search(part):
        return True
    toks = part.split()
    if toks[0] in ("uniq", "xxd"):  # `uniq IN OUT`, `xxd IN OUT`: a second operand is the output file
        rest = re.sub(r"\s-[fsw]\s+\S+" if toks[0] == "uniq" else r"\s-[lscgon]\s+\S+", "", part).split()[1:]
        return len([t for t in rest if not t.startswith("-")]) > 1
    if toks[:2] == ["git", "branch"]:
        return _branch_writes(toks[2:])
    return False


READ_TOOLS = ("read", "search")

CUE = ("[engine: your last two replies each sent one read-only look. Looks that do not depend on each other can go in one "
       "reply as separate calls; each result comes back as before.]")
CUE_MAX = 3  # cues per run
CUE_IDLE = 2  # cues in a row with no multi-call reply after them: the model does not take it, so no more

PARDESC = " Commands that do not depend on each other's output can be sent as separate shell calls in the same reply."


def first_cut_limit(limit, cached, on):
    """The result cap a new tool result is cut at: `limit` (the engine's own), or FIRST_CUT when the key is on and the
    provider keeps a prompt cache (a cached conversation pays a result once per later request)."""
    return min(limit, FIRST_CUT) if on and cached else limit


def probe(name, args):
    """Whether one call only looks: the read/search tools, or a shell command whose every part (split on ; && || | outside
    quotes) starts with a look command, with no redirect into a file, and whose quoted python -c / awk program writes,
    deletes, saves and runs nothing."""
    if name in READ_TOOLS:
        return True
    if name != "shell":
        return False
    cmd = (args or {}).get("command")
    if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > PROBE_MAX:
        return False
    quoted = _QUOTED.findall(cmd)
    bare = _QUIET.sub(" ", _QUOTED.sub("Q", cmd))  # `2>/dev/null`, `2>&1` write nothing; quoted text is no operator
    if _WRITE.search(bare) or _INNER.search(_QUOTED.sub(lambda m: "Q" if m[0][0] == "'" else m[0], cmd)):
        return False
    if re.search(r"(?<!&)&(?!&)", bare):  # a job in the background: what follows it is a command of its own
        return False
    parts = [p.strip() for p in re.split(r"&&|\|\||;|\||\n", bare) if p.strip()]
    parts = [p for p in parts if not re.match(r"cd\s", p)]  # `cd dir; cat f` looks as much as `cat dir/f`
    if not parts or not all(_PROBE.match(p) for p in parts):
        return False
    if any(_writes(p) for p in parts) or (any(re.match(r"sed\s", p) for p in parts) and any(_sed_writes(q) for q in quoted)):
        return False
    if any(re.match(r"python3?\s", p) for p in parts) and any(_PYWRITE.search(q) for q in quoted):
        return False
    return not (any(p.startswith("awk") for p in parts) and any(_AWKWRITE.search(q) for q in quoted))


def calls_of(message):
    """(name, args) of each tool call of an assistant message in the engine's OpenAI shape."""
    out = []
    for c in (message or {}).get("tool_calls") or []:
        f = c.get("function") or {}
        try:
            args = heredoc.loads(f.get("arguments") or "{}")  # the one bounded loader
        except ValueError:
            args = {}
        out.append((f.get("name"), args if isinstance(args, dict) else {}))
    return out


class Cue:
    """Key `parcue`: feed each assistant reply's calls in order (`seen`); it answers the note to put on that reply's last
    result, or None. A cue fires after the second of two replies in a row that each sent exactly one read-only probe; the
    streak then starts again. It stops for good after CUE_MAX cues, or after CUE_IDLE cues in a row that no reply with two
    or more calls followed (counted at the next reply). `sent`, `taken`: what the agent logs."""

    def __init__(self):
        self.streak, self.sent, self.taken, self.idle, self.pending = 0, 0, 0, 0, False

    def seen(self, calls):
        if self.pending:  # the reply right after a cue: did it batch?
            self.pending = False
            if len(calls) >= 2:
                self.taken, self.idle = self.taken + 1, 0
            else:
                self.idle += 1
        if len(calls) == 1 and probe(*calls[0]):
            self.streak += 1
        else:
            self.streak = 0
            return None
        if self.streak < 2 or self.sent >= CUE_MAX or self.idle >= CUE_IDLE:
            return None
        self.streak, self.sent, self.pending = 0, self.sent + 1, True
        return CUE


def shell_description(base, on):
    """Key `pardesc`: the shell tool's description with PARDESC after it, or `base` unchanged."""
    return base + PARDESC if on else base


# Key `famcue` : Sonnet tests one variant per request on one question (11 requests in one run: one consolidate.py
# option per request; 27 in another: one `from q import *` sweep per request). A family is consecutive shell runs that touch the
# same workspace files (scripts, data, a star-imported helper); a reply that runs no code (a notes write, a helper written, a source
# read) leaves the family as it is. After FAM_N requests in one family one note asks for the open hypotheses in one bounded probe; once per family, at most
# FAM_MAX per run (the note rides on the newest result, the tail, like `parcue`).
_FILE = re.compile(r"(?<![\w./-])[\w./-]*\w\.(?:py|pt|pth|pkl|pickle|json|jsonl|csv|tsv|npy|npz|safetensors|parquet)\b")
_STAR = re.compile(r"\bfrom\s+(\w+)\s+import\s+\*")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1")
_RUN = re.compile(r"(?:^|[\s;&|(])(?:python3?|node|ruby|perl|Rscript|julia|bash\s+\S+\.sh|sh\s+\S+\.sh|\./[\w.-]+)(?=[\s;&|)]|$)")
FAM_N = 3
FAM_EACH = 2
FAM_MAX = 4
FAMCUE = ("[engine: your last {n} replies each tested one variant on {files}. Write the hypotheses still open as one bounded "
          "list and test them all in one script that prints one table row per variant (one factor changed per row), not one "
          "variant per reply.]")


def _unheredoc(cmd):
    """`cmd` without the text of its heredocs, in time linear in its length."""
    lines, out, i, ends = cmd.split("\n"), [], 0, {}
    for n, line in enumerate(lines):
        ends.setdefault(line.strip(), []).append(n)
    while i < len(lines):
        for m in _HEREDOC.finditer(lines[i]):  # its text goes, up to its end word's line; one with no end stays
            at = ends.get(m[2], [])
            if (k := bisect.bisect_right(at, i)) < len(at):
                out.append(lines[i][:m.start()])
                i = at[k]
                break
        else:
            out.append(lines[i])
        i += 1
    return "\n".join(out)


def runs(cmd):
    """Whether a shell command runs code (an interpreter or a script) outside the text of its heredocs: writing a helper or
    reading source is not a test of a variant."""
    return bool(_RUN.search(_unheredoc(cmd)))


def family_keys(name, args):
    """The workspace files one call touches, if it runs code: file names with a code/data extension (by base name, so /app/x.py
    is x.py) and star-imported helper modules (`from q import *` is q.py). A call that runs nothing has none."""
    if name != "shell":
        return set()
    cmd = (args or {}).get("command")
    if not isinstance(cmd, str) or not runs(cmd):
        return set()
    keys = {m.rsplit("/", 1)[-1] for m in _FILE.findall(cmd)}
    return keys | {m + ".py" for m in _STAR.findall(cmd)}


class Family:
    """Key `famcue`: feed each assistant reply's calls in order (`seen`); it answers the note for that reply's last result, or
    None. A reply continues the family when it shares a file with the family's last reply; one with no file is neutral; any
    other starts a new family. `sent`: what the agent logs."""

    def __init__(self):
        self.keys, self.n, self.fired, self.sent = set(), 0, 0, 0

    def seen(self, calls):
        keys = set().union(*(family_keys(*c) for c in calls)) if calls else set()
        if not keys:
            return None
        if keys & self.keys:
            self.n += 1
        else:
            self.n, self.fired = 1, 0
        shared = sorted(keys & self.keys) or sorted(keys)
        self.keys = keys
        if self.n < FAM_N * (self.fired + 1) or self.fired >= FAM_EACH or self.sent >= FAM_MAX:
            return None
        self.fired, self.sent = self.fired + 1, self.sent + 1
        return FAMCUE.format(n=self.n, files=", ".join(shared[:3]))
