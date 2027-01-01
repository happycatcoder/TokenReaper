"""What a session did, told again where the model has lost it or never had it. Three notes, each one fact block:
after a compaction or resume (`recap`), from an earlier session of the same project (`recall`), and about another live
session changing the same folder (`peers`). The parsing and the digest are memory.RunMemory's; `Log` only keeps what it
does not: the user's messages and each command's latest outcome (Codex states no exit code, so RunMemory records no
check there). The store is JSON under `$HARNESS_HOME/memory`, not the markdown vault: the graph package is not installed.
Standard library only, no network."""
import hashlib
import json
import os
import re
import time
from pathlib import Path

from . import memory, policy

RECAP_MAX, OFFER_MAX, PEERS_MAX = 880, 500, 400  # characters of each note, before the adapter's label
OFFERED = 2  # records per prompt
KEEP, KEEP_DAYS, KEEP_ALL = 20, 90, 400  # records per project, their age, records in the whole store
PEER_FOR = 600  # seconds since its last change that another session still counts as changing the folder
BULLET = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+(.+)$", re.M)
STEP = re.compile(r"(?: (?:at|since))?\s*\br\d+(?:, r\d+)*\b")  # the engine's request numbers mean nothing to a host
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{5,}")
LONG = re.compile(r"[a-z]{7,}")
COMMON = frozenset(("another", "because", "between", "change", "changes", "changed", "correct", "directory", "function",
                    "install", "installed", "message", "messages", "nothing", "package", "project", "python", "python3",
                    "question", "repository", "running", "session", "should", "smallest", "something", "without",
                    "following", "dependencies", "implement", "version", "current", "reported", "faults"))
GENERIC = frozenset(("__init__.py", "__main__.py", "main.py", "setup.py", "index.js", "index.ts", "readme.md", "config.py",
                     "utils.py", "test.py", "package.json", "claude.md", "agents.md", "conftest.py", "cli.py", "app.py",
                     "base.py", "types.py", "client.py", "server.py", "models.py", "makefile", "mod.rs", "lib.rs", "main.rs", "main.go", "notes.txt", "out.txt"))


class Log:
    """One session's prompts and command outcomes, fed with its events."""

    def __init__(self):
        self.prompts = []  # the first and the newest few
        self.cmds = {}  # command -> {check, code, summary, err}: its latest run
        self.fixed = []  # (error line, files changed between)
        self.changed = []  # files in the order of their last change, absolute
        self.changed_at = 0.0
        self.told = set()  # the other sessions this one was told about

    def feed(self, session, e):
        t = e.get("type")
        if t == "prompt" and str(e.get("text") or "").strip():
            self.prompts.append(str(e["text"])[:4000])
            del self.prompts[1:-3]
        if t != "tool_result":
            return
        for p in e.get("changed") or ():
            if p in self.changed:
                self.changed.remove(p)
            self.changed.append(p)
            del self.changed[:-200]
            self.changed_at = float(e.get("ts") or time.time())
        c = session.memory.calls.get(e.get("id"))
        cmd = c[1].get("command") if c and c[0] == "shell" else None
        if not isinstance(cmd, str) or not cmd.strip():
            return
        pc = memory.parse_cmd(cmd)
        if pc["viewish"]:  # an error line in a file being read is source text
            return
        r = memory.parse_result(e.get("content", ""), runner=bool(pc["runner"]))
        code = e["exit"] if type(e.get("exit")) is int else r["code"]
        key = pc["ckey"] or cmd.strip().split("\n")[0][:120]
        err = r["errs"][0] if r["errs"] and code != 0 else None
        if code not in (None, 0) and not err:
            err = r["first"] or "exit %d" % code
        old = self.cmds.pop(key, None)
        if old and old["err"] and not err:
            since = [p for p in self.changed if p not in old["had"]]
            if since:
                self.fixed = (self.fixed + [(old["err"], since[-4:])])[-4:]
        if pc["check"] or err:
            self.cmds[key] = {"check": pc["check"], "code": code, "summary": r["summary"], "err": err,
                              "had": frozenset(self.changed)}
            while len(self.cmds) > 40:
                self.cmds.pop(next(iter(self.cmds)))


def _rel(path, root):
    return path[len(root) + 1:] if root and path.startswith(root + os.sep) else path


def _files(paths, root, n):
    """The newest `n` of `paths`, newest first, and how many more."""
    got = [memory.clean(_rel(p, root), 60) for p in paths[::-1][:n]]
    return ", ".join(got) + (" (+%d more)" % (len(paths) - n) if len(paths) > n else "")


