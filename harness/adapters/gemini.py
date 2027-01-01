"""Gemini CLI 0.74.1 hooks (its bundled docs/hooks/reference.md, and one probe of the real binary against a loopback fake
model). Command hooks in the user's settings.json; a payload names no tool call and no
version, so the forwarder adds the version at SessionStart and an event is known by the digest of its fields.

- condense: AfterTool `decision: "deny"` + `reason` is the only channel that replaces an output. The model then gets
  `{"error": reason}` whatever the command did, so the first line says so and gives the real exit code. The rest keeps
  the CLI's own `<untrusted_context>` wrapper and its exit code / signal / process lines.
- gate: AfterAgent `deny` sends the reason back as a new prompt. deny: BeforeTool `deny`. notes: `additionalContext`,
  which the CLI drops beside a `deny`: a note next to a rewrite goes at the end of the rewrite.
- mask is off: BeforeModel's `llm_request.messages` leaves out every tool result, so there is nothing to mask.

Version drift: on only for VERIFIED; an unknown version is off (a changed `deny` could hide an output)."""
import re

from . import LABEL, Host, denied, digest, normalize, tool_name

VERIFIED = ("0.74.1",)  # add a version only after checking it
EVENTS = {"SessionStart": "SessionStart", "BeforeAgent": "UserPromptSubmit", "BeforeTool": "PreToolUse",
          "AfterTool": "PostToolUse", "AfterAgent": "Stop", "SessionEnd": "SessionEnd"}
NAMES = {v: k for k, v in EVENTS.items()}
OPEN, CLOSE = "<untrusted_context>\nOutput: ", "\n</untrusted_context>"
# the lines the shell tool adds after the output, last first; the exit code only when it is not 0
META = [re.compile(p) for p in (r"Process Group PGID: \d+", r"Background PIDs: .*", r"Signal: .*", r"Exit Code: (-?\d+)", r"Error: .*")]


def unwrap(text):
    """(output, metadata lines as one text, what the command did) of run_shell_command's llmContent, or None for any
    other text (a cancelled or backgrounded command, another tool's result)."""
    if not isinstance(text, str) or not text.startswith(OPEN) or not text.endswith(CLOSE):
        return None
    body, tail, ended = text[len(OPEN):-len(CLOSE)], "", "exited 0"
    for i, rx in enumerate(META):
        head, nl, last = body.rpartition("\n")
        if nl and (m := rx.fullmatch(last)):
            body, tail = head, "\n" + last + tail
            ended = "exited " + m[1] if i == 3 else "did not exit normally" if i in (2, 4) and ended == "exited 0" else ended
    return body, tail, ended


class Gemini(Host):
    name = "gemini"
    OFF = {"mask": "the BeforeModel hook's messages leave out tool results, and no other hook sees the request"}

    def verified(self, version):
        return version in VERIFIED

    def translate(self, p):
        ev = EVENTS.get(p.get("hook_event_name")) if isinstance(p.get("hook_event_name"), str) else None
        if ev is None:
            return None
        out = {**p, "hook_event_name": ev, "event_id": digest(p.get("hook_event_name"), p.get("timestamp"), p.get("tool_name"),
                                                              p.get("tool_input"))}
        if ev == "PostToolUse":
            r = p.get("tool_response")
            out["tool_response"] = r = r.get("llmContent") if isinstance(r, dict) else r
            if tool_name(p.get("tool_name")) == "shell" and (got := unwrap(r)):
                out["tool_response"], out["tail"], out["ended"] = got
        return out

    def event_id(self, p):
        # without a timestamp two equal events look the same: then none is dropped
        return p["event_id"] if isinstance(p.get("timestamp"), str) and p["hook_event_name"] != "SessionStart" else None

    def events(self, p, session):
        if p["hook_event_name"] == "UserPromptSubmit" and str(p.get("prompt") or "").startswith(LABEL):
            return []  # the gate's own facts, back as the prompt AfterAgent asked for
        evs = normalize(p)
        for e in evs:
            if e["type"] == "tool_result" and p.get("tail"):
                e["content"] += p["tail"]
        return evs

    def names_original(self, p):
        return False  # its file tools stay in the workspace

    def rewritable(self, p):
        return "tail" in p

    def rewrite(self, p, new_text):
        head, _, body = new_text.partition("\n")
        return {"decision": "deny", "reason": "%s Gemini CLI marks every replaced output as an error; the command %s.\n%s%s%s%s" % (
            head, p["ended"], OPEN, body, p["tail"], CLOSE)}

    def context(self, event_name, text):
        return super().context(NAMES[event_name], text)

    def block_stop(self, reason):
        return {"decision": "deny", "reason": reason}

    def deny(self, reason):
        return {"decision": "deny", "reason": reason}

    def answer(self, payload, mode, notes=(), decision=None, session=None, shrunk=False):
        out = super().answer(payload, mode, notes, decision, session, shrunk)
        if "reason" in out and "hookSpecificOutput" in out:
            out["reason"] += "\n" + out.pop("hookSpecificOutput")["additionalContext"]
        return out


HOST = Gemini()
