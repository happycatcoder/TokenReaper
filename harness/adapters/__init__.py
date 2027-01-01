"""Host hook adapters for the compression plugin.

A host's raw hook JSON becomes normalized events (v1/v2) for the daemon's advisors, and the daemon's
answer becomes that host's hook output. Pure functions, standard library only; no network, no keys, no provider.

A `tool_result` may also carry: `exit` (int, only where the host states it), `failed` (the host says the call failed)
and, added by the daemon before the gate reads it, `changed` (absolute paths the call wrote; see harness/advise.py).

Shared rules (every host):
- `env` is dropped from the payload before anything else sees it (opencode hands hooks the full shell env).
- `transcript_path` is never opened here; only usage numbers may ever be read from it, elsewhere.
- Every rewrite is labelled `[tokenReaper] ...`; gate texts state facts, never commands.
- Commands another tool wrapped are left alone (one owner per job).
"""
import hashlib
import json
import re
import shlex

from .. import carry, condense, guard, percall

LABEL = "[tokenReaper]"
STOP_BLOCKS = 3  # completion-gate blocks per session, then the host stops freely
FACT_MAX = 300
FACTS_MAX = 4
COMMAND_MAX = 32_000  # characters of a shell command the advisors read (their parsers cost most on commands)
ARG_MAX = 200_000  # characters of any other argument or output
# what a host may support; Host.capabilities() answers each with True or the reason it is off
FEATURES = ("condense", "mask", "gate", "deny", "note", "slim", "route_in", "route_out")
VERSION = re.compile(r"(\d{1,6})\.(\d{1,6})(?:\.(\d{1,6}))?")
# a hold makes the answer the last message but one: `claude -p`, a script and the parent of a subagent read only the last
WHOLE = "\nThe reader may see only the next message, so it has to hold the complete final answer again, in the form that was asked for."
# a fact is a statement of what was measured; one that opens like an order is dropped (Codex refused such a reason)
IMPERATIVE = re.compile(r"^\s*(?:please|you (?:must|should|need)|run|execute|call|fix|try|retry|rerun|install|"
                        r"restore|undo|delete|remove)\b", re.I)
PREFIX = re.compile(r"^(?:\s*(?:cd\s+\S+\s*&&|env\s+|time\s+|\w+=\S*\s+))*\s*")
TOOL_NAMES = {"bash": "shell", "shell": "shell", "exec_command": "shell", "local_shell": "shell", "read": "read",
              "write": "write", "edit": "edit", "multiedit": "edit", "apply_patch": "edit",
              "run_shell_command": "shell", "read_file": "read", "write_file": "write", "replace": "edit"}


def scrub(payload):
    """The payload without `env` (top level and inside tool_input). Returns a new dict; never logs."""
    if not isinstance(payload, dict):
        return {}
    p = {k: v for k, v in payload.items() if k != "env"}
    if isinstance(p.get("tool_input"), dict) and "env" in p["tool_input"]:
        p["tool_input"] = {k: v for k, v in p["tool_input"].items() if k != "env"}
    return p


def tool_name(name):
    n = str(name or "")
    return TOOL_NAMES.get(n.lower(), n)


def command_of(tool_input):
    """The shell command a tool input carries (a string, or Codex's argv list), else ''."""
    if not isinstance(tool_input, dict):
        return ""
    c = tool_input.get("command", tool_input.get("cmd", ""))
    if isinstance(c, list):
        if len(c) >= 3 and c[0] in ("bash", "sh", "zsh") and c[1] in ("-c", "-lc"):
            return str(c[2])
        return shlex.join(str(x) for x in c)
    return str(c or "")


def _program(names, then):
    """`names` as the first word, quoted or behind a path or not, then `then`."""
    return r"""(?:"(?:[^"\n]*/)?(?:%s)"|'(?:[^'\n]*/)?(?:%s)'|(?:[^\s"']*/)?(?:%s))%s""" % (names, names, names, then)


# as each tool's README writes it (token-saver: its hook_pretool.py)
WRAPPERS = re.compile("|".join((
    _program("rtk", r"(?=\s|$)"), _program("squeez|tokenjuice|tokenade", r"\s+wrap(?=\s|$)"),
    _program("slimctx", r"\s+run(?=\s|$)"), _program("lean-ctx", r"\s+-c(?=\s|$)"),
    _program(r"python[\d.]*", r"""\s+["']?[^\s"']*token[-_]saver[^\s"']*/wrap\.py["']?(?=\s)"""))))


def wrapped(command):
    """The match (True: token-saver's variable) when another tool wraps this command, after cd/env/VAR= prefixes."""
    command = command or ""
    start = PREFIX.match(command).end()
    return WRAPPERS.match(command, start) or ("TOKEN_SAVER_SESSION=" in command[:start] or None)