def _outcome(c):
    code = "exit code not given" if c["code"] is None else "exit %d" % c["code"]
    said = c["summary"] or c["err"]
    return code + (", printed '%s'" % memory.clean(said, 80) if said else ", no error line" if c["code"] is None else "")


def _checks(log, n):
    got = [(k, c) for k, c in log.cmds.items() if c["check"]][-n:]
    return ["'%s': %s" % (memory.clean(k, 70), _outcome(c)) for k, c in got[::-1]]


def _open(log, n, checks=False):
    """Commands whose latest run failed (`checks`: those among them already listed as checks too)."""
    got = [(e, k) for e, k in {c["err"]: k for k, c in log.cmds.items() if c["err"] and (checks or not c["check"])}.items()][-n:]
    return ["%s (from '%s')" % (memory.clean(e, 90), memory.clean(k, 50)) for e, k in got[::-1]]


def task(text, n):
    """The points of a task (its list items), else its start."""
    points = [memory.clean(x, 110) for x in BULLET.findall(text)[:6]]
    return memory.clean_cut(" / ".join(points) if points else text, n)


def _fit(head, parts, limit):
    """`head` and as many whole parts as fit; None when none does."""
    out = head
    for p in parts:
        if len(out) + len(p) + 1 <= limit:
            out += " " + p
    return None if out == head else " ".join(policy.redact(out).split())


def recap(session, source):
    """The note after a compaction or resume, or None."""
    log, mem = session.recall, session.memory
    root = os.path.realpath(session.cwd) if session.cwd else ""
    lines = [STEP.sub("", x).strip(" :") for x in mem.lines()]
    parts = []
    if log.prompts:
        parts.append("Task: %s." % task(log.prompts[0], 330).rstrip("."))
        if len(log.prompts) > 1:
            parts.append("Latest user message: %s." % memory.clean(log.prompts[-1], 120).rstrip("."))
    if log.changed:
        parts.append("Files changed: %s." % _files(log.changed, root, 8))
    checks = [x for x in lines if x.startswith("Check '")][:2] or _checks(log, 2)
    if checks:
        parts.append("Checks, last result: %s." % "; ".join(memory.clean(x, 150) for x in checks))
    errors = _open(log, 2, checks=True)
    if errors:
        parts.append("Errors still open: %s." % "; ".join(errors))
    nums = [x for x in lines if x.startswith("Metric ")][:2]
    nums += [x for x in lines if re.match(r"[^:]{0,60}\|", x)][:1]
    if nums:
        parts.append("Numbers: %s." % "; ".join(memory.clean(x, 160) for x in nums))
    head = "From this session's log, after the %s:" % ("compaction" if source == "compact" else "restart")
    return _fit(head, parts, RECAP_MAX)


def project(cwd):
    """The project of a folder: its nearest ancestor with `.git`, else the folder."""
    real = os.path.realpath(cwd)
    p = Path(real)
    for d in (p, *p.parents):
        if d == Path.home():
            break
        if (d / ".git").exists():
            return str(d)
    return real


def _folder(home, root):
    return Path(home) / "memory" / hashlib.sha256(root.encode("utf-8", "replace")).hexdigest()[:24]


def _idents(text):
    """Words that name something in code: snake_case, camelCase, letters with digits."""
    return {w.lower() for w in WORD.findall(text) if "_" in w.strip("_") or w[1:] != w[1:].lower() and w[1:] != w[1:].upper()
            or any(c.isdigit() for c in w)} - COMMON


def _long(text):
    return set(LONG.findall(text.lower())) - COMMON


def record(home, session):
    """At the session's end: what it did, kept for the project's next sessions. Nothing for a session that changed no
    file and ran no check."""
    log = session.recall
    if not session.cwd or not log.prompts or not (log.changed or any(c["check"] for c in log.cmds.values())):
        return
    root = project(session.cwd)
    errs = [e for e, _ in log.fixed] + [c["err"] for c in log.cmds.values() if c["err"]]
    files = [_rel(p, root) for p in log.changed[-12:]]
    asked = policy.redact_stored(log.prompts[0])  # before any cut: a shortened secret would no longer be seen as one
    rec = policy.redact_stored({
        "at": time.time(), "goal": memory.clean(asked.strip().split("\n")[0], 110), "files": files,
        "checks": _checks(log, 2),
        "fixed": ["%s, gone after changes to %s" % (memory.clean(e, 90), _files(f, os.path.realpath(session.cwd), 3))
                  for e, f in log.fixed[-2:]],
        "open": _open(log, 2)})
    text = " ".join([asked[:2000], *errs, *files])
    rec["words"] = sorted(_idents(policy.redact_stored(text)))[:80]
    rec["long"] = sorted(_long(asked[:2000]))[:80]
    d = _folder(home, root)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = re.sub(r"[^\w.-]", "_", "%s-%s" % (session.host, session.sid))[:150] + ".json"
    tmp = d / (name + ".w")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(rec, f)
    os.replace(tmp, d / name)
    prune(Path(home) / "memory", d)


