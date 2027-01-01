"""A screenshot or render read in a chat is sent at the provider's
token-optimal size, re-encoded compactly, counted in exact tokens, and sent once per request (a later copy of the same
bytes is a pointer: context.shown). Standard library only: PNG is decoded, resized and re-encoded here; JPEG, GIF and
WebP are only measured (their dimensions) and sent as read.

Token facts: Claude counts ceil(w/28) * ceil(h/28) tokens; the standard tier allows a long edge of 1568 px and at
most 1568 tokens, the high-resolution tier 2576 px and 4784 tokens; a larger image is downscaled by the provider."""
import hashlib
import math
import struct
import zlib
from itertools import accumulate, repeat
from operator import add, mul, rshift, sub as _minus

_B = (255).__and__  # one byte of a wider int

PATCH = 28
TIERS = {"standard": (1568, 1568), "high": (2576, 4784)}  # long edge (px), most tokens
IMAGE_FLAT = 1600  # least tokens counted for a family whose figure is not known
GEMINI_TILE, GEMINI_MIN = 258, 1120  # UNVERIFIED Gemini figures (tile of 768 px; 3.x default); only ever raise a count
SNAP = 0.03  # a side is shortened to a whole number of patches when that changes it by at most this share
DECODE_MAX = 64_000_000  # raw pixel bytes this engine decodes at most (a larger PNG is sent as read)
_W = 4096  # fixed-point weight of one resampling pass (12 bits)
_PNG = b"\x89PNG\r\n\x1a\n"
_CH = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}  # PNG colour type -> channels as stored
_TYPE = {1: 0, 2: 4, 3: 2, 4: 6}  # channels -> PNG colour type written


def tokens(w, h):
    """Claude's token count of a w x h image as sent (already within its tier)."""
    return math.ceil(w / PATCH) * math.ceil(h / PATCH)


def provider_size(w, h, tier="standard"):
    """The size the provider itself would use: the aspect kept, the long edge and the token count within the tier, never
    enlarged. Searched from the long edge's tier limit down, one pixel at a time (a few hundred steps at most)."""
    edge, most = TIERS[tier]
    if max(w, h) <= edge and tokens(w, h) <= most:
        return w, h
    long_, short = (w, h) if w >= h else (h, w)
    n = min(long_, edge)
    while n > 1:
        s = max(1, round(short * n / long_))
        if tokens(n, s) <= most:
            break
        n -= 1
    s = max(1, round(short * n / long_))
    return (n, s) if w >= h else (s, n)


def snap(n):
    """n shortened to a whole number of patches when that drops a partial patch at a change of at most SNAP."""
    m = n // PATCH * PATCH
    return m if m and n - m <= SNAP * n else n


def target(w, h, tier="standard"):
    """The size to send: the provider's own size, each side snapped to whole patches (fewer tokens, same picture)."""
    pw, ph = provider_size(w, h, tier)
    return snap(pw), snap(ph)


def dims(raw):
    """(width, height) from the header of a PNG, JPEG, GIF or WebP file; None when it cannot be read."""
    try:
        if raw.startswith(_PNG) and raw[12:16] == b"IHDR":
            return struct.unpack(">II", raw[16:24])
        if raw.startswith(b"GIF8"):
            return struct.unpack("<HH", raw[6:10])
        if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            k = raw[12:16]
            if k == b"VP8X":
                return 1 + int.from_bytes(raw[24:27], "little"), 1 + int.from_bytes(raw[27:30], "little")
            if k == b"VP8L":
                b = int.from_bytes(raw[21:25], "little")
                return 1 + (b & 0x3FFF), 1 + ((b >> 14) & 0x3FFF)
            if k == b"VP8 ":
                w, h = struct.unpack("<HH", raw[26:30])
                return w & 0x3FFF, h & 0x3FFF
            return None
        if raw.startswith(b"\xff\xd8"):
            i = 2
            while i + 9 < len(raw):
                if raw[i] != 0xFF:
                    return None
                mk = raw[i + 1]
                if mk in (0xD8, 0x01) or 0xD0 <= mk <= 0xD7:
                    i += 2
                    continue
                if 0xC0 <= mk <= 0xCF and mk not in (0xC4, 0xC8, 0xCC):  # a start-of-frame marker
                    h, w = struct.unpack(">HH", raw[i + 5:i + 9])
                    return w, h
                i += 2 + struct.unpack(">H", raw[i + 2:i + 4])[0]
    except struct.error:
        return None
    return None


def _chunks(raw):
    i = 8
    while i + 8 <= len(raw):
        n, kind = struct.unpack(">I4s", raw[i:i + 8])
        yield kind, raw[i + 8:i + 8 + n]
        i += 12 + n


