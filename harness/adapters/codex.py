"""Codex CLI 0.174 hooks: the Claude Code hooks.json format, but PostToolUse
`updatedToolOutput` is silently ignored there. The rewrite channel that works is `decision: "block"` + `reason`: the
model sees the reason text in place of the output. No context masking in Codex (PreModelRequest carries no messages).

Version drift: on for 0.x from FLOOR; an older or another major version is off; an unreadable version is on."""
import re

from . import Host, denied, notes_text, version_of

FLOOR = "0.174.0"


class Codex(Host):
    name = "codex"
    OFF = {"mask": "PreModelRequest carries no messages"}

    def verified(self, version):
        v, floor = version_of(version), version_of(FLOOR)
        return v is None or (v[0] == floor[0] and v >= floor)

    def events(self, payload, session):
        """Codex states an exit code only in an edit's result (`Exit code: 0`); a command's result has none."""
        out = super().events(payload, session)
        for e in out:
            m = e["type"] == "tool_result" and e["name"] == "edit" and re.match(r"Exit code: (\d+)", e["content"])
            if m:
                e["exit"] = int(m[1])
        return out

    def carries_notes(self, event_name, payload=None):
        if event_name == "PreToolUse":  # a refusal has no room for one
            return not denied(payload or {})
        return super().carries_notes(event_name, payload)

    def answer(self, payload, mode, notes=(), decision=None, session=None, shrunk=False):
        """A note before a command stands in the chat while the command runs (seen live in 0.174.0)."""
        out = super().answer(payload, mode, notes, decision, session, shrunk)
        text = notes_text(notes) if mode != "off" and not out and payload.get("hook_event_name") == "PreToolUse" else None
        return self.context("PreToolUse", text) if text else out

    def rewritable(self, payload):
        # a command inside a model-written script (tool `exec`) has an id `exec-<uuid>`: there a block raises in the script,
        # its later commands never run, and nothing else changes what the script sees (seen live in 0.174.0)
        return isinstance(payload.get("tool_response"), str) and not str(payload.get("tool_use_id")).startswith("exec-")

    def rewrite(self, payload, new_text):
        return {"decision": "block", "reason": new_text}


HOST = Codex()
