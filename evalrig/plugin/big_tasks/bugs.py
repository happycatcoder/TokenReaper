"""Seven bugs. Each prompt says what a user sees, never the place; `bug` holds (path, right, wrong)."""
import io
import random
from datetime import datetime, timezone

from . import TASKS, Task, done

END = "\n\nFind the cause in this project and fix it. Follow AGENTS.md."


def bug(name, *a, **k):
    TASKS[name] = Task(name, "bugfix", *a, **k)


# big_ranges: a subsumed network becomes the one that the next is compared with
SAYS = "The result should never contain a network that another one in it covers"


def nets(*names):
    from kit import ipaddress
    return [str(n) for n in ipaddress.collapse_addresses(map(ipaddress.ip_network, names))]


def ranges_example():
    assert nets("10.0.0.0/8", "10.1.0.0/16", "10.4.0.0/16") == ["10.0.0.0/8"]


def ranges_many():
    assert nets("10.0.0.0/8", "10.1.0.0/16", "10.4.0.0/16", "10.9.0.0/24", "10.200.0.0/14", "11.0.0.0/9") == ["10.0.0.0/8", "11.0.0.0/9"]
    assert nets("10.1.2.3/32", "10.4.0.0/16", "10.0.0.0/8", "10.9.9.9/32") == ["10.0.0.0/8"]


def ranges_v6():
    assert nets("2001:db8::/32", "2001:db8:1::/48", "2001:db8:4::/48", "2001:db9::/48") == ["2001:db8::/32", "2001:db9::/48"]


def ranges_random():
    from kit import ipaddress
    r = random.Random(3)
    for _ in range(150):
        given = [(r.randrange(256) >> (32 - p) << (32 - p), p) for p in (r.randrange(25, 33) for _ in range(r.randrange(1, 12)))]
        got = list(ipaddress.collapse_addresses(ipaddress.IPv4Network(("10.0.0.%d" % a, p)) for a, p in given))
        covered = [int(x) & 255 for n in got for x in n]
        assert covered == sorted(set(covered)) == sorted({x for a, p in given for x in range(a, a + 2 ** (32 - p))})
        assert not any(a.supernet() == b.supernet() for a, b in zip(got, got[1:]))


bug("big_ranges", "ipaddress shlex", "ipaddress shlex",
    "Our firewall export has redundant rules. `kit.ipaddress.collapse_addresses` sometimes returns networks that a larger network in the same "
    "result already contains. For example 10.0.0.0/8, 10.1.0.0/16 and 10.4.0.0/16 give\n\n    [10.0.0.0/8, 10.4.0.0/16]\n\ninstead of only "
    "10.0.0.0/8. With just one of the two small networks the result is right. " + SAYS + "; what it covers together is right." + END,
    done("ipaddress", "`collapse_addresses` no longer returns networks that a larger one covers.",
         "from kit import ipaddress as ip\nnets = [ip.ip_network(n) for n in ('10.0.0.0/8', '10.1.0.0/16', '10.4.0.0/16')]\n"
         "self.assertEqual(list(ip.collapse_addresses(nets)), nets[:1])"),
    [("example", SAYS, ranges_example), ("several levels", SAYS, ranges_many), ("IPv6", SAYS, ranges_v6),
     ("random sets", "what it covers together is right", ranges_random)],
    bug=[("ipaddress.py", """    for net in sorted(subnets.values()):
        if last is not None:
            # Since they are sorted, last.network_address <= net.network_address
            # is a given.
            if last.broadcast_address >= net.broadcast_address:
                continue
        yield net
        last = net
""", """    for net in sorted(subnets.values()):
        # Since they are sorted, last.network_address <= net.network_address
        # is a given.
        subsumed = last is not None and last.broadcast_address >= net.broadcast_address
        last = net
        if not subsumed:
            yield net
""")])


