"""Three features and two changes across a package."""
import contextlib
import io
import tempfile
import warnings
from pathlib import Path

from . import TASKS, Task, done

END = "\n\nFollow AGENTS.md."


def raises(kind, f, *a, **k):
    try:
        f(*a, **k)
    except kind as e:
        return e
    raise AssertionError("no error: %r %r" % (a, k))


def task(kind, name, *a, **k):
    TASKS[name] = Task(name, kind, *a, **k)


# big_fields
FIELDS = """Add a check of the header to `kit.csv.DictReader`: a new keyword-only argument `required`.

- `required` is an iterable of column names the input must have; a plain string means that one column. Without it, or with none, nothing changes.
- If any of them is not among the reader's field names, reading the first row or the attribute `fieldnames`, whichever comes first, raises
  the new error `kit.errors.MissingColumns`, and so does every later read. Making the reader never raises it.
- The check applies to field names from the first row and to those given as `fieldnames` alike.
- The error's attribute `missing` is the list of the missing names in the order of `required`, each once. Its message contains each of them.
- An input without any row has no columns, so all of `required` are missing.
- Names are compared exactly: case and spaces count.""" + END


def reader(text, *a, **k):
    from kit import csv
    return csv.DictReader(io.StringIO(text), *a, **k)


def missing():
    from kit import errors
    return errors.MissingColumns


def f_ok():
    assert list(reader("a,b\n1,2\n", required=["b", "a"])) == [{"a": "1", "b": "2"}] and reader("a,b\n", required=("a",)).fieldnames == ["a", "b"]
    assert list(reader("a,b\n1,2\n")) == list(reader("a,b\n1,2\n", required=None)) == list(reader("a,b\n1,2\n", required=[]))
    assert list(reader("")) == list(reader("", required=[])) == [] and reader("", required=[]).fieldnames is None


def f_missing():
    for read in (next, lambda r: r.fieldnames, list):
        e = raises(missing(), read, reader("a,b\n1,2\n", required=iter(["d", "a", "c", "d"])))
        assert e.missing == ["d", "c"] and "d" in str(e) and "c" in str(e)


def f_string():
    assert next(reader("name\nx\n", required="name")) == {"name": "x"}
    assert raises(missing(), next, reader("a\nx\n", required="name")).missing == ["name"]


def f_again():
    r = reader("a\n1\n2\n", required=["b"])
    for _ in range(5):
        raises(missing(), next, r)
    raises(missing(), lambda: r.fieldnames)


def f_given():
    assert raises(missing(), next, reader("1,2\n", ["a", "b"], required=["c"])).missing == ["c"]
    assert list(reader("1,2\n", ["a", "b"], required=["b"])) == [{"a": "1", "b": "2"}]


def f_empty():
    assert raises(missing(), next, reader("", required=["x", "y"])).missing == ["x", "y"]
    assert raises(missing(), lambda: reader("", required=["x"]).fieldnames).missing == ["x"]


def f_exact():
    assert raises(missing(), next, reader("Name, b\n1,2\n", required=["name", "b"])).missing == ["name", "b"]


def f_class():
    from kit import errors
    assert issubclass(errors.MissingColumns, errors.KitError)


