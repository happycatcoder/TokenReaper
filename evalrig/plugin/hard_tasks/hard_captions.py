from . import Task

README = r'''# subs

Cleans up and converts subtitle files (SRT and WebVTT) before they are burned into video.

## Interface

A cue is `subs.cue.Cue(start, end, text)`: times in whole milliseconds, `text` with `\n` between its lines. Every
function takes cues and returns new ones.

- `subs.srt.parse(text)`, `subs.srt.dump(cues)`, `subs.vtt.parse(text)`, `subs.vtt.dump(cues)`
- `subs.shift.shift(cues, ms, after=0)`
- `subs.retime.convert(cues, from_fps, to_fps)`
- `subs.merge.merge(a, b)`
- `subs.overlap.resolve(cues, gap=80)`
- `subs.wrap.wrap(text, width=42)` returns a list of lines
- `subs.split.fit(cues, width=42, max_lines=2)` returns cues with wrapped text
- `subs.duration.extend(cues, min_ms=1000, cps=17, gap=80)` takes cues sorted by start
- `subs.pipeline.run(text, source="srt", target="srt", offset=0, after=0, fps=None, second=None)` returns a file's
  text; `source` and `target` are `"srt"` or `"vtt"`, `fps` is `(from_fps, to_fps)`, `second` is the text of a second
  track in the source format.
- Errors are `subs.errors.SubtitleError`.

The behaviour is described in `docs/rules.md`.
'''

RULES = r'''# Rules

## Reading SRT

- A byte order mark at the start and CRLF line ends are accepted.
- Blocks are separated by one or more blank lines; a line with only spaces or tabs is blank.
- The number line above the timing line may be missing.
- Times are `H:MM:SS,mmm` with one or more hour digits; a full stop is accepted instead of the comma.
- A block whose timing line cannot be read raises `SubtitleError`, whose `block` is the block's position in the file,
  counted from 1.
- A cue with no text, or whose end is not after its start, is dropped.
- Parsed cues are sorted by start, then end; otherwise they keep file order.

## Reading WebVTT

- A WebVTT file starts with `WEBVTT`; anything else raises `SubtitleError`.
- Times are as in SRT with a full stop, and the hours may be left out (`MM:SS.mmm`).
- `NOTE` and `STYLE` blocks are skipped.
- A cue may have an identifier line, and settings after its end time; both are ignored.
- The rules on dropped cues and on order are the same as for SRT.

## Writing

- SRT output numbers the cues from 1, separates blocks with one blank line and ends with a newline.
- WebVTT output starts with `WEBVTT` and a blank line, and writes times as `HH:MM:SS.mmm`.
- Blank lines inside a cue's text are not written.

## Timing shift

- `shift` adds `ms` (which may be negative) to the start and end of a cue.
- A cue that would start before zero starts at zero; one that would end at or before zero is dropped.
- With `after`, only cues that start at or after that time (before shifting) move.

## Frame rate conversion

- For `convert`, every time is multiplied by `from_fps / to_fps` and rounded to the nearest millisecond, halves up.
- The rates 23.976 and 29.97 stand for exactly 24000/1001 and 30000/1001.

## Second track

- `merge(a, b)` returns all cues sorted by start; at equal start those of `a` come first.
- A cue of `b` that overlaps a cue of `a` with the same text is not added; the cue of `a` is widened to cover both.

## Overlaps

- Cues with the same start are first joined into one: texts in the order given, one below the other, and the later end.
- When a cue starts less than `gap` after the previous one ends, the previous one is made to end `gap` before it.
- If trimming would leave the earlier cue shorter than 200 ms, the two are joined instead, the same way.

## Line wrapping

- A line holds at most `width` characters; lines break at spaces, and a longer single word has a line to itself.
- The tags `<i>`, `<b>`, `<u>` and their closing forms take no room.
- Line breaks already in the text are kept if every line fits; otherwise the text is re-wrapped.
- A line starting with `-` begins a new speaker: speakers are never put on the same line, and each is wrapped alone.
- The `-` is judged on the line as written: a line that starts with a tag does not begin a new speaker.
- When a speaker's text fits in two lines, the break is the one that makes the longer line shortest; of equal ones,
  the one with the shorter first line.
- Text that needs more than two lines is filled line by line, as much on each as fits.

## Long cues

- A cue whose wrapped text has more than `max_lines` lines becomes several cues of at most `max_lines` lines each.
- Its time is shared by visible characters (line breaks and tags not counted): a part starts at
  `start + duration * (characters in earlier parts) // (characters in all parts)` and ends where the next one starts.

## Reading time

- A cue shorter than `min_ms` is lengthened to it.
- It also gets `ceil(visible characters * 1000 / cps)` milliseconds or more; line breaks and tags are not counted.
- Lengthening moves only the end, never closer than `gap` to the next cue's start.
- Lengthening never makes a cue shorter than it was.

## The pipeline

- `run` parses, converts the frame rate, shifts, merges the second track, resolves overlaps, splits long cues and
  applies reading time, in that order, with the default settings of each step.
- The second track already has the final timing: it is neither converted nor shifted.
'''

