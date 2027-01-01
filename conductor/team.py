"""`reaper team`, `reaper auto` and `reaper keys`. harness/reaper.py loads this file only when one of them is typed.

Each verb is one function, `team`, `auto` and `key`. As in reaper.py, `o` writes the lines and `a` holds the arguments:
`a["rest"]` is what stood after the verb, `a["rc"]` becomes the exit code, and with `a["json"]` the data is returned."""
import getpass
import os
import shutil
import sys

from harness import install, keys

from . import api, run, state

USAGE = {"auto": "reaper auto on|ask|off|status",
         "team": "reaper team on|off|status",
         "keys": "reaper keys set|delete <%s>, or reaper keys list" % "|".join(api.PROVIDERS)}
GREEN, YELLOW, RED, DIM = "32", "33", "31", "2"


def _fail(o, a, text):
    a["rc"] = a["rc"] or 1
    if a["json"]:
        return {"error": text}
    o.line(o.c(RED, text))
    return None


def _cli_state(cli, on_path):
    if not on_path:
        return "missing"
    return "resting" if state.resting(cli) else "installed"


def team(o, a):
    """`reaper team`: Claude Code may hand work to Codex, and long texts are read by a cheap model."""
    rest = a["rest"] or ["status"]
    if rest not in (["on"], ["off"], ["status"]):
        a["rc"] = 2
        return _fail(o, a, "usage: " + USAGE["team"])
    want = rest[0]
    on_path = {"claude": bool(shutil.which("claude")), "codex": bool(shutil.which("codex"))}
    if want == "on":
        if not on_path["claude"] and "codex" not in install.installed():
            return _fail(o, a, "Claude Code is not installed (no `claude` on PATH): it is the one that hands out the work")
        if not {"claude-code", "codex"} & set(install.installed()):
            return _fail(o, a, "tokenReaper is not installed in Claude Code yet: run `reaper on claude` first")
    if want != "status":
        was = install.team(), install.auto_mode()
        install.set_team(want == "on", was[1] if want == "on" else None)  # auto mode needs the team: it goes off with it
        for host, name in (("claude-code", "claude"), ("codex", "codex")):
            if host in install.installed():
                try:
                    install.install(host)
                except (ValueError, OSError) as e:
                    install.set_team(*was)
                    return _fail(o, a, "%s; `reaper on %s` installs tokenReaper again" % (e, name))

    on = install.team()
    d = {"team": on, "clis": {c: _cli_state(c, found) for c, found in on_path.items()}, "keys": list(api.chosen())}
    if a["json"]:
        return d
    o.row("team", o.c(GREEN, "on") if on else "off")
    words = {"missing": "not installed", "resting": "rests after a rate limit"}
    o.row("CLIs", " · ".join("%s %s" % (c, words.get(s, s)) for c, s in d["clis"].items()))
    o.row("keys", ", ".join(d["keys"]) or "none (`reaper keys set gemini`; not needed for Codex)")
    if on and not on_path["codex"]:
        o.line(o.c(YELLOW, "Codex is not installed (no `codex` on PATH), so no work can go to it"))
    if want == "on":
        o.line(o.c(DIM, "from the next session on: ask Claude to hand a task to Codex; "
                        "long texts are read by a cheap Codex model"))
    return None