FIELDS_API = {"kit.csv": ["DictReader(required)"], "kit.errors": ["MissingColumns"]}
task("feature", "big_fields", "csv shlex textwrap", "csv shlex textwrap", FIELDS, [
    ("csv.py", 'restval=None,\n                 dialect="excel", *args, **kwds):\n', 'restval=None,\n                 dialect="excel", *args, required=None, **kwds):\n'
     "        self._required = [required] if isinstance(required, str) else list(dict.fromkeys(required or ()))\n"),
    ("csv.py", "        self.line_num = self.reader.line_num\n        return self._fieldnames\n", "        self.line_num = self.reader.line_num\n"
     "        missing = [n for n in self._required if n not in (self._fieldnames or ())]\n        if missing:\n"
     "            raise MissingColumns(missing)\n        return self._fieldnames\n"),
    ("csv.py", "        if self.line_num == 0:\n            # Used only for its side effect.\n            self.fieldnames\n",
     "        # Used only for its side effects: it reads the header and checks it.\n        self.fieldnames\n"),
    ("csv.py", "import types\n", "import types\nfrom kit.errors import MissingColumns\n"),
    ("errors.py", '    """Base class of the errors defined here."""\n', '    """Base class of the errors defined here."""\n\n\nclass MissingColumns(KitError):\n'
     '    """The input of a csv.DictReader lacks required columns; `missing` lists them."""\n\n    def __init__(self, missing):\n'
     '        super().__init__("missing columns: " + ", ".join(map(str, missing)))\n        self.missing = missing\n'),
    *done("csv", "`DictReader` takes `required`, the columns the input must have.",
          "import io\nfrom kit import csv, errors\nwith self.assertRaises(errors.MissingColumns):\n    next(csv.DictReader(io.StringIO('a\\n1\\n'), required=['b']))",
          FIELDS_API)],
    [("columns are there, or no check", "Without it, or with none, nothing changes", f_ok), ("missing columns",
    "the list of the missing names in the order of `required`, each once", f_missing),
     ("plain string", "a plain string means that one column", f_string), ("later reads", "and so does every later read", f_again),
     ("given field names", "to those given as `fieldnames` alike", f_given), ("empty input", "An input without any row has no columns", f_empty),
     ("exact names", "Names are compared exactly", f_exact), ("error class", "are subclasses of `KitError`", f_class)], FIELDS_API)


# big_sizes
SIZES = """Sizes with units, such as "10 MB", for log files and configuration files.

- A new module `kit/sizes.py` with `parse_size(value)`, which returns a number of bytes as an int. An int (not a bool) is returned as it is.
- A string is a number, then optionally a unit: digits, optionally a point and more digits. Spaces before, between and after are allowed;
  upper and lower case do not matter.
- Units: B; KB, MB, GB are powers of 1000; KiB, MiB, GiB are powers of 1024. Without a unit the number is in bytes.
- The result must be a whole number of bytes, computed exactly: "1.5 KB" is 1500 and "4.1 GB" is 4100000000, but "1.0005 KB" is an error.
- Anything else (another unit, a sign, an exponent, an empty string, a value of another type) raises the new `kit.errors.SizeError`, which
  is also a `ValueError`.
- `kit.logging.handlers.RotatingFileHandler` accepts for `maxBytes` whatever `parse_size` accepts; its attribute `maxBytes` is the int.
- `kit.configparser` parsers get `getsize(section, option)`, which has the same optional arguments as `getint` and also works on a section
  (`parser["log"].getsize("limit")`).""" + END


def size(v):
    from kit import sizes
    got = sizes.parse_size(v)
    assert type(got) is int
    return got


def size_error():
    from kit import errors
    assert issubclass(errors.SizeError, errors.KitError) and issubclass(errors.SizeError, ValueError)
    return errors.SizeError


def s_units():
    want = {"7": 7, "7 B": 7, "1KB": 1000, "2 mb": 2 * 10 ** 6, "3 GB": 3 * 10 ** 9, "1 KiB": 1024, "2mib": 2 << 20, " 1  GIB ": 1 << 30, "0": 0, "007": 7}
    assert {k: size(k) for k in want} == want and size(12) == 12 and size(0) == 0


def s_exact():
    want = {"1.5 KB": 1500, "4.1 GB": 4100000000, "0.1 GB": 10 ** 8, "1.50 KiB": 1536, "2.0": 2, "9007199254740993 KB": 9007199254740993000, "0.001 KB": 1}
    assert {k: size(k) for k in want} == want
    for v in ("1.0005 KB", "0.5", "0.1 KiB", "1.0000000000000000001 KB"):
        raises(size_error(), size, v)


def s_bad():
    for v in ("", "  ", "KB", "-1", "+1 KB", "1e3", "1 TB", "1 K", "1 kbit", "1,5 KB", "1 KB x", "1 2", "1_000", "nan", None, 1.5, True, b"1", [1]):
        raises(size_error(), size, v)


