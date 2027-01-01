import io
import json
import shutil
import subprocess
import tempfile
import time
import unittest
import unittest.mock as um
from datetime import datetime, timezone
from pathlib import Path

from harness import bill, install, reaper


def line(i, new=0, write=0, read=0, out=0, model="claude-sonnet-5-6", ago=60, hour=True):
    return json.dumps({"type": "assistant", "timestamp": datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat().replace("+00:00", "Z"),
                       "message": {"id": i, "model": model, "content": [{"type": "text", "text": "SECRET"}], "usage": {
                           "input_tokens": new, "cache_creation_input_tokens": write, "cache_read_input_tokens": read, "output_tokens": out,
                           "cache_creation": {"ephemeral_1h_input_tokens": write if hour else 0}}}})


class Bill(unittest.TestCase):
    def of(self, *files, days=7):
        with tempfile.TemporaryDirectory() as d:
            for i, lines in enumerate(files):
                p = Path(d, "projects", "p", "%d.jsonl" % i)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(lines) + "\n")
            return bill.bill(Path(d, "projects"), days)

    def test_the_sum_is_what_claude_code_itself_reports(self):
        rows = [line("a", 14, 23971, 188357, 4810)]  # a recorded run, whose own total was 0.1628477
        self.assertAlmostEqual(sum(bill.split(self.rows(rows))[0].values()), 0.1628477, places=6)

    def rows(self, lines):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl") as f:
            f.write("\n".join(lines))
            f.flush()
            return bill.requests(f.name, {})

    def test_each_cause_gets_its_own_part(self):
        c, _ = bill.split(self.rows([line("a", write=50_000, ago=1000), line("b", write=250_000, read=50_000, ago=1000), line("c", write=1000, read=300_000, ago=1000), line("d", write=301_000, out=1000)]))
        self.assertAlmostEqual(c["start"], (2 * 50_000 + .05 * 100_000) * 2e-6)
        self.assertAlmostEqual(c["long"], .05 * 100_000 * 2e-6)
        self.assertAlmostEqual(c["expired"], 2 * 301_000 * 2e-6)
        self.assertAlmostEqual(c["output"], 1000 * 10e-6)
        self.assertAlmostEqual(c["work"], (2 * 251_000 + .05 * 150_000) * 2e-6)
        c, _ = bill.split(self.rows([line("a", write=50_000), '{"type":"system","subtype":"compact_boundary"}', line("b", write=40_000)]))
        self.assertEqual(c["expired"], 0)  # a compaction rewrites the chat too, and is no lost cache

    def test_only_a_long_gap_on_the_same_model_is_an_expired_cache(self):
        first = line("a", write=50_000, ago=1000)
        for over, want in (({"ago": 800}, 0), ({"model": "claude-opus-5-6"}, 0), ({}, 1)):
            c, _ = bill.split(self.rows([first, line("b", write=60_000, **over)]))
            self.assertEqual(c["expired"] > 0, bool(want), over)
            self.assertEqual(c["work"] > 0, not want, over)

    def test_start_is_the_median_of_main_chats_from_their_first_request_with_tokens(self):
        with tempfile.TemporaryDirectory() as d:
            for name, lines in (("main.jsonl", [line("a"), line("b", write=40_000)]), ("x/subagents/1.jsonl", [line("c", write=5)]),
                                ("x/subagents/2.jsonl", [line("d", write=7)])):
                p = Path(d, name)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(lines))
            self.assertEqual(bill.bill(Path(d))["start_tokens"], 40_000)

    def test_odd_records_and_files_are_skipped(self):
        def odd(i, usage=None, **msg):
            d = json.loads(line(i, write=1000))
            d["message"]["usage"].update(usage or {})
            d["message"].update(msg)
            return json.dumps(d)
        rows = [odd("s", {k: "9" for k in ("input_tokens", "cache_creation_input_tokens", "output_tokens")}), odd("l", {"cache_creation": [1]}),
                odd("h", {"cache_creation": {"ephemeral_1h_input_tokens": "9"}}), odd(["a list"]), odd("big", {"input_tokens": 10**400}),
                odd("nan", {"output_tokens": float("nan")}), odd("neg", {"input_tokens": -10**9}), odd("m", model=[1]),
                '{"usage": %s1%s}' % ("[" * 200_000, "]" * 200_000)]
        with tempfile.TemporaryDirectory() as d:
            Path(d, "a.jsonl").write_text("\n".join([*rows, line("ok", write=1000)]))
            Path(d, "gone.jsonl").symlink_to(Path(d, "none"))
            Path(d, "dir.jsonl").mkdir()
            got = bill.bill(Path(d))
        self.assertGreater(got["usd_list"], 0)
        self.assertLess(got["usd_list"], 1)

    def test_repeats_old_requests_and_unknown_models_are_not_counted(self):
        a = [line("a", write=1000), line("a", write=1000, out=10), line("b", read=1000)]
        one, two = self.of(a), self.of(a, a + [line("c", read=1000)])
        self.assertEqual((one["requests"], two["requests"]), (2, 3))
        self.assertEqual(self.of([line("a", write=1000, ago=9 * 86400), line("b", read=1000)])["requests"], 1)
        got = self.of([line("a", write=1000, model="gpt-9"), "not json \"usage\"", '{"usage": 1, "message": null}'])
        self.assertEqual((got["unpriced"], got["usd_list"]), (1, 0))

    def test_prices(self):
        for m, want in (("claude-opus-5-6", (4, .05)), ("claude-opus-5", (5, .1)), ("claude-opus-4-8", (5, .1)), ("claude-opus-4-1-20250805", (15, .1)),
                        ("claude-fable-5-2", (8, .025)), ("claude-sonnet-5", (2, .1)), ("claude-haiku-5-5", (.1, .1)), ("other", None), (None, None)):
            self.assertEqual(bill.price(m, 10), want, m)
        self.assertEqual(bill.price("claude-haiku-5-5", 100_001), (.5, .1))
        self.assertEqual(bill.price("claude-opus-5-6", 10, fast=True), (8, .05))

    def test_the_command(self):
        with tempfile.TemporaryDirectory() as d, um.patch.object(install, "claude_dir", lambda: Path(d)), \
                um.patch.object(install, "codex_dir", lambda: Path(d, "codex")):
            def run(*a):
                out = io.StringIO()
                return reaper.main(list(a), out, {}, False), out.getvalue()
            self.assertIn("no Claude Code chat", run("bill")[1])
            Path(d, "projects").mkdir()
            Path(d, "projects", "a.jsonl").write_text("\n".join(line("r%d" % i, write=60_000 * (i == 0), read=60_000 * (i > 0), out=2000) for i in range(300)))
            rc, text = run("bill", "30")
            self.assertEqual(rc, 0)
            self.assertIn("last 30 days, 300 requests", text)
            self.assertIn("reaper slim", text)
            self.assertNotIn("SECRET", text + run("bill", "--json")[1])
            self.assertLessEqual(len(text.splitlines()), 8)
            self.assertEqual(json.loads(run("bill", "--json")[1])["days"], 7)
            self.assertEqual(run("bill", "0")[0], 2)