def auto(o, a, turn_on):
    """`reaper auto`: the plugin, the team and the prompt hook in one step. `turn_on` is `reaper on`."""
    want = (a["rest"] or ["on"])[0]
    if len(a["rest"]) > 1 or want not in ("on", "ask", "off", "status"):
        a["rc"] = 2
        return _fail(o, a, "usage: " + USAGE["auto"])
    if want in ("on", "ask"):
        if not shutil.which("codex"):
            return _fail(o, a, "Codex is not installed (no `codex` on PATH): its small models do the work")
        if why := run.elsewhere():
            return _fail(o, a, why)
        was = install.team(), install.auto_mode()
        install.set_team(True, want)
        hosts = [h for h in install.detect() if h in ("claude-code", "codex")]
        got = turn_on(o, {**a, "verb": "on", "hosts": hosts, "json": True}, "on")
        failed = [h for h in got["hosts"] if h.get("state") == "error"]
        if failed:
            install.set_team(*was)
            for host in {"claude-code", "codex"} & set(install.installed()):
                install.install(host)  # without the hook that was to come
            return _fail(o, a, "; ".join("%s: %s" % (h["host"], h["error"]) for h in failed))
    elif want == "off":
        install.set_team(install.team())  # the team stays as it is
        for host in {"claude-code", "codex"} & set(install.installed()):
            install.install(host)

    mode = install.auto_mode()
    if a["json"]:
        return {"auto": mode or "off", "hosts": install.installed()}
    o.row("auto", o.c(GREEN, "on" if mode == "on" else "on, asks first") if mode else "off")
    if mode and (why := run.elsewhere()):
        o.line(o.c(YELLOW, why))
    if want == "off" and install.installed():
        o.line("The plugin%s on; `reaper off` turns everything off." % (" and `reaper team` stay" if install.team() else " stays"))
    if want in ("on", "ask"):
        names = {"claude-code": "Claude Code", "codex": "Codex"}
        o.row("in", " and ".join(names[h] for h in hosts))
        o.line("Start a new session and type as always. Clear changes %s cheaper Codex models;" % (
            "go to" if mode == "on" else "are offered to"))
        o.line("everything else goes on as before. `you: ...` skips it, `reaper saved` shows the gain, "
               "`reaper auto off` ends it.")
        if mode == "ask":
            o.line("To know what to offer, a small Codex model sees each message and the names of the files, "
                   "before you answer.")
        if "codex" in hosts:
            o.line(o.c(YELLOW, "Codex asks once, at its next start, whether it may run the hooks: "
                               "choose \"Trust all and continue\"."))
    return None


def _choose(name, source):
    """Notes where the key of provider `name` is: "keychain", "env", or None for no longer used."""
    d = state.config()
    known = d["api"] if isinstance(d.get("api"), dict) else {}
    sources = {k: v for k, v in {**known, name: source}.items() if v}
    state._write("conductor.json", {**d, "api": sources})


def key(o, a):
    """`reaper keys`. The value comes from a hidden prompt or a pipe. Nothing the user typed as an argument is repeated:
    it may be a key."""
    rest = a["rest"] or ["list"]
    if rest == ["list"]:
        d = {"keys": api.chosen()}
        if a["json"]:
            return d
        for name in api.PROVIDERS:
            words = {"keychain": "set", "env": "set, from " + api.entry(name)["api_key_env"]}
            o.row(name, words.get(d["keys"].get(name), "-"), 12)
        return None
    if len(rest) != 2 or rest[0] not in ("set", "delete") or rest[1] not in api.PROVIDERS:
        a["rc"] = 2
        return _fail(o, a, "usage: %s. A key is never an argument: it is asked for, or read from a pipe" % USAGE["keys"])
    verb, name = rest
    return _delete_key(o, a, name) if verb == "delete" else _set_key(o, a, name)


def _delete_key(o, a, name):
    was = api.chosen().get(name)
    gone = keys.drop(api.account(name)) if keys.store() else was == "env"
    _choose(name, None)
    if not gone and was == "keychain":
        return _fail(o, a, "%s is no longer used, but its key could not be deleted from the keychain" % name)
    if a["json"]:
        return {"deleted": name}
    o.row(name, "no longer used" + (", key deleted" if gone and was == "keychain" else ""), 12)
    return None


def _set_key(o, a, name):
    env, note = api.entry(name)["api_key_env"], api.PROVIDERS[name][2]
    has_keychain = keys.store()
    if not a["json"]:
        o.row(name, note, 12)
    source = "keychain"
    if has_keychain:
        try:
            value = getpass.getpass("%s key (hidden): " % name) if sys.stdin.isatty() else sys.stdin.read(10_000)
        except (EOFError, KeyboardInterrupt):
            value = ""
        value = keys._clean({"name": name}, value)
        if not value:
            return _fail(o, a, "no key was given, or it holds a character no key has; nothing was changed")
        if not keys.save(api.account(name), value):
            return _fail(o, a, "the keychain did not take the key; nothing was changed")
    elif os.environ.get(env):
        source = "env"
    else:
        return _fail(o, a, "no keychain here (on Linux it needs `secret-tool`). Put the key into the environment variable %s "
                           "where you start Claude Code, then run this again" % env)
    _choose(name, source)
    if a["json"]:
        return {"set": name, "source": source, "note": note}
    o.row("key", "stored in the keychain" if source == "keychain" else "read from %s; nothing is stored" % env, 12)
    if not install.team():
        o.line(o.c(DIM, "used once the team is on: reaper team on"))
    return None
