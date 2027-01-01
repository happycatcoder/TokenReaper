#!/usr/bin/env python3
"""Variant sweep and component muting: score a whole grid in one process (stdlib only)."""
import argparse
import importlib.util
import itertools
import math
import os
import shlex
import signal
import sys

HELP = """usage: sweep.py SCORE.py --axis name=v1,v2,... [--axis ...] [--lower|--higher] [--max-cells N] [--pairs]
                [--mute a,b,c] [--cell-timeout S] [--rows N]
Scores every combination of the axes inside one process and prints a ranked table.
  SCORE.py   defines score(cfg: dict) -> float (or a tuple; the first is ranked), optional setup() called once
  --axis     one switch and its values; values parse as int, float, or text
  --lower    lower score is better (default); --higher the reverse
  --max-cells  full product up to N cells (default 4096), above it a pairwise covering set
  --pairs    list the 5 axis pairs whose joint effect most exceeds their single effects (shows masking)
  --mute     names; adds one keep/mute axis per name (score sees 'keep' or 'mute') and prints a leave-one-out table
  --cell-timeout S  a cell running longer than S seconds (default 60, 0 = off) is reported as timeout, not killed
  --rows N   output lines (default 60)
Output: best 15 rows, per axis mean score by value and spread, optional pairs. A cell that raises, times out or returns nan/inf is an error row, never fatal.
Anything score() prints is discarded. No file is written. Last line = best cell as --axis arguments.
example: sweep.py score.py --axis order=C,F --axis dtype=f32,f64 --axis sign=1,-1 --pairs
exit codes: 0 done, 2 bad usage"""


def parse_value(text):
    for conv in (int, float):
        try:
            v = conv(text)
        except ValueError:
            continue
        return text if v != v else v  # "nan" stays text: nan never equals itself
    return text


def g(x):
    return "%.6g" % x if isinstance(x, float) else str(x)


def cfg_str(cfg):
    return " ".join("%s=%s" % (k, g(v)) for k, v in cfg.items())


def mean(xs):
    return sum(xs) / len(xs)


def load_score(path):
    spec = importlib.util.spec_from_file_location("sweep_score_module", path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, os.path.dirname(os.path.abspath(path)))
    spec.loader.exec_module(mod)
    if not callable(getattr(mod, "score", None)):
        raise ValueError("SCORE.py has no score(cfg)")
    getattr(mod, "setup", lambda: None)()
    return mod.score


def cover(values):
    """Greedy pairwise covering set: every value pair of every two axes appears in at least one cell."""
    n = len(values)
    order = [(i, a, j, b) for i in range(n) for j in range(i + 1, n) for a in range(len(values[i])) for b in range(len(values[j]))]
    todo, cells = set(order), []
    for i, a, j, b in order:  # list order, so the result never depends on hash order
        if (i, a, j, b) not in todo:
            continue
        row = [None] * n
        row[i], row[j] = a, b
        for k in range(n):
            if row[k] is None:
                row[k] = max(range(len(values[k])), key=lambda v: sum(
                    ((k, v, m, row[m]) if k < m else (m, row[m], k, v)) in todo for m in range(n) if row[m] is not None))
        todo.difference_update((p, row[p], q, row[q]) for p in range(n) for q in range(p + 1, n))
        cells.append(tuple(values[k][row[k]] for k in range(n)))
    return cells


class CellTimeout(BaseException):  # not an Exception, so a score() that catches Exception cannot swallow it
    pass


def _alarm(sig, frame):
    raise CellTimeout()


def run_cell(score, cfg, limit=0.0):
    """-> (value, None) or (None, error text). Timeout needs signal.setitimer (not on Windows); a call stuck in C code only stops when it returns."""
    armed = limit > 0 and hasattr(signal, "setitimer")
    try:
        if armed:
            signal.signal(signal.SIGALRM, _alarm)
            signal.setitimer(signal.ITIMER_REAL, limit)
        r = score(dict(cfg))
        if armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
        v = float(r[0] if isinstance(r, (tuple, list)) else r)
        return (v, None) if math.isfinite(v) else (None, "nonfinite score %s" % v)
    except CellTimeout:
        return None, "timeout"
    except (Exception, SystemExit) as e:  # a failing cell must not stop the sweep
        return None, ("%s: %s" % (type(e).__name__, str(e)[:60])).replace("\n", " ")
    finally:
        if armed:
            signal.setitimer(signal.ITIMER_REAL, 0)


def interactions(names, values, results):
    """Per axis pair: largest 2x2 contrast of mean scores (joint change minus the single changes), top 5 by absolute size."""
    out = []
    for i, j in itertools.combinations(range(len(names)), 2):
        m = {}
        for cell, s in results:
            m.setdefault((cell[i], cell[j]), []).append(s)
        m = {k: mean(v) for k, v in m.items()}
        cs = [(m[(a1, b1)] - m[(a1, b0)] - m[(a0, b1)] + m[(a0, b0)], a0, a1, b0, b1)
              for a0, a1 in itertools.combinations(values[i], 2) for b0, b1 in itertools.combinations(values[j], 2)
              if all(k in m for k in ((a1, b1), (a1, b0), (a0, b1), (a0, b0)))]
        if cs:
            best = max(cs, key=lambda t: abs(t[0]))
            out.append((abs(best[0]), names[i], names[j], best))
    return sorted(out, key=lambda t: -t[0])[:5]


