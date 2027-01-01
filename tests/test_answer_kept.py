"""A finish check took "X.Y" in a question for a missing file, and the reply to it replaced the answer."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from harness import hostgate
from harness.adapters import claude_code


class Kept(unittest.TestCase):
    def need(self, text):
        with tempfile.TemporaryDirectory() as d:
            g = hostgate.HostGate(d)
            g.live({"type": "prompt", "text": text})
            return g.need

    def test_a_name_the_text_does_not_ask_to_make_is_no_output(self):
        for text in ('Which release removed it? Answer as "X.Y".', 'What is new in "Vue.js" 3.5?', "Create a `Next.js` comparison.", "Scrape `example.com` for prices.",
                     'Look up the "robots.txt" rules of three shops.', "Explain what `package.json` does."):
            self.assertEqual(self.need(text), [], text)

    def test_a_file_the_text_asks_for_still_is(self):
        self.assertEqual(self.need("Write the table to `prices.csv`."), ["prices.csv"])
        self.assertEqual(self.need('Save a summary in "report.md" and "data.json".'), ["report.md", "data.json"])
        self.assertEqual(self.need("The rows belong in ./out/rows.csv; create ./rows.csv too."), ["rows.csv"])

    def test_a_hold_asks_for_the_whole_answer_again(self):
        ad = claude_code.ClaudeCode()
        for ev in ("Stop", "SubagentStop"):
            out = ad.answer({"hook_event_name": ev}, "on", [], {"facts": ["not found: prices.csv"]}, SimpleNamespace(stop_blocks=0))
            self.assertIn("complete final answer again", out["reason"])

    def test_an_output_is_cut_only_when_that_saves_enough(self):
        def cut(n):
            text = "\n".join("row %d of the page, words that were printed to be read by someone" % i for i in range(n))
            return len(text), claude_code.ClaudeCode().shrink({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "./show"},
                                                               "tool_response": {"stdout": text, "stderr": ""}})
        size, got = cut(75)
        self.assertGreater(size, 4000)  # past the trim limit: it was cut before
        self.assertIsNone(got)
        self.assertIsNotNone(cut(400)[1])


if __name__ == "__main__":
    unittest.main()
