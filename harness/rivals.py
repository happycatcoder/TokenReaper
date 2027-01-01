"""Other token savers and agent mods named in the CLIs' settings. Read-only, bounded, fails open; an
entry holds a tool's name and the file it was found in, never a value, token or environment entry."""
import os
import re
import shlex
import tomllib
from pathlib import Path

from . import install, jsonc

MAX_BYTES, SCRIPT_BYTES, MAX_ITEMS = 1 << 20, 1 << 16, 200
OURS = re.compile(r"harness[./]hookfwd|tokenreaper|/api/hook/", re.I)
# kind: (overlap, names, what to do); first match wins
KINDS = {
    "rtk": ("rewrites shell commands", "rtk", ""),
    "shell": ("shortens shell output", "squeez token-saver slimctx tokenjuice", "`reaper shell off`, or remove %s"),
    "pick": ("works on the same tool output", "token-optimizer-mcp context-mode lean-ctx Tokenade",
             "use one of the two: `reaper off`, or remove %s"),
    "optimizer": ("may shorten shell output", "Token_Optimizer",
                  "keep its Bash compression off (TOKEN_OPTIMIZER_BASH_COMPRESS=0), or `reaper shell off`"),
    "proxy": ("compresses what was already cut", "Headroom Tamp", "not together: `reaper off`, or turn %s off"),
    "memory": ("session memory", "claude-mem", ""),
    "index": ("code index over MCP", "Serena code-review-graph codebase-memory", ""),
    "savior": ("may rewrite shell commands", "Token_Savior", "keep its Bash rewrite (TS_BASH_REWRITE) off"),
    "terse": ("reply and code rules", "caveman ponytail", "`reaper terse off`"),
    "mask": ("hides old tool results", "DCP", "`reaper mask off`"),
    "router": ("sends requests to other models", "claude-code-router", ""),
}
PATTERNS = {"token-optimizer-mcp": "token[-_]optimizer[-_]mcp|ooples", "lean-ctx": "lean[-_]?ctx",
            "DCP": "dynamic[-_]context[-_]pruning|opencode[-_]dcp|dcp"}
KNOWN = tuple((n.replace("_", " "), re.compile(r"(?<![a-z0-9])(?:%s)(?![a-z0-9])" % PATTERNS.get(n, re.sub("[-_]", "[-_]", n)),
                                               re.I), kind) for kind, v in KINDS.items() for n in v[1].split())
# hook event, shell tool names, how a hook replaces an output
REPLACES = {"claude": ("PostToolUse", ("Bash",), r"updatedToolOutput"),
            "codex": ("PostToolUse", ("Bash", "shell", "exec_command"), r"decision\W{1,6}block"),
            "gemini": ("AfterTool", ("run_shell_command",), r"decision\W{1,6}deny")}


def _read(path, limit=MAX_BYTES):
    try:
        p = Path(path)
        if p.name in install.FORBIDDEN or not p.is_file() or p.stat().st_size > limit:
            return ""
        return p.read_text(errors="replace")
    except (OSError, ValueError):
        return ""


def _load(path):
    try:
        d = (tomllib.loads if path.suffix == ".toml" else jsonc.loads)(_read(path) or "{}")
    except (ValueError, RecursionError):
        return {}
    return d if isinstance(d, dict) else {}


def _dict(d, key):
    v = d.get(key)
    return v if isinstance(v, dict) else {}


def _list(x):
    return x[:MAX_ITEMS] if isinstance(x, list) else []


def _items(d):
    """(kind, text to match, a hook's (event, matcher)) of all a settings file names."""
    for ev, entries in list(_dict(d, "hooks").items())[:MAX_ITEMS]:
        for e in _list(entries):
            for h in _list(e.get("hooks") if isinstance(e, dict) else None):
                if isinstance(h, dict) and isinstance(h.get("command"), str):
                    yield "hook", h["command"][:4000], (ev, e.get("matcher"))
    for key in ("enabledPlugins", "plugins", "plugin", "features", "model_providers"):
        v = d.get(key)
        if isinstance(v, dict):
            v = [k for k, x in v.items() if (x.get("enabled", True) if isinstance(x, dict) else x)]
        for x in _list(v):
            x = x[0] if isinstance(x, list) and x else x
            if isinstance(x, str):
                yield "plugin", x, None
    mcp = _dict(d, "mcp")
    servers = _dict(d, "mcpServers") or _dict(d, "mcp_servers") or _dict(mcp, "servers") or mcp
    for name, v in list(servers.items())[:MAX_ITEMS]:
        v = v if isinstance(v, dict) else {}
        words = [name, *(_list(v.get("command")) or [v.get("command")]), *_list(v.get("args"))]  # matched only
        yield "mcp", " ".join(w for w in words if isinstance(w, str))[:4000], None
    for x in (_dict(d, "statusLine").get("command"), d.get("model_provider")):
        if isinstance(x, str):
            yield "setting", x, None