def prune(store, d):
    """Old records go, then the oldest past the project's and the store's counts."""
    old = time.time() - KEEP_DAYS * 86400
    for files, keep in ((d.glob("*.json"), KEEP), (store.glob("*/*.json"), KEEP_ALL)):
        for i, (at, p) in enumerate(sorted(((p.stat().st_mtime, p) for p in files), reverse=True)):
            if i >= keep or at < old:
                p.unlink(missing_ok=True)


def _names(prompt, path):
    """Whether `prompt` names the file `path`: its telling name, and where it writes a folder before it, the same one."""
    parent, name = os.path.split(path)
    if "." not in name or name in GENERIC:
        return False
    before = re.findall(r"(?<![\w-])(?:([\w.-]+)/)?%s(?![\w-])" % re.escape(name), prompt)
    return any(not d or d == os.path.basename(parent) for d in before)


def fits(rec, prompt):
    """How clearly a record is about `prompt`: 0 unless they share a telling file name, two code names, or much of
    their longer words."""
    low = prompt.lower()
    names = [f for f in (str(f).lower() for f in rec.get("files") or ()) if _names(low, f)]
    ids = _idents(prompt) & set(rec.get("words") or ())
    mine = _long(prompt)
    words = mine & set(rec.get("long") or ())
    if names or len(ids) >= 2 or len(words) >= 6 and len(words) >= 0.4 * len(mine):
        return 10 * len(names) + 3 * len(ids) + len(words)
    return 0


def offer(home, session, prompt):
    """At a session's first prompt: at most OFFERED records of this project that fit it, or None."""
    if not session.cwd:
        return None
    own = re.sub(r"[^\w.-]", "_", "%s-%s" % (session.host, session.sid))[:150]
    found, now = [], time.time()
    files = sorted(_folder(home, project(session.cwd)).glob("*.json"))
    for p in files:
        try:
            rec = json.loads(p.read_text())
            score = fits(rec, prompt[:4000])
            days = int((now - rec["at"]) // 86400)
            if score and p.stem != own and days <= KEEP_DAYS:
                found.append((score, rec["at"], days, rec))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    parts = []
    for _, _, days, r in sorted(found, key=lambda x: x[:2], reverse=True)[:OFFERED]:
        bits = ["%s, task began '%s'" % ("today" if not days else "%d days ago" % days, memory.clean(r.get("goal"), 70))]
        if r.get("files"):
            bits.append("changed %s" % memory.clean(", ".join("/".join(f.split("/")[-3:]) for f in r["files"][::-1][:3]), 90))
        for label, key in (("check", "checks"), ("fixed", "fixed"), ("left failing", "open")):
            if r.get(key):
                bits.append("%s %s" % (label, memory.clean(r[key][0], 100)))
        part = "; ".join(bits)
        parts.append(memory.clean(part, (OFFER_MAX - 80) // min(len(found), OFFERED)) + ".")
    return _fit("Earlier sessions in this project (may be out of date):", parts, OFFER_MAX)


def peers(session, others):
    """One note for the live sessions, not told of yet, that changed a file in this session's folder."""
    if not session.cwd:
        return None
    root, now, parts, seen = os.path.realpath(session.cwd), time.time(), [], []
    for o in others:
        log = o.recall
        key = (o.host, o.sid)
        if o is session or key in session.recall.told or now - log.changed_at > PEER_FOR:
            continue
        here = [p for p in list(log.changed) if p.startswith(root + os.sep)]
        if not here:
            continue
        parts.append("a %s session changed %s (last %d min ago)." % (o.host, _files(here, root, 6),
                                                                     (now - log.changed_at) // 60))
        seen.append(key)
    note = _fit("Another live session is changing this folder:", parts, PEERS_MAX)
    if note:
        session.recall.told.update(seen)
    return note
