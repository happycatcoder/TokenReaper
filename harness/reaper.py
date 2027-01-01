"""The `reaper` command: turns tokenReaper on and off in the agent CLIs found here, and shows what it saves.

Start at `main`: it reads the arguments (`parse`) and calls the function of the verb from COMMANDS; `on`, `lite` and
`off` all go to `v_mode`. Every verb function takes `o`, the Out it writes to, and `a`, the dictionary `parse` made.
With `--json` it returns the data instead of writing lines, and `main` prints that. `HELP` lists the verbs.

CLI names (claude, codex, opencode, gemini) limit on/lite/off to those CLIs; `--project` limits them to the current
folder. Output: at most four ANSI colours, none with NO_COLOR or without a terminal, and about 8 lines for a verb (`on`
may add 3 for conflicts). The command talks to this machine only; netguard refuses every other connection."""
import difflib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import REAPER_VERSION, bill, daemon, hookfwd, install, netguard, osdep, rivals, startup, terse

HOSTS = {"claude": "claude-code", **{h: h for h in install.INSTALL}}
SWITCHES = ("cut", "recap", "recall", "peers", "comments", "shell", "mask")  # the verbs that are only on or off
VERBS = ("on", "lite", "off", "status", "terse", *SWITCHES, "window", "slim", "bill", "saved", "dash", "team", "keys",
         "auto", "codex", "do", "version", "help")
LEVELS = (*terse.TERSE, "off")
GREEN, YELLOW, RED, DIM = "32", "33", "31", "2"
MODE_COLOR = {"on": GREEN, "lite": YELLOW, "off": RED}
APP_PATHS = ("/Applications/tokenReaper.app", "~/Applications/tokenReaper.app")
APP_BIN = "tokenreaper-desktop"
HELP = """reaper auto           turn it on, then type as always: clear jobs go to cheaper models
reaper auto ask       the same, but it asks before it takes a job
reaper saved          what your jobs cost, and what your main model would have cost
reaper do "task"      give it one job by hand
reaper bill codex     where the cost of your Codex chats goes; bill: Claude Code too
reaper status         what is on
reaper auto off       stop taking jobs
reaper off            turn everything off: settings as before, logs deleted

Every setting: reaper help all"""
SETTINGS = """on, lite      only the plugin, in each CLI found or the ones named [claude|codex|opencode|gemini]; lite: without notes
team          on, off, status: Claude Code can hand work to Codex
keys          set, delete, list <provider>: a free API key of yours for team
codex         start Codex without what coding has no use for
slim          what a Claude Code session loads before your first word
terse         short chat replies in new sessions: lite, full, max, off
window        compact Claude Code chats near this size, e.g. 200k, off
cut           on, off: shorten file views past 6,000 characters (off: 12,000)
shell, mask   on, off: shorten command output; hide old results
recap, recall, peers, comments   on, off: notes to the agent
version       which one is installed
--json, --project   as data; for this project only"""


class Out:
    """Writes lines; colours only on a terminal without NO_COLOR."""

    def __init__(self, stream, tty, env):
        self.stream = stream
        self.color = bool(tty) and "NO_COLOR" not in env and env.get("TERM") != "dumb"

    def c(self, code, text):
        return "\x1b[%sm%s\x1b[0m" % (code, text) if self.color and code else text

    def row(self, label, value, width=8):
        self.stream.write(self.c(DIM, label.ljust(width)) + value + "\n")

    def line(self, text):
        self.stream.write(text + "\n")


def _k(n):
    return "%.1fk" % (n / 1000) if n >= 1000 else str(n)


def _short(p):
    """The path with ~ for the home folder."""
    h = str(Path.home())
    p = str(p)
    return "~" + p[len(h):] if h != "/" and p.startswith(h + os.sep) else p


# ---------- data ----------

def daemon_stats(st):
    """Today's savings and the live sessions: from the daemon when it runs (loopback, short timeout). Without it the
    savings come from the stats file, and no session is live."""
    today = daemon.Stats().today()
    live = {}
    if st.get("running") and st.get("port"):
        token = daemon.read_token()
        try:
            import http.client
            conn = http.client.HTTPConnection("127.0.0.1", st["port"], timeout=0.5)
            conn.request("GET", "/api/stats", headers={daemon.TOKEN_HEADER: token or ""})
            answer = conn.getresponse()
            if answer.status == 200:
                stats = json.loads(answer.read())
                today, live = stats.get("today") or today, stats.get("live") or {}
            conn.close()
        except (OSError, ValueError):
            pass
    return today, live


