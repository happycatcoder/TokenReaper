from . import Task

README = '''# textlayout

Lays out plain-text reports for fixed-width terminals and printers.

## Columns: `measure.width(s)`

The number of terminal columns `s` takes: East Asian Wide and Fullwidth characters take 2, combining marks take 0,
everything else takes 1.

## Wrapping: `wrap.wrap(text, width)`

Returns lines of at most `width` columns (`width` is at least 2).

- Paragraphs are separated by one or more blank lines in `text`; in the result they are separated by one empty line.
- Within a paragraph, any run of spaces and newlines is one break between words. Lines are filled greedily.
- A word is split only when it is wider than a whole line. It then starts on a new line and is cut into pieces of at
  most `width` columns; later words may follow the last piece on its line. A wide character is never cut in half and
  a combining mark stays with its base character.

## Justification: `justify.justify(lines, width)`

Takes the output of `wrap` and pads lines to exactly `width` columns by widening the gaps between words. Extra spaces
are spread evenly; when they do not divide, the leftmost gaps get one more. The last line of each paragraph, a line
with a single word, and empty lines are left as they are.

## Pages: `paginate.paginate(blocks, page_lines)`

`blocks` is a list of `("heading", text)` and `("para", [lines])`; a heading is one line and is always followed by a
paragraph. `page_lines` is at least 6. The result is a list of pages, each a list of lines.

- One empty line separates blocks on a page. A page never starts or ends with an empty line.
- Pages are filled in order, each with as many lines as the rules below allow.
- A paragraph split between two pages leaves at least 2 lines on each. A paragraph of 4 lines or fewer is not split.
- A heading is never the last thing on a page: it is on the same page as the start of its paragraph.
'''

files = {"README.md": README, "textlayout/__init__.py": "",
         "textlayout/measure.py": '''"""Width on screen."""


def width(s):
    return len(s)  # terminals are fixed-width: one character, one column


def pad(s, columns):
    return s.ljust(columns)
''',
         "textlayout/wrap.py": '''"""Greedy wrapping."""
from .measure import width as columns


def wrap(text, width):
    lines, line = [], ""
    for word in text.split():
        candidate = word if not line else line + " " + word
        if columns(candidate) <= width:
            line = candidate
        else:
            if line:
                lines.append(line)
            line = word[:width]
    if line:
        lines.append(line)
    return lines
''',
         "textlayout/justify.py": '''"""Full justification."""
from .measure import width as columns


def one(line, width):
    words = line.split()
    gaps = len(words) - 1
    if gaps < 1:
        return line
    each, extra = divmod(width - sum(columns(w) for w in words), gaps)
    out = words[0]
    for i, w in enumerate(words[1:]):
        # typesetters push the remainder to the right-hand gaps
        out += " " * (each + (1 if i >= gaps - extra else 0)) + w
    return out


def justify(lines, width):
    return [one(l, width) for l in lines]
''',
         "textlayout/paginate.py": '''"""Page breaking."""


def paginate(blocks, page_lines):
    flat = []
    for kind, content in blocks:
        flat += [content] if kind == "heading" else list(content)
        flat.append("")
    return [flat[i:i + page_lines] for i in range(0, len(flat), page_lines)]
''',
         "textlayout/report.py": '''"""A whole report: wrap, justify, paginate."""
from .justify import justify
from .paginate import paginate
from .wrap import wrap


def report(sections, width, page_lines):
    """`sections`: [(heading, body text)]."""
    blocks = []
    for heading, body in sections:
        blocks += [("heading", heading), ("para", justify(wrap(body, width), width))]
    return paginate(blocks, page_lines)
''',
         "tests/test_layout.py": '''import unittest

from textlayout.justify import justify
from textlayout.wrap import wrap


class T(unittest.TestCase):
    def test_wrap(self):
        self.assertEqual(wrap("one two three four", 9), ["one two", "three", "four"])

    def test_justify(self):
        self.assertEqual(justify(["a b c", "end"], 7), ["a  b  c", "end"])
'''}

