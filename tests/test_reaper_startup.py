import io
import json
import os
import tempfile
import unittest
import unittest.mock as um
from pathlib import Path

from harness import install, reaper, startup

ATT = lambda **a: {"type": "attachment", "attachment": a}  # noqa: E731
START = [
    {"type": "api-request-shape", "shape": {"tools": [{"name": "Bash", "description": "b" * 400}, {"name": "mcp__maps__find", "description": "m" * 800}]}},
    ATT(type="skill_listing", names=["kit:draw", "mine", "built-in"], content="- kit:draw: %s\n- mine: %s\n- built-in: %s" % ("d" * 400, "e" * 200, "f" * 900)),
    ATT(type="instructions", files=[{"path": "/x/CLAUDE.md", "content": "c" * 4000}]),
    ATT(type="deferred_tools_delta", addedNames=["mcp__mail__send", "WebFetch"]),
    ATT(type="mcp_instructions_delta", addedNames=["mail"], addedBlocks=["## mail\nThis connector is named \"Post\", x"]),
    ATT(type="skill_listing", names=3), ATT(type="instructions"), {"type": "attachment", "attachment": 5}]
CALL = lambda name, **i: {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": i}]}}  # noqa: E731


class Startup(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name)
        (self.home / "skills" / "mine").mkdir(parents=True)
        self.chats = self.home / "projects" / "-work"
        self.chats.mkdir(parents=True)

    def write(self, n, *calls):
        for i in range(n):
            (self.chats / ("%d.jsonl" % i)).write_text("\n".join(json.dumps(x, separators=(",", ":")) for x in (*START, *calls)) + "\nnot json \"tool_use\"\n")

    def unused(self):
        return [x["what"] for x in startup.report(self.home / "projects", "/work")["unused"]]

    def test_sizes_come_from_the_newest_chat(self):
        self.write(1, CALL("Bash"))
        parts = startup.report(self.home / "projects", "/work")["parts"]
        self.assertEqual(parts["file"], 1000)
        self.assertGreater(parts["server"], 200)
        self.assertLess(parts["tool"], 130)

    def test_only_what_no_chat_used_and_a_user_can_remove_is_named(self):
        self.write(12, CALL("Bash"))
        self.assertEqual(self.unused(), ["MCP server 'maps'", "plugin 'kit'", "skill 'mine'", "MCP server 'Post'"])
        self.write(12, CALL("mcp__maps__find"), CALL("Skill", skill="kit:draw"), {"type": "user", "message": {"content": "<command-name>/mine</command-name>"}})
        self.assertEqual(self.unused(), ["MCP server 'Post'"])

    def test_nothing_is_called_unused_on_few_chats_or_without_records(self):
        self.write(3, CALL("Bash"))
        self.assertEqual(self.unused(), [])
        self.assertIsNone(startup.report(self.home / "none", "/work"))

    def test_a_plugin_with_hooks_is_not_called_unused(self):
        self.write(12, CALL("Bash"))
        for name, file, text in (("kit", "hooks/hooks.json", "{}"), ("other", ".claude-plugin/plugin.json", '{"name": "kit", "hooks": {}}')):
            p = self.home / "plugins" / "cache" / "market" / name / "1.0" / file
            p.parent.mkdir(parents=True)
            p.write_text(text)
            self.assertNotIn("plugin 'kit'", self.unused(), file)
            p.unlink()
        self.assertIn("plugin 'kit'", self.unused())

    def test_odd_records_and_files_are_skipped(self):
        self.write(12, CALL("Bash"))
        odd = [ATT(type="agent_listing_delta", addedTypes=[5, ["a"]], addedLines=["x", "y"]), ATT(type="instructions", files=[{"path": 5, "content": "c"}]),
               CALL(5), CALL(["a"])]
        deep = '{"type":"assistant","tool_use":%s1%s}' % ("[" * 200_000, "]" * 200_000)
        with (self.chats / "odd.jsonl").open("w") as f:
            f.write("\n".join([*(json.dumps(x, separators=(",", ":")) for x in (*odd[:2], *START, *odd[2:])), deep]))
        (self.chats / "gone.jsonl").symlink_to(self.home / "none")
        (self.chats / "dir.jsonl").mkdir()
        shut = self.chats / "shut.jsonl"
        shut.write_text("{}")
        shut.chmod(0)
        got = startup.report(self.home / "projects", "/work")
        self.assertEqual(got["chats"], 13 + os.access(shut, os.R_OK))  # root reads it anyway
        self.assertIn("plugin 'kit'", [x["what"] for x in got["unused"]])

    def test_the_command(self):
        self.write(12, CALL("Bash"))
        out = io.StringIO()
        with um.patch.object(install, "claude_dir", lambda: self.home):
            self.assertEqual(reaper.main(["slim"], out, {}, False), 0)
        self.assertIn("no skill, agent or tool called in 12 chats", out.getvalue())
        self.assertIn("plugin 'kit'", out.getvalue())


if __name__ == "__main__":
    unittest.main()
