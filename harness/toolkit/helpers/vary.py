#!/usr/bin/env python3
"""Vary one field of a base case over its whole same-shape domain; list the values a program treats specially (stdlib only)."""
import argparse
import datetime
import glob
import importlib.util
import itertools
import json
import os
import random
import re
import shlex
import signal
import string
import subprocess
import sys
import tempfile
from collections import OrderedDict
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
T0, REAP_MAX = time.monotonic(), 2.0  # the call's start (for --budget); the budget's most kept for the reap at its end

HELP = """usage: vary.py --ref 'CMD {}' [--cand 'CMD {}'] --base CASE --vary N [--vary N ...] [--limit 2000] [--timeout S] [--budget S] [--rows N] [--json]
Takes one base case, changes ONE field at a time over the field's whole same-shape domain, runs the reference on every value.
  {}         replaced by the case text; commands run through the shell, so write ./ref {} and never '{}' or "{}"
  --base     the case. Split on commas when it has any, else on blanks; --vary N = 1-based column of the value to change.
             A case in the style --flag value --flag value works: count the value's column (--code AB has AB in column 2)
  --vary     repeat for several fields   --limit  largest domain run per field (default 2000; over it samples and says so)
  --timeout  seconds per run (default 10; a timeout is an error value, never a result)   --rows  output lines (default 60)
  --budget   seconds for the whole call (default none): values not started in time count as timeouts
  --json     without --cand: one JSON line, per field every output class with all its values (no --rows cut)
Domain: every string of the same length and character class (up to 3 characters), blank, case variants and garbage; numbers
  from -3 to three times the value plus powers of ten; decimals in half steps; ISO timestamps +-45 days, day boundaries, offsets.
Without --cand only the reference runs. Output per field: the distinct output classes, smallest first (a small class is a
  value the reference treats specially), then the common class by size only. A varying number gives many one-value classes.
With --cand both run; only values where cand differs from ref are printed (exit code and stdout). Never modifies files.
example: vary.py --ref './ref {}' --base '--code AB --n 120.5 --kind a' --vary 2
exit codes: 0 run completed, 1 the reference could not be started or every run failed (reason printed), 2 bad usage"""
# the shell's own words for a program it could not start (exit 126 or 127): an error, never an output class
NOSTART = re.compile(r"not found|No such file or directory|Permission denied|cannot execute|Exec format error")
GARBAGE = ["", " ", "abc", "-", "NaN", "inf", "null", "0x10", "1e3", "+1", "1,0"]
TS = "%Y-%m-%dT%H:%M:%SZ"
# SUB (Linux): vary is the one subreaper; a holder per case made 690 cases take 160 s, not 8
LIVE, LK, STOP, END, SUB = set(), threading.Lock(), [False], [None], []
# runs write to files in one private dir (never pipes: the budget is hard) and carry TAG=RUN_ID.n;
# what left a run's group (setsid, a middle process gone) is found by that tag, never by parent pid
# (a reaped pid can be reused): /proc on Linux, `ps -E` on macOS (same-user processes); a failed check is said on stderr
TAG, RUN_ID, DIR, SEQ = "VARY_RUN", "%d-%s" % (os.getpid(), os.urandom(4).hex()), [None], itertools.count()
_spec = importlib.util.spec_from_file_location("procscan", os.path.join(os.path.dirname(os.path.abspath(__file__)), "procscan.py"))
_ps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ps)


def marker_for(tag):
    """Marker files of one run (tag RUN_ID.n) or, for the bare RUN_ID, of every run of this call."""
    return glob.glob(os.path.join(DIR[0], "m.%s" % (tag.rsplit(".", 1)[1] if "." in tag else "*"))) if DIR[0] else []


def tagged(tag, pgids=(), roots=()):
    """Pids of the run `tag` (RUN_ID.n) or of the whole call (RUN_ID): see holders(); `roots`: pids whose descendants belong to
    it. A failed check is said on stderr."""
    pat = re.compile(rb"(?:^|[\0 ])%s=%s(?:\.\d+)?(?=[\0 ]|$)" % (TAG.encode(), re.escape(tag.encode())))
    bad = []
    pids = _ps.holders(pat, marker_for(tag), pgids, bad, roots=roots)
    print(*("vary: stray %s: a process that left its run may outlive it" % b for b in bad), sep="\n", file=sys.stderr, end="\n" * bool(bad))
    return pids


def kill_run(p, tag=None):
    """KILL p's group, then (tag given) every process of the run."""
    with suppress(OSError):
        os.kill(-p.pid, signal.SIGKILL)  # a negative pid is the group
    if tag:
        with LK:  # no run starts during the scan: one not yet in LIVE would look like a stray
            if END[0] is not None and time.monotonic() >= END[0]:
                return  # past the budget, reap()'s one scan takes every run's strays: a scan per run (0.15 s each) outran it
            _ps.kill_all(lambda: tagged(tag, [p.pid]) | (_ps.orphans({q.pid for q in LIVE if q is not p}, lambda live: tagged(RUN_ID, live)) if SUB == [True] else set()))