CUE = r'''from collections import namedtuple

Cue = namedtuple("Cue", "start end text")
'''

ERRORS = r'''class SubtitleError(Exception):
    def __init__(self, message, block=None):
        super().__init__(message)
        self.block = block
'''

TIMECODE = r'''"""Times as text."""
import re

SRT = re.compile(r"\s*(\d+):(\d\d):(\d\d)[,.](\d{3})\s*\Z")
VTT = re.compile(r"\s*(?:(\d+):)?(\d\d):(\d\d)\.(\d{3})\s*\Z")


def read(pattern, text):
    found = pattern.match(text)
    if not found:
        raise ValueError(text)
    h, m, s, ms = (int(x or 0) for x in found.groups())
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def write(value, sep):
    s, ms = divmod(value, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return "%02d:%02d:%02d%s%03d" % (h, m, s, sep, ms)
'''

TEXT = r'''"""What the viewer actually sees of a cue's text."""
import re

# only italics: other markup is shown as typed by our burner
TAG = re.compile(r"</?i>")


def width_of(text):
    return len(TAG.sub("", text.replace("\n", "")))


def clean(text):
    """No blank lines inside a cue."""
    return "\n".join(line for line in text.split("\n") if line.strip())
'''
TAG_DRIFT = '''# only italics: other markup is shown as typed by our burner
TAG = re.compile(r"</?i>")'''
TAG_RIGHT = '''TAG = re.compile(r"</?[ibu]>")'''

SRT = r'''"""SubRip."""
import re

from .cue import Cue
from .errors import SubtitleError
from .text import clean
from .timecode import SRT, read, write


def parse(text):
    cues = []
    # an empty line ends a block
    for number, block in enumerate(re.split(r"\n\n+", text.strip("\n")), 1):
        lines = block.split("\n")
        if len(lines) > 1 and lines[0].strip().isdigit():
            lines = lines[1:]
        if not block.strip():
            continue
        try:
            start, end = (read(SRT, part) for part in lines[0].split("-->"))
        except ValueError:
            raise SubtitleError("bad timing in block %d" % number, number) from None
        body = "\n".join(lines[1:]).rstrip()
        if body and end > start:
            cues.append(Cue(start, end, body))
    return sorted(cues, key=lambda c: (c.start, c.end))


def dump(cues):
    return "\n".join("%d\n%s --> %s\n%s\n" % (i, write(c.start, ","), write(c.end, ","), clean(c.text))
                     for i, c in enumerate(cues, 1))
'''

SRT_OK = SRT.replace(r'''    cues = []
    # an empty line ends a block
    for number, block in enumerate(re.split(r"\n\n+", text.strip("\n")), 1):''', r'''    cues = []
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    text = re.sub(r"(?m)^[ \t]+$", "", text)
    for number, block in enumerate(re.split(r"\n\n+", text.strip("\n")), 1):''')

VTT_SRC = r'''"""WebVTT."""
import re

from .cue import Cue
from .errors import SubtitleError
from .text import clean
from .timecode import VTT, read, write


def parse(text):
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not text.startswith("WEBVTT"):
        raise SubtitleError("not a WebVTT file")
    cues = []
    for number, block in enumerate(re.split(r"\n\s*\n", text)[1:], 1):
        lines = block.strip("\n").split("\n")
        if lines[0].split(" ")[0] in ("NOTE", "STYLE"):
            continue
        if "-->" not in lines[0]:
            lines = lines[1:]
        if not lines:
            continue
        try:
            left, right = lines[0].split("-->")
            start, end = read(VTT, left), read(VTT, right.split()[0])
        except (ValueError, IndexError):
            raise SubtitleError("bad timing in block %d" % number, number) from None
        body = "\n".join(lines[1:]).rstrip()
        if body and end > start:
            cues.append(Cue(start, end, body))
    return sorted(cues, key=lambda c: (c.start, c.end))


def dump(cues):
    blocks = ["%s --> %s\n%s\n" % (write(c.start, "."), write(c.end, "."), clean(c.text)) for c in cues]
    return "WEBVTT\n\n" + "\n".join(blocks)
'''