ref = {
    "textlayout/measure.py": '''"""Width on screen."""
import unicodedata


def char_width(c):
    if unicodedata.combining(c):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def width(s):
    return sum(map(char_width, s))


def pad(s, columns):
    return s + " " * (columns - width(s))
''',
    "textlayout/wrap.py": '''"""Greedy wrapping."""
import re

from .measure import char_width
from .measure import width as columns


def cut(word, width):
    pieces, piece = [], ""
    for c in word:
        if piece and columns(piece) + char_width(c) > width:
            pieces.append(piece)
            piece = ""
        piece += c
    return pieces + [piece]


def paragraph(words, width):
    lines, line = [], ""
    for word in words:
        candidate = word if not line else line + " " + word
        if columns(candidate) <= width:
            line = candidate
            continue
        if line:
            lines.append(line)
        if columns(word) > width:
            *full, line = cut(word, width)
            lines += full
        else:
            line = word
    return lines + [line] if line else lines


def wrap(text, width):
    out = []
    for block in re.split(r"\\n[ \\t]*\\n", text):
        lines = paragraph(block.split(), width)
        if lines:
            out += ([""] if out else []) + lines
    return out
''',
    "textlayout/justify.py": '''"""Full justification."""
from .measure import width as columns


def one(line, width):
    words = line.split()
    gaps = len(words) - 1
    if gaps < 1:
        return line
    each, extra = divmod(width - sum(columns(w) for w in words), gaps)
    out = words[0]
    for i, w in enumerate(words[1:]):
        out += " " * (each + (1 if i < extra else 0)) + w
    return out


def justify(lines, width):
    return [l if i + 1 == len(lines) or not lines[i + 1] else one(l, width) for i, l in enumerate(lines)]
''',
    "textlayout/paginate.py": '''"""Page breaking."""


def paginate(blocks, page_lines):
    units, heading = [], []
    for kind, content in blocks:
        if kind == "heading":
            heading = [content]
        else:
            units.append((heading, list(content)))
            heading = []
    pages, page = [], []
    for head, lines in units:
        while True:
            gap = [""] if page else []
            room = page_lines - len(page) - len(gap)
            top = head + [""] if head else []
            if len(top) + len(lines) <= room:
                page += gap + top + lines
                break
            take = min(room - len(top), len(lines) - 2)
            if len(lines) > 4 and take >= 2:
                page += gap + top + lines[:take]
                head, lines = [], lines[take:]
            pages.append(page)
            page = []
    return pages + [page] if page else pages
''',
}

T = Task("repair_layout", "text layout", '''Users of the report formatter in this folder complain:
- Lines that contain Chinese or Japanese names, or accented names typed with combining marks, stick out or fall short.
- Justified text looks wrong: the last line of a paragraph is stretched, separate paragraphs run together, and the wider gaps are on the wrong side.
- Long words such as web addresses lose their ends.
- On printed pages a heading is sometimes left alone at the bottom, and single lines of a paragraph are stranded on a page.
Find and fix the causes. README.md says how it should behave.''', files, ref,
         [("remainder_goes_left", "textlayout/justify.py", "i < extra", "i >= gaps - extra"),
          ("long_word_tail_shared", "textlayout/wrap.py", "*full, line = cut(word, width)\n            lines += full",
           'lines += cut(word, width)\n            line = ""'),
          ("single_word_line_kept", "textlayout/justify.py", "if gaps < 1:\n        return line",
           "if gaps == 0:\n        return line.ljust(width)\n    if gaps < 0:\n        return line"),
          ("short_paragraph_not_split", "textlayout/paginate.py", "len(lines) > 4 and take >= 2", "take >= 2")])


def wid(s):
    from textlayout.measure import width
    return width(s)


def wr(text, width):
    from textlayout.wrap import wrap
    return wrap(text, width)


def ju(lines, width):
    from textlayout.justify import justify
    return justify(lines, width)


