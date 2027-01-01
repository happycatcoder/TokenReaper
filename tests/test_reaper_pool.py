"""All readers in one `codex app-server`: a second reader on the first one's thread, what is refused, what is left on disk. The server is a fake; no model, no network."""
import json
import os
import unittest
import unittest.mock as um
from pathlib import Path

from test_reaper_team import Base, alive

from conductor import pool, reader, state

SERVER = r'''
import json, os, re, sys, threading, time
do = os.environ.get("FAKE_DO", "")
def log(**k):
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid(), **k}) + "\n")
if sys.argv[1] == "debug":
    print(json.dumps({"models": [{"slug": "gpt-6-luna", "tool_mode": "code_mode_only", "base_instructions": "long", "context_window": 1}, {"slug": "other"}]})); sys.exit()
if sys.argv[1] == "features":
    print("hooks   stable   true\nshell_tool   stable   true\nsteer   stable   true\ngoals   stable   false"); sys.exit()
def judged(text):
    out = ["[%s] %s" % (n, "+ " + m[0] if (m := re.search(r"FIT number \d+", b)) else "-") for n, b in re.findall(r"(?ms)^\[(\d+)\] \w+\n(.*?)(?=\n\n\[\d+\] \w+\n|\Z)", text)]
    return "\n".join(out)
if sys.argv[1] == "exec":
    log(kind="exec")
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": judged(sys.stdin.read())}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 9}})); sys.exit()
if do == "old":
    sys.exit(2)
def say(**m):
    sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
threads, n = {}, 0
at = os.path.join(os.environ["CODEX_HOME"], "sessions"); os.makedirs(at, exist_ok=True)
for line in sys.stdin:
    m = json.loads(line)
    if "method" not in m:
        log(kind="answer", said=m); continue
    p, i, how = m.get("params") or {}, m.get("id"), m["method"]
    if how == "initialize":
        say(id=i, result={})
    elif how == "thread/start":
        n += 1; t = "t%d" % n; path = os.path.join(at, "rollout-%s.jsonl" % t); open(path, "w").write("the text"); threads[t] = []
        log(kind=how, params=p)
        say(id=i, result={"thread": {"id": t, "path": path}})
    elif how == "thread/revert":
        if do == "norevert":
            say(id=i, error={"message": "unknown"}); continue
        had = threads[p["threadId"]]; threads[p["threadId"]] = had[:had.index(p["beforeTurnId"])]
        say(id=i, result={})
    elif how == "turn/start":
        t, text = p["threadId"], p["input"][0]["text"]; n += 1; turn = "u%d" % n; threads[t].append(turn)
        log(kind=how, thread=t, before=len(threads[t]) - 1, text=text)
        if do == "die" and n > 4:
            sys.exit(1)
        say(id=i, result={"turn": {"id": turn}})
        say(method="error", params={"threadId": t, "error": {"message": "Reconnecting"}, "willRetry": True}) if do == "refused" else None
        say(id=99, method="item/permissions", params={"threadId": t})  # asks for leave; the answer must be no and must not stop anything
        say(method="item/completed", params={"threadId": t, "item": {"type": "agentMessage", "text": judged(text)}})
        say(method="thread/tokenUsage/updated", params={"threadId": t, "tokenUsage": {"last": {"inputTokens": 100, "cachedInputTokens": 90 if len(text) < 5 else 10, "outputTokens": 5}}})
        say(method="turn/completed", params={"threadId": t, "turn": {"id": turn, "status": "failed", "error": {"message": "stop", "codexErrorInfo": "usageLimitExceeded"}} if do == "limit" else {"id": turn, "status": "completed"}})
'''