def status_data(project=None):
    st = daemon.status()
    modes = daemon.ModeStore()
    answering = bool(st["running"]) and _answers(st["port"])
    today, live = daemon_stats(st if answering else {**st, "running": False})
    return {
        "version": REAPER_VERSION,
        "extras": {**{k: modes.extra(k) for k in daemon.EXTRAS}, "window": install.window()},
        "mode": modes.mode_for(project) if project else modes.load()["mode"],
        "daemon": {"running": st["running"], "pid": st["pid"], "port": st["port"],
                   "answering": answering, "taken": None if st["running"] else _taken()},
        "live": live,
        "installed": install.installed(),
        "saved_today": today,
        "codex_silent": "codex" in install.installed() and _codex_silent(),
    }


def _answers(port):
    """True when the daemon on `port` answers and proves itself (only the hooks' token is sent)."""
    try:
        return hookfwd.probe(port, daemon.hook_token_path().read_text().strip(), 1.0) == "ok"
    except (OSError, ValueError):
        return False


def _taken():
    """The port the hooks call, when another program holds it."""
    port = daemon.configured_port()
    with socket.socket() as s:
        s.settimeout(0.5)
        return port if s.connect_ex(("127.0.0.1", port)) == 0 else None


def _codex_silent():
    """Did Codex skip our hooks? It skips those the user has not trusted, or that changed since, and says nothing about it
    in `codex exec`. "all": no session has run one since they were installed; "start": the newest session ran them, but
    not its start hook; else False."""
    try:
        since = (install.codex_dir() / "hooks.json").stat().st_mtime
    except OSError:
        return False
    try:
        logs = [(p.stat().st_mtime, p) for p in (daemon.sessions_dir() / "codex").glob("*/events.jsonl")]
        if not logs or max(logs)[0] < since:
            return "all"
        with open(max(logs)[1], "rb") as f:
            first = f.readline(1_000_000)
        return False if b'"type": "start"' in first else "start"
    except OSError:  # a log pruned meanwhile
        return False


def start_daemon():
    """Starts it on the usual port or, when another program holds that one, on a free port."""
    err = None
    for port in (None, 0):
        try:
            return daemon.start(port)
        except RuntimeError as e:
            err = err or str(e)
    return {"error": err}


def stop_daemon():
    return daemon.stop()


def beside(modes):
    """Other token savers active here, and what to do about each."""
    try:
        return rivals.detect(os.getcwd(), {k: modes.extra(k) for k in ("shell", "mask", "terse")})
    except Exception:  # an odd setting or a folder that is gone must not stop the command
        return []


# ---------- verbs ----------

def v_status(o, a):
    d = status_data(os.getcwd() if a["project"] else None)
    others = beside(daemon.ModeStore())
    if a["json"]:
        return {**d, "beside": others} if others else d
    mode = d["mode"]
    idle = not d["installed"] and mode != "off"  # only the command is there
    if a.get("bare") and idle and not d["daemon"]["running"] and not install.auto_mode():
        o.line("TokenReaper is installed, but not turned on.\n\n  reaper auto    turn it on\n  reaper help    all commands")
        return None
    o.row("reaper", "not turned on yet: run `reaper auto`" if idle else o.c(MODE_COLOR.get(mode), mode))
    if auto := install.auto_mode():
        o.row("auto", o.c(GREEN, {"on": "on", "ask": "asks first"}[auto]))
    if x := d.get("extras"):
        extras = ["terse %s" % x["terse"],
                  "cut %s" % ("on" if x["cut"] else "off"),
                  "window %s" % (_k(x["window"]).replace(".0k", "k") if x["window"] else "off")]
        extras += ["%s off" % k for k in ("shell", "mask") if not x.get(k, True)]  # named only when switched off
        o.row("extras", " · ".join(extras))
        notes = ("recap", "recall", "peers", "comments")
        if not idle:
            o.row("notes", " · ".join("%s %s" % (k, "on" if x[k] else "off") for k in notes))
    if silent := d.get("codex_silent"):
        o.row("codex", o.c(YELLOW, "the last session ran without the session-start hook; trust it in /hooks"
                           if silent == "start" else
                           "no session has run the hooks since they were installed; "
                           "if you used Codex since, trust them in /hooks"))
    o.row("daemon", _daemon_line(o, d))
    o.row("live", " · ".join("%s %d" % (h, n) for h, n in sorted(d["live"].items())) or "none")
    saved = d["saved_today"]
    o.row("saved", "%s tokens today · %d rewrite%s" % (
        _k(saved["saved_tokens"]), saved["rewrites"], "" if saved["rewrites"] == 1 else "s"))
    if others:
        o.row("beside", " · ".join("%s: %s" % (r["name"], r["action"]) if r["choose"] else r["name"] for r in others))
    return None