def main(argv):
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("score", nargs="?")
    ap.add_argument("--axis", action="append", default=[])
    ap.add_argument("--higher", action="store_true")
    ap.add_argument("--lower", action="store_true")
    ap.add_argument("--max-cells", type=int, default=4096)
    ap.add_argument("--pairs", action="store_true")
    ap.add_argument("--mute", default="")
    ap.add_argument("--cell-timeout", type=float, default=60.0)
    ap.add_argument("--rows", type=int, default=60)
    ap.add_argument("-h", "--help", action="store_true")
    a = ap.parse_args(argv)
    if a.help:
        print(HELP)
        return 0
    names, values = [], []
    mutes = [m for m in a.mute.split(",") if m]
    for spec in a.axis:
        name, sep, vals = spec.partition("=")
        if not sep or not name or not vals:
            ap.error("bad --axis %r, want name=v1,v2" % spec)
        names.append(name)
        values.append(list(dict.fromkeys(parse_value(v) for v in vals.split(","))))
    for m in mutes:
        names.append(m)
        values.append(["keep", "mute"])
    if not a.score or not names or not os.path.isfile(a.score) or a.max_cells < 1:
        ap.error("need an existing SCORE.py and at least one --axis or --mute")
    if len(set(names)) != len(names):
        ap.error("axis names must be distinct: %s" % ",".join(names))
    real_out, sys.stdout = sys.stdout, open(os.devnull, "w")  # score() prints would flood the output
    try:
        score = load_score(a.score)
    except BaseException as e:  # unreadable SCORE.py or failing setup() is a usage error
        sys.stdout = real_out
        print("cannot load %s: %s: %s" % (a.score, type(e).__name__, e), file=sys.stderr)
        return 2
    better, sign = ("higher", -1.0) if a.higher else ("lower", 1.0)  # sign: internal ranking is lower-first
    lines = []
    if mutes:
        base = {n: v[0] for n, v in zip(names, values)}
        b, e = run_cell(score, base, a.cell_timeout)
        lines.append("leave-one-out: %s score is better; delta = muted minus baseline (%s); 'better' marks a part"
                     " whose muting improves the score (suspect); other axes at their first value" % (
                         better, g(b) if e is None else "error " + e))
        for m in mutes:
            s, e = run_cell(score, dict(base, **{m: "mute"}), a.cell_timeout)
            lines.append("  mute %-20s %s%s" % (m, g(s) if e is None else "error " + e, "" if e or b is None else
                         "  delta %s%s" % (g(s - b), "  better" if sign * (s - b) < 0 else "")))
    total = math.prod(len(v) for v in values)
    if total <= a.max_cells:
        cells, mode = list(itertools.product(*values)), "full product"
    elif len(names) > 1:
        cells = cover(values)
        mode = "pairwise cover (product %d > max-cells %d; every value pair covered; effects are approximate)" % (total, a.max_cells)
    else:
        cells, mode = [(v,) for v in values[0][:a.max_cells]], "first %d values (max-cells)" % a.max_cells
    results, errs = [], []
    for cell in cells:
        s, e = run_cell(score, dict(zip(names, cell)), a.cell_timeout)
        (results if e is None else errs).append((cell, s) if e is None else (cell, e))
    sys.stdout = real_out
    lines.append("cells %d, scored %d, errors %d, mode: %s" % (len(cells), len(results), len(errs), mode))
    for cell, e in errs[:3]:
        lines.append("  error %s at %s" % (e, cfg_str(dict(zip(names, cell)))))
    ranked = sorted(results, key=lambda r: sign * r[1])
    lines.append("best rows (%s is better)" % better)
    for k, (cell, s) in enumerate(ranked[:15], 1):
        lines.append("  %2d %-12s %s" % (k, g(s), cfg_str(dict(zip(names, cell)))))
    eff = []
    for i in range(len(names)):
        means = [(v, mean([s for c, s in results if c[i] == v])) for v in values[i] if any(c[i] == v for c, _ in results)]
        eff.append((names[i], max([m for _, m in means]) - min([m for _, m in means]), means) if means else None)
    pairs = interactions(names, values, results) if a.pairs and len(names) > 1 and results else []
    scale = max([e[1] for e in eff if e] + [p[0] for p in pairs] + [0.0])
    snap = lambda x: 0.0 if abs(x) <= 1e-9 * scale else x  # float noise prints as 0
    lines.append("axis effect (mean score per value; effect = max mean - min mean)")
    lines += ["  %-14s effect %-10s %s" % (e[0], g(snap(e[1])), "  ".join("%s:%s" % (v, g(m)) for v, m in e[2])) for e in eff if e]
    if pairs:
        lines.append("pairs by absolute interaction (joint change minus the single changes; large = masking)")
        for mag, n1, n2, (c, a0, a1, b0, b1) in pairs:
            lines.append("  %s x %s interaction %s (%s %s->%s, %s %s->%s)" % (n1, n2, g(snap(c)), n1, a0, a1, n2, b0, b1))
    last = "best cell (score %s): %s" % (g(ranked[0][1]), " ".join(
        "--axis " + shlex.quote("%s=%s" % (n, v)) for n, v in zip(names, ranked[0][0]))) if ranked \
        else "best cell: none (every cell errored)"
    if len(lines) >= a.rows:
        lines = lines[:max(a.rows - 2, 0)] + ["(+%d lines hidden, use --rows)" % (len(lines) - a.rows + 2)]
    print("\n".join(lines + [last]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