def digest(*parts):
    raw = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:24]


def call_id(payload):
    for k in ("tool_use_id", "call_id", "tool_call_id"):
        if isinstance(payload.get(k), str) and payload[k]:
            return payload[k][:128]
    raw = json.dumps([payload.get("turn_id"), payload.get("tool_name"), payload.get("tool_input")], sort_keys=True,
                     default=str)
    return "h" + hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]


def response_text(resp):
    """A tool response as one text: a plain string (Codex), or Claude Code's {stdout, stderr} for Bash, else JSON."""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict) and ("stdout" in resp or "stderr" in resp):
        out, err = str(resp.get("stdout") or ""), str(resp.get("stderr") or "")
        return out + ("\n" + err if out and err else err)
    try:
        return json.dumps(resp)[:200_000]
    except (TypeError, ValueError):
        return str(resp)[:200_000]


def _capped(x, limit, depth=4):
    """`x` with its strings cut to `limit` characters (nested ones too); what nests deeper is dropped."""
    if isinstance(x, str):
        return x[:limit]
    if isinstance(x, (dict, list)) and not depth:
        return None
    if isinstance(x, dict):
        return {k: _capped(v, limit, depth - 1) for k, v in x.items()}
    return [_capped(v, limit, depth - 1) for v in x] if isinstance(x, list) else x


def version_of(text):
    """(major, minor, patch) of a version string, or None."""
    m = VERSION.match(text) if isinstance(text, str) else None
    return tuple(int(x or 0) for x in m.groups()) if m else None


def normalize(payload):
    """Normalized events for one hook payload (already scrubbed): a list, maybe empty."""
    ev = payload.get("hook_event_name")
    if ev == "SessionStart":
        return [{"type": "start", "cwd": payload.get("cwd"), "source": payload.get("source"),
                 "model": payload.get("model"), "version": payload.get("host_version")}]
    if ev == "PreToolUse":
        name, args = tool_name(payload.get("tool_name")), payload.get("tool_input")
        return [{"type": "tool_call", "id": call_id(payload), "name": name,
                 "arguments": _capped(args, COMMAND_MAX if name == "shell" else ARG_MAX) if isinstance(args, dict) else {}}]
    if ev == "PostToolUseFailure":  # Claude Code: the call failed; `error` starts "Exit code N" for a command that ran
        error = str(payload.get("error") or "")[:ARG_MAX]
        m = None if payload.get("is_interrupt") else re.match(r"Exit code (-?\d+)", error)
        return [{"type": "tool_result", "id": call_id(payload), "name": tool_name(payload.get("tool_name")),
                 "content": error, "failed": True, **({"exit": int(m[1])} if m else {})}]
    if ev == "PostToolUse":
        return [{"type": "tool_result", "id": call_id(payload), "name": tool_name(payload.get("tool_name")),
                 "content": response_text(payload.get("tool_response"))[:ARG_MAX]}]
    if ev == "UserPromptSubmit":  # the task text: commands in backticks there are the gate's shipped check
        return [{"type": "prompt", "text": str(payload.get("prompt") or "")[:20000]}]
    if ev in ("Stop", "SubagentStop"):
        return [{"type": "stop", "subagent": ev == "SubagentStop", "stop_hook_active": bool(payload.get("stop_hook_active"))}]
    if ev == "SessionEnd":
        return [{"type": "end", "reason": payload.get("reason")}]
    return []


# a line of a run's output that says something went wrong; a file or log being viewed is held to the log words only (source
# code names exceptions everywhere)
ERROR_LINE = re.compile(
    r"\b(?:ERROR|FATAL|FAILED|FAIL|CRITICAL|PANIC|Killed|EACCES|ENOENT|ENOSPC)\b|\b(?:error|fatal|failed|failure|exception|panic|"
    r"aborted|timeout|timed out)(?=[:\s\[(!,.]|$)|\w(?:Error|Exception)\b|^\s*not ok\b|^\s*[\u2715\u2716\u2717\u25cf]|^E\s{2,}\S|"
    r"\bpanicked at\b|segmentation fault|core dumped|\bnot found\b|no such file|permission denied|undefined reference|"
    r"unresolved|^traceback|^caused by:|out of memory", re.I)
LOG_LINE = re.compile(r"\b(?:ERROR|FATAL|CRITICAL|PANIC|SEVERE)\b|^\s*Caused by:|^\s*Traceback|^(?:\w+\.)*\w*(?:Error|Exception): |"
                      r"^panic: |^(?:fatal )?error[:\[]")