def reap():
    """Kill every run still alive (its whole process group) and every process carrying this call's tag; no run starts
    after this."""
    with LK:
        STOP[0] = True
        for p in list(LIVE):
            kill_run(p)
    _ps.kill_all(lambda: tagged(RUN_ID, (), [os.getpid()] if SUB == [True] else ()))
    if DIR[0]:
        __import__("shutil").rmtree(DIR[0], ignore_errors=True)


def run(cmd, case, timeout):
    """-> (exit code text, stdout lines); the exit text is timeout or start:REASON when it did not run."""
    left = timeout if END[0] is None else min(timeout, END[0] - time.monotonic())
    with LK:
        if STOP[0] or left <= 0:
            return "timeout", ()
        if not SUB and sys.platform.startswith("linux"):
            SUB.append(_ps.subreaper("vary: "))
        DIR[0], tag = DIR[0] or tempfile.mkdtemp(prefix="vary-"), "%s.%d" % (RUN_ID, next(SEQ))
        fd_, path_ = tempfile.mkstemp(dir=DIR[0])
        fo, fe = os.fdopen(fd_, "w+b"), open(path_ + ".err", "w+b")
        mfd = os.open(os.path.join(DIR[0], "m." + tag.rsplit(".", 1)[1]), os.O_RDONLY | os.O_CREAT, 0o600)  # the run's marker
        try:
            p = subprocess.Popen(["/bin/sh", "-c", cmd.replace("{}", case)], pass_fds=(mfd,), stdin=subprocess.DEVNULL,
                                 stdout=fo, stderr=fe, start_new_session=True, env={**os.environ, TAG: tag})
        except (OSError, ValueError) as e:  # ValueError: a NUL byte in the case
            fo.close(), fe.close()
            return "start:" + type(e).__name__, ()
        finally:
            os.close(mfd)
        LIVE.add(p)
    try:
        p.wait(timeout=left)
    except subprocess.TimeoutExpired:
        kill_run(p, tag)  # p not reaped yet; what left its group goes by its tag
        p.wait()
        fo.close(), fe.close()
        return "timeout", ()
    finally:
        with LK:
            LIVE.discard(p)
        kill_run(p)  # its group (a grandchild of a finished run never outlives it); a setsid one goes at reap()
        _ps.collect(p.pid)
    fo.seek(0), fe.seek(0)
    out, err = fo.read(), fe.read()
    fo.close(), fe.close()
    first = next((l for l in err.decode("utf-8", "replace").splitlines() if l.strip()), "")
    if p.returncode in (126, 127) and NOSTART.search(first):
        return "start:" + first[:120], ()
    ls = [l.rstrip() for l in out.decode("utf-8", "replace").split("\n")]
    while ls and not ls[-1]:
        ls.pop()
    return str(p.returncode), tuple(ls)


def domain(tok, limit):
    """-> (values, note); values of the same shape as tok, then boundary and garbage values."""
    rng, note, out = random.Random(0), "", []
    if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", tok):
        t = datetime.datetime.strptime(tok, TS)
        z = t.replace(hour=0, minute=0, second=0)
        for d in range(-45, 46):
            out += [(t + datetime.timedelta(days=d)).strftime(TS), (z + datetime.timedelta(days=d, seconds=-1)).strftime(TS),
                    (z + datetime.timedelta(days=d)).strftime(TS)]
        out += [tok[:-1] + o for o in ("+00:00", "+05:00", "-05:00", "+14:00", ".000Z", "")] + [tok[:10], tok.replace("T", " ")]
    elif re.fullmatch(r"-?\d+", tok):
        n = int(tok)
        out = [str(i) for i in range(-3, max(3 * abs(n), 64) + 1)] + [str(10 ** k) for k in range(2, 10)] + [tok + ".5", "0" + tok]
    elif re.fullmatch(r"-?\d+\.\d+", tok):
        out = ["%.2f" % (i * 0.5) for i in range(-6, int(max(3 * abs(float(tok)), 64) * 2) + 1)] + [str(10 ** k) for k in range(2, 10)]
    elif len(tok) <= 3 and tok.isalnum() and tok.isascii():
        cs = "".join(c for c, f in ((string.ascii_lowercase, str.islower), (string.ascii_uppercase, str.isupper),
                                    (string.digits, str.isdigit)) if any(f(x) for x in tok))
        n = len(cs) ** len(tok)
        out = ["".join(t) for t in itertools.product(cs, repeat=len(tok))] if n <= limit else list(
            {"".join(rng.choice(cs) for _ in tok) for _ in range(limit)})
        note = "sampled %d of %d" % (limit, n) if n > limit else "all %d same-shape values" % n
        out = sorted(out) + [tok.upper(), tok.lower(), tok.title()]
    else:  # long word: not enumerable, so perturbations
        out = [tok.upper(), tok.lower(), tok.title(), tok[:-1], tok[1:], tok + "s", tok[::-1]]
    out = list(OrderedDict.fromkeys(x for x in out + [" " + tok, tok + " "] + GARBAGE if x != tok))
    if len(out) > limit + len(GARBAGE) + 8 and not note:  # a continuous field: sample the domain, keep the rest
        out, note = sorted(rng.sample(out, limit)), "sampled %d of %d" % (limit, len(out))
    return out, note or "%d values" % len(out)