# big_tarnames: the length of a pax record counts itself, and one more digit makes it longer
def tar_trip(names, **k):
    from kit import tarfile
    f = io.BytesIO()
    with tarfile.open(fileobj=f, mode="w", **k) as t:
        for n in names:
            i = tarfile.TarInfo(n)
            i.size = 3
            t.addfile(i, io.BytesIO(b"abc"))
    f.seek(0)
    with tarfile.open(fileobj=f) as t:
        assert t.getnames() == list(names) and all(t.extractfile(m).read() == b"abc" for m in t)
        return t


TARSAYS = "Every archive we write must be readable, with the names and other values we gave"


def tar_example():
    tar_trip(["é" + "a" * 89])


def tar_names():
    for n in (*range(80, 100), *range(970, 1000)):
        tar_trip(["é" + "a" * n, "next"])


def tar_values():
    from kit import tarfile
    for n in (*range(75, 100), *range(975, 1000), *range(9970, 10000)):
        assert tar_trip(["x"], pax_headers={"comment": "c" * n}).pax_headers["comment"] == "c" * n
    for n in range(80, 100):
        f, i = io.BytesIO(), tarfile.TarInfo("link")
        i.type, i.linkname = tarfile.SYMTYPE, "é" * 2 + "b" * n
        with tarfile.open(fileobj=f, mode="w") as t:
            t.addfile(i)
        f.seek(0)
        with tarfile.open(fileobj=f) as t:
            assert t.getmember("link").linkname == i.linkname


def tar_length():
    from kit import tarfile
    for n in range(1, 1200):
        rec = tarfile.TarInfo.create_pax_global_header({"k": "v" * n})[512:].rstrip(b"\0")
        assert int(rec.split(b" ")[0]) == len(rec), n


bug("big_tarnames", "tarfile fnmatch", "tarfile fnmatch",
    "Some backups cannot be opened again. We write them with `kit.tarfile.open(path, \"w\")` in the default format; opening the file to read "
    "fails with `ReadError`, or stops before the end. It depends on the file names: an archive with one file named \"é\" followed by 89 "
    "times \"a\" fails, with 88 times it works, and with 91 times too. " + TARSAYS + "." + END,
    done("tarfile", "archives with names or header values of certain lengths can be read again.",
         "import io\nfrom kit import tarfile\nf, name = io.BytesIO(), 'é' + 'a' * 89\nwith tarfile.open(fileobj=f, mode='w') as t:\n"
         "    t.addfile(tarfile.TarInfo(name))\nf.seek(0)\nself.assertEqual(tarfile.open(fileobj=f).getnames(), [name])"),
    [("example", TARSAYS, tar_example), ("names of all lengths", TARSAYS, tar_names), ("other values", TARSAYS, tar_values),
     ("record lengths", "is the size # of the complete record including the length field itself and # the newline", tar_length)],
    bug=[("tarfile.py", """            n = p = 0
            while True:
                n = l + len(str(p))
                if n == p:
                    break
                p = n
            records += bytes(str(p), "ascii")""", """            l += len(str(l))
            records += bytes(str(l), "ascii")""")])


# big_helpwidth: the wrapper takes a hyphen that no longer fits; seen in the help of both option parsers
WORD = "backup_2026-12-28_0001-of-0040_part-7_checksum-9f3a1c-verified_2026-12-29_0002-of-0040_part-8"
WIDE = "No line of a help text may be longer than the width allows"


def arg_help(text, width):
    from kit import argparse
    p = argparse.ArgumentParser(prog="p", description=text, formatter_class=lambda prog: argparse.HelpFormatter(prog, width=width))
    p.add_argument("--name", help=text)
    return p.format_help()


def opt_help(text, width):
    from kit import optparse
    p = optparse.OptionParser(prog="p", description=text, formatter=optparse.IndentedHelpFormatter(width=width))
    p.add_option("--name", help=text)
    return p.format_help()


def narrow(make):
    for width in range(40, 90):
        for text in (WORD, "see " + WORD, "the file " + WORD + " and " + WORD[3:]):
            got = make(text, width)
            assert max(map(len, got.splitlines())) <= width, width
            assert "".join(got.split()).count("".join(text.split())) == 2, width


def help_argparse():
    narrow(arg_help)


def help_optparse():
    narrow(opt_help)


