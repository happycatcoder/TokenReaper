#!/usr/bin/env python3
"""One-call digest of data files by extension: csv tsv json jsonl npy npz sqlite text (stdlib only)."""
import argparse
import ast
import csv
import json
import os
import pathlib
import sqlite3
import struct
import sys
import zipfile

HELP = """usage: peek.py FILE [FILE ...] [--rows N]
Prints a digest per file, chosen by extension:
  csv tsv    row count, column names, inferred types, null and distinct counts (at most 20 columns), 3 sample rows
  json jsonl top-level shape; a list of objects is digested like a table, an object lists its keys with types
  npy npz    dtype and shape from the header, read without numpy (xlsx, parquet and other formats: size only)
  sqlite db  tables, columns with types, row counts, 3 sample rows each (immutable read-only open: no file is created;
             an unflushed -wal file is not read)
  other      size and the first 5 lines
Sample rows are cut to 120 characters. Counts use the first 1,000,000 rows; distinct counts stop at 1000.
Never modifies files.   --rows N  output lines (default 60)
example: peek.py inputs/data.csv answer.json
exit codes: 0 done, 2 bad usage"""
NULLS = ("", "na", "n/a", "nan", "null", "none")


def cut(s, n=120):
    s = str(s).replace("\n", " ")
    return s if len(s) <= n else s[:n - 3] + "..."


def kind_of(v):
    if v is None:
        return "null"
    if isinstance(v, str):
        if v.strip().lower() in NULLS:
            return "null"
        for name, conv in (("int", int), ("float", float)):
            try:
                if "_" not in v:  # python accepts 1_000; a data column rarely means it
                    conv(v)
                    return name
            except ValueError:
                pass
        return "bool" if v.lower() in ("true", "false") else "str"
    return type(v).__name__


def digest(names, rows):
    """names, iterable of row lists -> lines: row count, per column type/null/distinct, 3 sample rows."""
    stats = [{"t": {}, "nulls": 0, "d": set()} for _ in names]
    samples, n = [], 0
    for row in rows:
        n += 1
        if len(samples) < 3:
            samples.append(row)
        for st, v in zip(stats[:20], row):
            k = kind_of(v)
            if k == "null":
                st["nulls"] += 1
                continue
            st["t"][k] = st["t"].get(k, 0) + 1
            if len(st["d"]) < 1000:
                st["d"].add(json.dumps(v, default=str) if not isinstance(v, str) else v)
        if n >= 1000000:
            break
    L = ["rows %d%s, columns %d" % (n, "+" if n >= 1000000 else "", len(names))]
    for name, st in zip(names[:20], stats):
        types = "/".join(sorted(st["t"], key=lambda k: -st["t"][k])) or "empty"
        d = len(st["d"])
        L.append("  %-24s %-12s nulls %-8d distinct %s" % (cut(name, 24), types, st["nulls"], str(d) if d < 1000 else ">=1000"))
    if len(names) > 20:
        L.append("  ... %d more columns" % (len(names) - 20))
    for r in samples:
        L.append("  row: " + cut(" | ".join(str(x) for x in r)))
    return L


def do_delimited(path, delim):
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:  # -sig: drop a BOM
        rd = csv.reader(f, delimiter=delim)
        head = next(rd, None)
        if head is None:
            return ["empty file"]
        return digest(head, rd) + (["  note: one column, header holds ; tab or |: the delimiter may differ"]
                                   if len(head) == 1 and any(c in head[0] for c in ";\t|") else [])


def table_of(objs):
    names = []
    for o in objs[:200]:
        names += [k for k in o if k not in names]
    return names, ([o.get(k) for k in names] for o in objs)


def shape(v):
    if isinstance(v, list):
        return "list[%d]" % len(v)
    if isinstance(v, dict):
        return "object[%d keys]" % len(v)
    return "%s %s" % (type(v).__name__, cut(json.dumps(v), 40))


def do_json(path, lines_mode):
    more = False
    with open(path, encoding="utf-8", errors="replace") as f:
        if lines_mode:
            data = []
            for line in f:
                if len(data) >= 100000:
                    more = True
                    break
                if line.strip():
                    data.append(json.loads(line))
        else:
            if os.path.getsize(path) > 50 << 20:
                return fallback(path)
            data = json.load(f)
    if isinstance(data, list) and data and all(isinstance(o, dict) for o in data):
        names, rows = table_of(data)
        return ["json list of objects"] + digest(names, rows) + (["  (first 100000 lines only)"] if more else [])
    if isinstance(data, dict):
        L = ["json object with %d keys" % len(data)]
        return L + ["  %-24s %s" % (cut(k, 24), shape(v)) for k, v in list(data.items())[:20]]
    return ["json " + shape(data)] + (["  first items: " + cut(json.dumps(data[:3]))] if isinstance(data, list) else [])