def _daemon_line(o, d):
    """What `reaper status` says about the daemon; `d` is status_data()."""
    dd = d["daemon"]
    if dd["running"] and dd.get("answering", True):
        return "running · pid %s · 127.0.0.1:%s" % (dd["pid"], dd["port"])
    if dd["running"]:
        return o.c(RED, "not answering · pid %s: nothing runs; `reaper off`, then `reaper on`" % dd["pid"])
    if dd.get("taken") and d["installed"]:
        return o.c(RED, "stopped: another program holds port %s; `reaper on` takes a free one" % dd["taken"])
    if d["mode"] != "off" and d["installed"]:
        return o.c(YELLOW, "stopped: the mode is on but nothing runs; a new session or `reaper on` starts it")
    return o.c(YELLOW, "stopped")


def v_mode(o, a, mode):
    """on, lite, off."""
    project = os.getcwd() if a["project"] else None
    names, store = a["hosts"], daemon.ModeStore()
    keep = False
    if a["update"]:  # install.sh over an earlier install: the user's modes and choice of CLIs stay
        was = store.load()["mode"]
        if was == "off":
            if a["json"]:
                return {"mode": "off", "project": None, "hosts": [], "daemon": None}
            return o.line("reaper stays off, as you left it (`reaper on` turns it on)")
        if keep := bool(chosen := sorted({*install.installed(), *install.wanted()})):
            mode, names = was, chosen

    # Without CLI names the mode is everyone's. With names it is theirs alone, unless all was off until now.
    if not keep and (not names or mode != "off" and store.load()["mode"] == "off"):
        store.set(mode, project)
    res = {"mode": mode, "project": project, "hosts": [], "daemon": None}
    if mode == "off" and not project:
        _turn_off(names, store, res)
    elif mode != "off" and not project:  # --project notes this folder's mode and touches no CLI
        _turn_on(names, store, res, None if keep else mode)

    failed = any(h.get("state") == "error" for h in res["hosts"]) or (res.get("daemon") or {}).get("error")
    a["rc"] = int(bool(failed))
    if mode != "off":
        res["beside"] = beside(store)
    if a["json"]:
        return res
    _print_mode(o, res)
    return None


def _turn_off(names, store, res):
    """Takes the plugin out of the CLIs in `names`, or of all; what was done goes into `res`."""
    install.want({*install.wanted()} - {*names} if names else ())
    # all of them: also the CLIs that hold our entries with no record of it
    hosts = names or sorted({*install.installed(), *install.detect()})
    res["hosts"] = [r for r in map(install.uninstall, hosts) if names or r["state"] != "absent"]
    # The team is part of the Claude Code plugin and goes with it, but auto mode goes on in a CLI that stays.
    if not names or not install.installed() or "claude-code" in names and not install.auto_mode():
        install.set_team(False)
        for h in install.installed():
            install.install(h)  # again, now without the team
    for h in names:
        store.set(None, host=h)
    if not names or not install.installed():  # all of them, or the last one
        store.set("off")
        res["daemon"] = stop_daemon()
        shutil.rmtree(daemon.sessions_dir(), ignore_errors=True)  # it holds prompts and outputs; memory/ stays
        for p in (daemon.home() / "conductor/auto").glob("*.json"):  # requests and reports. The empty .lock files stay: a job that runs may hold one
            p.unlink(missing_ok=True)
        res["logs_deleted"] = True


def _turn_on(names, store, res, mode):
    """Starts the daemon and installs into the CLIs in `names`, or in all found; what was done goes into `res`. `mode` is
    noted for each CLI in `names`; None leaves their modes as they are."""
    port = daemon.configured_port()
    res["daemon"] = start_daemon()  # first: the hooks are written for the port it got
    moved = res["daemon"].get("port") not in (None, port)
    hosts = {*(names or install.detect()), *(install.installed() if moved else ())}
    install.want(hosts.union(install.wanted()))  # all of them now: a run that is killed may not get to the last one
    for h in sorted(hosts):
        try:
            res["hosts"].append(install.install(h))
            if h in names and mode:
                store.set(mode, host=h)
        except (ValueError, OSError) as e:
            res["hosts"].append({"host": h, "state": "error", "error": str(e)})
    for p in daemon.home().glob("*.tmp"):  # of a run that was killed while it wrote
        if time.time() - p.stat().st_mtime > 3600:
            p.unlink(missing_ok=True)


