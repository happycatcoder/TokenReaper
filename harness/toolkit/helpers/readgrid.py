#!/usr/bin/env python3
"""Score every joint reading of selected arrays in one process; readings come from array shapes only (numpy needed)."""
import argparse
import collections
import importlib.util
import itertools
import json
import math
import os
import re
import struct
import sys
import time

HELP = """usage: readgrid.py SCORE.py --arrays FILE[:key1,key2,...] [--arrays ...] [--lower|--higher] [--max-cells 4096] [--rows N]
SCORE.py defines score(arrays: dict) -> float (and optionally setup(), called once). arrays maps every key of every FILE to a
  numpy array; score must not modify them. FILE is .npy, .npz or .safetensors. :key1,key2 selects the arrays whose name
  contains (regular expression search) any of the keys; without keys all arrays of the file are selected. Needs numpy.
Selected arrays are grouped by name with the numbers before the last two dotted parts masked (all layers or experts of one
  kind form one axis; a dense and a routed down_proj stay apart), shown by their shortest unique name end. Readings per group,
  from the shape alone: identity; block-wise reshape-then-transpose and transpose-then-reshape (whole array, and k blocks along
  each dimension for every divisor k up to 8); the two halves swapped along each dimension. Per pair of groups of equal shape
  under one parent: swap, and row interleave (whole, and per k blocks). Every cell is scored jointly.
Prints the best 15 cells, the best score when one axis alone leaves identity, and the best cell. --lower (default) means a
  smaller score is better, --higher the opposite. Above --max-cells it first scores every axis alone and prints the axes
  ranked by that effect (at once), then every two of the 6 best axes together (it says so). Never writes its inputs.
example: readgrid.py score.py --arrays weights.safetensors:block --lower
exit codes: 0 run completed, 2 bad usage"""
TOP = 6  # over --max-cells: pairs only among this many axes, best single effect first
DT = {"F64": "<f8", "F32": "<f4", "F16": "<f2", "I64": "<i8", "I32": "<i4", "I16": "<i2", "I8": "i1", "U8": "u1", "BOOL": "?"}


def load(path):
    import numpy as np
    if path.endswith(".npy"):
        return {os.path.basename(path)[:-4]: np.load(path)}
    if path.endswith(".npz"):
        z = np.load(path)
        return {k: z[k] for k in z.files}
    with open(path, "rb") as f:
        head = json.loads(f.read(struct.unpack("<Q", f.read(8))[0]))
        base, out = f.tell(), {}
        for k, m in head.items():
            if k == "__metadata__":
                continue
            f.seek(base + m["data_offsets"][0])
            raw = f.read(m["data_offsets"][1] - m["data_offsets"][0])
            if m["dtype"] == "BF16":
                a = (np.frombuffer(raw, "<u2").astype("<u4") << 16).view("<f4")
            elif m["dtype"] in DT:
                a = np.frombuffer(raw, DT[m["dtype"]])
            else:
                raise ValueError("%s: unsupported dtype %s" % (k, m["dtype"]))
            out[k] = a.reshape(m["shape"])
    return out


def read(w, d, k, op):
    """One reading of a 2-D (or flattened) array: d dimension and k blocks (None = whole), op rt / tr / half."""
    s, w2 = w.shape, w.reshape(w.shape[0], -1)
    if d is not None and w2.shape[d] % k:
        return w
    parts = [w2] if d is None else np.array_split(w2, k, axis=d)
    if op == "half":
        parts = [np.concatenate(np.array_split(w2, 2, axis=d)[::-1], axis=d)]
    else:
        parts = [b.reshape(b.shape[::-1]).T if op == "rt" else b.T.reshape(b.shape) for b in parts]
    return np.ascontiguousarray(parts[0] if d is None or op == "half" else np.concatenate(parts, axis=d)).reshape(s)