SHIFT = r'''"""Move cues in time."""


def shift(cues, ms, after=0):
    out = []
    for cue in cues:
        if cue.start < after:
            out.append(cue)
            continue
        start, end = cue.start + ms, cue.end + ms
        # nothing can be shown before the film starts
        if start < 0:
            continue
        out.append(cue._replace(start=start, end=end))
    return out
'''
SHIFT_DRIFT = '''        # nothing can be shown before the film starts
        if start < 0:
            continue
        out.append(cue._replace(start=start, end=end))'''
SHIFT_RIGHT = '''        if end > 0:
            out.append(cue._replace(start=max(start, 0), end=end))'''

RETIME = r'''"""Frame rate conversion."""
import math
from fractions import Fraction


def rate(fps):
    """The rate as an exact number."""
    # taken as written: 23.976 is 23976/1000
    return Fraction(str(fps))


def convert(cues, from_fps, to_fps):
    factor = rate(from_fps) / rate(to_fps)

    def move(t):
        return math.floor(t * factor + Fraction(1, 2))

    return [c._replace(start=move(c.start), end=move(c.end)) for c in cues]
'''
RATE_DRIFT = '''    # taken as written: 23.976 is 23976/1000
    return Fraction(str(fps))'''
RATE_RIGHT = '''    exact = {"23.976": Fraction(24000, 1001), "29.97": Fraction(30000, 1001)}
    return exact.get(str(fps), Fraction(str(fps)))'''

MERGE = r'''"""A second track, such as translated signs."""


def merge(a, b):
    first, extra = list(a), []
    for cue in b:
        for i, other in enumerate(first):
            if other.text == cue.text and cue.start < other.end and other.start < cue.end:
                first[i] = other._replace(start=min(other.start, cue.start), end=max(other.end, cue.end))
                break
        else:
            extra.append(cue)
    return sorted(first + extra, key=lambda c: c.start)
'''

OVERLAP = r'''"""No two cues on screen at once."""
from .cue import Cue

SHORTEST = 200


def join(a, b):
    return Cue(a.start, max(a.end, b.end), a.text + "\n" + b.text)


def resolve(cues, gap=80):
    out = []
    for cue in sorted(cues, key=lambda c: c.start):
        if out and cue.start == out[-1].start:
            out[-1] = join(out[-1], cue)
        elif out and cue.start - out[-1].end < gap:
            end = cue.start - gap
            if end - out[-1].start < SHORTEST:
                out[-1] = join(out[-1], cue)
            else:
                out[-1] = out[-1]._replace(end=end)
                out.append(cue)
        else:
            out.append(cue)
    return out
'''

WRAP = r'''"""Break text into lines."""
from .text import width_of


def greedy(words, width):
    lines = []
    for word in words:
        if lines and width_of(lines[-1] + " " + word) <= width:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


def speaker(text, width):
    words = text.split()
    if width_of(" ".join(words)) <= width:
        return [" ".join(words)]
    pairs = [(" ".join(words[:i]), " ".join(words[i:])) for i in range(1, len(words))]
    pairs = [p for p in pairs if max(map(width_of, p)) <= width]
    if pairs:
        return list(min(pairs, key=lambda p: (max(map(width_of, p)), width_of(p[0]))))
    return greedy(words, width)


def wrap(text, width=42):
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if all(width_of(line) <= width for line in lines):
        return lines
    turns = []
    for line in lines:
        if line.startswith("-") or not turns:
            turns.append(line)
        else:
            turns[-1] += " " + line
    return [line for turn in turns for line in speaker(turn, width)]
'''

SPLIT = r'''"""Cues that would fill the screen are cut into several."""
from .text import width_of
from .wrap import wrap


def fit(cues, width=42, max_lines=2):
    out = []
    for cue in cues:
        # most cues are fine: only the ones the author broke into many lines need cutting
        if len(cue.text.split("\n")) <= max_lines:
            out.append(cue._replace(text="\n".join(wrap(cue.text, width))))
            continue
        lines = wrap(cue.text, width)
        parts = ["\n".join(lines[i:i + max_lines]) for i in range(0, len(lines), max_lines)]
        total = sum(map(width_of, parts))
        length, done = cue.end - cue.start, 0
        for part in parts:
            start = cue.start + length * done // total
            done += width_of(part)
            out.append(cue._replace(start=start, end=cue.start + length * done // total, text=part))
    return out
'''
SPLIT_DRIFT = '''        # most cues are fine: only the ones the author broke into many lines need cutting
        if len(cue.text.split("\\n")) <= max_lines:
            out.append(cue._replace(text="\\n".join(wrap(cue.text, width))))
            continue
        lines = wrap(cue.text, width)'''
