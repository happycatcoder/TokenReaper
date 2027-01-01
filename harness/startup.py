"""What a Claude Code chat loads before its first prompt, and which of it recent chats never used: read from Claude Code's own session
files. The format is not documented, so a record that looks different is skipped and `reaper slim` says less. Sizes are characters / 4."""
import json
import re
import time
from pathlib import Path

from .bill import recent

DAYS, CHATS = 30, 10  # nothing is called unused on fewer chats
USED = re.compile(r'"type":\s?"tool_use"')
SLASH = re.compile(r"<command-name>/?([\w:.-]+)</command-name>")
NAMED = re.compile(r'## ([\w:.-]+)\s*\n\s*This connector is named "([^"\n]{1,60})"')


def server(tool):
    """The MCP server of a tool's name, or None."""
    return tool.split("__")[1] if tool.startswith("mcp__") and tool.count("__") >= 2 else None


def _lines(path, *marks):
    with open(path, errors="replace") as f:
        for line in f:
            if any(m in line for m in marks):
                try:
                    d = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(d, dict):
                    yield d


def loaded(path):
    """{(kind, name): tokens} of one session file's start: tool, server, skill, agent, file, note; {} when it holds none."""
    out, names = {}, {}

    def add(kind, name, text):
        if isinstance(name, str):
            out[kind, name] = out.get((kind, name), 0) + len(text) / 4
    for d in _lines(path, '"attachment"', '"api-request-shape"', '"type":"assistant"'):
        if d.get("type") == "assistant":
            break
        a = d.get("attachment") if isinstance(d.get("attachment"), dict) else {}
        try:
            if d.get("type") == "api-request-shape" and not any(k == "tool" for k, _ in out):
                for t in d["shape"]["tools"]:
                    s = server(t["name"])
                    add(*(("server", s) if s else ("tool", t["name"])), json.dumps(t, ensure_ascii=False))
            elif a.get("type") == "skill_listing":
                for x in re.split(r"\n(?=- )", a["content"]):
                    n = next((n for n in sorted(a["names"], key=len, reverse=True) if x.startswith("- %s:" % n) or x.startswith("- %s (" % n)), None)
                    if n:
                        add("skill", n, x)
            elif a.get("type") == "instructions":
                for f in a["files"]:
                    add("file", f["path"], f["content"])
            elif a.get("type") == "agent_listing_delta":
                for n, x in zip(a["addedTypes"], a["addedLines"]):
                    if n not in a.get("builtInTypes", ()):
                        add("agent", n, x)
            elif a.get("type") == "deferred_tools_delta":
                for n in a["addedNames"]:
                    if server(n):
                        add("server", server(n), n + "\n")
            elif a.get("type") == "mcp_instructions_delta":
                for n, x in zip(a["addedNames"], a["addedBlocks"]):
                    add("server", re.sub(r"[^\w-]", "_", n), x)
                    names.update(NAMED.findall(x))
            elif a.get("type") == "hook_additional_context":
                add("note", "hooks", "".join(a["content"]))
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            continue
    return {(k, names.get(n, n)): (round(v), n) for (k, n), v in out.items()}


def used(folder, days=DAYS, budget=20.0):
    """(names of the skills, agents and MCP servers called in recent chats, number of chats read, whether all were read)."""
    since, t0, got, chats = time.time() - days * 86400, time.monotonic(), set(), 0
    for _, p in recent(folder.rglob("*.jsonl"), since):
        if time.monotonic() - t0 > budget:
            return got, chats, False
        try:
            records = list(_lines(p, '"tool_use"', "<command-name>"))  # shortcut: one file's matching lines in memory
        except OSError:
            continue
        chats += "subagents" not in p.parts
        for d in records:
            c = d["message"].get("content") if isinstance(d.get("message"), dict) else None
            if isinstance(c, str):
                got.update(("skill", n) for n in SLASH.findall(c))
            for b in c if isinstance(c, list) else ():
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and d.get("type") == "user":
                    got.update(("skill", n) for n in SLASH.findall(str(b.get("text"))))
                if b.get("type") != "tool_use":
                    continue
                i = b.get("input") if isinstance(b.get("input"), dict) else {}
                n = str(b.get("name"))
                if server(n):
                    got.add(("server", server(n)))
                elif n == "Skill":
                    got.add(("skill", str(i.get("skill")).lstrip("/")))
                elif n in ("Agent", "Task"):
                    got.add(("agent", str(i.get("subagent_type"))))
    return got, chats, True


def hooked(claude):
    """Names of the installed plugins that ship hooks: they work without ever being called."""
    out = set()
    for d in (claude / "plugins" / "cache").glob("*/*/*"):  # marketplace/plugin/version
        try:
            m = json.loads((d / ".claude-plugin" / "plugin.json").read_text(errors="replace"))
        except (OSError, ValueError, RecursionError):
            m = {}
        m = m if isinstance(m, dict) else {}
        if "hooks" in m or (d / "hooks" / "hooks.json").is_file():
            out |= {d.parent.name, str(m.get("name"))}
    return out


def report(folder, cwd):
    """{tokens, parts, unused: [{what, tokens}], chats} for the newest chat of `cwd`, else of any folder; None without a readable one."""
    def newest(files):
        for _, p in recent(files)[:20]:
            try:
                if got := loaded(p):
                    return got
            except OSError:
                continue
    here = folder / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    got = newest(here.glob("*.jsonl")) or newest(folder.glob("*/*.jsonl"))
    if not got:
        return None
    parts = {}
    for (kind, _), (n, _) in got.items():
        parts[kind] = parts.get(kind, 0) + n
    calls, chats, whole = used(folder)
    own = {p.name for d in (folder.parent / "skills", Path(cwd) / ".claude" / "skills") if d.is_dir() for p in d.iterdir()}
    groups = {}
    for (kind, name), (n, raw) in got.items():
        if kind == "skill" and ":" not in raw and raw not in own or raw.startswith("ccd_"):
            continue  # part of Claude Code or its app: nothing a user can take out
        if kind in ("skill", "agent"):  # one plugin's skills and agents go together: that is what can be switched off
            plugin = raw.split(":")[0] if ":" in raw else None
            g = groups.setdefault(("plugin", plugin) if plugin else (kind, name), [0, False])
        elif kind == "server":
            m = re.fullmatch(r"plugin_(.+)_[^_]+", raw)
            g = groups.setdefault(("plugin", m[1]) if m else ("MCP server", name), [0, False])
        else:
            continue
        g[0], g[1] = g[0] + n, g[1] or (kind, raw) in calls
    keep = {("plugin", n) for n in hooked(folder.parent)} | {("plugin", "reaper")}
    unused = [{"what": "%s '%s'" % k, "tokens": n} for k, (n, was) in groups.items() if not was and k not in keep and k[1] != "reaper"] if chats >= CHATS and whole else []
    return {"tokens": sum(parts.values()), "parts": parts, "unused": sorted(unused, key=lambda x: -x["tokens"]), "chats": chats, "days": DAYS}