def readings(shape):
    """-> list of (name, d, k, op) valid for this shape (columns = the rest flattened); identity first."""
    if len(shape) < 2:
        return [("id", None, None, None)]
    dims, out = (shape[0], math.prod(shape[1:])), [("id", None, None, None)]
    for g, d, k in [("whole", None, 1)] + [("b%dd%d" % (k, d), d, k) for d in (0, 1) for k in range(2, 9) if dims[d] % k == 0]:
        blk = [dims[0] // (k if d == 0 else 1), dims[1] // (k if d == 1 else 1)]
        out += [("%s.%s" % (g, op), d, k, op) for op in (("rt",) if blk[0] == blk[1] else ("rt", "tr"))]  # square blocks: rt == tr
    return out + [("half%d" % d, d, 2, "half") for d in (0, 1) if dims[d] % 2 == 0]


def pair(a, b, mode):
    if mode == "id":
        return a, b
    if mode == "swap":
        return b, a
    k = int(mode[3:] or 1)  # ilvK: interleave the rows of the two arrays inside each of K blocks
    ra, rb = [], []
    for x, y in zip(np.array_split(a, k, 0), np.array_split(b, k, 0)):
        f = np.concatenate([x, y], 0)
        ra.append(f[0::2]); rb.append(f[1::2])
    return np.concatenate(ra, 0), np.concatenate(rb, 0)


def main(argv):
    global np
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("score")
    ap.add_argument("--arrays", action="append")
    ap.add_argument("--higher", action="store_true")
    ap.add_argument("--lower", action="store_true")
    ap.add_argument("--max-cells", type=int, default=4096)
    ap.add_argument("--rows", type=int, default=60)
    ap.add_argument("-h", "--help", action="store_true")
    if "-h" in argv or "--help" in argv:
        return print(HELP) or 0
    a = ap.parse_args(argv)
    if not a.arrays or a.max_cells < 1 or a.higher and a.lower:
        ap.error("need SCORE.py and at least one --arrays FILE[:keys]")
    try:
        import numpy as np
    except ImportError:
        ap.error("numpy is not installed")
    spec = importlib.util.spec_from_file_location("score_mod", a.score) if os.path.isfile(a.score) else None
    if spec is None:  # a missing or non-.py SCORE.py is a usage error, never a traceback
        ap.error("cannot load %s: no such .py file" % a.score)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
        arrays, sel = {}, []
        for item in a.arrays:
            path, _, keys = item.partition(":")
            got = load(path)
            if set(got) & set(arrays):
                ap.error("the same array name occurs in two files")
            arrays.update(got)
            sel += [k for k in got if not keys or any(re.search(p, k) for p in keys.split(","))]
    except (OSError, ValueError, ImportError, SyntaxError) as e:
        ap.error("cannot load: %s" % e)
    if not sel or not hasattr(mod, "score"):
        ap.error("no array selected, or SCORE.py has no score()")
    if hasattr(mod, "setup"):
        mod.setup()
    sign = -1.0 if a.higher else 1.0
    fam, leaf = collections.OrderedDict(), lambda f: ".".join(f.split(".")[-2:])  # noqa: E731
    for k in sel:
        p = k.split(".")
        fam.setdefault(".".join([re.sub(r"\d+", "*", x) for x in p[:-2]] + p[-2:]), []).append(k)
    rd = {f: readings(arrays[ks[0]].shape) for f, ks in fam.items()}
    prs = [(f, g) for f, g in itertools.combinations(fam, 2) if f[:-len(leaf(f))] == g[:-len(leaf(g))]
           and arrays[fam[f][0]].shape == arrays[fam[g][0]].shape and arrays[fam[f][0]].ndim == 2
           and any(k[:-len(leaf(f))] + leaf(g) in arrays for k in fam[f])]

    def short(f):  # the shortest name end (two parts or more) no other group shares
        p = f.split(".")
        return next((".".join(p[-n:]) for n in range(2, len(p)) if sum(".".join(x.split(".")[-n:]) == ".".join(p[-n:])
                                                                       for x in fam) == 1), f)
    modes = ["id", "swap", "ilv"] + ["ilv%d" % k for k in range(2, 9) if arrays[fam[prs[0][0]][0]].shape[0] % k == 0] if prs else []
    axes = [[r[0] for r in rd[f]] for f in fam] + [modes] * len(prs)
    names = ["group " + short(f) for f in fam] + ["pair %s+%s" % (short(f), leaf(g)) for f, g in prs]

    def cell(c):
        st = dict(arrays)
        for f, ci in zip(fam, c):
            _, d, k, op = rd[f][ci]
            for key in fam[f]:
                st[key] = read(arrays[key], d, k, op) if op else arrays[key]
        for p, ci in zip(prs, c[len(fam):]):
            for kf in fam[p[0]]:
                kg = kf[:-len(leaf(p[0]))] + leaf(p[1])
                if kg in st:
                    st[kf], st[kg] = pair(st[kf], st[kg], modes[ci])
        return sign * float(mod.score(st))

    sizes = [len(x) for x in axes]
    full = 1
    for n in sizes:
        full *= n
    t0, res, errs = time.time(), [], 0

    def score_all(cells):
        nonlocal errs
        for c in cells:
            try:
                res.append((cell(c), c))
            except Exception:  # a reading the scorer cannot take ranks last and is counted
                res.append((float("inf"), c))
                errs += 1
    nm = lambda c: " ".join("%s=%s" % (n.split()[-1], rd[f][i][0] if f else modes[i])  # noqa: E731
                            for n, f, i in zip(names, list(fam) + [None] * len(prs), c) if i)
    if full <= a.max_cells:
        score_all(itertools.product(*[range(n) for n in sizes]))
        note = "%d cells (full grid)" % full
    else:  # each axis alone first, ranked and printed at once; then every two of the TOP best axes together
        zero = [0] * len(sizes)
        score_all([tuple(zero)] + [tuple(zero[:i] + [x] + zero[i + 1:]) for i, n in enumerate(sizes) for x in range(1, n)])
        alone = {i: min((v for v, c in res if c[i]), default=float("inf")) for i in range(len(sizes))}
        top = sorted(alone, key=lambda i: (alone[i], i))[:TOP]
        print("axes ranked by their best reading alone (identity %.6g): " % (sign * res[0][0]) + ", ".join(
            "%s %.6g" % (names[i].split()[-1], sign * alone[i]) for i in sorted(alone, key=lambda i: (alone[i], i))[:20]), flush=True)
        n1 = len(res)
        score_all([tuple(zero[:i] + [x] + zero[i + 1:j] + [y] + zero[j + 1:]) for i, j in itertools.combinations(sorted(top), 2)
                   for x in range(1, sizes[i]) for y in range(1, sizes[j])])
        note = ("full grid is %d cells, over --max-cells: %d cells with one axis changed, then %d with two of the %d best axes "
                "changed together (%s)" % (full, n1, len(res) - n1, len(top), ", ".join(names[i].split()[-1] for i in top)))
    res.sort(key=lambda r: (r[0], r[1]))
    ident = [r for r in res if not any(r[1])]
    out = ["axes: " + ", ".join("%s (%d)" % (n, s) for n, s in zip(names, sizes)), "%s, %.1f s, scorer errors %d" % (note, time.time() - t0, errs),
           "identity %.6g" % (sign * ident[0][0])]
    out += ["best %.6g  %s" % (sign * v, nm(c)) for v, c in res[:15]]
    for i, n in enumerate(names):
        alone = [r for r in res if all(x == 0 for j, x in enumerate(r[1]) if j != i) and r[1][i]]
        if alone:
            out.append("axis %s alone: best %.6g  %s" % (n, sign * alone[0][0], nm(alone[0][1])))
    out.append("BEST CELL %.6g  %s" % (sign * res[0][0], nm(res[0][1])))
    if len(out) > a.rows:
        out = out[:a.rows - 2] + ["(+%d lines hidden, use --rows)" % (len(out) - a.rows + 1), out[-1]]
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