def help_wrap():
    from kit import textwrap
    for width in range(5, 95):
        lines = textwrap.wrap(WORD, width)
        assert max(map(len, lines)) <= width and "".join(lines) == WORD, width
    assert textwrap.wrap("a_1-b_2-c", 4) == ["a_1-", "b_2-", "c"] and textwrap.wrap("a_1-b_2-c", 5) == ["a_1-", "b_2-c"]


bug("big_helpwidth", "argparse optparse gettext textwrap shlex", "argparse optparse gettext textwrap shlex",
    "The help output of our tools is sometimes one character too wide, so the terminal breaks the line again. It happens with long file "
    "names in a description or an option's help, such as `" + WORD + "`, and only at some terminal widths, with tools on "
    "`kit.argparse` and on `kit.optparse`. " + WIDE + ", as long as a word can be broken; where a long word breaks after a hyphen "
    "now and the line fits, that must stay." + END,
    done("textwrap", "long words that break at a hyphen no longer make a line one character too long.",
         "from kit import textwrap\nself.assertEqual(textwrap.wrap('a_1-b_2-c', 3), ['a_1', '-b_', '2-c'])"),
    [("argparse", WIDE, help_argparse), ("optparse", WIDE, help_optparse),
     ("wrap", "Reformat the single paragraph in 'text' so it fits in lines of no more than 'width' columns", help_wrap)],
    bug=[("textwrap.py", "hyphen = chunk.rfind('-', 0, space_left)", "hyphen = chunk.rfind('-', 0, space_left + 1)")])


# big_loggers: in both ways to configure, a logger counts as a child when its name only starts with the same letters
LOGSAYS = "A logger that the new configuration does not name must be disabled, unless it is below one that it names"
INI = """[loggers]\nkeys=root,shop\n[handlers]\nkeys=h\n[formatters]\nkeys=\n[logger_root]\nhandlers=\n[logger_shop]\nqualname=shop
handlers=h\nlevel=INFO\n[handler_h]\nclass=NullHandler\nargs=()\n"""


def configure(how, **k):
    """The loggers shopping, shop-old and shop.cart after configuring only shop."""
    from kit import logging
    import kit.logging.config as config
    old = [logging.getLogger(n) for n in ("shop.cart", "shop.cart.items", "shopping", "shopping.list", "shop-old", "shop2", "other")]
    for x in old:
        x.disabled, x.propagate, x.level, x.handlers = False, False, logging.ERROR, [logging.NullHandler()]
    if how == "dict":
        config.dictConfig({"version": 1, "loggers": {"shop": {"level": "INFO"}}, **k})
    else:
        config.fileConfig(io.StringIO(INI), **k)
    return old


def log_check(how):
    old = configure(how)
    assert [x.disabled for x in old] == [False, False, True, True, True, True, True]
    assert all(x.propagate and not x.handlers and x.level == 0 for x in old[:2])


def log_dict():
    log_check("dict")


def log_ini():
    log_check("ini")


def log_keep():
    for how in ("dict", "ini"):
        old = configure(how, disable_existing_loggers=False)
        assert not any(x.disabled for x in old) and all(x.handlers and x.level == 40 for x in old[2:]), how


bug("big_loggers", "logging configparser", "logging configparser",
    "Our program already uses the loggers `shop`, `shop.cart`, `shopping` and `billing` when it calls `kit.logging.config.dictConfig` with a "
    "configuration for `shop` only. Afterwards `shopping`, which belongs to an old plugin, is still enabled, and its level and its handlers are "
    "gone. `billing` is disabled as it should be. " + LOGSAYS +
    " (`shop.cart` stays enabled, that is right); this holds for every way to load a configuration. We only use `dictConfig` and "
    "have not looked at the others. With `disable_existing_loggers=False` the loggers that are not below a configured one must stay exactly as they were." + END,
    done("logging.config", "loggers whose name only starts like a configured one are disabled again.",
         "from kit import logging\nimport kit.logging.config\nshop, old = logging.getLogger('shop'), logging.getLogger('shopping')\n"
         "logging.config.dictConfig({'version': 1, 'loggers': {'shop': {}}})\nself.assertTrue(old.disabled)"),
    [("dictConfig", LOGSAYS, log_dict), ("fileConfig", "this holds for every way to load a configuration", log_ini),
     ("disable_existing_loggers", "the loggers that are not below a configured one must stay exactly as they were", log_keep)],
    bug=[("logging/config.py", '            prefixed = qn + "."\n            pflen = len(prefixed)\n', "            pflen = len(qn)\n"),
         ("logging/config.py", "                if existing[i][:pflen] == prefixed:\n                    child",
          "                if existing[i][:pflen] == qn:\n                    child"),
         ("logging/config.py", '                        prefixed = name + "."\n                        pflen = len(prefixed)\n',
          "                        pflen = len(name)\n"),
         ("logging/config.py", "existing[i][:pflen] == prefixed:\n                                child",
          "existing[i][:pflen] == name:\n                                child")])


