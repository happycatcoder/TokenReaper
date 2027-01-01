#!/usr/bin/env python3
"""Differential runner: run a reference and a candidate on many cases, print only the differences (stdlib only)."""
import argparse
import os
import re
import shlex
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

HELP = """usage: diffrun.py --ref 'CMD {}' --cand 'CMD {}' (--cases FILE | --gen 'CMD' | --ints A:B)
                  [--stdin] [--timeout S] [--norm strip|sort|float:1e-9] [--stop N] [--rows N]
Runs both commands for every case, compares exit code and normalised stdout, prints only differing cases.
  {}         replaced by the case text, already shell-quoted by diffrun: write ./ref {} and never '{}' or "{}"
             (commands run through the shell, so pipes and && work; without {} use --stdin)
  --cases FILE (one case per line)  --gen CMD (stdout lines are the cases)  --ints A:B (integers A up to B-1)
  --stdin    also feed the case on standard input
  --timeout  seconds per command (default 10); a timeout counts as an error case, not a difference
  --norm     strip (default: trailing blanks), sort (lines sorted), float:TOL (whitespace-separated numbers equal within TOL)
  --stop N   stop after N differences (default 10)
Output per differing case: case, both exit codes, first differing line of each (at most 3 lines); a side that exits non-zero
adds its first stderr line. A timeout, a start failure or an empty case list is never counted as same.
Last lines: "cases X same Y differ Z errors E", then the first differing case. Never modifies files.
example: diffrun.py --ref './ref {}' --cand 'python3 cand.py {}' --ints 0:200 --norm float:1e-9
one field of a base case over its whole domain: use vary.py (same {} rule).
exit codes: 0 run completed, 1 a program could not be started or both sides failed on every case (reason printed),
  2 bad usage"""
# the shell's own words for a program it could not start (exit 126 or 127): an error, never an output
NOSTART = re.compile(r"not found|No such file or directory|Permission denied|cannot execute|Exec format error")


def run(cmd, case, use_stdin, timeout):
    """-> (exit code text, stdout text, first stderr line); exit text is timeout or start:Name when it did not run."""
    cmd = cmd.replace("{}", shlex.quote(case))
    try:
        p = subprocess.Popen(cmd, shell=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True)
    except (OSError, ValueError) as e:  # ValueError: a NUL byte in the case
        return "start:" + type(e).__name__, "", ""
    try:
        out, err = p.communicate((case + "\n").encode() if use_stdin else b"", timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=1)
        except subprocess.TimeoutExpired:  # a process that left the group still holds the pipes: they are not waited for
            for f in (p.stdout, p.stderr):
                f.close()
        return "timeout", "", ""
    first = next((l for l in err.decode("utf-8", "replace").splitlines() if l.strip()), "")
    if p.returncode in (126, 127) and NOSTART.search(first):
        return "start:%d" % p.returncode, "", first
    return str(p.returncode), out.decode("utf-8", "replace"), first


def lines_of(text, norm):
    ls = [l.rstrip() for l in text.split("\n")]
    while ls and not ls[-1]:
        ls.pop()
    return sorted(ls) if norm == "sort" else ls


def same_line(x, y, tol):
    if x == y or tol is None:
        return x == y
    tx, ty = x.split(), y.split()
    if len(tx) != len(ty):
        return False
    for u, v in zip(tx, ty):
        try:
            fu, fv = float(u), float(v)
        except ValueError:
            if u != v:
                return False
            continue
        if not (fu == fv or (fu != fu and fv != fv) or abs(fu - fv) <= tol * max(1.0, abs(fu), abs(fv))):  # equal, both nan, or close
            return False
    return True


def first_diff(a, b, tol):
    for i in range(max(len(a), len(b))):
        x, y = a[i] if i < len(a) else "<missing>", b[i] if i < len(b) else "<missing>"
        if not same_line(x, y, tol):
            return i + 1, x, y


def cut(s, n=100):
    return s if len(s) <= n else s[:n] + "..."