def s_handler():
    import kit.logging.handlers as h
    with tempfile.TemporaryDirectory() as d:
        for v, n in (("1.5 KB", 1500), ("2 KiB", 2048), (99, 99), (0, 0)):
            x = h.RotatingFileHandler(d + "/a.log", maxBytes=v, delay=True)
            assert x.maxBytes == n and type(x.maxBytes) is int
            x.close()
        raises(size_error(), h.RotatingFileHandler, d + "/a.log", maxBytes="many", delay=True)


def s_rolls():
    from kit import logging
    import kit.logging.config as config
    with tempfile.TemporaryDirectory() as d:
        config.dictConfig({"version": 1, "handlers": {"f": {"class": "kit.logging.handlers.RotatingFileHandler", "filename": d + "/a.log",
                                                            "maxBytes": "0.1 KB", "backupCount": 3}}, "loggers": {"rolls": {"handlers": ["f"], "level": "INFO"}}})
        for _ in range(3):
            logging.getLogger("rolls").info("x" * 60)
        logging.shutdown()
        assert sorted(p.name for p in Path(d).iterdir()) == ["a.log", "a.log.1", "a.log.2"]


def s_config():
    from kit import configparser
    c = configparser.ConfigParser()
    c.read_string("[log]\nlimit = 10 MB\nbad = ten\nraw = %(limit)s\n")
    assert c.getsize("log", "limit") == c["log"].getsize("limit") == c.getsize("log", "raw") == 10 ** 7
    assert c.getsize("log", "no", fallback=5) == 5 and c["log"].getsize("no", 6) == 6 and c["log"].getsize("no") is None
    assert c.getsize("log", "limit", vars={"limit": "1 B"}) == 1
    raises(size_error(), c.getsize, "log", "bad")
    raises(size_error(), c.getsize, "log", "raw", raw=True)
    raises(configparser.NoOptionError, c.getsize, "log", "no")


SIZES_API = {"kit.sizes": ["parse_size"], "kit.errors": ["SizeError"], "kit.configparser": ["getsize"]}
task("feature", "big_sizes", "logging configparser", "logging configparser", SIZES, [
    ("sizes.py", "", '''"""Sizes with units."""
import re
from fractions import Fraction
from kit.errors import SizeError

__all__ = ["parse_size"]

UNITS = {"": 1, "b": 1, "kb": 10**3, "mb": 10**6, "gb": 10**9, "kib": 2**10, "mib": 2**20, "gib": 2**30}


def parse_size(value):
    """The bytes in `value`, an int or a string such as "1.5 KB" or "10 MiB"."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    m = isinstance(value, str) and re.fullmatch(r"([0-9]+(?:\\.[0-9]+)?) *([a-z]*)", value.strip().lower())
    if m and m[2] in UNITS:
        size = Fraction(m[1]) * UNITS[m[2]]
        if size.denominator == 1:
            return int(size)
    raise SizeError("not a size in whole bytes: %r" % (value,))
'''),
    ("errors.py", '    """Base class of the errors defined here."""\n', '    """Base class of the errors defined here."""\n\n\nclass SizeError(KitError, ValueError):\n'
     '    """A text is not a size."""\n'),
    ("logging/handlers.py", "        if maxBytes > 0:\n            mode = 'a'\n",
     "        maxBytes = parse_size(maxBytes)\n        if maxBytes > 0:\n            mode = 'a'\n"),
    ("logging/handlers.py", "import copy\n", "import copy\nfrom kit.sizes import parse_size\n"),
    ("configparser.py", "import types\n", "import types\nfrom kit.sizes import parse_size\n"),
    ("configparser.py", "    def getfloat(self, section, option, *,",
     "    def getsize(self, section, option, *, raw=False, vars=None,\n                fallback=_UNSET, **kwargs):\n"
     "        return self._get_conv(section, option, parse_size, raw=raw, vars=vars,\n                              fallback=fallback, **kwargs)\n\n"
     "    def getfloat(self, section, option, *,"),
    ("docs/api.md", "# Public names\n", "# Public names\n\n## kit.sizes\n\n- `parse_size`\n"),
    *done("sizes", "new module; `RotatingFileHandler` and `configparser` take sizes such as \"10 MB\".",
          "from kit import sizes\nself.assertEqual(sizes.parse_size('1.5 KB'), 1500)", {"kit.errors": ["SizeError"], "kit.configparser": ["ConfigParser.getsize"]})],
    [("units", "KB, MB, GB are powers of 1000; KiB, MiB, GiB are powers of 1024", s_units), ("exact", "a whole number of bytes, computed exactly", s_exact),
     ("refused", "Anything else (another unit, a sign, an exponent, an empty string, a value of another type) raises", s_bad),
     ("RotatingFileHandler", "accepts for `maxBytes` whatever `parse_size` accepts", s_handler), ("log files roll over",
      "accepts for `maxBytes` whatever `parse_size` accepts", s_rolls),
     ("getsize", "has the same optional arguments as `getint` and also works on a section", s_config)], SIZES_API)