# big_markup: two of the three XML writers leave a tab in an attribute as it is, and a parser turns that into a space
XMLSAYS = "An attribute must have the same value after writing and reading, whichever writer of kit.xml is used"
VALUES = ("a\tb", "\t", "a\nb", "a\rb", "\t\r\n x", "a & \"b\" <c> 'd'\t", "&#9;", "é\t€")


def read_back(text):
    from kit.xml.etree import ElementTree as ET
    return ET.fromstring(text).get("v")


def xml_etree():
    from kit.xml.etree import ElementTree as ET
    for v in VALUES:
        e = ET.Element("r", v=v)
        assert read_back(ET.tostring(e)) == v and read_back(ET.tostring(e, encoding="unicode")) == v, v
        f = io.BytesIO()
        ET.ElementTree(e).write(f, encoding="utf-8", xml_declaration=True)
        assert read_back(f.getvalue()) == v, v


def xml_sax():
    from kit.xml.sax import saxutils, xmlreader
    for v in VALUES:
        for ns in (False, True):
            f = io.StringIO()
            g = saxutils.XMLGenerator(f, "utf-8")
            g.startDocument()
            if ns:
                g.startElementNS((None, "r"), "r", xmlreader.AttributesNSImpl({(None, "v"): v}, {(None, "v"): "v"}))
                g.endElementNS((None, "r"), "r")
            else:
                g.startElement("r", {"v": v})
                g.endElement("r")
            assert read_back(f.getvalue().split("?>", 1)[1]) == v, v
        assert read_back("<r v=%s/>" % saxutils.quoteattr(v)) == v


def xml_minidom():
    from kit.xml.dom import minidom
    for v in VALUES:
        d = minidom.parseString("<r/>")
        d.documentElement.setAttribute("v", v)
        assert read_back(d.documentElement.toxml()) == v, v


def xml_text():
    from kit.xml.etree import ElementTree as ET
    from kit.xml.sax import saxutils
    e = ET.Element("r")
    e.text = "a\tb\nc"
    assert ET.tostring(e) == b"<r>a\tb\nc</r>" and saxutils.escape("a\tb\n") == "a\tb\n"


bug("big_markup", "xml html", "minidom xml_etree sax pulldom html htmlparser",
    "Tabs in attributes get lost. We write a report with `kit.xml.etree.ElementTree`, `ET.Element(\"cell\", v=\"a\\tb\")`, and when another "
    "program (or ElementTree itself) reads the file, the value is \"a b\", with a space. Line breaks in attributes survive. " + XMLSAYS +
    ": some of our reports come from other writers than ElementTree. Tabs in the text between tags are fine and must be written as before." + END,
    done("xml.etree.ElementTree", "tabs in attribute values survive, also with `xml.sax.saxutils`.",
         "from kit.xml.etree import ElementTree as ET\nself.assertEqual(ET.fromstring(ET.tostring(ET.Element('r', v='a\\tb'))).get('v'), 'a\\tb')"),
    [("ElementTree", XMLSAYS, xml_etree), ("XMLGenerator", XMLSAYS, xml_sax), ("minidom", XMLSAYS, xml_minidom),
     ("text", "Tabs in the text between tags are fine and must be written as before", xml_text)],
    bug=[("xml/etree/ElementTree.py", '        if "\\t" in text:\n            text = text.replace("\\t", "&#09;")\n', ""),
         ("xml/etree/ElementTree.py", "contained in following six lines", "contained in following lines"),
         ("xml/sax/saxutils.py", ", '\\r': '&#13;', '\\t':'&#9;'}", ", '\\r': '&#13;'}")])


