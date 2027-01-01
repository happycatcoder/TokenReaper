#!/usr/bin/env python3
"""One-call look at unknown binary data: magic, entropy, strings, record size, offsets, hexdump (stdlib only)."""
import argparse
import math
import re
import struct
import sys
from collections import Counter

HELP = """usage: binprobe.py FILE [FILE ...] [--at OFFSET] [--len N] [--rows N]
Prints per file: size, magic, byte entropy (overall and for 16 equal blocks), printable share,
the 10 longest printable strings with offsets, likely fixed record sizes 2..4096 (byte autocorrelation, top 3; none for constant or noise-like data),
counts of aligned 4-byte little/big-endian words that look like offsets or lengths (0 < value <= size),
and a hexdump (--len bytes, default 64) at the start and at --at.
With several files also a table of size, entropy and the common prefix and suffix length against the first file.
Reads at most the first 2 MiB for statistics (the output says so); never modifies files.
  --at OFFSET  extra hexdump position (decimal or 0x..)   --rows N  output lines (default 60)
example: binprobe.py shard_0.bin shard_1.bin --at 0x200
exit codes: 0 done, 2 bad usage"""

SAMPLE = 1 << 21
MAGIC = [(b"\x1f\x8b", "gzip"), (b"PK\x03\x04", "zip"), (b"\x7fELF", "ELF"), (b"\x89PNG\r\n\x1a\n", "PNG"),
         (b"%PDF", "PDF"), (b"\xff\xd8\xff", "JPEG"), (b"GIF8", "GIF"), (b"BZh", "bzip2"),
         (b"\xfd7zXZ\x00", "xz"), (b"\x28\xb5\x2f\xfd", "zstd"), (b"SQLite format 3\x00", "sqlite3"),
         (b"\xcf\xfa\xed\xfe", "Mach-O 64 LE"), (b"\xfe\xed\xfa\xcf", "Mach-O 64 BE"), (b"\x00asm", "wasm"),
         (b"\xca\xfe\xba\xbe", "Java class or Mach-O fat"), (b"RIFF", "RIFF (wav/avi/webp)"), (b"ID3", "mp3 (ID3)"),
         (b"OggS", "ogg"), (b"7z\xbc\xaf\x27\x1c", "7z"), (b"MZ", "DOS/PE exe"), (b"\xd4\xc3\xb2\xa1", "pcap LE"),
         (b"\xa1\xb2\xc3\xd4", "pcap BE"), (b"QFI\xfb", "qcow2"), (b"\x93NUMPY", "numpy .npy"),
         (b"\x0a\x0d\x0d\x0a", "pcapng"), (b"fLaC", "flac"), (b"II*\x00", "TIFF LE"), (b"MM\x00*", "TIFF BE")]


def magic(head):
    for sig, name in MAGIC:
        if head.startswith(sig):
            return name
    if head[257:262] == b"ustar":
        return "tar"
    return "unknown"


def entropy(b):
    n = len(b)
    if not n:
        return 0.0
    return max(0.0, -sum(c / n * math.log2(c / n) for c in Counter(b).values()))