class Shared(Base):
    def setUp(self):
        super().setUp()
        os.environ["PATH"] += ":/usr/bin:/bin:/usr/sbin"  # ps, lsof
        self.codex = self.tmp / "codex-home"
        self.codex.mkdir()
        os.environ["CODEX_HOME"] = str(self.codex)
        self.addCleanup(os.environ.pop, "CODEX_HOME", None)
        self.addCleanup(os.environ.pop, "FAKE_DO", None)
        state.set_enabled(True)
        self.fake("codex", SERVER)
        (self.work / "notes.md").write_text("\n".join("## Note %03d\nA plain day, %s, and that is all there is to say about it.\n" % (i, "FIT number %d" % i if i in (7, 150, 300) else "no news")
                                                      for i in range(1, 301)))

    def read(self, do=""):
        os.environ["FAKE_DO"] = do
        self.log.unlink(missing_ok=True)
        with um.patch.object(reader, "PIECES", ((3000, 3000), (3000, 3000), (4000, 4000))):
            text, err = self.server().call("read_long", {"files": ["notes.md"], "question": "Which fit?", "how": "It fits."}, 1)
        calls = [json.loads(x) for x in self.log.read_text().splitlines()]
        self.assertFalse([c for c in calls if alive(c["pid"])])
        self.assertFalse(list((state.home() / "conductor").glob("readers-*")))
        self.assertFalse(list(self.codex.glob("sessions/*")), "the text stays on disk")
        return text, err, calls

    def whole(self, text):
        self.assertIn("judged once: 300, and again: 300, never: 0", text)
        self.assertIn("opening them again only costs (3):\nnotes.md:20 [Note 007] | FIT number 7", text)

    def test_the_second_reader_takes_the_first_ones_place_and_knows_nothing_of_it(self):
        text, err, calls = self.read()
        self.assertFalse(err, text)
        self.whole(text)
        turns = [c for c in calls if c["kind"] == "turn/start"]
        self.assertEqual({c["before"] for c in turns}, {0})
        self.assertEqual(len({c["pid"] for c in calls}), 1)
        first = {c["thread"]: c["text"] for c in turns if not c["text"].endswith(reader.BACKWARDS)}
        second = [c for c in turns if c["text"].endswith(reader.BACKWARDS)]
        self.assertGreater(len(second), 3)
        for c in second:  # the same words in front, or the provider has nothing in its cache
            self.assertEqual(c["text"], first[c["thread"]] + reader.BACKWARDS)
        self.assertTrue(all("error" in c["said"] for c in calls if c["kind"] == "answer"))
        self.assertTrue(all(c["params"]["sandbox"] == "read-only" and c["params"]["approvalPolicy"] == "never" for c in calls if c["kind"] == "thread/start"))

    def test_it_is_started_bare(self):
        (self.codex / "config.toml").write_text('[mcp_servers.mine]\ncommand = "x"\n')
        _, _, calls = self.read()
        argv = " ".join(calls[0]["argv"])
        for said in ("--disable hooks --disable shell_tool", "mcp_servers.mine.enabled=false", "model_catalog_json=", "sqlite_home="):
            self.assertIn(said, argv)
        self.assertNotIn("steer", argv)
        bare = json.loads((state.home() / "conductor-models.json").read_text())["models"]
        self.assertEqual(bare, [{"slug": "gpt-6-luna", "tool_mode": None, "base_instructions": pool.SAY, "context_window": 1}])

    def test_no_reader_starts_when_codex_sends_elsewhere(self):
        (self.codex / "config.toml").write_text('model_provider = "corp"\n')
        self.log.write_text("")
        text, err = self.server().call("read_long", {"files": ["notes.md"], "question": "Which fit?", "how": "It fits."}, 1)
        self.assertIn("`corp`", text)
        self.assertEqual(self.log.read_text(), "")

    def test_whatever_it_cannot_do_a_process_for_each_reader_does(self):
        for do in ("old", "norevert", "die"):
            text, err, calls = self.read(do)
            self.assertFalse(err, (do, text))
            self.whole(text)
            self.assertIn("exec" if do != "norevert" else "turn/start", {c["kind"] for c in calls})
        for config in ('[mcp_servers."a.b"]\ncommand = "x"\n', "not toml ["):
            (self.codex / "config.toml").write_text(config)
            text, err, calls = self.read()
            self.whole(text)
            self.assertEqual({c["kind"] for c in calls}, {"exec"})

    def test_refused_connections_and_a_limit(self):
        with um.patch.object(reader, "LATE", (0, 0)):
            text, _, calls = self.read("refused")
        self.whole(text)
        text, err, _ = self.read("limit")
        self.assertTrue(err)
        self.assertTrue(state.resting("codex"))

    def test_what_a_killed_job_left_goes_with_the_next_one(self):
        old, kept, mine = state.home() / "conductor/readers-old", self.codex / "sessions/rollout-x.jsonl", self.codex / "sessions/mine.txt"
        old.mkdir(parents=True)
        kept.parent.mkdir()
        for f in (kept, mine):
            f.write_text("x")
        (old / "kept").write_text("%s\n%s\n" % (kept, mine))
        os.utime(old, (1, 1))
        pool.forget(old)
        self.assertEqual([Path(p).name for p in kept.parent.iterdir()], ["mine.txt"])
        self.assertFalse(old.exists())


if __name__ == "__main__":
    unittest.main()