# big_zones: two parsers of date zones, each wrong in its own way for a negative zone with minutes
WHEN, MOMENT = "Mon, 06 Jul 2026 12:00:00 %s", 1783339200  # noon UTC
ZONES = {"-0330": -12600, "-0930": -34200, "-0015": -900, "-0500": -18000, "+0530": 19800, "+0545": 20700, "+0000": 0, "-1200": -43200}
ZSAYS = "12:00:00 at -0330 is 15:30:00 UTC"


def zone_mail():
    from kit import email
    from kit.email import policy, utils
    for z, s in ZONES.items():
        got = utils.parsedate_to_datetime(WHEN % z)
        assert got.utcoffset().total_seconds() == s and got.timestamp() == MOMENT - s, z
        assert utils.parsedate_tz(WHEN % z)[9] == s and utils.mktime_tz(utils.parsedate_tz(WHEN % z)) == MOMENT - s, z
        m = email.message_from_string("Date: %s\n\nx" % (WHEN % z), policy=policy.default)
        assert m["Date"].datetime.timestamp() == MOMENT - s, z


def zone_unknown():
    from kit.email import utils
    assert utils.parsedate_tz(WHEN % "-0000")[9] == 0 and utils.parsedate_tz(WHEN % "EST")[9] == -18000


def zone_http():
    from kit.http import cookiejar
    for z, s in ZONES.items():
        for text in (WHEN % z, "06-Jul-2026 12:00:00 " + z):
            assert cookiejar.http2time(text) == MOMENT - s, text
        assert cookiejar.iso2time("2026-07-06 12:00:00 " + z) == MOMENT - s, z


def zone_cookie():
    from kit import email
    from kit.http import cookiejar
    from kit.urllib import request

    class Response:
        def info(self):
            return email.message_from_string("Set-Cookie: a=1; path=/; expires=Mon, 06 Jul 2076 12:00:00 -0330\n\n")
    jar = cookiejar.CookieJar()
    jar.extract_cookies(Response(), request.Request("http://www.example.com/"))
    assert [c.expires for c in jar] == [datetime(2076, 7, 6, 15, 30, tzinfo=timezone.utc).timestamp()]


bug("big_zones", "email http urllib html", "urlparse urllib2 urllib http_cookies http_cookiejar robotparser html htmlparser email/__init__ email/test_utils "
    "email/test_message email/test_headerregistry email/test_policy email/test_parser email/test_generator",
    "Times from our office in St. John's are wrong. A mail with `Date: Mon, 06 Jul 2026 12:00:00 -0330` was sent at 15:30 UTC, but "
    "`kit.email.utils.parsedate_to_datetime` gives a datetime with the offset -02:50. Cookies have a problem as well: with the zone -0330 in "
    "`expires`, `kit.http.cookiejar` lets them end at a wrong moment, and it is not off by the same amount. Zones with whole hours are right, "
    "and so is +0530. To be clear: " + ZSAYS + "." + END,
    done("email.utils", "dates with a negative zone that has minutes are right, also in `http.cookiejar`.",
         "from kit.email import utils\nfrom kit.http import cookiejar\nwhen = 'Mon, 06 Jul 2026 12:00:00 -0330'\n"
         "self.assertEqual(utils.parsedate_tz(when)[9], -12600)\nself.assertEqual(cookiejar.http2time(when), 1783351800)"),
    [("mail dates", ZSAYS, zone_mail), ("no zone, named zone", "Zones with whole hours are right", zone_unknown), ("HTTP dates", ZSAYS, zone_http),
     ("cookies", ZSAYS, zone_cookie)],
    bug=[("email/_parseaddr.py", """    if tzoffset:
        if tzoffset < 0:
            tzsign = -1
            tzoffset = -tzoffset
        else:
            tzsign = 1
        tzoffset = tzsign * ( (tzoffset//100)*3600 + (tzoffset % 100)*60)
""", """    if tzoffset:
        hours, minutes = divmod(tzoffset, 100)
        tzoffset = hours*3600 + minutes*60
"""), ("http/cookiejar.py", """            if m.group(3):
                offset = offset + 60 * int(m.group(3))
            if m.group(1) == '-':
                offset = -offset
""", """            if m.group(1) == '-':
                offset = -offset
            if m.group(3):
                offset = offset + 60 * int(m.group(3))
""")])


