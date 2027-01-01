"""The learning ledger store: counters per (cause, toolkit entry).

It ranks curated entries of harness/toolkit/ledger.json and never stores text. One note per key, at
`<vault>/lessons/toolkit/<cause with ":" -> "-">__<entry>.json`: {"cause", "entry", "counters": {offered, used, v1, v2,
v2_n: int 0..10^6}, "applied": [journal entry ids]}. Causes and entries come from closed domains of the loaded ledger
("pre", "kind:<kind id>", "signal:<SIGNALS name>"; ids of entries the model can see): no task text, path, command, value
or reward detail can be stored. A run writes one row per offered (cause, entry) to its own journal: offered 1, used (a
footprint hit at a request after the offer), v1 (used and the run's Observer verified its oracle or best). A merge between
jobs with `--rewards` adds V2 from each trial's verifier reward: per offered row v2_n 1 and v2 = used and reward 1.0.
Counters are kept per model family (the run's first provider name, `family()`): journal rows carry
`model`, a merge writes them to `lessons/toolkit/<model>/`, and a run's Store reads its model's notes over the legacy
flat notes (of older versions, no model), which stay where they are, are never deleted, and new runs never write.
Retirement (toolkit.retired): at least 8 offers counted from runs with a merged reward and no verified use
among them; in-run evidence never retires an entry. Notes of still older versions (lessons/env/, lessons/strategy/,
lessons/*.md) are never read and never deleted. No model call; nothing here runs a command or writes the workspace.
Writes: a run journals to its own output folder; a merge takes an flock on lessons/.lock and replaces each note
atomically (temp file, fsync, os.replace).

CLI: python3 -m harness.lessons merge VAULT JOURNAL... [--rewards] [--dry-run] | list VAULT [--retired] [--model=NAME]
"""
import fcntl
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path

from . import toolkit

COUNTERS = ("offered", "used", "v1", "v2", "v2_n")
CAP = 10 ** 6
APPLIED_MAX = 2000  # journal entry ids a note remembers (one per run that touched it)
SUB = "toolkit"
RID = re.compile(r"[0-9a-f]{24}(:v2)?")  # journal ids are secrets.token_hex(12) (+ the derived V2 suffix)
MODEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")  # a model family key, also a folder name


def family(name):
    """The lessons key of a provider name: lower case, every other character "-", at most 64; None if empty."""
    k = re.sub(r"[^a-z0-9._-]", "-", str(name or "").lower()).lstrip("._-")[:64]
    return k if MODEL.fullmatch(k) else None


def causes(ledger=None):
    """The closed cause domain of the loaded ledger."""
    led = ledger or toolkit.load()
    return frozenset({"pre"} | {"kind:" + k["id"] for k in led["kinds"]} | {"signal:" + s for s in toolkit.SIGNALS}
                     | {"verify:widen", "verify:stale"})  # a defect class the verifier sent


def entries(ledger=None):
    return frozenset(e["id"] for e in (ledger or toolkit.load())["entries"] if e["delivery"] != "engine-action")


def _num(v):
    return type(v) is int and 0 <= v <= CAP


def _key_ok(x):
    return isinstance(x, dict) and isinstance(x.get("cause"), str) and isinstance(x.get("entry"), str) \
        and x["cause"] in causes() and x["entry"] in entries()


def valid(note):
    """A stored note: closed cause and entry, counters exactly named ints in 0..10^6, `applied` journal ids (RID)."""
    ap = note.get("applied", []) if isinstance(note, dict) else None
    return _key_ok(note) and set(note) <= {"cause", "entry", "counters", "applied"} and isinstance(note.get("counters"), dict) \
        and all(k in COUNTERS and _num(v) for k, v in note["counters"].items()) and isinstance(ap, list) \
        and len(ap) <= APPLIED_MAX and all(isinstance(x, str) and RID.fullmatch(x) for x in ap)


def _entry_ok(e):
    """A journal entry: closed key, an `inc` of known counters, and an optional model family key."""
    return _key_ok(e) and set(e) - {"model"} == {"cause", "entry", "inc"} and isinstance(e["inc"], dict) and e["inc"] and all(
        k in COUNTERS and _num(v) for k, v in e["inc"].items()) and (
        "model" not in e or isinstance(e["model"], str) and bool(MODEL.fullmatch(e["model"])))


def _m(model):
    return {"model": model} if model else {}


