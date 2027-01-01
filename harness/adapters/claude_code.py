"""Claude Code hooks: condense through PostToolUse `updatedToolOutput`, keeping the tool's output
shape (Bash answers {stdout, stderr, interrupted, ...}; only stdout and stderr change).

Version drift: on for 2.x from FLOOR, the version the hooks were checked on; an older or another major version is off; a
version the forwarder could not read is on (the output shape is checked on every rewrite)."""
from . import Host, version_of

FLOOR = "2.1.336"


class ClaudeCode(Host):
    name = "claude-code"
    OFF = {"mask": "no Claude Code hook sees or edits the messages of a request"}

    def verified(self, version):
        v, floor = version_of(version), version_of(FLOOR)
        return v is None or (v[0] == floor[0] and v >= floor)

    def events(self, payload, session):
        out = super().events(payload, session)
        # a failed command goes to PostToolUseFailure, so a finished one seen here exited 0
        r = payload.get("tool_response")
        if payload.get("hook_event_name") == "PostToolUse" and payload.get("tool_name") == "Bash" and isinstance(r, dict) \
                and "stdout" in r and not r.get("interrupted") and not r.get("backgroundTaskId"):
            out = [{**e, "exit": 0} for e in out]
        return out

    def rewritable(self, payload):
        r = payload.get("tool_response")
        return isinstance(r, dict) and isinstance(r.get("stdout"), str) and isinstance(r.get("stderr", ""), str) and \
            not r.get("isImage") and not r.get("persistedOutputPath")  # already shown as a short preview of a saved file

    def names_original(self, payload):
        # other modes ask before a read outside the project
        return payload.get("permission_mode") in ("bypassPermissions", "auto")

    def rewrite(self, payload, new_text):
        resp = payload["tool_response"]
        new = {**resp, "stdout": new_text}
        if "stderr" in resp:
            new["stderr"] = ""  # stderr was folded into the condensed text
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": new}}


HOST = ClaudeCode()