# big_longnames: pieces of a parameter sorted as text (10 before 2), in the old and in the new header parser
NSAYS = "The pieces belong together in the order of their numbers, in whatever order they arrive"


def pieces(n, encoded, turn=0):
    """(header value, file name) of a name in n pieces."""
    words = ["%03dé _" % i if encoded else "%03d-" % i for i in range(n)]
    part = ["filename*%d%s=%s%s" % (i, "*" * encoded, "utf-8''" * (encoded and not i), w.replace("é", "%C3%A9").replace(" ", "%20") if encoded
                                    else '"%s"' % w) for i, w in enumerate(words)]
    return "attachment;\n " + ";\n ".join(part[turn:] + part[:turn]), "".join(words)


def name_check(policy, turn=0):
    from kit import email
    from kit.email import policy as policies
    for encoded in (False, True):
        for n in (2, 9, 10, 11, 12, 25, 101, 120):
            head, name = pieces(n, encoded, turn and n // 2)
            m = email.message_from_string("Content-Disposition: %s\n\nx" % head, policy=getattr(policies, policy))
            assert m.get_filename() == name, (encoded, n, m.get_filename())


def name_old():
    name_check("compat32")


def name_new():
    name_check("default")


def name_shuffled():
    name_check("compat32", 1)
    name_check("default", 1)


def name_trip():
    from kit import email
    from kit.email import message, policy
    name = "".join("Übersicht %d, " % i for i in range(80)) + ".pdf"
    m = message.EmailMessage()
    m.set_content("x")
    m.add_attachment(b"abc", maintype="application", subtype="pdf", filename=name)
    for p in (policy.default, policy.compat32):
        got = email.message_from_bytes(m.as_bytes(), policy=p)
        assert [a.get_filename() for a in got.walk() if a.get_filename()] == [name], p


bug("big_longnames", "email mailbox mimetypes html", "mailbox email mimetypes html htmlparser",
    "Attachments with very long file names come back with a garbled name. The sender splits such a name into numbered pieces (`filename*0*=`, "
    "`filename*1*=` and so on, RFC 2231). Up to ten pieces the name is right; with eleven or more `get_filename()` returns the pieces "
    "in a wrong order, or some are missing. We see it in old code that uses `kit.email.message_from_bytes(data)` as it is, and in new code that "
    "passes `policy=kit.email.policy.default`. " + NSAYS + "." + END,
    done("email.message", "parameters in more than ten pieces (RFC 2231) are put together in the right order.",
         "from kit import email\nfrom kit.email import policy\n"
         "text = 'Content-Disposition: attachment' + ''.join(';\\n filename*%d=\"%d,\"' % (i, i) for i in range(12)) + '\\n\\nx'\n"
         "for p in (policy.compat32, policy.default):\n"
         "    self.assertEqual(email.message_from_string(text, policy=p).get_filename(), ''.join('%d,' % i for i in range(12)))"),
    [("default policy of old code", NSAYS, name_old), ("policy.default", NSAYS, name_new), ("pieces in another order", NSAYS, name_shuffled),
     ("written and read", "Attachments with very long file names come back with a garbled name", name_trip)],
    bug=[("email/utils.py", "            if num is not None:\n                num = int(num)\n", ""),
         ("email/_header_value_parser.py", "parts = sorted(parts, key=itemgetter(0))", "parts = sorted(parts, key=lambda part: str(part[0]))")])
