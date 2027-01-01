"""opencode 2.x plugin events. The plugin (hosts/opencode/tokenreaper.ts) forwards
raw events `{event, sessionID, version, features, cwd, ...}` to `POST /api/hook/opencode` and applies the answer:
`{"deny"}` (execute.before throws), `{"result", "note"}` (execute.after), `{"mask": {call id: text}}` (context hook),
`{"synthetic": {id, text}}` (a resume message after a succeeded execution: opencode has no stop veto).

Version drift: a feature is on only when the version is one that was observed and the plugin found its API; anything
else answers {} and the host runs unchanged."""
from .. import context
from . import LABEL, Host, denied, digest, normalize, notes_text

VERIFIED = ("2.4.5",)  # observed live; add a version only after checking it
FEATURES = ("tool", "context", "gate")
NEEDS = {"tool_before": "tool", "tool_after": "tool", "context": "context", "stop": "gate"}
KEEP = 16000  # tokens of tool results left unmasked (as many as the engine keeps)
MAX_CHARS = 2_000_000


class OpenCode(Host):
    name = "opencode"

    def verified(self, version):
        return version is None or version in VERIFIED  # translate() already reads it on every event

    def event_id(self, p):
        if p.get("hook_event_name") == "Stop":
            return "stop:" + p["event_id"][:128] if p.get("event_id") else None
        return super().event_id(p)

    def translate(self, p):
        """The shared hook shape for one plugin event, or None when its feature is not verified here."""
        ev = p.get("event")
        features = p.get("features") if isinstance(p.get("features"), list) else []
        if p.get("version") not in VERIFIED:
            return None
        need = NEEDS.get(ev)
        if need and (need not in FEATURES or need not in features):
            return None
        out = {"session_id": p.get("sessionID"), "cwd": p.get("cwd")}
        if ev == "start":
            out.update(hook_event_name="SessionStart", source="opencode")
        elif ev == "compaction":  # the note waits for the next tool result, opencode's one place for it
            out.update(hook_event_name="SessionStart", source="compact")
        elif ev in ("tool_before", "tool_after"):
            name = str(p.get("tool") or "")
            args = dict(p["input"]) if isinstance(p.get("input"), dict) else {}
            if "filePath" in args:
                args["file_path"] = args.pop("filePath")
            args.pop("env", None)
            out.update(tool_name="apply_patch" if name == "patch" else name, tool_input=args,
                       tool_use_id=str(p.get("id") or "")[:128], hook_event_name="PreToolUse")
            if ev == "tool_after":
                out.update(hook_event_name="PostToolUse", tool_response=str(p.get("text") or ""),
                           failed=p.get("status") != "completed")
        elif ev == "context":
            out.update(hook_event_name="Context", results=p.get("results"), prompt=p.get("prompt"))
        elif ev == "stop":
            out.update(hook_event_name="Stop", stop_hook_active=False, event_id=str(p.get("id") or ""))
        elif ev == "end":
            out.update(hook_event_name="SessionEnd", reason="deleted")
        else:
            return None
        return out

    def events(self, p, session):
        if p.get("hook_event_name") != "Context":
            return normalize(p)
        text = p.get("prompt")
        if not isinstance(text, str) or not text or text.startswith(LABEL) or \
                digest(text[:20000]) in getattr(session, "prompts", ()):
            return []
        return [{"type": "prompt", "text": text[:20000]}]

    def carries_notes(self, event_name, payload=None):
        return event_name == "PostToolUse" and not (payload or {}).get("failed")

    def block_stop(self, reason):
        return {"synthetic": {"text": reason}}

    def answer(self, payload, mode, notes=(), decision=None, session=None, shrunk=False):
        if mode == "off":
            return {}
        ev = payload.get("hook_event_name")
        if ev == "Context":
            text = payload.get("prompt")
            if session is not None and isinstance(text, str):
                session.prompts.add(digest(text[:20000]))
            return mask(payload.get("results")) if mode == "on" else {}
        if ev == "PreToolUse":
            text = denied(payload) if mode == "on" else None
            return {"deny": text} if text else {}
        if ev == "PostToolUse":
            if payload.get("failed"):
                return {}
            s = self.shrink(payload) if shrunk is False else shrunk
            out = {"result": s[0]} if s is not None else {}
            note = notes_text(notes)
            if note:
                out["note"] = note
            return out
        if ev == "Stop":
            out = super().answer(payload, mode, (), decision, session)
            if out:
                key = payload.get("event_id") or out["synthetic"]["text"]
                out["synthetic"]["id"] = "msg_tr_" + digest(payload.get("session_id"), key)
            return out
        return {}


def mask(results):
    """{call id: placeholder} for the old tool results of one request (context.mask: stable as the session grows). The
    plugin sends only each result's id, length and first line, which is all a placeholder holds."""
    msgs = []
    for r in results if isinstance(results, list) else []:
        if isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("n"), int):
            n = max(0, min(r["n"], MAX_CHARS))
            head = str(r.get("head") or "").split("\n", 1)[0][:80]
            msgs.append({"role": "tool", "tool_call_id": r["id"], "content": (head + "\n").ljust(n)[:n]})
    if not msgs:
        return {}
    view = context.mask(msgs, KEEP, low=KEEP // 3)[0]
    out = {new["tool_call_id"]: "%s %s" % (LABEL, new["content"])
           for old, new in zip(msgs, view)
           if new["content"] != old["content"] and len(new["content"]) + len(LABEL) + 1 < len(old["content"])}
    return {"mask": out} if out else {}


HOST = OpenCode()