def show(v, n=20):
    return repr(v) if len(repr(v)) <= n else repr(v)[:n] + "..'"


def listing(vals, n=240):
    s, k = "", 0
    for v in vals:
        if len(s) + len(show(v)) > n and k:
            return s + " (+%d more)" % (len(vals) - k)
        s, k = s + (" " if s else "") + show(v), k + 1
    return s


def main(argv):
    ap = argparse.ArgumentParser(add_help=False)
    for k in ("ref", "cand", "base"):
        ap.add_argument("--" + k)
    ap.add_argument("--vary", type=int, action="append")
    ap.add_argument("--limit", type=int, default=2000)
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--budget", type=float)
    ap.add_argument("--rows", type=int, default=60)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("-h", "--help", action="store_true")
    a = ap.parse_args(argv)
    if a.help:
        return print(HELP) or 0
    sep = "," if a.base and "," in a.base else None
    toks = a.base.split(sep) if a.base else []
    if not (a.ref and a.base and a.vary and a.limit >= 1 and a.rows >= 4) or not all(1 <= f <= len(toks) for f in a.vary):
        ap.error("need --ref, --base and --vary N (N a 1-based column of --base)")
    END[0] = None if a.budget is None else T0 + a.budget - min(REAP_MAX, a.budget / 3)  # the whole call, reap included

    def case(f, v):
        t = toks[:f - 1] + [v] + toks[f:]
        return shlex.quote(",".join(t)) if sep else " ".join(shlex.quote(x) for x in t)

    out, execs, why, js = [], 0, None, []
    for f in a.vary:
        vals, note = domain(toks[f - 1], a.limit)
        pool = ThreadPoolExecutor(8)
        refs = list(pool.map(lambda v: run(a.ref, case(f, v), a.timeout), vals))
        cands = list(pool.map(lambda v: run(a.cand, case(f, v), a.timeout), vals)) if a.cand else None
        execs += len(vals) * (2 if a.cand else 1)
        bad = [v for v, r in zip(vals, refs) if r[0] == "timeout" or r[0].startswith("start:")]
        # a program that cannot be started, or one that fails on every value, is never a result
        why = why or next(("cannot start: " + r[0][6:] for r in refs + (cands or []) if r[0].startswith("start:")), None) or (
            "every run exited non-zero (exit %s)" % refs[0][0] if vals and all(r[0] != "0" for r in refs + (cands or [])) else None)
        key = lambda v, r: (r[0], tuple(l.replace(v, "@") if v.strip() else l for l in r[1]))  # the value inside the output is masked
        if cands:
            dep = [(v, r, c) for v, r, c in zip(vals, refs, cands) if r != c and v not in bad]
            out.append("field %d: %s, differ %d errors %d" % (f, note, len(dep), len(bad)))
            out += ["  value %s: exit ref %s cand %s; ref %s | cand %s" % (
                show(v, 40), r[0], c[0], show((r[1] or ("<none>",))[0], 40), show((c[1] or ("<none>",))[0], 40)) for v, r, c in dep]
            continue
        cls = OrderedDict()
        for v, r in zip(vals, refs):
            if v not in bad:
                cls.setdefault(key(v, r), []).append(v)
        order = sorted(cls.items(), key=lambda kv: len(kv[1]))
        js.append({"field": f, "note": note, "errors": bad, "classes": [  # the engine reads this form
            {"exit": code, "out": [l[:200] for l in ls[:2]], "values": vs} for (code, ls), vs in order]})
        out.append("field %d: %s, %d output classes, errors %d" % (f, note, len(order), len(bad)))
        for (code, ls), vs in order[:-1]:
            out.append("  %d value%s exit %s out %s: %s" % (len(vs), "s" * (len(vs) > 1), code, show(" / ".join(ls[:2]), 60), listing(vs)))
        if order:
            (code, ls), vs = order[-1]
            out.append("  common (%d values) exit %s out %s" % (len(vs), code, show(" / ".join(ls[:2]), 60)))
    if a.json and not a.cand:
        print(json.dumps({"fields": js, "runs": execs, "error": why}))
        return 1 if why else 0
    out.append("runs %d" % execs)
    if len(out) > a.rows:
        out = out[:a.rows - 2] + ["(+%d lines hidden, use --rows)" % (len(out) - a.rows + 1), out[-1]]
    print("\n".join(out + (["error: " + why] if why else [])))
    return 1 if why else 0


def stopped(sig, _):
    reap()
    os._exit(128 + sig)


if __name__ == "__main__":
    for s_ in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s_, stopped)
    try:
        rc = main(sys.argv[1:])
    finally:
        reap()
    sys.exit(rc)