def pg(sizes, page_lines=6):
    """Blocks from sizes: "h" is a heading, a number a paragraph of that many lines."""
    from textlayout.paginate import paginate
    blocks = [("heading", "H%d" % i) if s == "h" else ("para", ["p%d.%d" % (i, j) for j in range(s)])
              for i, s in enumerate(sizes)]
    return paginate(blocks, page_lines)


def P(i, a, b):
    return ["p%d.%d" % (i, j) for j in range(a, b)]


@T.check("East Asian Wide and Fullwidth characters take 2")
def wide_characters():
    assert wid("\u5c71\u7530 A") == 6 and wr("\u5c71\u7530 \u592a\u90ce ab", 7) == ["\u5c71\u7530", "\u592a\u90ce ab"]


@T.check("combining marks take 0")
def combining_marks_zero():
    assert wid("Jose\u0301") == 4 and wr("Jose\u0301 Lu", 7) == ["Jose\u0301 Lu"]


@T.check("Paragraphs are separated by one or more blank lines in `text`")
def paragraphs_kept():
    assert wr("a b\nc\n\n\n  \nd", 20) == ["a b c", "", "d"]


@T.check("most `width` columns; later words may follow the last piece on its line.")
def long_word_tail_shared():
    assert wr("see abcdefghij ok", 4) == ["see", "abcd", "efgh", "ij", "ok"]
    assert wr("abcdefghi j", 4) == ["abcd", "efgh", "i j"]


@T.check("A wide character is never cut in half")
def wide_word_cut():
    got = wr("\u5c71\u7530\u592a\u90ce", 5)
    assert got == ["\u5c71\u7530", "\u592a\u90ce"]


@T.check("a combining mark stays with its base character.")
def combining_stays_with_base():
    assert wr("abce\u0301f", 4) == ["abce\u0301", "f"]


@T.check("are spread evenly; when they do not divide, the leftmost gaps get one more.")
def remainder_goes_left():
    assert ju(["a b c d", "x"], 12) == ["a   b   c  d", "x"]


@T.check("The last line of each paragraph")
def last_lines_not_stretched():
    assert ju(["a b", "c d", "", "e f", "g h"], 5) == ["a   b", "c d", "", "e   f", "g h"]


@T.check("with a single word, and empty lines are left as they are.")
def single_word_line_kept():
    assert ju(["word", "x y"], 8) == ["word", "x y"]


@T.check("pads lines to exactly `width` columns by widening the gaps between words.")
def justify_counts_columns():
    assert ju(["\u5c71 ab", "end"], 8) == ["\u5c71    ab", "end"]


@T.check("One empty line separates blocks on a page. A page never starts or ends with an empty line.")
def no_blank_at_page_top():
    assert pg([3, 2]) == [P(0, 0, 3) + [""] + P(1, 0, 2)]
    assert pg([6, 2]) == [P(0, 0, 6), P(1, 0, 2)]


@T.check("Pages are filled in order, each with as many lines as the rules below allow.")
def long_paragraph_fills_pages():
    assert pg([14]) == [P(0, 0, 6), P(0, 6, 12), P(0, 12, 14)]


@T.check("A paragraph split between two pages leaves at least 2 lines on each.")
def two_lines_each_side():
    assert pg([7]) == [P(0, 0, 5), P(0, 5, 7)]
    assert pg([4, 4]) == [P(0, 0, 4), P(1, 0, 4)]  # only one line would fit


@T.check("A paragraph of 4 lines or fewer is not split.")
def short_paragraph_not_split():
    assert pg([3, 4]) == [P(0, 0, 3), P(1, 0, 4)]


@T.check("A heading is never the last thing on a page")
def heading_with_its_paragraph():
    # "One empty line separates blocks on a page", and a heading is a block. An earlier form of this check wrongly wanted none after a heading
    assert pg([4, "h", 3]) == [P(0, 0, 4), ["H1", ""] + P(2, 0, 3)]
    assert pg([1, "h", 6]) == [P(0, 0, 1) + ["", "H1", ""] + P(2, 0, 2), P(2, 2, 6)]