def _sources(cwd):
    cc, cx, gm, oc = install.claude_dir(), install.codex_dir(), install.gemini_dir(), install.opencode_dir()
    files = [("claude", p) for p in (cc / "settings.json", cwd / ".claude" / "settings.json",
                                     cwd / ".claude" / "settings.local.json", cwd / ".mcp.json")]
    files += [("codex", d / n) for d in (cx, cwd / ".codex") for n in ("hooks.json", "config.toml")]
    files += [("gemini", d / "settings.json") for d in (gm, cwd / ".gemini")]
    files += [("opencode", d / n) for d in (oc, cwd, cwd / ".opencode") for n in ("opencode.json", "opencode.jsonc")]
    for host, p in files:
        for item in _items(_load(p)):
            yield host, p, *item
    folders = [("gemini", gm / "extensions")]
    folders += [("opencode", d / n) for d in (oc, cwd / ".opencode") for n in ("plugins", "plugin")]
    for host, folder in folders:
        try:
            names = sorted(os.listdir(folder))[:MAX_ITEMS]
        except OSError:
            continue
        for name in names:
            yield host, folder / name, "plugin", name, None
    for p in (d / n for d in (oc, cwd / ".opencode") for n in ("dcp.jsonc", "dcp.json")):
        if p.is_file():
            yield "opencode", p, "plugin", "dcp", None


def _program(command):
    """(name, path) of a hook's program or script; never its arguments (secrets)."""
    try:
        words = [w for w in shlex.split(command) if not re.match(r"\w+=", w)]
    except ValueError:
        words = []
    while len(words) > 1 and re.match(r"(?:python[\d.]*|node|bun|deno|bash|sh|zsh|ruby|npx|env)$", os.path.basename(words[0])):
        if words[1] in ("-c", "-m", "-e"):  # inline code or a module: only the interpreter is named
            return os.path.basename(words[0]), None
        words = [w for w in words[1:] if not w.startswith("-")]
    if not words:
        return None, None
    name = os.path.basename(words[0])
    return (name if re.fullmatch(r"[\w.@-]{1,60}", name) else None), words[0]


def _replaces(host, cwd, command, event, matcher):
    """The name of a hook that replaces shell output, else None: its command or its script says so."""
    want, tools, marker = REPLACES[host]
    if event != want or isinstance(matcher, str) and matcher not in ("", "*") and \
            not any(re.search(matcher, t) for t in tools):
        return None
    name, path = _program(command)
    if path:
        path = os.path.expanduser(re.sub(r"\$\{?CLAUDE_PROJECT_DIR\}?", lambda _: str(cwd), path))
    if re.search(marker, command) or path and re.search(marker, _read(os.path.join(cwd, path), SCRIPT_BYTES)):
        return name or "unnamed"
    return None


def detect(cwd, extras):
    """[{name, where, overlaps, action, choose}]; `extras`: our shell, mask and terse switches."""
    cwd, shell = Path(cwd), extras["shell"]
    found, unknown = {}, {}
    for host, path, kind, text, hook in _sources(cwd):
        try:
            if OURS.search(text):
                continue
            if known := next((k for k in KNOWN if k[1].search(text)), None):
                found.setdefault(known[0], (known[2], str(path), set()))[2].add(kind)
            elif hook and host in REPLACES and (name := _replaces(host, cwd, text, *hook)):
                unknown.setdefault(name, str(path))
        except Exception:  # fail open: one odd entry (a bad matcher) never hides the others or breaks `reaper`
            continue
    out = []

    def add(name, where, overlaps, todo):
        out.append({"name": name, "where": where, "overlaps": overlaps, "action": todo or "nothing", "choose": bool(todo)})

    for name, (kind, where, seen) in found.items():
        overlaps, _, todo = KINDS[kind]
        applies = {"shell": shell, "optimizer": shell, "savior": shell and seen & {"hook", "plugin"},
                   "terse": extras["terse"] != "off", "mask": extras["mask"]}.get(kind, True)
        add(name, where, overlaps, todo.replace("%s", name) if applies else "")
    for name, where in unknown.items():
        add("another hook changes shell output: %s" % name, where, "replaces shell output",
            "`reaper shell off`, or remove that hook" if shell else "")
    return out