def npy_header(f):
    if f.read(6) != b"\x93NUMPY":
        return None
    major = f.read(2)[0]
    n = struct.unpack("<H", f.read(2))[0] if major == 1 else struct.unpack("<I", f.read(4))[0]
    if n > 1 << 16:  # a corrupt length must not make us read gigabytes
        return None
    return ast.literal_eval(f.read(n).decode("latin1").strip())


def npy_text(h):
    return "dtype %s shape %s" % (h.get("descr"), h.get("shape")) if isinstance(h, dict) else "not a valid npy header"


def do_npy(path):
    with open(path, "rb") as f:
        return ["npy " + npy_text(npy_header(f))]


def do_npz(path):
    L = []
    with zipfile.ZipFile(path) as z:
        total = len(z.namelist())
        for name in z.namelist()[:20]:
            with z.open(name) as f:
                L.append("  %-24s %s" % (cut(name, 24), npy_text(npy_header(f))))
    return ["npz with %d arrays%s" % (total, " (first 20 shown)" if total > 20 else "")] + L


def do_sqlite(path):
    # immutable=1: no locks, no -shm or journal files; never touches the directory. Read-only, so cannot create a database.
    con = sqlite3.connect(pathlib.Path(os.path.abspath(path)).as_uri() + "?mode=ro&immutable=1", uri=True)
    L = ["note: a -wal file exists beside it; its newest rows are not read"] if os.path.isfile(path + "-wal") else []
    for (t,) in con.execute("select name from sqlite_master where type='table' order by name limit 20").fetchall():
        q = '"%s"' % t.replace('"', '""')
        cols = con.execute("pragma table_info(%s)" % q).fetchall()
        L.append("table %s: %d rows, columns %s" % (t, con.execute("select count(*) from %s" % q).fetchone()[0],
                                                     cut(", ".join("%s %s" % (c[1], c[2]) for c in cols), 80)))
        for r in con.execute("select * from %s limit 3" % q).fetchall():
            L.append("  row: " + cut(" | ".join(str(x) for x in r)))
    con.close()
    return L or ["sqlite database with no tables"]


def fallback(path):
    with open(path, "rb") as f:
        head = f.read(4096)
    size = os.path.getsize(path)
    if b"\x00" in head:
        return ["%d bytes, binary (try binprobe.py)" % size, "  start: " + cut(repr(head[:40]), 100)]
    first = head.decode("utf-8", "replace").split("\n")[:5]  # from the first 4096 bytes: one huge line cannot fill memory
    return ["%d bytes, text" % size] + ["  " + cut(l) for l in first if l]


def peek(path):
    ext = os.path.splitext(path)[1].lower()
    table = {".csv": (do_delimited, ","), ".tsv": (do_delimited, "\t"), ".json": (do_json, False), ".jsonl": (do_json, True),
             ".ndjson": (do_json, True), ".npy": (do_npy,), ".npz": (do_npz,), ".sqlite": (do_sqlite,), ".sqlite3": (do_sqlite,),
             ".db": (do_sqlite,)}
    fn, *extra = table.get(ext, (fallback,))
    try:
        return fn(path, *extra)
    except Exception as e:  # a damaged file still gets the plain fallback
        return ["could not parse as %s (%s: %s)" % (ext or "file", type(e).__name__, cut(e, 60))] + fallback(path)


def main(argv):
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("files", nargs="*")
    ap.add_argument("--rows", type=int, default=60)
    ap.add_argument("-h", "--help", action="store_true")
    a = ap.parse_args(argv)
    if a.help:
        print(HELP)
        return 0
    if not a.files:
        ap.error("need at least one FILE")
    lines = []
    for p in a.files:
        if not os.path.isfile(p):
            ap.error("not a file: %s" % p)
        lines += ["== %s" % p] + peek(p)
    if len(lines) > a.rows:
        lines = lines[:a.rows - 1] + ["(+%d lines hidden, use --rows)" % (len(lines) - a.rows + 1)]
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