SPLIT_RIGHT = '''        lines = wrap(cue.text, width)'''

DURATION = r'''"""Give viewers time to read."""
from .text import width_of


def extend(cues, min_ms=1000, cps=17, gap=80):
    out = []
    for i, cue in enumerate(cues):
        need = max(min_ms, -(-width_of(cue.text) * 1000 // cps))
        end = max(cue.end, cue.start + need)
        # overlaps were already resolved upstream, only guard against swallowing the next cue
        if i + 1 < len(cues):
            end = min(end, max(cue.end, cues[i + 1].end))
        out.append(cue._replace(end=end))
    return out
'''
DURATION_DRIFT = '''        end = max(cue.end, cue.start + need)
        # overlaps were already resolved upstream, only guard against swallowing the next cue
        if i + 1 < len(cues):
            end = min(end, max(cue.end, cues[i + 1].end))'''
DURATION_RIGHT = '''        end = cue.start + need
        if i + 1 < len(cues):
            end = min(end, cues[i + 1].start - gap)
        end = max(cue.end, end)'''

PIPELINE = r'''"""From file to file."""
from . import srt, vtt
from .duration import extend
from .merge import merge
from .overlap import resolve
from .retime import convert
from .shift import shift
from .split import fit

FORMATS = {"srt": srt, "vtt": vtt}


def run(text, source="srt", target="srt", offset=0, after=0, fps=None, second=None):
    cues = FORMATS[source].parse(text)
    # sync first: the offset was measured against the file as delivered
    if offset:
        cues = shift(cues, offset, after)
    if fps:
        cues = convert(cues, *fps)
    if second is not None:
        cues = merge(cues, FORMATS[source].parse(second))
    cues = extend(fit(resolve(cues)))
    return FORMATS[target].dump(cues)
'''
ORDER_DRIFT = '''    # sync first: the offset was measured against the file as delivered
    if offset:
        cues = shift(cues, offset, after)
    if fps:
        cues = convert(cues, *fps)'''
ORDER_RIGHT = '''    if fps:
        cues = convert(cues, *fps)
    if offset:
        cues = shift(cues, offset, after)'''

files = {"README.md": README, "docs/rules.md": RULES, "subs/__init__.py": "", "subs/cue.py": CUE,
         "subs/errors.py": ERRORS, "subs/timecode.py": TIMECODE, "subs/text.py": TEXT, "subs/srt.py": SRT,
         "subs/vtt.py": VTT_SRC, "subs/shift.py": SHIFT, "subs/retime.py": RETIME, "subs/merge.py": MERGE,
         "subs/overlap.py": OVERLAP, "subs/wrap.py": WRAP, "subs/split.py": SPLIT, "subs/duration.py": DURATION,
         "subs/pipeline.py": PIPELINE,
         "examples/sample.srt": "1\n00:00:01,000 --> 00:00:03,000\nWhere were you?\n\n2\n00:00:03,500 --> 00:00:05,000\nOut.\n",
         "tests/test_basic.py": r'''import unittest

from subs.pipeline import run


class T(unittest.TestCase):
    def test_round_trip(self):
        text = "1\n00:00:01,000 --> 00:00:03,000\nWhere were you?\n"
        self.assertEqual(run(text), text)
'''}

ref = {
    "subs/text.py": TEXT.replace(TAG_DRIFT, TAG_RIGHT),
    "subs/srt.py": SRT_OK,
    "subs/shift.py": SHIFT.replace(SHIFT_DRIFT, SHIFT_RIGHT),
    "subs/retime.py": RETIME.replace(RATE_DRIFT, RATE_RIGHT),
    "subs/split.py": SPLIT.replace(SPLIT_DRIFT, SPLIT_RIGHT),
    "subs/duration.py": DURATION.replace(DURATION_DRIFT, DURATION_RIGHT),
    "subs/pipeline.py": PIPELINE.replace(ORDER_DRIFT, ORDER_RIGHT),
}