def rows(offered, used, v1, model=None):
    """One journal row per offered (entry id, cause): offered 1, used, v1 = used and the run's V1."""
    out = []
    for i, cause in dict.fromkeys((str(x[0]), str(x[1])) for x in offered):
        u = int(i in used)
        e = {"cause": cause, "entry": i, "inc": {"offered": 1, "used": u, "v1": int(bool(u and v1))}, **_m(model)}
        if _entry_ok(e):
            out.append(e)
    return out


def verify_rows(defects, model=None):
    """One journal row per defect the verifier sent: cause verify:<class>, its linked entry; offered 1, used
    (the model ran the linked command), v1 (the defect was gone at a later verification point)."""
    out = []
    for d in defects:
        e = {"cause": "verify:" + str(d.get("cls")), "entry": str(d.get("entry")),
             "inc": {"offered": 1, "used": int(bool(d.get("used"))), "v1": int(bool(d.get("gone")))}, **_m(model)}
        if _entry_ok(e):
            out.append(e)
    return out


def note_path(d, cause, entry):
    return Path(d) / ("%s__%s.json" % (cause.replace(":", "-"), entry))


def _fsync_replace(path, text):
    """Temp file in the same folder, fsync, os.replace: a kill or a full disk leaves the old note or the new."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Lock:
    """fcntl.flock(LOCK_EX | LOCK_NB) on the lock file, retried every 20 ms up to `wait` seconds. The file is
    never unlinked and the kernel releases the lock when its holder dies: there is no stale lock to reclaim."""

    def __init__(self, path, wait=30.0):
        self.path, self.wait, self.fd = Path(path), wait, None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        end = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() > end:
                    os.close(self.fd)
                    raise TimeoutError(f"lessons lock held: {self.path}")
                time.sleep(0.02)

    def __exit__(self, *a):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


class Store:
    """A snapshot of the store read once at run start (its hash recorded); a run's rows go to its journal."""

    def __init__(self, vault, journal=None, model=None):
        self.dir = Path(vault) / "lessons" / SUB
        self.journal, self.notes, self.bad, self.skipped = journal, {}, 0, []
        self.model, self.own = family(model) if model else None, 0  # this run's key; notes of its own
        for d in (self.dir,) + ((self.dir / self.model,) if self.model else ()):  # legacy first, the model's over it
            for p in sorted(d.glob("*.json")) if d.is_dir() else []:
                try:
                    n = json.loads(p.read_text(encoding="utf-8"))
                    if not valid(n) or p.name != note_path(d, n["cause"], n["entry"]).name:
                        raise ValueError("not a note")
                    self.notes[(n["cause"], n["entry"])] = n
                    self.own += d != self.dir
                except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                    self.bad += 1  # a corrupt or hand-edited note is skipped, never fatal
                    self.skipped.append(p.name)
        self.snapshot = hashlib.sha256(json.dumps(sorted((list(k), v) for k, v in self.notes.items()),
                                                  sort_keys=True).encode()).hexdigest()[:16]

    def counts(self):
        """(cause, entry id) -> counters, for toolkit.offer."""
        return {k: dict(n["counters"]) for k, n in self.notes.items()}

    def retired(self):
        """(entry id, cause) of every retired note."""
        return sorted((e, c) for (c, e), n in self.notes.items() if toolkit.retired(n["counters"]))


def _sum(e):
    return hashlib.sha256(json.dumps(e, sort_keys=True).encode()).hexdigest()


def journal(path, entries_):
    """Append rows to a run's own journal, one JSON line each with its checksum and a unique id (a note
    records the ids it absorbed, so a journal merged twice, or again after a kill, counts once)."""
    with open(path, "a", encoding="utf-8") as f:
        for e in entries_:
            f.write(json.dumps({"e": e, "sum": _sum(e), "id": secrets.token_hex(12)}) + "\n")
        f.flush()
        os.fsync(f.fileno())


def read_journal(path):
    """The valid entries of a journal, each with its id; a torn, altered or out-of-domain line is skipped."""
    out = []
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            r = json.loads(line)
            e, rid = r["e"], r["id"]
            if r["sum"] == _sum(e) and _entry_ok(e) and isinstance(rid, str) and RID.fullmatch(rid) and not rid.endswith(":v2"):
                out.append({**e, "id": rid})
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return out


def reward_of(journal_path):
    """The verifier reward of the trial that wrote `journal_path` (<trial>/agent/lessons.journal.jsonl[.merged]):
    <trial>/result.json verifier_result.rewards.reward; None when unknown."""
    try:
        r = json.loads((Path(journal_path).resolve().parent.parent / "result.json").read_text(encoding="utf-8"))
        v = ((r.get("verifier_result") or {}).get("rewards") or {}).get("reward")
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    except (OSError, ValueError, AttributeError):
        return None


