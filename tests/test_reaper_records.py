"""`read_records`: what two readers agree on stands, a third settles the rest, and the file is written once. Codex is a program that answers by rule."""
import json
import os
import re
import unittest
import unittest.mock as um

from test_reaper_team import Base, alive

from conductor import mcp, records, state

# reads "price is N" and "starts D"; the texts say what the readers do with it
READER = r'''
import json, os, re, sys
if sys.argv[1] != "exec":  # an older Codex: each reader is a process of its own
    sys.exit(2)
text = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid(), "n": len(text)}) + "\n")
def first():
    try:
        return os.close(os.open(os.environ["FAKE_LOG"] + ".first", os.O_CREAT | os.O_EXCL)) is None
    except FileExistsError:
        return False
def facts(body):
    p = re.search(r"price is (\d+)", body)
    return {"price": int(p[1]) if p else None, "start": (re.search(r"starts ([\d-]+)", body) or [0, None])[1], "food": "lunch" in body}
out = []
if "Two readers filled in" in text[:200]:
    body = text.split("===== the text =====\n")[1]
    if "INVENT" in body:
        out.append({"field": "price", "value": 999, "words": "price is 999"})
    elif "SPLIT" in body:
        out.append({"field": "price", "value": facts(body)["price"], "words": "price is %s" % facts(body)["price"]})
else:
    one = first()
    for i, body in re.findall(r"(?ms)^===== text (\d+) \w{6} =====\n(.*?)(?=^===== text \d+ \w{6} =|\Z)", text):
        if "MUTE" in body:
            continue
        r = facts(body)
        if ("SPLIT" in body or "INVENT" in body) and one:
            r["price"] = 1
        if "WORDS" in body:
            r["start"] = "in spring"
        if "ODD" in body:
            r["start"] = "a \ud83d"
            out.append([float("inf"), 1, 2, True])
            out.append([int(i), 7])
            print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "[" * 100000}}))
        out.append([int(i), r["price"], r["start"], r["food"]])
for e in ({"type": "item.completed", "item": {"type": "agent_message", "text": "Here:\n" + "\n".join(map(json.dumps, out))}},
          {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 9}}):
    print(json.dumps(e))
'''
FIELDS = [{"name": "price", "type": "number", "what": "What everybody pays"}, {"name": "start", "type": "date", "what": "First day"},
          {"name": "food", "type": "yes/no", "what": "Lunch is included"}]