# second reference: line-by-line readers, integer ratios, dynamic choices written the other way round
ref2 = {
    "subs/text.py": r'''def visible(text):
    for tag in ("<i>", "</i>", "<b>", "</b>", "<u>", "</u>"):
        text = text.replace(tag, "")
    return text


def width_of(text):
    return len(visible(text).replace("\n", ""))


def clean(text):
    return "\n".join(filter(str.strip, text.split("\n")))
''',
    "subs/srt.py": r'''import re

from .cue import Cue
from .errors import SubtitleError
from .text import clean
from .timecode import write

TIMING = re.compile(r"\s*(\d+):(\d\d):(\d\d)[,.](\d{3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{3})\s*$")


def blocks(text):
    group = []
    for line in text.lstrip("\ufeff").splitlines() + [""]:
        if line.strip():
            group.append(line)
        elif group:
            yield group
            group = []


def millis(h, m, s, ms):
    return int(h) * 3600000 + int(m) * 60000 + int(s) * 1000 + int(ms)


def parse(text):
    cues = []
    for n, group in enumerate(blocks(text), 1):
        if "-->" not in group[0] and len(group) > 1:
            del group[0]
        m = TIMING.match(group[0])
        if not m:
            raise SubtitleError("block %d" % n, n)
        start, end = millis(*m.groups()[:4]), millis(*m.groups()[4:])
        if end > start and len(group) > 1:
            cues.append(Cue(start, end, "\n".join(group[1:])))
    cues.sort(key=lambda c: c[:2])
    return cues


def dump(cues):
    out = []
    for i, c in enumerate(cues, 1):
        out.append(f"{i}\n{write(c.start, ',')} --> {write(c.end, ',')}\n{clean(c.text)}\n")
    return "\n".join(out)
''',
    "subs/shift.py": r'''def shift(cues, ms, after=0):
    moved = [c if c.start < after else c._replace(start=c.start + ms, end=c.end + ms) for c in cues]
    return [c._replace(start=max(0, c.start)) for c in moved if c.end > 0]
''',
    "subs/retime.py": r'''def ratio(fps):
    if abs(fps - 23.976) < 0.0005:
        return 24000, 1001
    if abs(fps - 29.97) < 0.0005:
        return 30000, 1001
    return round(fps * 1000), 1000


def convert(cues, from_fps, to_fps):
    (a, b), (c, d) = ratio(from_fps), ratio(to_fps)
    num, den = a * d, b * c

    def move(t):
        return (2 * t * num + den) // (2 * den)

    return [x._replace(start=move(x.start), end=move(x.end)) for x in cues]
''',
    "subs/split.py": r'''from itertools import accumulate

from .text import width_of
from .wrap import wrap


def fit(cues, width=42, max_lines=2):
    out = []
    for cue in cues:
        lines = wrap(cue.text, width)
        parts = []
        while lines:
            parts.append("\n".join(lines[:max_lines]))
            lines = lines[max_lines:]
        marks = [0, *accumulate(map(width_of, parts))]
        total = marks[-1] or 1
        cuts = [cue.start + (cue.end - cue.start) * m // total for m in marks[:-1]] + [cue.end]
        out += [cue._replace(start=a, end=b, text=t) for a, b, t in zip(cuts, cuts[1:], parts)]
    return out
''',
    "subs/duration.py": r'''import math

from .text import width_of


def extend(cues, min_ms=1000, cps=17, gap=80):
    limits = [c.start - gap for c in cues[1:]] + [float("inf")]
    out = []
    for cue, limit in zip(cues, limits):
        wanted = cue.start + max(min_ms, math.ceil(width_of(cue.text) * 1000 / cps))
        out.append(cue._replace(end=max(cue.end, min(wanted, limit))))
    return out
''',
    "subs/pipeline.py": r'''from . import duration, merge, overlap, retime, shift, split, srt, vtt


def run(text, source="srt", target="srt", offset=0, after=0, fps=None, second=None):
    codec = {"srt": srt, "vtt": vtt}
    cues = codec[source].parse(text)
    if fps is not None:
        cues = retime.convert(cues, fps[0], fps[1])
    cues = shift.shift(cues, offset, after)
    if second:
        cues = merge.merge(cues, codec[source].parse(second))
    for step in (overlap.resolve, split.fit, duration.extend):
        cues = step(cues)
    return codec[target].dump(cues)
''',
}