def emit(a, out):
    if len(out) > a.rows:
        out = out[:max(a.rows - 3, 0)] + ["(+%d lines hidden, use --rows)" % (len(out) - a.rows + 1)] + out[-2:]
    return print("\n".join(out)) or 0


def main(argv):
    ap, tol = argparse.ArgumentParser(add_help=False), None
    for k in ("ref", "cand", "cases", "gen", "ints"):
        ap.add_argument("--" + k)
    ap.add_argument("--stdin", action="store_true")
    ap.add_argument("--norm", default="strip")
    for k, t, d in (("timeout", float, 10.0), ("stop", int, 10), ("rows", int, 60)):
        ap.add_argument("--" + k, type=t, default=d)
    ap.add_argument("-h", "--help", action="store_true")
    a = ap.parse_args(argv)
    if a.help:
        return print(HELP) or 0
    if a.norm.startswith("float:"):
        try:
            tol = float(a.norm[6:])
        except ValueError:
            ap.error("bad --norm")
    elif a.norm not in ("strip", "sort"):
        ap.error("bad --norm")
    if not a.ref or not a.cand or [a.cases, a.gen, a.ints].count(None) != 2 or a.stop < 1:
        ap.error("need --ref, --cand and exactly one of --cases, --gen, --ints")
    if a.cases:
        try:
            with open(a.cases, encoding="utf-8", errors="replace") as f:
                cases = f.read().splitlines()
        except OSError as e:
            ap.error("cannot read cases: %s" % e)
    elif a.gen:
        try:
            cases = subprocess.run(a.gen, shell=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                   timeout=max(a.timeout, 60)).stdout.decode("utf-8", "replace").splitlines()
        except subprocess.TimeoutExpired:
            ap.error("--gen command ran longer than %g s" % max(a.timeout, 60))
    else:
        try:
            lo, hi = a.ints.split(":")
            cases = range(int(lo), int(hi))
        except ValueError:
            ap.error("bad --ints, want A:B")
    if not len(cases):
        ap.error("no cases (empty --cases file, --gen output or --ints range)")
    out, first, why = [], None, None
    same = differ = errors = failed = 0
    for case in cases:
        case = str(case)
        rc, ro, re_ = run(a.ref, case, a.stdin, a.timeout)
        cc, co, ce = run(a.cand, case, a.stdin, a.timeout)
        if any(x == "timeout" or x.startswith("start:") for x in (rc, cc)):
            errors += 1
            out.append("case %s: error ref %s cand %s" % (cut(repr(case), 60), rc, cc))
            why = why or next(("cannot start %s: %s" % (n, cut(e, 100)) for n, x, e in (("--ref", rc, re_), ("--cand", cc, ce))
                               if x.startswith("start:") and x != "start:ValueError"), None)  # ValueError: the case
            continue
        d = first_diff(lines_of(ro, a.norm), lines_of(co, a.norm), tol)
        if rc == cc and d is None:
            same += 1
            failed += rc != "0"
            continue
        differ += 1
        first = first or case
        out.append("case %s: exit ref %s cand %s" % (cut(repr(case), 60), rc, cc))
        for side, code, er, k in (("ref ", rc, re_, 1), ("cand", cc, ce, 2)):
            note = "  [stderr: %s]" % cut(er, 60) if er and code != "0" else ""
            if d:
                out.append("  %s line %d: %s%s" % (side, d[0], cut(d[k]), note))
            elif note:
                out.append("  %s%s" % (side, note))
        if differ >= a.stop:
            break
    if same and failed == same and not differ:  # both sides failing on every case is never `same`
        why = why or "both sides exited non-zero on every case (exit %s): %s" % (rc, cut(re_ or ce or "no stderr", 100))
        same, errors = 0, errors + same
    emit(a, out + ["cases %d same %d differ %d errors %d" % (same + differ + errors, same, differ, errors),
                   "first differing case: %s" % (cut(repr(first), 100) if first is not None else "none")] + (["error: " + why] if why else []))
    return 1 if why else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