def turn(model="gpt-6.2-sol", effort="high", t="t1"):
    return json.dumps({"type": "turn_context", "payload": {"model": model, "effort": effort, "turn_id": t, "cwd": "SECRET"}})


def tok(total, i, cached=0, out=0, think=0, ago=60):
    u = {"input_tokens": i, "cached_input_tokens": cached, "output_tokens": out, "reasoning_output_tokens": think}
    return json.dumps({"timestamp": datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat().replace("+00:00", "Z"), "type": "event_msg",
                       "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": total}, "last_token_usage": u}}})


class Codex(unittest.TestCase):
    def home(self, *files):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = Path(d.name, "sessions", "2026", "01", "01")
        p.mkdir(parents=True)
        for i, rows in enumerate(files):
            (p / ("rollout-%d.jsonl" % i)).write_text("\n".join(rows) + "\n")
        return Path(d.name)

    def test_parts_add_up_and_each_is_priced(self):
        got = bill.codex_bill(self.home([turn(), tok(1, 10_000, 4_000, 1_000, 600), tok(2, 30_000, 25_000, 100)]))
        self.assertAlmostEqual(sum(got["share"].values()), 1, delta=.003)
        usd = (6_000 * 2 + 4_000 * .1 + 1_000 * 10) + (5_000 * 2 + 25_000 * .1 + 100 * 10)
        self.assertEqual(got["usd_list"], round(usd / 1e6, 2))
        for k, v in {"thinking": 6_000, "writing": 5_000, "new": 22_000, "start": 400 + 1_000, "history": 1_500, "expired": 0}.items():
            self.assertAlmostEqual(got["share"][k], v / usd, places=3, msg=k)

    def test_repeats_copies_days_and_prompts(self):
        a = [turn(), tok(1, 100), tok(1, 100), turn(t="t2"), tok(2, 200), tok(3, 300)]
        got = bill.codex_bill(self.home(a))
        self.assertEqual((got["requests"], got["chats"], got["requests_per_prompt"]), (3, 1, 2))
        self.assertEqual(bill.codex_bill(self.home(a, a + [tok(4, 400)]))["requests"], 4)
        self.assertEqual(bill.codex_bill(self.home([turn(), tok(1, 100, ago=9 * 86400), tok(2, 100)]), 7)["requests"], 1)

    def test_expired_cache_needs_a_gap_the_same_model_and_no_compaction(self):
        first = [turn(), tok(1, 50_000, ago=1000)]
        for rows, want in (([tok(2, 60_000, 100)], 49_900), ([tok(2, 60_000, 100, ago=900)], 0), ([tok(2, 40_000, 100)], 0),
                           ([tok(2, 60_000, 45_000)], 0), ([turn("gpt-9"), tok(2, 60_000)], 0),
                           ([json.dumps({"type": "compacted", "payload": {}}), tok(2, 60_000)], 0)):
            got = bill.codex_split(bill.codex_requests(self.home(first + rows) / "sessions/2026/01/01/rollout-0.jsonl", set())[0])
            self.assertAlmostEqual(got[-1][1]["expired"], want * 2e-6, msg=rows)

    def test_effort_unknown_model_broken_lines_and_no_text(self):
        secret = json.dumps({"type": "response_item", "payload": {"type": "message", "content": "SECRET token_count"}})
        rows = [secret, "not json \"token_count\"", '["token_count"]', '{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":1}}}',
                turn("SECRET-model", "low"), tok(1, 0, out=100, think=50), turn(effort="max", t="t2"), tok(2, 0, out=300), turn(effort="SECRET", t="t3"), tok(3, 0, out=100)]
        got = bill.codex_bill(self.home(rows))
        self.assertEqual((got["effort"], got["unpriced"], got["usd_list"]), ({"low": .2, "max": .6, "other": .2}, 1, 0.0))
        home = self.home(rows[:6])
        with um.patch.object(install, "codex_dir", lambda: home), um.patch.object(install, "claude_dir", lambda: home):
            out = io.StringIO()
            self.assertEqual(reaper.main(["bill", "codex"], out, {}, False), 0)
            self.assertIn("gpt-6.2-sol weights", out.getvalue())
            self.assertNotIn("$", out.getvalue())
            self.assertIn("less effort", out.getvalue())
            reaper.main(["bill", "--json"], out, {}, False)
            self.assertNotIn("SECRET", out.getvalue())
            self.assertIn('"codex"', out.getvalue())

    def test_a_packed_chat_is_read_or_said_to_be_unread(self):
        home = self.home()
        (home / "sessions/2026/01/01/rollout-z.jsonl.zst").write_bytes(b"not zstd")
        self.assertEqual(bill.codex_bill(home)["unread"], 1)
        if shutil.which("zstd"):
            plain = home / "rollout-a.jsonl"
            plain.write_text("\n".join([turn(), tok(1, 100)]))
            subprocess.run(["zstd", "-q", str(plain), "-o", str(home / "sessions/2026/01/01/rollout-a.jsonl.zst")], check=True)
            self.assertEqual(bill.codex_bill(home)["requests"], 1)


if __name__ == "__main__":
    unittest.main()