FINE_LINE = re.compile(r"\bPASSED\b|^\s*(?:ok\b|PASS\b|[\u2713\u2714])|\.\.\. ok$|\b(?:SKIPPED|XFAIL)\b")
ZERO = re.compile(r"\b(?:0|no|without)\s+(?:\w+\s+)?(?:errors?|failures?|failed|exceptions?)\b", re.I)
# a smaller cut costs more than it saves when the model asks for the rest again: 34 % of the cuts, 6 % of the saving
SAVED_MIN = 2000
# Text a command prints to be read (cat, sed -n, grep) stays whole up to here: 11 of 25 such cuts were asked for again, some of those were cut
# again, and each time costs a request. Claude Code itself bounds an output at 30,000.
VIEW_WHOLE = 30_000
KEPT_LINES, KEPT_CHARS, SHRUNK_MAX, AROUND = 20, 3000, 13_600, 200


def _says(rx, line):
    """`line` matches `rx` and is not a passing test's line or a count of zero."""
    return bool(rx.search(line)) and not FINE_LINE.search(line) and bool(rx.search(ZERO.sub("", line)))


def keep_errors(text, new, rx=ERROR_LINE):
    """`new` (the condensed `text`) plus the error lines it lost, verbatim under their line numbers: one of each kind
    first, at most KEPT_LINES, the rest counted. A line past condense.LINE_MAX gives the part around its error."""
    have, shapes, first, more = set(map(str.strip, new.split("\n"))), set(), [], []
    left = 0
    for i, line in enumerate(text.split("\n"), 1):
        if len(line) > condense.LINE_MAX:
            at = next((m for m in rx.finditer(line) if line[max(0, m.start() - 20):m.end() + 20] not in new), None)
            if at is None:
                continue
            line = "[...] %s [...]" % line[max(0, at.start() - AROUND):at.end() + AROUND]
        elif not rx.search(line) or line.strip() in have or not _says(rx, line):
            continue
        shape = re.sub(r"\d+", "0", line)
        if shape not in shapes and len(shapes) < KEPT_LINES:
            shapes.add(shape)
            first.append((i, line))
        elif len(more) < KEPT_LINES:
            more.append((i, line))
        else:
            left += 1
    room, out = min(KEPT_CHARS, SHRUNK_MAX - len(new)), []
    for i, line in first + more:
        if len(out) < KEPT_LINES and len(line) + 20 <= room:
            room -= len(line) + 20
            out.append((i, line))
        else:
            left += 1
    if not out:
        return new
    return "%s\n[error lines from the omitted part]\n%s%s" % (
        new, "\n".join("line %d: %s" % x for x in sorted(out)), "\n[%d more lines like these]" % left if left else "")