def decode(raw):
    """A non-interlaced 8-bit PNG as (width, height, channels, rows of bytes); a palette image comes back as RGB or RGBA.
    None for any other PNG (16-bit, interlaced, low bit depth, larger than DECODE_MAX) or a broken one."""
    if not raw.startswith(_PNG):
        return None
    ihdr, plte, trns, idat = None, None, None, []
    for kind, body in _chunks(raw):
        if kind == b"IHDR":
            ihdr = body
        elif kind == b"PLTE":
            plte = body
        elif kind == b"tRNS":
            trns = body
        elif kind == b"IDAT":
            idat.append(body)
    if not ihdr or len(ihdr) != 13 or not idat:
        return None
    w, h, depth, ctype, _, _, lace = struct.unpack(">IIBBBBB", ihdr)
    if depth != 8 or lace or ctype not in _CH or (ctype == 3 and not plte) or not w or not h:
        return None
    bpp = _CH[ctype]
    stride = w * bpp
    if h * stride > DECODE_MAX:
        return None
    try:
        data = zlib.decompress(b"".join(idat))
    except zlib.error:
        return None
    if len(data) < h * (stride + 1):
        return None
    rows = _unfilter(data, w, h, bpp)
    if rows is None:
        return None
    if ctype == 3:
        n = 4 if trns else 3
        table = [plte[3 * k:3 * k + 3] + (bytes([trns[k] if k < len(trns) else 255]) if trns else b"")
                 for k in range(len(plte) // 3)]
        table += [bytes(n)] * (256 - len(table))  # an index past the palette reads as black (transparent)
        rows = [b"".join(map(table.__getitem__, r)) for r in rows]
        bpp = n
    return w, h, bpp, rows


def _unfilter(data, w, h, bpp):
    stride, rows, prev, pos = w * bpp, [], bytes(w * bpp), 0
    for _ in range(h):
        f, raw = data[pos], data[pos + 1:pos + 1 + stride]
        pos += 1 + stride
        if f == 0:
            row = raw
        elif f == 1:
            row = bytearray(raw)
            for c in range(bpp):
                row[c::bpp] = bytes(map(_B, accumulate(raw[c::bpp])))
            row = bytes(row)
        elif f == 2:
            row = bytes(map(_B, map(add, raw, prev)))
        elif f in (3, 4):
            row = bytearray(stride)
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                if f == 3:
                    row[i] = (raw[i] + ((a + b) >> 1)) & 255
                else:
                    c = prev[i - bpp] if i >= bpp else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    row[i] = (raw[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
            row = bytes(row)
        else:
            return None
        rows.append(row)
        prev = row
    return rows


def _taps(src, dst):
    """Area-average weights: per output index, (source indices, weights summing to _W)."""
    r, out = src / dst, []
    for x in range(dst):
        a, b = x * r, (x + 1) * r
        idx = list(range(int(a), min(src, math.ceil(b))))
        ws = [round((min(b, i + 1) - max(a, i)) / r * _W) for i in idx]
        ws[ws.index(max(ws))] += _W - sum(ws)
        out.append((idx, ws))
    return out


def resize(w, h, bpp, rows, nw, nh):
    """Rows of a w x h image (bpp interleaved 8-bit channels) averaged down to nw x nh (each output pixel the area
    average of the source pixels it covers). A channel set with alpha is averaged premultiplied."""
    alpha = bpp in (2, 4)
    if alpha:
        rows = [_premul(r, bpp) for r in rows]
    f = next((f for f in range(min(w // nw, h // nh), 1, -1) if w % f == 0 and h % f == 0), 1)
    if f > 1:  # an exact integer factor: box-average first (cheap strided sums), then one resample pass for the rest
        rows, w, h = _box(rows, w, h, bpp, f), w // f, h // f
    hx = _taps(w, nw)
    k = max(len(i) for i, _ in hx)
    idx = [[(i[j] if j < len(i) else i[0]) * bpp + c for i, _ in hx for c in range(bpp)] for j in range(k)]
    wts = [[(ws[j] if j < len(ws) else 0) for _, ws in hx for c in range(bpp)] for j in range(k)]
    cache = {}

    def horiz(y):
        if y not in cache:
            g = rows[y].__getitem__
            acc = list(map(mul, map(g, idx[0]), wts[0]))
            for j in range(1, k):
                acc = list(map(add, acc, map(mul, map(g, idx[j]), wts[j])))
            cache[y] = acc
        return cache[y]

    out, half = [], 1 << 23
    for ys, ws in _taps(h, nh):
        for y in [y for y in cache if y < ys[0]]:
            del cache[y]
        acc = list(map(mul, horiz(ys[0]), repeat(ws[0])))
        for y, wy in zip(ys[1:], ws[1:]):
            acc = list(map(add, acc, map(mul, horiz(y), repeat(wy))))
        out.append(bytes(map(rshift, map(add, acc, repeat(half)), repeat(24))))
    return [_unpremul(r, bpp) for r in out] if alpha else out


def _box(rows, w, h, bpp, f):
    """rows of w x h averaged down by the whole factor f (w and h divisible by f)."""
    out, sq, half = [], f * f, f * f // 2
    for y in range(0, h, f):
        col = list(rows[y])
        for r in rows[y + 1:y + f]:
            col = list(map(add, col, r))
        acc = [0] * (w // f * bpp)
        for j in range(f):
            for c in range(bpp):
                acc[c::bpp] = map(add, acc[c::bpp], col[j * bpp + c::f * bpp])
        out.append(bytes(map(lambda v: (v + half) // sq, acc)))
    return out


def _premul(row, bpp):
    r, a = bytearray(row), row[bpp - 1::bpp]
    for c in range(bpp - 1):
        r[c::bpp] = bytes((v * x + 127) // 255 for v, x in zip(row[c::bpp], a))
    return bytes(r)


def _unpremul(row, bpp):
    r, a = bytearray(row), row[bpp - 1::bpp]
    for c in range(bpp - 1):
        r[c::bpp] = bytes(min(255, (v * 255 + x // 2) // x) if x else 0 for v, x in zip(row[c::bpp], a))
    return bytes(r)


def opaque(bpp, rows):
    """The rows without their alpha channel when every pixel is opaque; else unchanged. (bpp, rows)."""
    if bpp not in (2, 4):
        return bpp, rows
    full = b"\xff" * (len(rows[0]) // bpp)
    if any(r[bpp - 1::bpp] != full for r in rows):
        return bpp, rows
    n = bpp - 1
    if n == 1:
        return 1, [r[0::2] for r in rows]
    out = []
    for r in rows:
        b = bytearray(len(r) // 4 * 3)
        for c in range(3):
            b[c::3] = r[c::4]
        out.append(bytes(b))
    return 3, out


def encode(w, h, bpp, rows):
    """A PNG of the rows: of the filters None, Sub and Up (one for the whole image) the one that compresses smallest."""
    zero = bytes(w * bpp)
    sub = [bytes(map(_B, map(_minus, r, bytes(bpp) + r[:-bpp]))) for r in rows]
    up = [bytes(map(_B, map(_minus, r, p))) for r, p in zip(rows, [zero] + rows[:-1])]
    best = min((zlib.compress(b"".join(bytes([f]) + r for r in rs), 9) for f, rs in ((0, rows), (1, sub), (2, up))),
               key=len)

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    return _PNG + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, _TYPE[bpp], 0, 0, 0)) + chunk(b"IDAT", best) \
        + chunk(b"IEND", b"")


def count(img, family=None):
    """Tokens of the sent picture `img` (prepare's dict) for a model `family` (the provider module's name for it): the Claude formula for
    claude; for gemini GEMINI_TILE tokens per 768 px tile, at least GEMINI_MIN (UNVERIFIED); any other
    family, or none known, the highest of these and IMAGE_FLAT, so a budget never counts too little. None when unknown."""
    c = img.get("tokens")
    if family == "claude" or not c:
        return c
    w, h = img.get("w") or 0, img.get("h") or 0
    g = max(GEMINI_MIN, GEMINI_TILE * math.ceil(w / 768) * math.ceil(h / 768))
    return max(c, g) if family == "gemini" else max(c, g, IMAGE_FLAT)


def _reencode(raw, w, h, nw, nh):
    got = decode(raw)
    if not got:
        return None
    bpp, rows = opaque(got[2], got[3])
    return encode(nw, nh, bpp, resize(w, h, bpp, rows, nw, nh))


def prepare(raw, media_type, tier="standard", cap=None):
    """The image to attach for the file bytes `raw`: {"media_type", "data" (bytes), "w", "h", "tokens", "sha", "from"}.
    `sha` is of the bytes as read (the duplicate key); `from` the size as read; `tokens` the Claude count. The ORIGINAL
    bytes go untouched (the provider downscales an oversize picture itself and the snap saves under 6 % of the tokens,
    not worth seconds of pure Python) unless a decodable PNG is over `cap` bytes: then it is resized, so the cap applies
    to what is sent. `w`, `h`, `tokens` are None
    when the header cannot be read."""
    sha = hashlib.sha256(raw).hexdigest()
    d = dims(raw)
    if not d or not all(d):
        return {"media_type": media_type, "data": raw, "w": None, "h": None, "tokens": None, "sha": sha, "from": None}
    w, h = d
    pw, ph = provider_size(w, h, tier)
    base = tokens(pw, ph)
    nw, nh = target(w, h, tier)
    if media_type == "image/png" and (nw, nh) != (w, h) and cap and len(raw) > cap:
        png = _reencode(raw, w, h, nw, nh)
        if png:
            return {"media_type": "image/png", "data": png, "w": nw, "h": nh, "tokens": tokens(nw, nh), "sha": sha,
                    "from": (w, h)}
    return {"media_type": media_type, "data": raw, "w": w, "h": h, "tokens": base, "sha": sha, "from": (w, h)}