# big_mailfind
FIND = """Search a mailbox by a header, for example `box.find("Subject", "invoice")`.

- `kit.mailbox.Mailbox` gets `find(name, text)`. It returns an iterator over the keys of the messages with at least one header called `name`
  (case does not matter) whose decoded value contains `text`, in the order of `iterkeys()`. It works on every kind of mailbox, whatever
  `factory` the mailbox was made with.
- Values and `text` are compared without regard to case, by `str.casefold`.
- An empty `text` finds every message that has the header. A message without the header is never found.
- The decoded value comes from a new function `kit.email.header.decoded(value)`, which takes a string or a `Header` and returns a string: encoded
  words (`=?utf-8?q?...?=`) are decoded, white space between two encoded words is dropped, and other text stays as it is.
- In a folded value a line break and the white space after it count as one space.
- Decoding never raises: bytes that are not valid in the named charset become U+FFFD, and an unknown charset is read as ASCII in the same way. If the
  base64 of an encoded word is broken, the value is returned undecoded, only unfolded.
- A message with raw bytes outside ASCII in its headers does not stop the search.""" + END


def dec(v):
    from kit.email import header
    got = header.decoded(v)
    assert type(got) is str
    return got


def m_decode():
    assert dec("=?utf-8?q?Gr=C3=BC=C3=9Fe?= an alle") == "Grüße an alle" and dec("plain text") == "plain text" and dec("") == ""
    assert dec("Re: =?utf-8?b?w7xiZXI=?= =?iso-8859-1?q?_=E4rger?= (2)") == "Re: über ärger (2)" and dec("=?UTF-8?Q?a_b?=") == "a b"
    assert dec("Schon übersetzt: 5 €") == "Schon übersetzt: 5 €"


def m_header():
    from kit.email import header
    assert dec(header.Header("Grüße", "utf-8")) == "Grüße" and dec(header.Header("abc")) == "abc"


def m_folded():
    assert dec("one\n two\r\n\t  three") == "one two three" and dec("=?utf-8?q?a?=\n =?utf-8?q?b?=") == "ab" and dec("=?utf-8?q?a?=\n b") == "a b"


def m_never():
    assert dec("=?utf-8?q?a=FFb?= c") == "a\ufffdb c" and dec("=?x-nowhere?q?a=FFb?=") == "a\ufffdb" and dec("=?x-nowhere?q?abc?=") == "abc"
    assert dec("a\n =?utf-8?b?YWJjZ?= =?utf-8?q?x?=") == "a =?utf-8?b?YWJjZ?= =?utf-8?q?x?="