def _first_cut(command, text):
    """A file view past percall.FIRST_CUT characters: about two thirds from its start, one third from its end, and for a
    whole file the map of its headings and definitions. The file is still there to read the rest from."""
    limit = percall.FIRST_CUT
    new = condense.ends(text, limit * 2 // 3, limit // 3) if len(text) > limit else None
    span = new and carry.view_span("shell", {"command": command})
    outline = span and span[1:] == (1, None) and carry.outline(text)
    return new + "\n" + outline if outline else new


def _shrink_text(command, text, cut=True):
    """Condensed text or None: recognised noisy commands (test/build/install), long file views, long unknown output.
    An error line is never lost (keep_errors). `cut`: file views are held to the engine's first cut, half of view()'s."""
    if not text:
        return None
    command = command[:COMMAND_MAX]
    if condense.VIEW.search(command):
        if len(text) <= VIEW_WHOLE:
            return None
        new, rx = (_first_cut(command, text) if cut else condense.view(text)), LOG_LINE
    else:
        new, rx = condense.condense(command, None, text) or condense.trim(text), ERROR_LINE
    return new and keep_errors(text, new, rx)


def shrink(payload, cut=True):
    """(new_text, saved_chars, lines) for a shell tool's output, or None. Never touches wrapped commands, non-shell
    tools, or output already labelled by us."""
    if tool_name(payload.get("tool_name")) != "shell":
        return None
    command = command_of(payload.get("tool_input"))
    if wrapped(command):
        return None
    text = response_text(payload.get("tool_response"))
    if LABEL in text[:200]:
        return None
    new = _shrink_text(command, text, cut)
    if new is None or len(text) - len(new) < SAVED_MIN:
        return None
    lines = text.count("\n") + 1
    head = "%s %d lines condensed to %d; omitted ranges are marked and can be re-read.\n" % (
        LABEL, lines, new.count("\n") + 1)
    return head + new, len(text) - len(new) - len(head), lines


def denied(payload):
    """Why a shell command that reruns a check until it passes is not run (guard.retry_loop, the engine's rule), or None."""
    if tool_name(payload.get("tool_name")) != "shell":
        return None
    command = command_of(payload.get("tool_input"))[:COMMAND_MAX]
    found = guard.retry_loop(command)
    if not found and (m := wrapped(command)) and m is not True:  # a wrapper takes the command as one quoted word
        try:
            found = guard.retry_loop((shlex.split(command[m.end():]) or [""])[-1])
        except ValueError:
            pass
    return found and ("%s not run: this command reruns a check until it passes (%s). The rule is fixed, so do not "
                      "retry it: the same command is refused again." % (LABEL, " ".join(found.split())[:120]))


def facts_text(facts):
    """The gate's facts as one labelled block, or None when no fact survives (imperatives dropped, capped)."""
    keep = []
    for f in facts or ():
        f = " ".join(str(f).split())[:FACT_MAX]
        if f and not IMPERATIVE.match(f):
            keep.append(f)
    if not keep:
        return None
    return "%s %s" % (LABEL, "; ".join(keep[:FACTS_MAX]))


def notes_text(notes):
    out = [" ".join(str(n.get("text", "")).split())[:n.get("max", 400)] for n in notes or () if isinstance(n, dict)]
    out = [t for t in out if t]
    return ("%s %s" % (LABEL, " | ".join(out))) if out else None


NOTE_EVENTS = ("PostToolUse", "PostToolUseFailure", "SessionStart", "UserPromptSubmit")


class Host:
    """A host's output dialect. Subclasses say how a rewrite, a note and a stop block are expressed."""
    name = ""
    OFF = {}  # feature -> why this host does not have it

    def capabilities(self):
        """{feature: True, or the reason it is off}, for every one of FEATURES."""
        never = {"route_in": "compression only: no request is ever sent into this CLI",
                 "route_out": "compression only: this CLI's requests stay with it and are never sent elsewhere"}
        return {f: never.get(f) or self.OFF.get(f) or True for f in FEATURES}

    def verified(self, version):
        """Whether the host version its SessionStart hook reported (None: unknown) is one whose hooks were checked."""
        return True

    def rewritable(self, payload):
        """Whether the tool response has the shape this host was seen to send."""
        return True

    def event_id(self, payload):
        """One id per event where the host names its events, so one sent twice counts once; else None."""
        kind = {"PreToolUse": "pre", "PostToolUse": "post", "PostToolUseFailure": "post"}.get(payload.get("hook_event_name"))
        cid = next((payload[k] for k in ("tool_use_id", "call_id", "tool_call_id") if isinstance(payload.get(k), str) and payload[k]), None)
        return "%s:%s" % (kind, cid[:128]) if kind and cid else None

    def names_original(self, payload):
        """Whether the model can read a file under HARNESS_HOME, outside the project, without being stopped."""
        return True

    def shrink(self, payload, cut=True):
        return shrink(payload, cut) if self.rewritable(payload) else None

    def translate(self, payload):
        """A host's raw payload in the shared hook shape, or None to do nothing with it."""
        return payload

    def events(self, payload, session):
        """Normalized events for a translated payload; `session` is the live one, or None."""
        return normalize(payload)

    def rewrite(self, payload, new_text):
        raise NotImplementedError

    def context(self, event_name, text):
        return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": text}}

    def deny(self, reason):
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}

    def block_stop(self, reason):
        return {"decision": "block", "reason": reason}

    def answer(self, payload, mode, notes=(), decision=None, session=None, shrunk=False):
        """The hook's output for `payload` in `mode`. `session` carries the stop-block count; `shrunk` is shrink()'s
        result when the caller already has it (False: compute it here). Unknown shapes give {}."""
        if mode == "off":
            return {}
        ev = payload.get("hook_event_name")
        if ev == "PreToolUse":
            text = denied(payload) if mode == "on" else None
            return self.deny(text) if text else {}
        out = {}
        if ev == "PostToolUse":
            s = self.shrink(payload) if shrunk is False else shrunk
            if s is not None:
                out = self.rewrite(payload, s[0])
        if ev in ("Stop", "SubagentStop"):
            facts = decision.get("facts") if isinstance(decision, dict) else None
            text = facts_text(facts)
            if text and not payload.get("stop_hook_active") and session is not None and \
                    getattr(session, "stop_blocks", 0) < STOP_BLOCKS:
                session.stop_blocks = getattr(session, "stop_blocks", 0) + 1
                return self.block_stop(text + WHOLE)
            return {}
        if ev in NOTE_EVENTS:
            text = notes_text(notes)
            if text:
                ctx = self.context(ev, text)
                hso = {**out.get("hookSpecificOutput", {}), **ctx["hookSpecificOutput"]}
                out = {**out, "hookSpecificOutput": hso}
        return out

    def carries_notes(self, event_name, payload=None):
        return event_name in NOTE_EVENTS