def merge(vault, journals, rewards=False, dry_run=False):
    """Apply journals under the lock: per note, the entries whose ids it has not absorbed, counters capped, written
    atomically. `rewards`: each offered row of a journal whose trial has a verifier reward adds a derived entry (id
    ":v2") with v2_n 1 and v2 = used and reward 1.0; `.merged` journals are accepted (their base ids are applied already).
    A note that is corrupt or invalid on disk is left as it is and its journals stay unrenamed ("kept"); the others
    become *.merged. dry_run writes and renames nothing. -> {"written", "skipped", "kept"} (+ "deltas" on a dry run)."""
    d = Path(vault) / "lessons" / SUB
    d.mkdir(parents=True, exist_ok=True)
    out = {"written": 0, "skipped": 0, "kept": []}
    deltas = {}
    with Lock(d.parent / ".lock"):
        inc = {}
        for j in journals:
            es = read_journal(j)
            rw = reward_of(j) if rewards else None
            for e in es + [{"cause": e["cause"], "entry": e["entry"], **_m(e.get("model")), "id": e["id"] + ":v2", "inc": {
                    "v2_n": 1, "v2": int(e["inc"].get("used", 0) >= 1 and rw == 1.0)}} for e in es
                    if rw is not None and e["inc"].get("offered")]:
                inc.setdefault((e.get("model") or "", e["cause"], e["entry"]), []).append((e, j))
        bad_j = set()
        for (model, cause, entry), es in sorted(inc.items()):
            md = d / model if model else d  # a model's notes in its folder; model-less (old) rows: legacy
            md.mkdir(exist_ok=True)
            p = note_path(md, cause, entry)
            note = {"cause": cause, "entry": entry, "counters": {}, "applied": []}
            if p.exists():
                try:
                    note = json.loads(p.read_text(encoding="utf-8"))
                    if not valid(note) or (note["cause"], note["entry"]) != (cause, entry):
                        raise ValueError
                except (OSError, ValueError, RecursionError, TypeError, KeyError):
                    out["skipped"] += len(es)
                    bad_j |= {j for _, j in es}
                    continue
            seen = set(note.get("applied", []))
            es = [(e, j) for e, j in es if e["id"] not in seen]
            if not es:
                continue
            add = {}
            for e, _ in es:
                for k, v in e["inc"].items():
                    add[k] = add.get(k, 0) + v
            deltas[" ".join(x for x in (model, cause, entry) if x)] = add
            for k, v in add.items():
                note["counters"][k] = min(CAP, note["counters"].get(k, 0) + v)
            note["applied"] = (note.get("applied", []) + [e["id"] for e, _ in es])[-APPLIED_MAX:]
            if not dry_run:
                _fsync_replace(p, json.dumps(note, sort_keys=True, indent=1))
            out["written"] += 1
        out["kept"] = sorted(str(j) for j in bad_j)
        for j in journals if not dry_run else ():
            if j not in bad_j and not str(j).endswith(".merged"):
                try:
                    os.replace(j, str(j) + ".merged")
                except OSError:
                    pass
    if dry_run:
        out["deltas"] = deltas
    return out


def listing(vault, only_retired=False, model=None):
    """One line per stored note: cause, entry, the five counters, retired yes/no (`model`: that family's view)."""
    s = Store(vault, model=model)
    lines = []
    for (c, e), n in sorted(s.notes.items()):
        r = toolkit.retired(n["counters"])
        if r or not only_retired:
            lines.append("%-28s %-26s %s retired %s" % (c, e, " ".join("%s %d" % (k, n["counters"].get(k, 0)) for k in COUNTERS),
                                                       "yes" if r else "no"))
    return lines + (["(%d unreadable notes skipped: %s)" % (s.bad, ", ".join(s.skipped[:10]))] if s.bad else [])


def main(argv):
    model = next((a.split("=", 1)[1] for a in argv if a.startswith("--model=")), None)
    flags = {a for a in argv if a.startswith("--") and not a.startswith("--model=")}
    args = [a for a in argv if not a.startswith("--")]
    if len(args) >= 3 and args[0] == "merge" and flags <= {"--rewards", "--dry-run"}:
        r = merge(args[1], args[2:], rewards="--rewards" in flags, dry_run="--dry-run" in flags)
        for k, v in sorted(r.pop("deltas", {}).items()):
            print("delta %s %s" % (k, json.dumps(v, sort_keys=True)))
        print(json.dumps(r))
        return 0
    if len(args) == 2 and args[0] == "list" and flags <= {"--retired"}:
        print("\n".join(listing(args[1], "--retired" in flags, model)) or "(no notes)")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