def _print_mode(o, res):
    mode, project = res["mode"], res["project"]
    o.row("reaper", o.c(MODE_COLOR[mode], mode) + (o.c(DIM, " · this project") if project else ""))
    for h in res["hosts"][:5]:
        if h.get("state") == "error":
            text = o.c(RED, h["error"])
        elif mode == "off":
            gone = [f for f in h["files"] if f["how"] == "removed"]
            shown = [f for f in h["files"] if f["how"] != "removed"] if len(gone) > 2 else h["files"]
            parts = ["%s %s" % (f["how"], _short(f["path"])) for f in shown]
            text = ", ".join(["removed our %d files" % len(gone)] * (len(gone) > 2) + parts) or "nothing to restore"
        else:
            files = ", ".join(_short(f) for f in h["files"])
            text = " · ".join(filter(None, (h["state"], files)))
        o.row(h["host"], text, 13)
    if project and mode != "off" and not install.installed():
        o.row("hosts", o.c(YELLOW, "no CLI has the plugin yet: `reaper on` adds it"))
    if mode != "off" and not project and not res["hosts"]:
        o.row("hosts", o.c(YELLOW, "no agent CLI found (Claude Code, Codex, opencode, Gemini CLI)"))

    dd = res["daemon"]
    if dd and dd.get("error"):
        o.row("daemon", o.c(YELLOW, "not started: hooks pass through until it runs"))
    elif dd and dd.get("port"):
        o.row("daemon", "127.0.0.1:%s" % dd["port"])

    choose = [x for x in res.get("beside", ()) if x["choose"]]
    shown = 3 if len(choose) <= 3 else 2  # at most three lines, the last one for the rest
    for x in choose[:shown]:
        o.row("beside", "%s: %s" % (x["name"], x["action"]))
    if len(choose) > shown:
        o.row("beside", "%d more: `reaper status`" % (len(choose) - shown))

    if res.get("logs_deleted"):
        memory = _short(daemon.home() / "memory")
        o.line(o.c(DIM, "session logs deleted; session memory stays in %s" % memory))
    if any(h["host"] == "codex" and h.get("state") == "installed" for h in res["hosts"]):
        o.line(o.c(YELLOW, "Codex runs new or changed hooks only once you trust them: choose \"Trust all and continue\" when it asks, or say yes in /hooks"))
    if mode != "off":
        o.line(o.c(DIM, "reaper off restores every CLI's settings"))


def v_terse(o, a):
    store = daemon.ModeStore()
    if a["level"]:
        store.set_extra("terse", a["level"])
    level = store.extra("terse")
    if a["json"]:
        return {"terse": level}
    o.row("terse", level)
    if a["level"] and level != "off":
        o.line(o.c(DIM, "applies to new sessions (not opencode: it has no session-start text)"))
    return None


def v_switch(o, a):
    """The verbs in SWITCHES: on or off."""
    store, key = daemon.ModeStore(), a["verb"]
    if a["level"]:
        store.set_extra(key, a["level"] == "on")
    on = store.extra(key)
    if a["json"]:
        return {key: on}
    o.row(key, "on" if on else "off")
    return None


def v_window(o, a):
    if a["level"]:
        size = 0 if a["level"] == "off" else a["level"]
        if size or install.window():
            install.set_window(size or None)
        daemon.ModeStore().set_extra("window", size)  # what the next `reaper on` does
    size = install.window()
    if a["json"]:
        return {"window": size}
    o.row("window", "%s tokens" % _k(size) if size else "Claude Code's own")
    if a["level"] and size:
        o.line(o.c(DIM, "applies to new Claude Code sessions"))
    return None


def _size(x):
    """`200k` or `200000` as a number of tokens Claude Code accepts, else None."""
    m = re.fullmatch(r"(\d{1,7})(k?)", x)
    n = int(m[1]) * (1000 if m[2] else 1) if m else 0
    return n if n >= install.WINDOW_MIN else None


def _recent_logs(host):
    """The daemon's own logs of the last 20 sessions in one CLI, the newest last."""
    folder = daemon.sessions_dir() / host
    if not folder.is_dir():
        return []
    return sorted(folder.glob("*/events.jsonl"), key=lambda p: p.stat().st_mtime)[-20:]


def _gemini_mcp_calls():
    """(names of the MCP tools called, number of sessions) in Gemini CLI's recent sessions."""
    names, logs = set(), _recent_logs("gemini")
    for log in logs:
        names.update(re.findall(r'"name": "(mcp_[^"\\]+)"', log.read_text(errors="replace")))
    return names, len(logs)


def _claude_mcp_calls():
    """(names of the MCP servers used, number of sessions) in Claude Code's recent sessions."""
    used, logs = set(), _recent_logs("claude-code")
    for log in logs:
        for line in log.read_text(errors="replace").splitlines():
            if '"tool_call"' in line and "mcp__" in line:
                try:
                    tool = json.loads(line).get("name", "")
                except ValueError:
                    continue
                if tool.startswith("mcp__"):  # mcp__<server>__<tool>
                    used.add(tool.split("__")[1])
    return used, len(logs)


