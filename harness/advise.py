"""What a host's hooks do not send, derived for the daemon's advisors, and the toolkit and learning ledgers.

Hosts send calls and results, never requests, replies or file changes. So here: a request is a batch of tool calls, numbered
from 1; a reply is that batch (no text, no thinking count: hooks carry neither); a change is what an edit call or a shell
command's redirect, `tee`, `sed -i`, `cp`/`mv`, `open(..., "w")` or patch names. Pure parts; `record` alone writes, under
`$HARNESS_HOME`. Standard library only.
"""
import json
import os
import re

from . import heredoc, lessons, memory, toolkit
from .toolkit.signals import Signals

NOTES = 3  # toolkit notes per session (one per signal or cause)
NOTE_MAX = 400  # a longer note is not sent: cut, its command would not run
PATCH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.M)
QUOTED = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"")
SCRATCH = ("/dev/", "/tmp/", "/private/tmp/", "/var/folders/", "/private/var/")
CODE = re.compile(r"\s*exit code:? (-?\d+)[^\n]*\n?", re.I)


def arguments(e):
    """A tool_call's arguments as a dict ({} when they are none)."""
    try:
        a = heredoc.loads(e.get("arguments") or "{}")
    except (ValueError, TypeError, RecursionError):
        return {}
    return a if isinstance(a, dict) else {}


def edit_view(e):
    """An edit or write call as the advisors read one: `path` (the first file) and `content`, from Claude Code's
    `file_path` or a patch. Returns (event, [paths])."""
    a = arguments(e)
    patch = next((a[k] for k in ("command", "input", "patch") if isinstance(a.get(k), str) and "*** " in a[k]), "")
    paths = [p.strip() for p in PATCH.findall(patch)] or [p for p in (a.get("file_path"), a.get("path")) if isinstance(p, str) and p][:1]
    if not paths:
        return e, []
    text = "\n".join(x[1:] for x in patch.split("\n") if x.startswith("+")) if patch else \
        str(a.get("content", a.get("new_string", a.get("new", ""))))
    return dict(e, arguments=json.dumps({"path": paths[0], "paths": paths, "content": text})), paths


def written(command):
    """The files a shell command names as written. A `>` inside a quoted search pattern is not one."""
    if not isinstance(command, str):
        return []
    pc = memory.parse_cmd(command)
    got = set(pc["writes"])
    bare = QUOTED.sub(lambda m: m[0] if re.fullmatch(r"""["'][\w./-]+["']""", m[0]) or "open(" in m[0] else "Q", command)
    if got and bare != command:  # kept only if the command without its quoted text, or an inline script, still writes it
        got &= set(memory.parse_cmd(bare)["writes"]) | {p for b in pc["bodies"] for p in memory.WRITE_RE[4].findall(b)}
    if "apply_patch" in command:
        got |= {p.strip() for p in PATCH.findall(command)}
    return sorted(got)


def changed(paths, cwd, scratch=False):
    """`paths` made absolute, unexpanded names left out, and (unless `scratch`: an edit call meant its file) scratch files
    outside the working folder."""
    out, root = [], os.path.join(os.path.realpath(cwd), "") if cwd else None
    for p in paths:
        if not p or any(c in p for c in "$*?`{}") or p in ("Q", ".", ".."):
            continue
        full = os.path.normpath(os.path.join(cwd or "/", p))
        if not scratch and full.startswith(SCRATCH) and not (root and os.path.realpath(full).startswith(root)):
            continue
        out.append(full)
    return out


def result_view(e):
    """A tool_result as the advisors read one: with the host's exit code as the first line `exit code N`."""
    code = e.get("exit")
    if type(code) is not int:
        return e
    text = str(e.get("content") or "")
    m = CODE.match(text)
    return dict(e, content="exit code %d\n%s" % (code, text[m.end():] if m else text))


class Toolkit:
    """The signals of the toolkit ledger over one session, and which of its methods were offered and then used."""

    def __init__(self):
        self.signals = Signals()
        self.signals.tkdir, self.signals.scripts = toolkit.HELPERS, None  # nothing is written into the install
        self.offered, self.notes, self.lite = [], 0, False  # offered: (entry id, cause, request); lite: nothing is sent
        self.entries = {e["id"] for e in toolkit.load()["entries"]}

    def _send(self, text, entry, cause):
        if not text or self.notes >= NOTES or len(text) > NOTE_MAX:
            return None
        self.notes += 1
        if entry and not self.lite:
            self.offered.append((entry, cause, self.signals.step))
        return text

    def attach(self, e, observer, rec):
        """[(cause, text)]: the fact line under this result (signals.attach), at most one."""
        got = self.signals.attach(e.get("id"), e.get("content"), observer, rec)
        if not got:
            return []
        cause, line = got
        entry = cause[3:] if cause.startswith("c4:") else None
        text = self._send(line, entry if entry in self.entries else None, "pre")
        return [(cause, text)] if text else []

    def fire(self, observer, rec, home, model):
        """[(signal, text)]: the methods of the signals that hold for the first time now."""
        new = self.signals.fire(None, observer, [rec])
        if not new:
            return []
        counts = lessons.Store(home, model=lessons.family(model)).counts()
        out = []
        for s in new:
            for x in toolkit.offer((), [s], [(i, c) for i, c, _ in self.offered], counts=counts)[:1]:
                text = x["text"]
                if x.get("helper"):
                    path = os.path.join(toolkit.HELPERS, x["helper"])
                    text = text.replace("python3 " + x["helper"], 'python3 "%s"' % path if " " in path else "python3 " + path, 1)
                if text := self._send(text, x["id"], x["cause"]):
                    out.append((s, text))
        return out

    def record(self, home, log_dir, model):
        """At the session's end: one journal row per offered method (offered, used), merged into the store in `home`."""
        used = {i for i, _, at in self.offered if any(r > at for r in self.signals.hits.get(i, ()))}
        rows = lessons.rows([(i, c) for i, c, _ in self.offered], used, False, lessons.family(model))
        self.offered = []
        if rows:
            path = os.path.join(log_dir, "lessons.journal.jsonl")
            lessons.journal(path, rows)
            lessons.merge(home, [path])