def record_sizes(d):
    """Top 3 lags (2..4096) where bytes repeat more often than chance; [] for constant or noise-like data."""
    d = d[:1 << 17]
    n, out = len(d), []
    base = sum(c * c for c in Counter(d).values()) / max(n, 1) ** 2  # chance that two random bytes agree
    if base > 0.99:
        return []
    sd = math.sqrt(base * (1 - base) / max(n, 1))
    big = int.from_bytes(d, "big")
    for k in range(2, min(4096, n // 4) + 1):
        x = (big >> (8 * k)) ^ (big & ((1 << (8 * (n - k))) - 1))  # d[:-k] xor d[k:]
        s = x.to_bytes(n - k, "big").count(0) / (n - k)
        if s - base >= max(10 * sd, 0.005):  # drop what random data reaches by chance
            out.append((s, k))
    kept = []  # a multiple of a kept lag with no better score is the same record size seen twice
    for s, k in sorted(out, key=lambda t: t[1]):
        if not any(k % c == 0 and s <= 1.1 * cs for cs, c in kept):
            kept.append((s, k))
    return sorted(kept, key=lambda t: (-t[0], t[1]))[:3]


def hexdump(data, off, length):
    lines = []
    for i in range(0, length, 16):
        chunk = data[i:i + 16]
        if not chunk:
            break
        lines.append("  %08x  %-47s  %s" % (off + i, " ".join("%02x" % c for c in chunk),
                                             "".join(chr(c) if 32 <= c < 127 else "." for c in chunk)))
    return lines or ["  (no data at this offset)"]


def probe(path, at, length):
    with open(path, "rb") as f:
        d = f.read(SAMPLE)
        f.seek(0, 2)
        size = f.tell()
        tail = b""
        if size:
            f.seek(max(0, size - (1 << 20)))
            tail = f.read()
        dump_at = b""
        if at is not None:
            f.seek(at)
            dump_at = f.read(length)
    note = "" if size <= SAMPLE else " (statistics on first %d bytes)" % SAMPLE
    L = ["== %s: %d bytes, magic %s%s" % (path, size, magic(d[:300]), note)]
    nb = 16
    blocks = [entropy(d[i * len(d) // nb:(i + 1) * len(d) // nb]) for i in range(nb)] if len(d) >= nb else []
    printable = sum(1 for c in d if 32 <= c < 127 or c in (9, 10, 13))
    L.append("entropy %.6g bits/byte; per block: %s; printable %.6g%%" % (
        entropy(d), " ".join("%.2f" % e for e in blocks) or "n/a", 100.0 * printable / max(len(d), 1)))
    strs = sorted(((m.start(), m.group()) for m in re.finditer(rb"[\x20-\x7e]{4,}", d)), key=lambda t: (-len(t[1]), t[0]))[:10]
    L.append("longest strings: " + ("; ".join("@%d %r" % (o, s[:50].decode()) for o, s in strs) or "none"))
    rs = record_sizes(d) if len(d) >= 16 else []
    L.append("record size guesses (size:match share): " + (", ".join("%d:%.4f" % (k, s) for s, k in rs) or "n/a"))
    words = len(d) // 4
    le = sum(1 for v in struct.unpack("<%dI" % words, d[:words * 4]) if 0 < v <= size)
    be = sum(1 for v in struct.unpack(">%dI" % words, d[:words * 4]) if 0 < v <= size)
    L.append("aligned 4-byte words with 0 < value <= size: little-endian %d, big-endian %d of %d" % (le, be, words))
    L.append("hexdump at 0:")
    L += hexdump(d[:length], 0, length)
    if at is not None:
        L.append("hexdump at %d:" % at)
        L += hexdump(dump_at, at, length)
    return L, (size, entropy(d), d, tail)


def common(a, b):
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def main(argv):
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("files", nargs="*")
    ap.add_argument("--at", default=None)
    ap.add_argument("--len", type=int, default=64)
    ap.add_argument("--rows", type=int, default=60)
    ap.add_argument("-h", "--help", action="store_true")
    a = ap.parse_args(argv)
    if a.help:
        print(HELP)
        return 0
    if not a.files or not 1 <= a.len <= 4096:
        ap.error("need at least one FILE and --len between 1 and 4096")
    try:
        at = int(a.at, 0) if a.at is not None else None
        if at is not None and at < 0:
            raise ValueError
    except ValueError:
        ap.error("bad --at, want a non-negative number")
    lines, info = [], []
    for p in a.files:
        try:
            L, i = probe(p, at, a.len)
        except OSError as e:
            ap.error("cannot read %s: %s" % (p, e))
        lines += L
        info.append((p, i))
    if len(info) > 1:  # the table is the point of a multi-file call: it keeps its place when the rows run out
        tab = ["== table (prefix/suffix = common bytes with the first file)",
               "  %-30s %12s %8s %8s %8s" % ("file", "size", "entropy", "prefix", "suffix")]
        first = info[0][1]
        for p, (size, ent, d, tail) in info:
            tab.append("  %-30s %12d %8.4f %8d %8d" % (p[-30:], size, ent, common(first[2], d), common(first[3][::-1], tail[::-1])))
        room = max(a.rows - len(tab) - 1, 0)
        if len(lines) > room:
            lines = lines[:room] + ["(+%d per-file lines hidden, use --rows)" % (len(lines) - room)]
        lines += tab
    if len(lines) > a.rows:
        lines = lines[:a.rows - 1] + ["(+%d lines hidden, use --rows)" % (len(lines) - a.rows + 1)]
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
