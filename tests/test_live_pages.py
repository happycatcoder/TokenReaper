"""The page test's own key and grader: the same facts every time, and what differs is found."""
import json
import tempfile
import unittest
from pathlib import Path

from evalrig.plugin import live_pages


class Pages(unittest.TestCase):
    def test_the_grader_finds_what_differs_and_only_that(self):
        facts = [t[0] for t in live_pages.facts(5)]
        self.assertEqual(facts, [t[0] for t in live_pages.facts(5)])
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "key.json").write_text(json.dumps({"%03d" % (i + 1): f for i, f in enumerate(facts)}))
            rows = [{**f, "page": "%03d.txt" % (i + 1), "level": "?"} for i, f in enumerate(facts)]
            at = Path(d) / "courses.json"
            at.write_text(json.dumps(rows))
            self.assertEqual(live_pages.grade(d, d, 5), [])
            rows[1]["seats"] += 1
            at.write_text(json.dumps(rows[:4]))
            bad = live_pages.grade(d, d, 5)
            self.assertEqual(bad[0], ["002", "seats", facts[1]["seats"], facts[1]["seats"] + 1])
            self.assertEqual({b[0] for b in bad[1:]}, {"005"})
            at.write_text("no")
            self.assertEqual(live_pages.grade(d, d, 5)[0][0], "all")


if __name__ == "__main__":
    unittest.main()
