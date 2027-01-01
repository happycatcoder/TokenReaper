"""`reaper auto`: the prompt hook does what the small models can finish and lets everything else through. Codex is a program with fixed answers."""
import json
import os
import subprocess
import sys
import unittest
import unittest.mock as um
from pathlib import Path

from test_reaper_lean import Agent

from conductor import auto, lean, run, state
from harness import install

DONE = "@@ a.py 1-1\nx = 2\n@@ check\ntrue\n@@ report\nIt is two now.\nDONE"
OPEN = "@@ report\nI cannot.\nOPEN"


class Auto(Agent):
    def setUp(self):
        super().setUp()
        self.first.stop()
        self.addCleanup(self.first.start)
        for k in [k for k in os.environ if k.startswith("CLAUDE")]:
            del os.environ[k]
        install.set_team(True, "on")
        self.log = self.home / "session.jsonl"
        self.log.write_text("")

    def ask(self, text, *answers, host="claude-code", sid="s", **more):
        open(os.environ["FAKE_LOG"], "w").close()
        os.environ["ONCE"] = json.dumps(answers)
        return auto.answer({"session_id": sid, "cwd": str(self.work), "prompt": text, "transcript_path": str(self.log), "permission_mode": "default", **more}, host, [])

    def asked(self):
        return [json.loads(x)["stdin"] for x in Path(os.environ["FAKE_LOG"]).read_text().splitlines()]

    def test_a_change_is_done_and_the_main_model_hears_of_it_later(self):
        got = self.ask("make x two, please", "CHANGE", DONE)
        self.assertEqual(got["decision"], "block")
        self.assertIn("TokenReaper did this with gpt-6-luna. Claude was not used.\n\nIt is two now.\n\nchanged files (1): a.py\n", got["reason"])
        self.assertNotIn("tokens read", got["reason"])
        self.assertEqual((self.work / "a.py").read_text(), "x = 2\n")
        self.assertEqual(len((state.home() / "conductor/do.jsonl").read_text().splitlines()), 1)  # `reaper saved` counts it
        self.ask("and now back to one", "CHANGE", DONE.replace("x = 2", "x = 1"))
        self.assertTrue(all("make x two, please" in x for x in self.asked()))  # both small requests know what was done before
        told = self.ask("why did you do that?", "OTHER")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("make x two, please", told)
        self.assertIn("and now back to one", told)
        self.assertIsNone(self.ask("and what does it mean?", "OTHER"))  # told once

    def test_off_deletes_what_auto_mode_kept(self):
        self.ask("make x two, please", "CHANGE", DONE)
        kept = lambda: [p for p in (state.home() / "conductor/auto").iterdir() if p.stat().st_size]
        self.assertIn("make x two, please", kept()[0].read_text())
        self.assertEqual(self.reaper("off")[0], 0)
        self.assertEqual(kept(), [])

    def test_what_goes_on_as_typed(self):
        for text, more in (("ok", {}), ("/compact now please", {}), ("you: make x two", {}), ("make x two [Image #1]", {}), ("make x two now", {"permission_mode": "plan"}),
                           ("make x two now", {"attachments": [1]}), ("use sk-" + "proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD here", {}),
                           ("connect with password=hunter2horse now", {}), ("put the token: q8Zr41LmPw into conf.py", {}), ("the password is hunter2horse, use it", {})):
            self.assertIsNone(self.ask(text, **more), (text, more))
            self.assertEqual(self.asked(), [], text)
        for word in ("OTHER", "I would say CHANGE", ""):
            self.assertIsNone(self.ask("make x two now", word))
        self.assertEqual((self.work / "a.py").read_text(), "x = 1\n")

    def test_a_codex_that_sends_elsewhere_gets_nothing_from_here(self):
        conf = self.home / ".codex/config.toml"
        conf.parent.mkdir(exist_ok=True)
        gate = '[model_providers.corp]\nbase_url = "https://ai.corp.example/v1"\n'
        said = lambda: (run.elsewhere() or "")
        for text, name in (('model_provider = "corp"\n' + gate, "`corp`"), ('profile = "work"\n[profiles.work]\nmodel_provider = "corp"\n' + gate, "`corp`"),
                           ('openai_base_url = "https://ai.corp.example/v1"\n', "ai.corp.example"), ('chatgpt_base_url = "http://127.0.0.1:9/"\n', "127.0.0.1"),
                           ('model_provider = "corp" and a slip\n', "cannot be read")):
            conf.write_text(text)
            self.assertIsNone(self.ask("make x two now", "CHANGE", DONE), text)
            self.assertEqual(self.asked(), [], text)
            self.assertIn(name, said())
            for argv in (["do", "make x two"], ["auto"]):
                r = subprocess.run([sys.executable, "-P", "-m", "harness.reaper", *argv], cwd=self.work, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": run.REPO})
                self.assertEqual((r.returncode, r.stdout.strip()), (1, said()), argv)
            job = lean.Ladder("make x two", str(self.work), 60)  # as Claude's tool starts it
            job.run()
            self.assertIn(name, job.report)
            self.assertEqual(self.asked(), [], text)
        for text in ('model = "gpt-6"\n' + gate, 'model_provider = "openai"\nchatgpt_base_url = "https://chatgpt.com/backend-api/"\n',
                     'model_provider = "openai"\n[profiles.other]\nmodel_provider = "corp"\n', "a slip\n"):
            conf.write_text(text)
            self.assertEqual(said(), "", text)
        self.assertEqual(self.ask("make x two now", "CHANGE", DONE)["decision"], "block")

    def test_a_plain_question_waits_for_no_small_model(self):
        for text in ("what does a.py do? one sentence", "Why is x one?", "ok, explain a.py", "is x one here?", "how does the loader work?"):
            self.assertIsNone(self.ask(text, "CHANGE", DONE), text)
            self.assertEqual(self.asked(), [], text)
        for text in ("why is x one? fix it", "when x is empty it crashes", "what about two?", "is it possible to rename x?", "does not work with 0", "why is x one\nit has to be two",
                     "do what a.py says in its first line"):
            self.assertIsNone(self.ask(text, "OTHER"), text)
            self.assertEqual(len(self.asked()), 1, text)

    def test_nothing_happens_when_it_is_off_or_nobody_sees_it(self):
        with um.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            self.assertIsNone(self.ask("make x two now"))
        self.log.write_text('{"type":"session_meta","payload":{"originator":"codex_exec","source":"exec"}}\n')
        self.assertIsNone(self.ask("make x two now", host="codex", turn_id="t"))
        state.rest("codex", 60)
        self.assertIsNone(self.ask("make x two now"))
        state.rest("codex", -1)
        install.set_team(True)
        self.assertIsNone(self.ask("make x two now"))
        self.assertEqual(self.asked(), [])

    def test_a_message_typed_while_the_main_model_works_is_not_taken(self):
        def codex(*items):
            self.log.write_text("".join(json.dumps({"type": t, "payload": p}) + "\n" for t, p in items))
        meta, mine = ("session_meta", {"source": "cli"}), {"internal_chat_message_metadata_passthrough": {"turn_id": "t2"}}
        codex(meta, ("response_item", {"type": "message", "role": "assistant", **mine}))
        self.assertIsNone(self.ask("make x two now", host="codex", turn_id="t2"))
        codex(meta, ("turn_context", {"turn_id": "t3", "sandbox_policy": {"type": "read-only"}}))
        self.assertIsNone(self.ask("make x two now", host="codex", turn_id="t3"))
        for last in ({"role": "assistant", "stop_reason": "tool_use", "content": []}, {"role": "user", "content": [{"type": "tool_result"}]}):
            self.log.write_text(json.dumps({"type": last["role"], "message": last}) + "\n")
            self.assertIsNone(self.ask("make x two now"))
        self.assertEqual(self.asked(), [])
        codex(meta, ("response_item", {"type": "message", "role": "assistant", **mine}), ("turn_context", {"turn_id": "t3", "sandbox_policy": {"type": "workspace-write"}}))
        self.assertEqual(self.ask("make x two now", "CHANGE", DONE, host="codex", turn_id="t3")["decision"], "block")
        self.assertIn("talked before this", self.asked()[0])

    def test_a_task_nobody_finished_goes_to_the_main_model_with_what_is_there(self):
        got = self.ask("make x two now", "CHANGE", *[OPEN] * 20)
        self.assertNotIn("decision", got)
        self.assertIn("did not finish", got["hookSpecificOutput"]["additionalContext"])

    def test_a_check_that_needs_longer_goes_to_the_main_model_at_once(self):
        with um.patch.object(lean, "CHECK_FOR", 1):
            told = self.ask("make x two now", "CHANGE", DONE.replace("\ntrue\n", "\nsleep 60\n"))["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(len(self.asked()), 2)  # the sorting and the job
        for said in ("it needs longer", "changed files (1): a.py", "`sleep 60`", "make x two now"):
            self.assertIn(said, told)

    def test_ask_offers_and_waits(self):
        install.set_team(True, "ask")
        for reply, want in (("go", "x = 2\n"), ("yes please", "x = 2\n"), ("no", "x = 1\n"), ("what is x?", "x = 1\n")):
            (self.work / "a.py").write_text("x = 1\n")
            got = self.ask("make x two now", "CHANGE", sid=reply)
            self.assertIn("Reply `go`", got["reason"])
            got = self.ask(reply, DONE, sid=reply)
            self.assertEqual((self.work / "a.py").read_text(), want)
            self.assertEqual("decision" not in got, "make x two now" in json.dumps(got))  # the main model never saw it
            self.assertIsNone(self.ask("go", sid=reply + "x"))  # an offer holds for one message of its own session

    def test_an_offer_is_never_lost(self):
        def offered(sid):
            install.set_team(True, "ask")
            self.log.write_text("")
            (self.work / "a.py").write_text("x = 1\n")
            self.assertEqual(self.ask("make x two now", "CHANGE", sid=sid)["decision"], "block")
        offered("a")
        self.log.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result"}]}}) + "\n")
        self.assertIn("make x two now", json.dumps(self.ask("go", sid="a")))
        offered("b")
        install.set_team(True)
        self.assertIn("make x two now", json.dumps(self.ask("go", sid="b")))
        offered("c")
        self.assertIn("The request:\\nmake x two now", json.dumps(self.ask("go", *[OPEN] * 20, sid="c")))

    def test_a_deleted_file_that_git_does_not_hold_is_kept(self):
        (self.work / "notes.txt").write_text("only here\n")
        got = self.ask("delete the notes and make x two", "CHANGE", DONE.replace("@@ check", "@@ notes.txt gone\n@@ check"))["reason"]
        self.assertFalse((self.work / "notes.txt").exists())
        self.assertIn("notes.txt (deleted)", got)
        copy = got.split("notes.txt (a copy: ")[1].split(")")[0]
        self.assertEqual(Path(copy).read_text(), "only here\n")

    def test_nothing_is_lost_when_our_folder_cannot_be_written(self):
        install.set_team(True, "ask")
        with um.patch.object(auto.Memory, "save", return_value=False):
            self.assertIsNone(self.ask("make x two now", "CHANGE"))
        self.ask("make x two now", "CHANGE")
        with um.patch.object(auto.Memory, "save", return_value=False):
            self.assertIn("The request:\\nmake x two now", json.dumps(self.ask("go", DONE)))
        install.set_team(True, "on")
        with um.patch.object(auto.lean.Ladder, "compose", side_effect=TypeError):
            got = json.dumps(self.ask("make x two now", "CHANGE", DONE, sid="c"))
        self.assertIn("broke off (TypeError)", got)
        self.assertIn("The request:\\nmake x two now", got)

    def test_a_codex_that_cannot_sort_is_asked_once_in_ten_minutes(self):
        with um.patch.object(auto.lean, "options", return_value=[]):
            self.assertIn("does not list its models", self.ask("make x two now", "CHANGE", DONE)["systemMessage"])
        self.assertEqual(self.asked(), [])  # the bare message would have been a task to it
        self.assertIsNone(self.ask("make x two now", "CHANGE", DONE))
        self.assertEqual(self.asked(), [])
        state.rest("auto", -1)
        self.assertEqual(self.ask("make x two now", "CHANGE", DONE)["decision"], "block")

    def test_what_the_user_saves_meanwhile_is_not_the_jobs_work(self):
        real = lean.run.run_codex

        def saves(job, res):
            (self.work / "mine.txt").write_text("me")
            return real(job, res)
        nothing = "@@ check\ntrue\n@@ report\nIt is so already.\nDONE"
        with um.patch.object(lean.run, "run_codex", saves):
            self.assertNotIn("decision", self.ask("make x two now", "CHANGE", nothing, nothing))

    def test_earlier_work_is_told_with_a_task_that_was_given_up(self):
        self.ask("make x two, please", "CHANGE", DONE)
        got = json.dumps(self.ask("now rename it all", "CHANGE", *[OPEN] * 20))
        self.assertIn("make x two, please", got)
        self.assertIn("did not finish", got)

    def test_what_the_audit_found(self):
        nothing = "@@ check\ntrue\n@@ report\nIt is so already.\nDONE"
        self.assertNotIn("decision", self.ask("make x two now", "CHANGE", nothing, nothing))  # said to be done, nothing changed
        self.log.write_text('{"type":"session_meta","payload":{"source":"cli"}}\n{"type":"turn_context","payload":{"turn_id":"t","collaboration_mode":{"mode":"plan"},"sandbox_policy":{"type":"workspace-write"}}}\n')
        self.assertIsNone(self.ask("make x two now", "CHANGE", DONE, host="codex", turn_id="t", sid="p"))
        self.log.write_text("")
        with auto.alone(str(self.work)):
            self.assertIn("Another session", json.dumps(self.ask("make x two now", "CHANGE", DONE, sid="l")))
        with um.patch.object(auto.lean.Ladder, "run", side_effect=SystemExit), self.assertRaises(SystemExit):  # Esc, or the hook's limit
            self.ask("make x two now", "CHANGE", sid="e")
        self.assertIn("stopped before it ended", json.dumps(self.ask("why?", sid="e")))
        for i in range(8):
            (self.work / "a.py").write_text("x = 1\n")
            self.ask("request %d " % i + "w" * 900, "CHANGE", DONE.replace("It is two now.", "r" * 1400), sid="m")
        told = json.dumps(self.ask("why was that?", "OTHER", sid="m"))
        self.assertTrue(all("request %d" % i in told for i in range(8)))
        for bad in ("[]", '{"turns": 5, "told": "x", "offer": 1}'):
            auto.Memory("s").path.write_text(bad)
            self.assertEqual(auto.Memory("s").turns, [])
        self.assertEqual((self.work / "a.py").read_text(), "x = 2\n")
        (self.work / ".gitignore").write_text("CLAUDE.local.md\n")
        (self.work / "CLAUDE.local.md").write_text("Never edit a.py\n")
        self.assertNotIn("decision", self.ask("make x one now", "CHANGE", DONE, sid="r") or {})

    def test_a_script_that_an_app_starts_is_left_alone(self):
        fake = self.tmp / "claude"
        fake.write_text("#!/bin/sh\n%s -c 'from conductor import auto; print(auto.scripted())'\n:\n" % sys.executable)
        fake.chmod(0o755)
        env = {**os.environ, "PYTHONPATH": str(install.REPO)}
        got = [subprocess.run([str(fake), *a], capture_output=True, text=True, env=env, timeout=30).stdout.strip() for a in (["-p", "hello"], [])]
        self.assertEqual(got, ["True", "False"])

    def test_a_check_finds_the_modules_of_the_callers_pythonpath(self):
        """PYTHONPATH also starts us: the project's own has to come through that, in the hook and in the command."""
        (self.work / "src").mkdir()
        (self.work / "src/mine.py").write_text("")
        done = DONE.replace("\ntrue\n", "\n%s -c 'import mine, importlib.util as u; assert not u.find_spec(\"conductor\")'\n" % sys.executable)
        r = subprocess.run([str(install.REPO / "install.sh"), "--command-only"], env={**os.environ, "PATH": "/usr/bin:/bin", "PYTHON": sys.executable}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        hook = install.auto_hook(install.values(), "codex")["hooks"][0]["command"]
        event = json.dumps({"session_id": "p", "cwd": str(self.work), "prompt": "make x two now", "transcript_path": str(self.log), "turn_id": "t"})
        for argv, answers in ((["sh", "-c", hook], ("CHANGE", done)), ([str(self.home / ".local/bin/reaper"), "do", "make x two"], (done,))):
            for path, good in (("src", True), (None, False)):
                (self.work / "a.py").write_text("x = 1\n")
                open(os.environ["FAKE_LOG"], "w").close()
                env = {**os.environ, "ONCE": json.dumps([*answers, *[OPEN] * 9]), **({"PYTHONPATH": path} if path else {})}
                got = subprocess.run(argv, cwd=self.work, input=event, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual('"decision": "block"' in got.stdout or argv[1] == "do" and got.returncode == 0, good, (argv, path, got))

    def test_our_path_is_never_handed_on(self):
        ours = run.REPO
        for path, saved, want in ((ours, None, None), (ours, "", None), (ours, "src:lib", "src:lib"), (ours + ":src", None, "src"), ("src", None, "src"), (None, None, None)):
            env = {k: v for k, v in (("PYTHONPATH", path), ("TOKENREAPER_PYTHONPATH", saved)) if v is not None}
            self.assertEqual(run.callers(env), {"PYTHONPATH": want} if want else {}, env)

    def test_each_window_gets_the_form_it_shows(self):
        out = {"decision": "block", "reason": "R"}
        self.assertEqual(auto.held(out, "codex"), out)
        self.assertEqual(auto.held(out, "claude-code"), {"continue": False, "stopReason": "R"})
        with um.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}):
            self.assertEqual(auto.held(out, "claude-code")["decision"], "block")

    def test_the_users_rules_go_along_in_codex_only(self):
        d = self.home / ".codex"
        d.mkdir(exist_ok=True)
        (d / "AGENTS.md").write_text("Always use tabs.")
        with um.patch.dict(os.environ, {"CODEX_HOME": str(d)}):
            self.assertIn("use tabs", auto.rules("codex"))
            self.assertEqual(auto.rules("claude-code"), "")

    def test_long_texts_are_read_and_the_answer_is_the_report(self):
        (self.work / "notes").mkdir()
        for i in range(20):
            (self.work / ("notes/%d.md" % i)).write_text("One of the parcels was lost on the way.\n" * 300)
        ask = "Go through notes/ and tell me which parcels were lost"
        for word, answer in (("CHANGE", "All of them.\nDONE"), ("READ", "DONE"), ("READ", "I guess all of them.\nDONE")):  # no reader read a thing
            self.assertNotIn("reason", self.ask(ask, word, answer), answer)
            self.assertIn("there are readers", self.asked()[0])
        with um.patch.object(lean.Ladder, "reads", lambda job: [{"model": "gpt-6-luna", "input_tokens": 9, "cached_input_tokens": 0, "output_tokens": 1}]):
            self.assertNotIn("reason", self.ask(ask, "READ", "DONE"))
            self.assertIn("All of them.", self.ask(ask, "READ", "All of them.\nDONE")["reason"])

    def test_a_larger_project_is_done_by_asking_for_its_parts(self):
        (self.work / "big.py").write_text("y = 1\n" * 10_000)
        got = self.ask("make x two now", "CHANGE", "@@ look\na.py", "@@ a.py 1\nx = 2\n@@ check\ngrep -q 2 a.py\n@@ report\nIt is two now.\nDONE", "@@ report\nDONE")
        self.assertIn("It is two now.", got["reason"])
        self.assertEqual((self.work / "a.py").read_text(), "x = 2\n")

    def test_the_command_puts_the_hook_in_and_takes_it_out(self):
        cfg = self.home / ".codex/hooks.json"
        cfg.parent.mkdir(exist_ok=True)

        def hooks():
            return [h for e in json.loads(cfg.read_text())["hooks"]["UserPromptSubmit"] for h in e["hooks"]]
        install.set_team(False)
        install.install("codex")
        self.assertEqual(len(hooks()), 1)
        rc, out = self.reaper("auto")
        self.assertEqual(rc, 0, out)
        self.assertIn("type as always", out)
        self.assertEqual(len(hooks()), 2)
        run = subprocess.run(hooks()[1]["command"], shell=True, input="nonsense", capture_output=True, text=True, timeout=30)
        self.assertEqual((run.returncode, run.stdout), (0, ""))  # whatever goes wrong, the prompt goes on
        self.reaper("auto", "ask")
        self.assertEqual((install.auto_mode(), len(hooks())), ("ask", 2))
        self.reaper("auto", "off")
        self.assertEqual((install.auto_mode(), install.team(), len(hooks())), (None, True, 1))
        self.assertEqual(self.reaper("auto", "nonsense")[0], 2)
        self.reaper("auto")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.work)
        self.reaper("off", "--project")
        self.assertIsNone(self.ask("make x two now", "CHANGE", DONE))
        install.uninstall("codex")
        self.assertFalse(cfg.exists() and "conductor" in cfg.read_text())


if __name__ == "__main__":
    unittest.main()