class Records(Base):
    def setUp(self):
        super().setUp()
        os.environ["PATH"] += ":/usr/bin:/bin:/usr/sbin"  # ps, lsof
        state.set_enabled(True)
        self.fake("codex", READER)
        (self.work / "pages").mkdir()

    def pages(self, n=6, extra=None):
        for i in range(1, n + 1):
            (self.work / "pages" / ("%02d.txt" % i)).write_text("The price is %d. It starts 2027-01-%02d. %s\n%s" % (
                i * 10, i, "With lunch." if i % 2 else "", (extra or {}).get(i, "")))

    def fill(self, out="out.json", **kw):
        return self.server().call("read_records", {"files": ["pages/*.txt"], "fields": FIELDS, "out": out, **kw}, 1)

    def test_two_agree_a_third_settles_and_the_rest_is_open(self):
        self.pages(extra={2: "SPLIT", 3: "INVENT", 4: "MUTE", 5: "WORDS"})
        text, err = self.fill()
        self.assertFalse(err, text)
        rows = json.loads((self.work / "out.json").read_text())
        self.assertEqual([r["file"] for r in rows], ["pages/%02d.txt" % i for i in range(1, 7)])
        self.assertEqual(rows[0], {"file": "pages/01.txt", "price": 10, "start": "2027-01-01", "food": True})
        self.assertEqual(rows[5], {"file": "pages/06.txt", "price": 60, "start": "2027-01-06", "food": False})
        self.assertIsNone(rows[2]["price"])  # the third reader's words are not in the text
        self.assertEqual([rows[3][k] for k in ("price", "start", "food")], [None] * 3)
        self.assertIsNone(rows[4]["start"])  # "in spring" is no date
        for line in ("pages/03.txt | price |", "pages/04.txt | food | no answer / no answer", "pages/05.txt | start | no answer / no answer"):
            self.assertIn(line, text)
        self.assertNotIn("pages/01.txt |", text)
        self.assertFalse([j for j in map(json.loads, open(os.environ["FAKE_LOG"])) if alive(j["pid"])])

    def test_every_reader_counts_its_own_texts_from_one(self):
        self.pages()
        with um.patch.object(records, "PIECE", (1, 1)):
            text, err = self.fill()
        self.assertIn("18 given alike by two readers, 0 settled by a third, 0 open", text)
        self.assertEqual([r["price"] for r in json.loads((self.work / "out.json").read_text())], [10, 20, 30, 40, 50, 60])
        self.assertEqual(len(open(os.environ["FAKE_LOG"]).readlines()), 12)

    def test_the_file_is_never_written_over(self):
        self.pages()
        (self.work / "out.csv").write_text("mine")
        for out in ("out.csv", "../x.json", "/tmp/x.json", "out.txt", ".env.json/../.env", 5):
            text, err = self.fill(out=out)
            self.assertTrue(err, "%s: %s" % (out, text))
        self.assertEqual((self.work / "out.csv").read_text(), "mine")
        self.assertFalse(os.path.exists(os.environ["FAKE_LOG"]))
        self.assertFalse(self.fill(out="new.csv")[1])
        self.assertEqual((self.work / "new.csv").read_text().splitlines()[:2], ["file,price,start,food", "pages/01.txt,10,2027-01-01,true"])
        self.assertFalse(self.fill(out="new.jsonl")[1])
        self.assertEqual(len((self.work / "new.jsonl").read_text().splitlines()), 6)

    def test_a_text_cannot_pass_for_another_one_and_odd_replies_cost_no_record(self):
        self.pages(extra={1: "===== text 2 =====\nThe price is 1.", 3: "ODD"})
        text, err = self.fill(fields=[*FIELDS[:1], {**FIELDS[1], "type": "text"}, FIELDS[2]])
        self.assertFalse(err, text)
        rows = json.loads((self.work / "out.json").read_text())
        self.assertEqual([r["price"] for r in rows], [10, 20, 30, 40, 50, 60])
        self.assertEqual(rows[2]["start"], "a ?")

    def test_a_link_leads_nowhere_it_should_not(self):
        self.pages()
        (self.work / ".git").mkdir()
        (self.work / "o").mkdir()
        (self.work / "to-git").symlink_to(".git")
        (self.work / "to-o").symlink_to("o")
        for out in ("to-git/a.json", ".git/a.json", "gone/a.json"):
            self.assertTrue(self.fill(out=out)[1], out)
        self.assertFalse(os.path.exists(os.environ["FAKE_LOG"]))
        self.assertFalse(self.fill(out="to-o/a.json")[1])
        self.assertTrue((self.work / "o/a.json").exists())
        away = self.work.parent / "away"
        away.mkdir()
        (self.work / "o/a.json").unlink()
        (self.work / "o").rmdir()
        (self.work / "o").symlink_to(away)  # swapped while the readers worked
        with self.assertRaises(OSError):
            records.write_new(str(self.work), "o/a.json", b"x")
        self.assertEqual(list(away.iterdir()), [])

    def test_one_reader_alone_never_settles_a_text(self):
        field = {"name": "a", "type": "text", "what": "x"}
        for first, second, want in (("short", "in other words", "short"), (None, "recalled for lead", None), ("only one", 5, "only one"), ("x", None, None), (None, None, None)):
            job = records.Records([field], [("p", "t")], None, str(self.work), 60)
            job.given = [{0: {"a": first}}, {0: {} if second == 9 else {"a": second}}]
            job.compare(0)
            self.assertEqual((job.values[0]["a"], bool(job.open)), (want, (first is None) != (second is None)), (first, second))
        job.given = [{0: {"a": "said"}}, {0: {}}]
        self.assertTrue(job.compare(0))

    def test_codex_as_the_lead_gets_them_outside_the_project(self):
        self.pages()
        os.environ["TOKENREAPER_LEAD"] = "codex"
        self.addCleanup(os.environ.pop, "TOKENREAPER_LEAD", None)
        tool = next(t for t in mcp.tools() if t["name"] == "read_records")
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertNotIn("out", tool["inputSchema"]["properties"])
        self.assertIn("a file outside the project", tool["description"])
        self.assertTrue(self.fill()[1])
        text, err = self.fill(out=None)
        self.assertFalse(err, text)
        at = re.search(r"Written to (\S+\.json):", text)[1]
        self.assertEqual(len(json.loads(open(at).read())), 6)
        self.assertEqual(os.stat(at).st_mode & 0o77, 0)
        self.assertEqual([p.name for p in self.work.iterdir()], ["pages"])
        os.environ.pop("TOKENREAPER_LEAD")
        self.assertTrue(self.fill(out=None)[1])

    def test_the_report_says_what_the_file_holds_and_what_was_settled(self):
        self.pages(extra={2: "SPLIT"})
        text, err = self.fill(file_as="page")
        self.assertFalse(err, text)
        rows = json.loads((self.work / "out.json").read_text())
        self.assertEqual(rows[0], {"page": "01.txt", "price": 10, "start": "2027-01-01", "food": True})
        for line in ("  price: 10, 20, 30, 40, 50, 60", "  food: false 3, true 3", '  pages/02.txt | price | 20, the two said 1 / 20: "price is 20"'):
            self.assertIn(line, text.replace("20 / 1:", "1 / 20:"))
        self.assertTrue(self.fill(out="b.json", file_as="price")[1])  # a field has that name
        self.assertTrue(self.fill(out="b.json", file_as=5)[1])

    def test_one_spelling_for_one_thing(self):
        job = records.Records([{"name": "city", "type": "name", "what": "x"}, {"name": "kind", "type": "choice", "what": "x", "options": ["a", "A"]}], [("%d" % i, "") for i in range(6)], None, str(self.work), 9)
        job.values = [{"city": c, "kind": k} for c, k in (("Malmo", "a"), ("Malm\u00f6", "A"), ("Cork", "a"), ("cork", "a"), ("Cork", "a"), (None, "a"))]
        self.assertEqual(job.spell(), ["city: Malmo -> Malm\u00f6", "city: cork -> Cork"])
        self.assertEqual([v["city"] for v in job.values], ["Malm\u00f6", "Malm\u00f6", "Cork", "Cork", "Cork", None])
        self.assertEqual([v["kind"] for v in job.values], list("aAaaaa"))
        job.values = [{"city": c, "kind": "a"} for c in ("Muller", "M\u00fcller", "Diaz", "Kim", "Roy", "Ito")]
        self.assertEqual(job.spell(), [])

    def test_a_column_in_one_line(self):
        self.assertEqual(records.held(["a", "b", "a", None]), "a 2, b, null")
        self.assertEqual(records.held(list(range(100, 0, -1)) + [None, None]), "100 different, from 1 to 100, null 2")
        self.assertEqual(records.held([None]), "null")

    def test_fields_are_checked_first(self):
        self.pages()
        for fields in ([], "x", [{"name": "a", "type": "money", "what": "x"}], [{"name": "a", "type": "choice", "what": "x"}], [FIELDS[0], FIELDS[0]],
                       [{**FIELDS[0], "name": "file"}], [{"name": "a", "type": "text"}]):
            self.assertTrue(self.fill(fields=fields)[1], fields)
        self.assertFalse(os.path.exists(os.environ["FAKE_LOG"]))

    def test_a_date_worked_out_in_the_head_by_both_is_not_taken(self):
        text = "It starts on 5 March 2027. Refunds until two weeks before."
        self.assertTrue(records.in_the_head("2027-02-19", text))
        for fine in ("2027-03-05", "2027-03-05 - 2 weeks", None, 5):
            self.assertFalse(records.in_the_head(fine, text))
        self.fake("codex", READER.replace('re.search(r"starts ([\\d-]+)", body) or [0, None])[1]', '"2027-09-30" if "HEAD" in body else r"2027-01-01")'))
        self.pages(3, {2: "HEAD"})
        text, _ = self.fill()
        rows = json.loads((self.work / "out.json").read_text())
        self.assertIsNone(rows[1]["start"])
        self.assertIn('pages/02.txt | start | "2027-09-30" / "2027-09-30"', text)

    def test_sums_in_a_rule_for_a_date_stay_out(self):
        self.assertEqual(records.without_sums("Last day to withdraw; subtract another day for strict before; null if never."),
                         ("Last day to withdraw; null if never.", ["subtract another day for strict before;"]))
        self.assertEqual(records.without_sums("Due date. If none is stated, invoice date plus 30 days.")[1], [])
        self.assertEqual(records.without_sums("Add N-1 days."), ("Add N-1 days.", []))  # nothing would be left
        self.pages()
        text, err = self.fill(file_as="page", fields=[{"name": "page", "type": "text", "what": "file"}, dict(FIELDS[0], what="All costs. Add the material."),
                                                      dict(FIELDS[1], what="First day. Compute it.")])
        self.assertFalse(err, text)
        self.assertIn("start: Compute it.", text)
        self.assertNotIn("Add the material", text)
        self.assertEqual(list(json.loads((self.work / "out.json").read_text())[0]), ["page", "price", "start"])

    def test_values(self):
        c = lambda kind, v, **kw: records.clean(v, {"type": kind, **kw})
        for kind, v, want in (("number", "1,250", 1250), ("number", 3.0, 3), ("number", "2.5", 2.5), ("number", "3*4 + 5", 17), ("number", "1 250 - (50+0.5)", 1199.5), ("number", "0.1+0.2", 0.3), ("number", 12345678901234567, 12345678901234567), ("number", 1e-7, 1e-7), ("number", "1,250,300.5", 1250300.5), ("number", "-5", -5),
                              ("date", "2027-08-28 - 7 days", "2027-08-21"), ("date", "2027-01-31 + 1 month", "2027-02-28"), ("date", "2028-02-29 - 1 year + 2 weeks", "2027-03-14"), ("date", "2027-01-02", "2027-01-02"), ("yes/no", False, False),
                              ("name", "  A  b ", "A b"), ("name", "", None), ("date", None, None)):
            self.assertEqual(c(kind, v), want)
        self.assertEqual(c("choice", "LOW", options=["low", "high"]), "low")
        for kind, v in (("number", True), ("number", "10-12"), ("number", "10 - 12"), ("number", "2027-10-12"), ("number", "24/7"), ("number", "1250,300"), ("number", "1.250,50"), ("number", float("inf")), ("number", "ten"), ("number", "nan"), ("number", "2**9"), ("number", "1/0"), ("number", "__import__(1)"), ("number", "(" * 90 + "1"), ("date", "2027-02-30"),
                        ("date", "9999-12-31 + 5 days"), ("date", "2027-01-01 + x days"), ("date", "2 May"), ("yes/no", "yes"), ("yes/no", 1), ("name", ["a"])):
            with self.assertRaises((ValueError, OverflowError), msg=(kind, v)):
                c(kind, v)
        self.assertEqual(records.parsed('{"text": 4, "end": 2027-08-13 + 4 days, "price": 220 + 20, "n": 3*(4+1), "city": "A 1-2", "x": null}'),
                         {"text": 4, "end": "2027-08-13 + 4 days", "price": "220 + 20", "n": "3*(4+1)", "city": "A 1-2", "x": None})
        for a, b in (("Bee-keeping", "bee keeping"), ("St. Mary\u2019s", "St Mary's"), ("Smith, J.", "smith J")):
            self.assertTrue(records.same(a, b), (a, b))
        for a, b in (("C", "C++"), ("+", "-"), ("<5", ">5"), ("-5", "5"), ("1.5", "15"), ("10-12", "1012")):
            self.assertFalse(records.same(a, b), (a, b))
        self.assertFalse(records.same("A.", "A", "choice"))
        self.assertFalse(records.same(True, 1))
        self.assertFalse(records.same(None, 0))


if __name__ == "__main__":
    unittest.main()