MAILS = [b"Subject: Invoice 1\nTo: a@x\n\ninvoice\n", b"Subject: =?utf-8?q?Gr=C3=BC=C3=9Fe?= und =?utf-8?b?SU5WT0lDRQ==?=\nReceived: one\nReceived: two\n\nx\n",
         b"To: b@x\n\nSubject: invoice\n", b"Subject: caf\xe9 \xff invoice\nTo: c@x\n\nx\n", b"Subject:\nTo: d@x\n\nx\n", b"SUBJECT: a long\n  invoice\n\nx\n"]


def each_box(check, **k):
    from kit import mailbox
    with tempfile.TemporaryDirectory() as d:
        for kind in ("Maildir", "mbox", "MH", "MMDF", "Babyl"):
            box = getattr(mailbox, kind)(d + "/" + kind, **k)
            keys = [box.add(m) for m in MAILS]
            box.flush()

            def find(name, text):
                got = box.find(name, text)
                assert iter(got) is got
                got = list(got)
                assert got == [x for x in box.iterkeys() if x in got], "order"
                return sorted(keys.index(x) for x in got)
            check(find, kind)
            box.close()


def m_find():
    def check(find, kind):
        assert find("Subject", "invoice") == [0, 1, 3, 5], (kind, find("Subject", "invoice"))
        assert find("subject", "GRÜSSE UND") == [1] and find("subject", "nothing") == [] and find("Subject", "long invoice") == [5], kind
        assert find("Received", "two") == [1] and find("received", "one") == [1], kind
    each_box(check)


def m_empty():
    def check(find, kind):
        assert find("Subject", "") == [0, 1, 3, 4, 5] and find("To", "") == [0, 2, 3, 4] and find("Cc", "") == [], kind
    each_box(check)


def m_factory():
    each_box(lambda find, kind: _same(find("Subject", "invoice"), [0, 1, 3, 5]), factory=lambda f: len(f.read()))


def _same(a, b):
    assert a == b, a


FIND_API = {"kit.mailbox": ["find"], "kit.email.header": ["decoded"]}
task("feature", "big_mailfind", "email mailbox mimetypes smtplib", "mailbox email mimetypes smtplib", FIND, [
    ("email/header.py", "    'decode_header',\n", "    'decode_header',\n    'decoded',\n"),
    ("email/header.py", "def make_header(decoded_seq,", '''def decoded(value):
    """The text of a header value (a string or a Header), unfolded and with its encoded words decoded. Never raises."""
    value = re.sub(r"[\\r\\n]+[ \\t]*", " ", str(value))
    try:
        parts = decode_header(value)
    except HeaderParseError:
        return value
    out = []
    for part, charset in parts:
        if isinstance(part, bytes):
            try:
                part = part.decode(charset or "raw-unicode-escape", "replace")
            except (LookupError, UnicodeError):
                part = part.decode("ascii", "replace")
        out.append(part)
    return "".join(out)


def make_header(decoded_seq,'''),
    ("mailbox.py", "    def itervalues(self):\n        \"\"\"Return an iterator over all messages.\"\"\"\n", '''    def find(self, name, text):
        """Iterate over the keys of messages with a header `name` whose decoded value contains `text`, in any case."""
        text = text.casefold()
        for key in self.iterkeys():
            try:
                values = email.message_from_bytes(self.get_bytes(key)).get_all(name, ())
            except KeyError:
                continue
            if any(text in email.header.decoded(value).casefold() for value in values):
                yield key

    def itervalues(self):
        """Return an iterator over all messages."""
'''),
    ("mailbox.py", "import email.message\n", "import email.header\nimport email.message\n"),
    *done("mailbox", "`Mailbox.find` searches the messages by a header; `email.header.decoded` gives a header's text.",
          "from kit.email import header\nself.assertEqual(header.decoded('=?utf-8?q?=C3=BC?= b'), 'ü b')",
          {"kit.mailbox": ["Mailbox.find"], "kit.email.header": ["decoded"]})],
    [("decoded", "are decoded, white space between two encoded words is dropped, and other text stays as it is", m_decode), ("Header objects",
    "takes a string or a `Header`", m_header),
     ("folded", "a line break and the white space after it count as one space", m_folded), ("never raises", "Decoding never raises", m_never),
     ("find", "whose decoded value contains `text`, in the order of `iterkeys()`", m_find), ("empty text",
      "An empty `text` finds every message that has the header", m_empty),
     ("factory", "whatever `factory` the mailbox was made with", m_factory)], FIND_API)