def slim_data(cwd):
    """What a session of an agent CLI loads before the first prompt, estimated as characters / 4, and what is worth
    cutting. Reads settings and instruction files only (never ~/.claude.json or credentials); what was used comes from
    the daemon's own logs."""
    cwd = Path(cwd)
    context, seen = [], set()  # the instruction files, each counted once even when two paths lead to it
    plugins, hook_events = 0, set()

    def add_context(p):
        if p.is_file() and os.path.realpath(p) not in seen:
            seen.add(os.path.realpath(p))
            context.append({"kind": "context", "name": _short(p), "tokens": len(p.read_text(errors="replace")) // 4})

    # Claude Code
    claude, claude_servers = install.claude_dir(), set()
    for p in (claude / "CLAUDE.md", cwd / "CLAUDE.md", cwd / ".claude" / "CLAUDE.md"):
        add_context(p)
    settings = (claude / "settings.json", cwd / ".claude" / "settings.json", cwd / ".mcp.json")
    for p in dict.fromkeys(map(os.path.realpath, settings)):
        try:
            d = json.loads(Path(p).read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        claude_servers.update(k for k in (d.get("mcpServers") or {}) if isinstance(k, str))
        plugins += sum(1 for on in (d.get("enabledPlugins") or {}).values() if on)
        hook_events.update(k for k in (d.get("hooks") or {}) if isinstance(k, str))

    # opencode
    opencode, opencode_servers = install.opencode_dir(), set()
    if opencode.is_dir():
        for p in (opencode / "AGENTS.md", cwd / "AGENTS.md"):
            add_context(p)
        for folder in dict.fromkeys((opencode, cwd, cwd / ".opencode")):
            for name in ("opencode.json", "opencode.jsonc"):
                d = rivals._load(folder / name)
                mcp = d.get("mcp") if isinstance(d.get("mcp"), dict) else {}
                mcp = mcp["servers"] if isinstance(mcp.get("servers"), dict) else mcp
                opencode_servers.update(k for k, v in mcp.items() if isinstance(v, dict))
                plugins += len(d["plugins"]) if isinstance(d.get("plugins"), list) else 0

    # Gemini CLI
    gemini, gemini_servers = install.gemini_dir(), set()
    if (gemini / "settings.json").is_file() or shutil.which("gemini"):
        names = ["GEMINI.md"]  # unless the settings give other names; the project's settings win
        for folder in dict.fromkeys(map(os.path.realpath, (gemini, cwd / ".gemini"))):
            d = rivals._load(Path(folder) / "settings.json")
            gemini_servers.update(rivals._dict(d, "mcpServers"))
            hook_events.update(rivals._dict(d, "hooks"))
            given = rivals._dict(d, "context").get("fileName")  # one name or a list
            if isinstance(given, str):
                given = [given]
            elif not isinstance(given, list):
                given = []
            names = [n for n in given if isinstance(n, str)] or names
        files = [folder / n for n in names for folder in (gemini, cwd)]
        for extension in sorted((gemini / "extensions").glob("*/gemini-extension.json")):
            d = rivals._load(extension)
            plugins += 1
            gemini_servers.update(rivals._dict(d, "mcpServers"))
            name = d["contextFileName"] if isinstance(d.get("contextFileName"), str) else "GEMINI.md"
            files.append(extension.parent / name)
        for p in files:
            add_context(p)

    # The cuts. "Unused" is said only after three sessions or more.
    unused = "MCP server '%s' unused in the last %d sessions"
    cuts = []
    used, sessions = _claude_mcp_calls()
    if sessions >= 3:
        cuts += [unused % (s, sessions) for s in sorted(claude_servers) if s != "reaper" and s not in used]
    calls, gemini_sessions = _gemini_mcp_calls()
    if gemini_sessions >= 3:
        for s in sorted(gemini_servers - {"reaper"}):
            # the tool is mcp_<server>_<tool>: a server's name may hold a "_" too, so compare from the front
            start = "mcp_%s_" % re.sub(r"[^\w.-]", "_", s)
            if not any(call.startswith(start) for call in calls):
                cuts.append(unused % (s, gemini_sessions))
    big = [f for f in context if f["tokens"] > 1500]
    for f in sorted(big, key=lambda f: -f["tokens"]):
        cuts.append("%s loads %s tokens every session" % (f["name"], _k(f["tokens"])))

    return {"context_tokens": sum(f["tokens"] for f in context), "context_files": context,
            "mcp_servers": sorted(claude_servers | opencode_servers | gemini_servers),
            "plugins_enabled": plugins, "hook_events": sorted(hook_events),
            "sessions_seen": max(sessions, gemini_sessions), "cuts": cuts,
            "estimate": "chars/4", "applies": False}


def v_slim(o, a):
    """What each session loads: measured in the newest Claude Code chat, or else estimated from the settings files."""
    d = slim_data(os.getcwd())
    got = d["claude"] = startup.report(install.claude_dir() / "projects", os.getcwd())
    if a["json"]:
        return d
    if got:
        _slim_measured(o, got)
    else:
        o.row("slim", "~%s tokens of context files at start %s" % (
            _k(d["context_tokens"]), o.c(DIM, "(estimate, chars/4)")))
        o.row("loads", "%d context files · %d MCP servers · %d plugins · %d hook events" % (
            len(d["context_files"]), len(d["mcp_servers"]), d["plugins_enabled"], len(d["hook_events"])))
        for c in d["cuts"][:5]:
            o.row("cut", c)
        if not d["cuts"]:
            too_early = "" if d["sessions_seen"] >= 3 else o.c(DIM, " yet: needs 3 recorded sessions")
            o.row("cut", "nothing to cut" + too_early)
    o.line(o.c(DIM, "read-only: nothing was changed"))
    return None


def _slim_measured(o, got):
    """`got` is startup.report()."""
    names = {"tool": "built-in tools", "server": "MCP servers", "skill": "skills", "agent": "agents",
             "file": "instruction files", "note": "hook notes"}
    o.row("slim", "~%s tokens of tools, rules and lists before your first prompt, sent again with every request %s" % (
        _k(got["tokens"]), o.c(DIM, "(newest Claude Code chat, chars/4)")))
    largest_first = sorted(got["parts"].items(), key=lambda x: -x[1])
    o.row("loads", " · ".join("%s %s" % (names[k], _k(n)) for k, n in largest_first))
    cuts = got["unused"]
    if cuts:
        o.row("unused", "~%s tokens: no skill, agent or tool called in %d chats of the last %d days:" % (
            _k(sum(c["tokens"] for c in cuts)), got["chats"], got["days"]))
        more = ", %d more (--json)" % (len(cuts) - 4) if len(cuts) > 4 else ""
        o.row("", ", ".join("%s %s" % (c["what"], _k(c["tokens"])) for c in cuts[:4]) + more)
        o.row("cut", "switch off what you do not need: plugins in /plugin, servers in /mcp; "
                     "a skill by moving its folder")
    elif got["chats"] >= startup.CHATS:
        o.row("cut", "nothing unused")
    else:
        o.row("cut", "needs %d chats of the last %d days" % (startup.CHATS, got["days"]))


def v_bill(o, a):
    """The bill of Claude Code and, when there is one, of Codex; `bill codex` shows only the second."""
    days, only_codex = a["level"] or 7, bool(a["hosts"])
    claude = None if only_codex else bill.bill(install.claude_dir() / "projects", days)
    codex = bill.codex_bill(install.codex_dir(), days)
    show_codex = only_codex or codex["requests"] or codex["unread"]
    if a["json"]:
        return {**(claude or {}), **({"codex": codex} if show_codex else {})}
    if claude and claude["usd_list"]:
        _bill_claude(o, claude, days)
    if show_codex:
        _bill_codex(o, codex, days)
    elif not claude["usd_list"]:
        o.row("bill", "no Claude Code chat with a known price in the last %d days" % days)
    return None


def v_saved(o, a):
    """What `reaper auto` and `reaper do` cost, against the same tokens on the model the user's Codex runs on. What the
    plugin itself saved stands in `reaper status`."""
    d = bill.saved(daemon.home() / "conductor/do.jsonl", a["level"] or 7)
    if a["json"]:
        return d
    if not d["tasks"]:
        o.row("saved", 'no task in the last %d days; `reaper auto` turns it on' % d["days"])
        return None
    o.row("saved", "last %d days, %d tasks done by small models: $%.4f at list price" % (
        d["days"], d["tasks"], d["usd_list"]))
    times = "%.1f times as much" % (d["usd_strong"] / d["usd_list"])
    o.row("", "the same tokens on %s: $%.4f, %s" % (d["model"], d["usd_strong"], o.c(GREEN, times)))
    o.line(o.c(DIM, "plain Codex would also have sent about 17,000 tokens of its own with every request; "
                    "that is not counted here"))
    return None


def _bill_shares(o, shares, causes):
    """One line for each cause, the largest share first. `causes` names each: (what it is, what helps), and the second is
    shown from 5 % on."""
    for cause, share in sorted(shares.items(), key=lambda x: -x[1]):
        what, helps = causes[cause]
        o.row("%5.1f %%" % (100 * share), what + (o.c(GREEN, "  -> " + helps) if helps and share >= .05 else ""))


def _files_read(d):
    """Says so when the time was too short for all files."""
    return "" if d["read"] == d["files"] else ", newest %d of %d files" % (d["read"], d["files"])


def _bill_claude(o, d, days):
    causes = {
        "start": ("start-up load: tools, rules, first prompt (median %s tokens)" % _k(d["start_tokens"]), "reaper slim"),
        "long": ("reading chats again past 200k tokens",
                 "window is set, new chats stay below" if install.window() else "reaper window 200k"),
        "expired": ("sending a chat again after its cache expired", "after a long break, start a new chat"),
        "work": ("the work itself: prompts, results, reading them again", ""),
        "output": ("what the model wrote", ""),
    }
    o.row("bill", "Claude Code, last %d days, %d requests%s" % (days, d["requests"], _files_read(d)))
    _bill_shares(o, d["share"], causes)
    left_out = "; %d requests of unknown price left out" % d["unpriced"] if d["unpriced"] else ""
    o.line(o.c(DIM, "shares of $%.0f at API list price; your plan's own meter may weigh tokens differently%s" % (
        d["usd_list"], left_out)))


def _bill_codex(o, d, days):
    unread = ""
    if d["unread"]:
        unread = "%d chats could not be read (compressed ones need zstd or Python 3.14)" % d["unread"]
    if not d["requests"]:
        o.row("bill", unread or "no Codex chat in the last %d days" % days)
        return
    causes = {
        "thinking": ("thinking", "less effort for routine work; a hard long task can fail at medium and pass at max"),
        "writing": ("writing: replies and tool calls", ""),
        "new": ("new input: prompts and results", ""),
        "start": ("reading the fixed start again (median %s tokens)" % _k(d["start_tokens"]),
                  "turn off unused MCP servers and skills"),
        "history": ("reading the rest of the chat again", "start a new chat for a new task"),
        "expired": ("sending a chat again after its cache expired", "after a long break, start a new chat"),
    }
    o.row("bill", "Codex, last %d days, %d requests in %d chats, %d per prompt (median)%s" % (
        days, d["requests"], d["chats"], d["requests_per_prompt"], _files_read(d)))
    _bill_shares(o, d["share"], causes)
    efforts = sorted(d["effort"].items(), key=lambda x: -x[1])
    o.row("effort", ", ".join("%s %.0f %%" % (k, 100 * v) for k, v in efforts))

    other = d["unpriced"]  # requests of models without a known price
    if not other:
        money = "shares of $%.2f at API list price" % d["usd_list"]
    elif other == d["requests"]:
        money = "shares at gpt-6.2-sol weights"
    else:
        money = "shares at gpt-6.2-sol weights for %d requests of other models; $%.2f at list price for the rest" % (
            other, d["usd_list"])
    meter = "; your plan's own meter may weigh tokens differently"
    o.line(o.c(DIM, money + meter + ("; " + unread if unread else "")))


def find_app():
    """The command that opens the desktop app, or None."""
    for p in APP_PATHS:
        p = os.path.expanduser(p)
        if os.path.isdir(p):
            return ["open", "-a", p]
    b = shutil.which(APP_BIN)
    return [b] if b else None


def open_app(cmd):
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def v_dash(o, a):
    app = find_app()
    st = daemon.status()
    port = st["port"] or daemon.configured_port()
    url = "http://127.0.0.1:%d/" % port
    d = {"app": bool(app), "url": url, "daemon": st["running"], "token_file": str(daemon.token_path())}
    if app:
        open_app(app)
    if a["json"]:
        return d
    if app:
        o.row("dash", "opened the tokenReaper app")
        return None
    if not (daemon.uis.STATIC / "index.html").is_file():
        o.row("dash", "the browser page is not part of this install: see `reaper status`")
        return None
    o.row("dash", url + ("" if st["running"] else o.c(YELLOW, " (daemon stopped: reaper on)")))
    o.row("token", _short(daemon.token_path()) + o.c(DIM, "  paste after #t= in the URL"))
    return None


def v_team(o, a):
    """team, keys. Only these, `auto`, `codex` and `do` load the conductor package."""
    from conductor import team
    return (team.team if a["verb"] == "team" else team.key)(o, a)


def v_auto(o, a):
    from conductor import team
    return team.auto(o, a, v_mode)


def v_lean(o, a):
    from conductor import lean
    return lean.codex(a["rest"]) if a["verb"] == "codex" else lean.do(o, a)


def v_version(o, a):
    if a["json"]:
        return {"version": REAPER_VERSION}
    o.line("tokenReaper " + REAPER_VERSION)
    return None


def v_help(o, a):
    if a["json"]:
        return {"verbs": list(VERBS), "flags": ["--json", "--project"]}
    o.line("%s\n\nMore: %s" % (SETTINGS if a["level"] else HELP, install.REPO / "docs/TOKENREAPER.md"))
    return None


def parse(argv):
    """The arguments as a dictionary. `bad` holds one that has no meaning where it stands; `rc` is the exit code, which
    the verbs may change; `level` is a verb's own value: a size, a number of days, "on" or "off"."""
    a = {"json": False, "project": False, "verb": "status", "bad": None, "hosts": [], "level": None, "update": False,
         "rc": 0, "rest": [], "bare": not argv}
    for x in argv:
        verb = a["verb"]
        if verb in ("codex", "do"):
            a["rest"].append(x)  # Codex's own arguments, or the task
        elif x == "--json":
            a["json"] = True
        elif x == "--project":
            a["project"] = True
        elif verb in ("team", "keys", "auto"):
            a["rest"].append(x)  # checked by the verb, which never repeats it: it may be a key
        elif x == "--update" and verb == "on":
            a["update"] = True
        elif x in ("-h", "--help"):
            a["verb"] = "help"
        elif x == "--version" and verb == "status":
            a["verb"] = "version"
        elif verb == "help" and x == "all":
            a["level"] = x
        elif x in LEVELS and verb == "terse" and not a["level"]:
            a["level"] = x
        elif x in ("on", "off") and verb in SWITCHES and not a["level"]:
            a["level"] = x
        elif verb == "window" and not a["level"] and (x == "off" or _size(x)):
            a["level"] = x if x == "off" else _size(x)
        elif verb in ("bill", "saved") and not a["level"] and re.fullmatch(r"[1-9]\d{0,2}", x):
            a["level"] = int(x)
        elif verb == "bill" and x == "codex":
            a["hosts"] = ["codex"]
        elif x in VERBS and verb == "status":
            a["verb"] = x
        elif x in HOSTS and verb in MODE_COLOR:
            a["hosts"] = sorted({*a["hosts"], HOSTS[x]})
        else:
            a["bad"] = x
    verb = a["verb"]
    if a["project"] and verb in ("terse", *SWITCHES, "window", "team", "keys", "auto"):
        a["bad"] = "--project with " + verb
    elif a["hosts"] and a["project"]:
        a["bad"] = "--project with a CLI name"
    elif verb in ("on", "lite") and (gone := set(a["hosts"]) - set(install.detect())):
        a["bad"] = "%s (not found on this machine)" % ", ".join(sorted(gone))
    return a


COMMANDS = {"status": v_status, "terse": v_terse, **dict.fromkeys(SWITCHES, v_switch), "window": v_window,
            "slim": v_slim, "bill": v_bill, "saved": v_saved, "dash": v_dash, "team": v_team, "keys": v_team,
            "auto": v_auto, "codex": v_lean, "do": v_lean, "version": v_version, "help": v_help}  # on, lite and off are v_mode's


def main(argv=None, out=None, env=None, tty=None):
    netguard.install()
    argv = sys.argv[1:] if argv is None else argv
    out = out or sys.stdout
    env = os.environ if env is None else env
    tty = out.isatty() if tty is None and hasattr(out, "isatty") else bool(tty)
    a = parse(argv)
    o = Out(out, tty, env)

    def error(text, color=RED, hint=""):
        if a["json"]:
            out.write(json.dumps({"error": text}) + "\n")
        else:
            o.line(o.c(color, text) + hint)

    if a["bad"]:
        near = difflib.get_close_matches(a["bad"], VERBS, 1) if a["verb"] == "status" else []
        error("unknown argument: %s" % a["bad"], hint="  (did you mean `reaper %s`?)" % near[0] if near else "  (reaper help)")
        return 2
    verb = a["verb"]
    if osdep.WINDOWS:
        if tty:
            os.system("")  # an old console window shows colours only after this
        if verb not in osdep.VERBS:
            error(osdep.ONLY, YELLOW)
            return 1
    try:
        res = COMMANDS[verb](o, a) if verb in COMMANDS else v_mode(o, a, verb)
    except ValueError as e:
        if verb != "window":
            raise
        error(str(e))
        return 1
    except OSError as e:
        error("cannot use %s: %s" % (e.filename or daemon.home(), e.strerror or e))
        return 1
    if a["json"]:
        out.write(json.dumps(res, sort_keys=True) + "\n")
    return a["rc"]


if __name__ == "__main__":
    sys.exit(main())