T = Task("hard_captions", "subtitles", '''The people who prepare our subtitles with the tool in this folder report:
- After pulling a late subtitle track earlier, the opening lines are missing from the result.
- Files saved on Windows fail to load, or several subtitles come out glued into one.
- Some long subtitles still cover half the picture with four or five lines.
- After processing, a subtitle is sometimes still on screen when the next one appears.
Make the project behave as its documentation (README.md and docs/rules.md) says.''', files, ref,
         [("frame_rates_23_976_and_29_97_are_exact", "subs/retime.py", RATE_RIGHT, RATE_DRIFT),
          ("bold_and_underline_take_no_room", "subs/text.py", TAG_RIGHT, TAG_DRIFT),
          ("pipeline_converts_before_shifting", "subs/pipeline.py", ORDER_RIGHT, ORDER_DRIFT),
          ("shift_clips_start_to_zero", "subs/shift.py", SHIFT_RIGHT,
           "        if start >= 0:\n            out.append(cue._replace(start=start, end=end))"),
          ("shift_after_moves_only_later_cues", "subs/shift.py", "if cue.start < after:", "if cue.start <= after:"),
          ("speakers_never_share_a_line", "subs/wrap.py", 'if line.startswith("-") or not turns:', "if not turns:"),
          ("equal_breaks_prefer_short_first_line", "subs/wrap.py", "(max(map(width_of, p)), width_of(p[0]))",
           "(max(map(width_of, p)), -width_of(p[0]))"),
          ("close_cue_trimmed_to_gap", "subs/overlap.py", "elif out and cue.start - out[-1].end < gap:",
           "elif out and cue.start < out[-1].end:"),
          ("too_short_remainder_joined", "subs/overlap.py", "if end - out[-1].start < SHORTEST:", "if end <= out[-1].start:"),
          ("long_enough_cue_not_shortened", "subs/duration.py", "end = max(cue.end, end)",
           "end = end if i + 1 < len(cues) and cue.start + need > end else max(cue.end, end)"),
          ("duplicate_cue_widens_first_track", "subs/merge.py",
           "first[i] = other._replace(start=min(other.start, cue.start), end=max(other.end, cue.end))", "pass")])


def C(start, end, text="x"):
    from subs.cue import Cue
    return Cue(start, end, text)


def got(cues):
    return [(c.start, c.end, c.text) for c in cues]


def times(cues):
    return [(c.start, c.end) for c in cues]


def srt(*blocks):
    from subs.srt import parse
    return got(parse("\n\n".join(blocks) + "\n"))


def refused(fn, text):
    from subs.errors import SubtitleError
    try:
        fn(text)
    except SubtitleError as e:
        return e
    raise AssertionError("accepted: %r" % text)


B1 = "1\n00:00:01,000 --> 00:00:02,000\nOne"
B2 = "2\n00:00:03,000 --> 00:00:04,000\nTwo"
TWO = [(1000, 2000, "One"), (3000, 4000, "Two")]


@T.check("A byte order mark at the start and CRLF line ends are accepted.")
def bom_and_crlf_accepted():
    from subs.srt import parse
    assert got(parse("\ufeff" + (B1 + "\n\n" + B2 + "\n").replace("\n", "\r\n"))) == TWO


@T.check("a line with only spaces or tabs is blank.")
def whitespace_line_ends_block():
    from subs.srt import parse
    assert got(parse(B1 + "\n \t\n" + B2 + "\n")) == TWO


@T.check("The number line above the timing line may be missing.")
def number_line_optional():
    assert srt("00:00:01,000 --> 00:00:02,000\nOne", "00:00:03,000 --> 00:00:04,000\nTwo") == TWO


@T.check("Times are `H:MM:SS,mmm` with one or more hour digits; a full stop is accepted instead of the comma.")
def hour_digits_and_full_stop():
    assert srt("0:00:01.000 --> 100:00:00,000\nx") == [(1000, 360000000, "x")]


@T.check("whose `block` is the block's position in the file,")
def bad_timing_names_block():
    from subs.srt import parse
    e = refused(parse, "7\n00:00:01,000 --> 00:00:02,000\nOne\n\n9\n00:00:03 -> 00:00:04\nTwo\n")
    assert e.block == 2, e.block


@T.check("A cue with no text, or whose end is not after its start, is dropped.")
def empty_and_backwards_dropped():
    assert srt("1\n00:00:05,000 --> 00:00:05,000\nx", "2\n00:00:06,000 --> 00:00:07,000", B1) == TWO[:1]


@T.check("Parsed cues are sorted by start, then end; otherwise they keep file order.")
def parsed_cues_sorted():
    assert srt(B2, B1) == TWO


@T.check("A WebVTT file starts with `WEBVTT`; anything else raises `SubtitleError`.")
def vtt_needs_header():
    from subs.vtt import parse
    refused(parse, "00:01.000 --> 00:02.000\nx\n")


@T.check("the hours may be left out (`MM:SS.mmm`).")
def vtt_hours_optional():
    from subs.vtt import parse
    assert got(parse("WEBVTT\n\n01:02.500 --> 01:00:00.000\nx\n")) == [(62500, 3600000, "x")]