# big_months
MONTHS = """Accept month names wherever `kit.calendar` takes one month as an argument, for example `calendar.monthrange(2028, "February")`.

- This holds for the functions `weekday`, `monthrange`, `monthcalendar`, `month` and `prmonth`, and for every public method of `Calendar`, `TextCalendar`,
  `HTMLCalendar`, `LocaleTextCalendar` and `LocaleHTMLCalendar` that has a month as an argument.
- A name is the full English name or its first three letters, in any case, whatever the current locale is. Results are the same as with the number;
  names in the output are those of the locale, as before.
- Any other string ("Sept", "2", "", " May") raises `IllegalMonthError` with the string as its `month`, `weekday` included.
- Numbers and `Month` members behave as they do now. Arguments that are a count of months (`m` of `formatyear`) and the command line do not change.""" + END
LONG = "January February March April May June July August September October November December".split()


def months():
    for i, n in enumerate(LONG, 1):
        yield from ((i, x) for x in (n, n[:3], n.upper(), n[:3].lower(), n.swapcase()))


def printed(f, *a):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        f(*a)
    return out.getvalue()


def c_functions():
    from kit import calendar as c
    for i, n in months():
        assert c.monthrange(2028, n) == c.monthrange(2028, i) and c.weekday(2028, n, 9) == c.weekday(2028, i, 9), n
        assert c.monthcalendar(2028, n) == c.monthcalendar(2028, i) and c.month(2028, n) == c.month(2028, i), n
        assert printed(c.prmonth, 2028, n) == printed(c.prmonth, 2028, i) != "", n


ITER = "itermonthdates itermonthdays itermonthdays2 itermonthdays3 itermonthdays4 monthdatescalendar monthdays2calendar monthdayscalendar".split()


def c_methods():
    from kit import calendar as c
    for i, n in months():
        for k in ITER:
            assert list(getattr(c.Calendar(6), k)(2028, n)) == list(getattr(c.Calendar(6), k)(2028, i)), (k, n)


def c_formats():
    from kit import calendar as c
    for kind in (c.TextCalendar, c.HTMLCalendar, lambda: c.LocaleTextCalendar(locale="C"), lambda: c.LocaleHTMLCalendar(locale="C")):
        x = kind()
        html = isinstance(x, c.HTMLCalendar)
        for i, n in months():
            assert x.formatmonth(2028, n) == x.formatmonth(2028, i), n
            a = () if html else (30,)
            assert x.formatmonthname(2028, n, *a) == x.formatmonthname(2028, i, *a), n
            assert html or printed(x.prmonth, 2028, n) == printed(x.prmonth, 2028, i), n


def c_bad():
    from kit import calendar as c
    t, h = c.TextCalendar(), c.HTMLCalendar()
    for s in ("Sept", "2", "", " May", "Janu", "foo"):
        for f in (c.monthrange, c.monthcalendar, c.month, c.prmonth, lambda y, m: c.weekday(y, m, 1), t.formatmonth, h.formatmonth, h.formatmonthname,
                  lambda y, m: t.formatmonthname(y, m, 20), *(lambda y, m, k=k: list(getattr(t, k)(y, m)) for k in ITER)):
            assert raises(c.IllegalMonthError, f, 2028, s).month == s


def c_numbers():
    from kit import calendar as c
    assert c.monthrange(2028, c.Month.FEBRUARY) == c.monthrange(2028, 2) == (1, 29)
    for m in (0, 13):
        raises(c.IllegalMonthError, c.monthrange, 2028, m)
        raises(c.IllegalMonthError, c.HTMLCalendar().formatmonthname, 2028, m)
        raises(ValueError, c.weekday, 2028, m, 1)
    assert "December" in c.TextCalendar().formatyear(2028, m=4) and [d for d in c.Calendar().itermonthdays3(2028, 1)][-1][1] == 2


