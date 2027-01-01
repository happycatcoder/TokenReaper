"""Gemini CLI 0.74.1's hook side, faked from its own bundle and one probe of the real binary against a loopback fake
model: user settings.json `hooks`, `bash -c <command>`, the event JSON on stdin, SIGTERM to
that one process at `timeout` ms, and a result only once the hook's pipes are closed (so a forked child that outlives the
shell is waited for). stdout, or stderr when stdout is empty, is parsed; text that is no JSON becomes a systemMessage."""
import json
import os
import re
import subprocess
import threading
import time


class FakeGemini:
    def __init__(self, settings, cwd, env=None, sid="0b7c2a54-1111-4222-8333-444455556666"):
        self.settings, self.cwd, self.sid = settings, str(cwd), sid
        self.env = dict(os.environ if env is None else env)
        self.messages, self.slowest, self.n = [], 0.0, 0

    def fire(self, event, **fields):
        """The merged hook output of `event` (0.74.1 mergeWithOrDecision, for the keys our hooks use)."""
        self.n += 1
        payload = {"session_id": self.sid, "transcript_path": self.cwd + "/nope.jsonl", "cwd": self.cwd,
                   "hook_event_name": event, "timestamp": "2026-12-24T06:46:30.%06dZ" % self.n, **fields}
        return self.send(payload)

    def send(self, payload):
        with open(self.settings) as f:
            defs = json.load(f).get("hooks", {}).get(payload["hook_event_name"], [])
        out = {}
        for d in defs:
            if payload.get("tool_name") and d.get("matcher") not in (None, "", "*") and \
                    not re.search(d["matcher"], payload["tool_name"]):
                continue
            for h in d["hooks"]:
                got = self.run(h, payload)
                for k, v in (got or {}).items():
                    if k == "hookSpecificOutput":
                        out.setdefault(k, {}).update(v)
                    else:
                        out[k] = v
        if "systemMessage" in out:
            self.messages.append(out["systemMessage"])
        return out

    def run(self, h, payload):
        t = time.monotonic()
        p = subprocess.Popen(["bash", "-c", h["command"]], cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env={**self.env, "GEMINI_SESSION_ID": self.sid})
        late = threading.Event()
        timer = threading.Timer(h.get("timeout", 60000) / 1000, lambda: (late.set(), p.send_signal(15)))
        timer.start()
        o, e = p.communicate(json.dumps(payload).encode())  # returns at pipe close, as the CLI's `close` event
        timer.cancel()
        self.slowest = max(self.slowest, time.monotonic() - t)
        text = o.decode().strip() or e.decode().strip()
        if late.is_set() or not text:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return {"systemMessage": text}

    @staticmethod
    def shell_result(output, code=0):
        """run_shell_command's llmContent."""
        parts = ["Output: " + (output or "(empty)")] + (["Exit Code: %d" % code] if code else []) + ["Process Group PGID: 4242"]
        return "<untrusted_context>\n%s\n</untrusted_context>" % "\n".join(parts)

    def tool(self, name, args, result):
        """What the model gets for one tool call: ("output" | "error", text)."""
        b = self.fire("BeforeTool", tool_name=name, tool_input=args)
        if b.get("decision") in ("deny", "block"):
            return "error", b["reason"]
        a = self.fire("AfterTool", tool_name=name, tool_input=args, tool_response={"llmContent": result, "returnDisplay": result})
        if a.get("decision") in ("deny", "block"):
            return "error", a["reason"]
        ctx = a.get("hookSpecificOutput", {}).get("additionalContext")
        if ctx and isinstance(result, str):
            result += "\n\n<hook_context>%s</hook_context>" % ctx.replace("<", "&lt;").replace(">", "&gt;")
        return "output", result