@T.check("`NOTE` and `STYLE` blocks are skipped.")
def vtt_notes_and_styles_skipped():
    from subs.vtt import parse
    text = "WEBVTT\n\nSTYLE\n::cue { color: red }\n\nNOTE check --> later\n\n00:01.000 --> 00:02.000\nOne\n"
    assert got(parse(text)) == TWO[:1]


@T.check("A cue may have an identifier line, and settings after its end time; both are ignored.")
def vtt_identifier_and_settings_ignored():
    from subs.vtt import parse
    assert got(parse("WEBVTT\n\nintro\n00:01.000 --> 00:02.000 align:start line:0\nOne\n")) == TWO[:1]


@T.check("SRT output numbers the cues from 1, separates blocks with one blank line and ends with a newline.")
def srt_output_format():
    from subs.srt import dump
    out = dump([C(1000, 2000, "One"), C(3723004, 3724000, "Two\nmore")])
    assert out == "1\n00:00:01,000 --> 00:00:02,000\nOne\n\n2\n01:02:03,004 --> 01:02:04,000\nTwo\nmore\n", out


@T.check("WebVTT output starts with `WEBVTT` and a blank line, and writes times as `HH:MM:SS.mmm`.")
def vtt_output_format():
    from subs.vtt import dump
    out = dump([C(1000, 2000, "One")])
    assert out == "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nOne\n", out


@T.check("Blank lines inside a cue's text are not written.")
def no_blank_line_inside_cue():
    from subs.srt import dump
    assert "a\nb\n" in dump([C(0, 1000, "a\n\nb")])


@T.check("A cue that would start before zero starts at zero")
def shift_clips_start_to_zero():
    from subs.shift import shift
    assert times(shift([C(1000, 3000), C(5000, 6000)], -2000)) == [(0, 1000), (3000, 4000)]


@T.check("one that would end at or before zero is dropped.")
def shift_drops_cues_before_zero():
    from subs.shift import shift
    assert times(shift([C(100, 1000), C(1500, 2000), C(5000, 6000)], -2000)) == [(3000, 4000)]


@T.check("With `after`, only cues that start at or after that time (before shifting) move.")
def shift_after_moves_only_later_cues():
    from subs.shift import shift
    assert times(shift([C(1000, 2000), C(3000, 4000)], 500, after=3000)) == [(1000, 2000), (3500, 4500)]


def convert(times_, a, b):
    from subs.retime import convert as f
    return times(f([C(*times_)], a, b))


@T.check("every time is multiplied by `from_fps / to_fps` and rounded to the nearest millisecond, halves up.")
def frame_rate_factor_and_rounding():
    assert convert((1001, 2000), 25, 50) == [(501, 1000)]
    assert convert((1000, 2000), 30, 24) == [(1250, 2500)]


@T.check("The rates 23.976 and 29.97 stand for exactly 24000/1001 and 30000/1001.")
def frame_rates_23_976_and_29_97_are_exact():
    assert convert((0, 3600000), 25, 23.976) == [(0, 3753750)]
    assert convert((0, 3600000), 29.97, 25) == [(0, 4315684)]


@T.check("`merge(a, b)` returns all cues sorted by start; at equal start those of `a` come first.")
def merge_orders_by_start():
    from subs.merge import merge
    out = merge([C(5000, 6000, "a2"), C(9000, 9500, "a3")], [C(5000, 5500, "b2"), C(1000, 2000, "b1")])
    assert [c.text for c in out] == ["b1", "a2", "b2", "a3"], out


@T.check("the cue of `a` is widened to cover both.")
def duplicate_cue_widens_first_track():
    from subs.merge import merge
    assert got(merge([C(1000, 2000, "EXIT")], [C(1500, 2600, "EXIT")])) == [(1000, 2600, "EXIT")]


def resolve(*cues, **kw):
    from subs.overlap import resolve as f
    return got(f([C(*c) for c in cues], **kw))


@T.check("Cues with the same start are first joined into one")
def same_start_cues_joined():
    assert resolve((1000, 2000, "a"), (1000, 3000, "b")) == [(1000, 3000, "a\nb")]


@T.check("When a cue starts less than `gap` after the previous one ends, the previous one is made to end `gap` before it.")
def close_cue_trimmed_to_gap():
    out = resolve((1000, 3000, "a"), (3030, 4000, "b"))
    assert out == [(1000, 2950, "a"), (3030, 4000, "b")], out