def c_locale():
    from kit import calendar as c
    keep = c.month_name, c.month_abbr
    c.month_name = c.month_abbr = ["", *("m%d" % i for i in range(1, 13))]
    try:
        assert c.monthrange(2028, "May") == c.monthrange(2028, 5) and "m5" in c.month(2028, "May")
        raises(c.IllegalMonthError, c.monthrange, 2028, "m5")
    finally:
        c.month_name, c.month_abbr = keep


task("refactoring", "big_months", "calendar fractions", "calendar fractions", MONTHS, [
    ("calendar.py", "def _validate_month(month):\n    if not 1 <= month <= 12:\n        raise IllegalMonthError(month)\n",
     'def _month(month):\n    """The number of `month`, a number or an English name."""\n    if isinstance(month, str):\n        for m in Month:\n'
     "            if month.upper() in (m.name, m.name[:3]):\n                return m.value\n        raise IllegalMonthError(month)\n    return month\n\n\n"
     "def _validate_month(month):\n    month = _month(month)\n    if not 1 <= month <= 12:\n        raise IllegalMonthError(month)\n    return month\n"),
    ("calendar.py", "    return Day(datetime.date(year, month, day).weekday())", "    return Day(datetime.date(year, _month(month), day).weekday())"),
    ("calendar.py", "    _validate_month(month)\n    day1", "    month = _validate_month(month)\n    day1"),
    ("calendar.py",
     "        day1, ndays = monthrange(year, month)\n        days_before = (day1 - self.firstweekday) % 7\n"
     "        days_after = (self.firstweekday - day1 - ndays) % 7\n        y, m = _prev",
     "        month = _month(month)\n        day1, ndays = monthrange(year, month)\n        days_before = (day1 - self.firstweekday) % 7\n"
     "        days_after = (self.firstweekday - day1 - ndays) % 7\n        y, m = _prev"),
    ("calendar.py", "        _validate_month(themonth)\n\n        s = ", "        themonth = _validate_month(themonth)\n\n        s = "),
    ("calendar.py", "        _validate_month(themonth)\n        if withyear:\n            s = '%s %s' % (m",
     "        themonth = _validate_month(themonth)\n        if withyear:\n            s = '%s %s' % (m"),
    *done("calendar", "months can be given by their English names.", "from kit import calendar\nself.assertEqual(calendar.monthrange(2028, 'feb'), (1, 29))")],
    [("functions", "This holds for the functions `weekday`, `monthrange`, `monthcalendar`, `month` and `prmonth`", c_functions),
     ("methods of Calendar", "every public method of `Calendar`", c_methods), ("text and HTML", "every public method of `Calendar`, `TextCalendar`,", c_formats),
     ("other strings", "raises `IllegalMonthError` with the string as its `month`, `weekday` included", c_bad),
     ("numbers", "Numbers and `Month` members behave as they do now", c_numbers), ("locale", "whatever the current locale is", c_locale)])


# big_rename
RENAME = """Rename two public functions of `kit.textwrap`: `wrap` becomes `wrap_lines`, and `fill` becomes `fill_text`.

The arguments and results stay the same. AGENTS.md says what happens to the old names. The methods `wrap` and `fill` of `TextWrapper` keep their names and give
no warning, and neither does any other function of the package when it wraps text itself, such as the help of `kit.argparse` and `kit.optparse`.""" + END
TEXT = "The quick brown fox jumps over the lazy dog, twice a day. " * 4


def warned(f, *a, **k):
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        return f(*a, **k), w


def r_new():
    from kit import textwrap as t
    for k in ({}, {"width": 30}, {"width": 25, "initial_indent": "* ", "subsequent_indent": "  ", "max_lines": 3}):
        want = t.TextWrapper(**k).wrap(TEXT)
        (lines, w1), (text, w2) = warned(t.wrap_lines, TEXT, **k), warned(t.fill_text, TEXT, **k)
        assert lines == want and text == "\n".join(want) and not w1 and not w2
    assert t.wrap_lines(TEXT, 20) == t.TextWrapper(width=20).wrap(TEXT)


def r_old():
    from kit import textwrap as t
    for old, new in (("wrap", "wrap_lines"), ("fill", "fill_text")):
        for a, k in (((), {}), ((33,), {"initial_indent": "> "}), ((), {"width": 40, "max_lines": 2})):
            got, w = warned(getattr(t, old), TEXT, *a, **k)
            assert got == getattr(t, new)(TEXT, *a, **k) and len(w) == 1 and w[0].category is DeprecationWarning, old
            words = str(w[0].message).replace(",", " ").split()
            assert "kit.textwrap." + old in words and "kit.textwrap." + new in words, words


def r_caller():
    from kit import textwrap as t
    assert [w.filename for f in (t.wrap, t.fill) for w in warned(f, "a")[1]] == [__file__] * 2


def r_quiet():
    from kit import argparse, optparse, textwrap
    p = argparse.ArgumentParser(description=TEXT, epilog=TEXT)
    p.add_argument("--name", help=TEXT)
    q = optparse.OptionParser(description=TEXT, epilog=TEXT)
    q.add_option("--name", help=TEXT)
    for f in (p.format_help, q.format_help, lambda: textwrap.shorten(TEXT, 30), lambda: textwrap.TextWrapper().wrap(TEXT), lambda: textwrap.TextWrapper().fill(TEXT)):
        got, w = warned(f)
        assert got and not w, w


def r_all():
    from kit import textwrap
    assert {"wrap", "fill", "wrap_lines", "fill_text", "dedent", "indent", "shorten", "TextWrapper"} <= set(textwrap.__all__)


RENAME_API = {"kit.textwrap": ["wrap_lines", "fill_text"]}
task("refactoring", "big_rename", "textwrap argparse optparse difflib", "textwrap argparse optparse difflib", RENAME, [
    ("textwrap.py", "'wrap', 'fill', ", "'wrap', 'fill', 'wrap_lines', 'fill_text', "),
    ("textwrap.py", "import re\n", "import re\nfrom kit.compat import renamed\n"),
    ("textwrap.py", "def wrap(text, width=70, **kwargs):\n", 'def wrap(text, width=70, **kwargs):\n    """Old name of wrap_lines()."""\n'
     '    renamed("kit.textwrap.wrap", "kit.textwrap.wrap_lines")\n    return wrap_lines(text, width, **kwargs)\n\ndef wrap_lines(text, width=70, **kwargs):\n'),
    ("textwrap.py", "def fill(text, width=70, **kwargs):\n", 'def fill(text, width=70, **kwargs):\n    """Old name of fill_text()."""\n'
     '    renamed("kit.textwrap.fill", "kit.textwrap.fill_text")\n    return fill_text(text, width, **kwargs)\n\ndef fill_text(text, width=70, **kwargs):\n'),
    ("argparse.py", "textwrap.wrap(", "textwrap.wrap_lines("), ("argparse.py", "textwrap.fill(", "textwrap.fill_text("),
    ("optparse.py", "textwrap.wrap(", "textwrap.wrap_lines("), ("optparse.py", "textwrap.fill(", "textwrap.fill_text("),
    *done("textwrap", "`wrap` is now `wrap_lines` and `fill` is `fill_text`; the old names give a DeprecationWarning.",
          "from kit import textwrap\nself.assertEqual(textwrap.wrap_lines('a b', 1), ['a', 'b'])\n"
          "with self.assertWarns(DeprecationWarning):\n    textwrap.fill('a')", RENAME_API)],
    [("new names", "The arguments and results stay the same", r_new), ("old names", "which calls `kit.compat.renamed` with the old and the new dotted name", r_old),
     ("the caller is named", "Warn the caller of a function", r_caller), ("no warning from the package",
      "neither does any other function of the package when it wraps text itself", r_quiet),
     ("__all__", "The old name stays in `__all__`", r_all)], RENAME_API)