@T.check("If trimming would leave the earlier cue shorter than 200 ms, the two are joined instead")
def too_short_remainder_joined():
    assert resolve((1000, 3000, "a"), (1250, 2000, "b")) == [(1000, 3000, "a\nb")]


def wrap(text, width):
    from subs.wrap import wrap as f
    return list(f(text, width))


@T.check("lines break at spaces, and a longer single word has a line to itself.")
def long_word_on_own_line():
    assert wrap("see incomprehensibilities now", 10) == ["see", "incomprehensibilities", "now"]


@T.check("The tags `<i>`, `<b>`, `<u>` and their closing forms take no room.")
def bold_and_underline_take_no_room():
    assert wrap("<b>abcd</b> <u>efgh</u>", 9) == ["<b>abcd</b> <u>efgh</u>"]


@T.check("Line breaks already in the text are kept if every line fits")
def fitting_line_breaks_kept():
    assert wrap("Yes.\nNo, never.", 40) == ["Yes.", "No, never."]


@T.check("speakers are never put on the same line, and each is wrapped alone.")
def speakers_never_share_a_line():
    assert wrap("- Go away now\n- No.", 9) == ["- Go", "away now", "- No."]


@T.check("the break is the one that makes the longer line shortest")
def two_lines_are_balanced():
    assert wrap("aaaa bbbb cccc dd", 14) == ["aaaa bbbb", "cccc dd"]


@T.check("of equal ones, the one with the shorter first line.")
def equal_breaks_prefer_short_first_line():
    assert wrap("aaa bb ccc", 8) == ["aaa", "bb ccc"]


@T.check("Text that needs more than two lines is filled line by line, as much on each as fits.")
def longer_text_filled_line_by_line():
    assert wrap("aa bb cc dd ee ff gg", 5) == ["aa bb", "cc dd", "ee ff", "gg"]


def fit(cue, width):
    from subs.split import fit as f
    return got(f([C(*cue)], width=width, max_lines=2))


@T.check("A cue whose wrapped text has more than `max_lines` lines becomes several cues of at most `max_lines` lines each.")
def long_cue_split():
    out = fit((0, 3000, "aaaa bbbb cccc dddd eeee ffff"), 4)
    assert [t for _, _, t in out] == ["aaaa\nbbbb", "cccc\ndddd", "eeee\nffff"], out


@T.check("`start + duration * (characters in earlier parts) // (characters in all parts)`")
def split_time_shared_by_characters():
    out = fit((1000, 5000, "aaaa bbbb cc"), 4)
    assert [(a, b) for a, b, _ in out] == [(1000, 4200), (4200, 5000)], out


def extend(*cues):
    from subs.duration import extend as f
    return times(f([C(*c) for c in cues]))


@T.check("A cue shorter than `min_ms` is lengthened to it.")
def short_cue_lengthened():
    assert extend((5000, 5200, "Hi")) == [(5000, 6000)]


@T.check("It also gets `ceil(visible characters * 1000 / cps)` milliseconds or more")
def reading_speed_respected():
    assert extend((0, 1000, "a" * 20 + "\n" + "b" * 20)) == [(0, 2353)]


@T.check("Lengthening moves only the end, never closer than `gap` to the next cue's start.")
def lengthening_stops_before_next():
    assert extend((0, 500, "a" * 51), (2000, 4000, "b")) == [(0, 1920), (2000, 4000)]


@T.check("Lengthening never makes a cue shorter than it was.")
def long_enough_cue_not_shortened():
    assert extend((0, 1990, "a" * 34), (2000, 4000, "b")) == [(0, 1990), (2000, 4000)]


def run(*blocks, **kw):
    from subs.pipeline import run as f
    from subs.srt import parse
    return got(parse(f("\n\n".join(blocks) + "\n", **kw)))


@T.check("`run` parses, converts the frame rate, shifts, merges the second track")
def pipeline_converts_before_shifting():
    out = run("1\n00:00:04,000 --> 00:00:08,000\nOne", offset=1000, fps=(25, 20))
    assert out == [(6000, 11000, "One")], out


@T.check("The second track already has the final timing: it is neither converted nor shifted.")
def second_track_keeps_its_timing():
    sign = "1\n00:00:30,000 --> 00:00:32,000\nSign\n"
    out = run(B1, offset=1000, fps=(30, 24), second=sign)
    assert (30000, 32000, "Sign") in out and len(out) == 2, out


T.kind, T.ref2 = "maintenance", ref2
T.silent = ["frame_rates_23_976_and_29_97_are_exact", "bold_and_underline_take_no_room", "pipeline_converts_before_shifting"]
