"""Installs the compression plugin into every agent CLI found, and takes it out again.

Start at `install` and `uninstall`, at the end of the file. The rest is one section for each CLI: what we write into its
settings, and how our part is found and removed later.

Claude Code: the plugin is rendered into `$HARNESS_HOME/claude-market` and installed with Claude Code's own CLI
(`claude plugin marketplace add <dir>`, `claude plugin install reaper@tokenreaper`); settings alone do not install a
plugin. Before that, the config files the CLI may touch (settings.json and plugins/) are snapshotted; `uninstall` runs
`claude plugin uninstall` + `claude plugin marketplace remove` and then puts every touched file back byte-identical when
it differs from the snapshot only by tokenReaper's entries or by Claude Code's reformatting, and deletes the
bookkeeping files, cache folders and empty folders the install created.

Codex: hooks.json and config.toml are edited directly and backed up; `uninstall` puts each file back byte-identical (or
removes it when it did not exist before) as long as it still holds exactly what install wrote; when the user changed it
since, only tokenReaper's own entries are removed and the result says so.

Gemini CLI: `hooks` entries in the user's settings.json, inserted without touching any other byte (comments included).
Not an extension: `gemini extensions install` asks for folder trust on a terminal, and a folder put in place by hand is
refused for want of the CLI's own integrity record, which is not ours to write.

opencode: one plugin file, `<config>/plugins/tokenreaper.ts` (auto-discovered); opencode.json is never edited.

Never opens a host's auth or credential files (FORBIDDEN). A settings file that is a symlink stays one: its target is
edited. An install that fails half-way puts back what it had changed. The hosts' configs hold the daemon's hook token
only, which posts hook events and nothing else.
"""
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import daemon, jsonc

REPO = Path(__file__).resolve().parent.parent
# `reaper team`: its tool server and skill go into our own Claude Code plugin
TEAM_SRC = REPO / "conductor-plugin"
TEAM_FILES = (".mcp.json", "skills/team/SKILL.md")
HOSTS_SRC = REPO / "hosts"
MARKET = "tokenreaper"
PLUGIN = "reaper"
PLUGIN_KEY = "%s@%s" % (PLUGIN, MARKET)
TOML_BEGIN = "# tokenReaper begin"
TOML_END = "# tokenReaper end"
FORBIDDEN = ("auth.json", ".credentials.json", ".claude.json", "oauth_creds.json", "google_accounts.json",
             "gemini-credentials.json", "mcp-oauth-tokens.json", "trustedFolders.json", ".env")  # never read, never written
CLI_TIMEOUT = 60  # seconds per `claude plugin ...` call
SNAP_COPY_MAX = 1 << 20  # JSON files up to 1 MiB are copied into the snapshot so they can be put back


def claude_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def codex_dir():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def opencode_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(os.environ.get("OPENCODE_CONFIG_DIR") or Path(base) / "opencode")


def gemini_dir():
    return Path(os.environ.get("GEMINI_CLI_HOME") or Path.home()) / ".gemini"


def detect():
    """Hosts found on this machine, in order: a config folder or the command on PATH."""
    found = []
    if claude_dir().is_dir() or shutil.which("claude"):
        found.append("claude-code")
    if codex_dir().is_dir() or shutil.which("codex"):
        found.append("codex")
    if opencode_dir().is_dir() or shutil.which("opencode"):
        found.append("opencode")
    if (gemini_dir() / "settings.json").is_file() or shutil.which("gemini"):  # other Google tools make ~/.gemini too
        found.append("gemini")
    return sorted(found)


def record_path():
    return daemon.home() / "installed.json"


def _load_record():
    try:
        d = json.loads(record_path().read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_record(d):
    daemon.home().mkdir(parents=True, exist_ok=True, mode=0o700)
    daemon._write_atomic(record_path(), json.dumps(d, indent=1))


AUTO = "-P -m conductor"  # how the hook of `reaper auto` starts the conductor; `_is_ours` knows the hook by it
STOP_WAIT = 115  # seconds the hook at the end of a turn waits, since the daemon runs the project's check then
HOOK_WAIT = 2  # seconds for every other hook


def installed():
    return sorted(_load_record())


def _wanted_file():
    return daemon.home() / "installing.json"


def wanted():
    """The CLIs that a `reaper on` still has to finish. An install takes its old entries out first, so one that is killed there leaves no record
    of the CLI; this list does."""
    try:
        d = json.loads(_wanted_file().read_text())
    except (OSError, ValueError):
        return []
    return sorted(h for h in d if h in INSTALL) if isinstance(d, list) else []


def want(hosts):
    if hosts:
        daemon.home().mkdir(parents=True, exist_ok=True, mode=0o700)
        daemon._write_atomic(_wanted_file(), json.dumps(sorted(hosts)))
    else:
        _wanted_file().unlink(missing_ok=True)


def _team_file():
    return daemon.home() / "conductor.json"


def _team_config():
    try:
        d = json.loads(_team_file().read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def team():
    """`reaper team` is on (off unless the user turned it on)."""
    return _team_config().get("team") is True


def set_team(on, auto=None):
    """Notes whether the team is on. `auto` is for `reaper auto`, which needs the team: "on", "ask", or None for off."""
    if (on, auto) != (team(), auto_mode()):
        daemon.home().mkdir(parents=True, exist_ok=True, mode=0o700)
        config = {**_team_config(), "team": on, "enabled": on, "auto": auto}
        daemon._write_atomic(_team_file(), json.dumps(config))


def auto_mode():
    """How `reaper auto` is on, "on" or "ask"; None when it is off."""
    m = _team_config().get("auto")
    return m if team() and m in ("on", "ask") else None


def auto_hook(vals, host):
    """The prompt hook of `reaper auto` (conductor/auto.py). It is an entry of its own because it may work for minutes,
    while our other prompt hook answers in two seconds."""
    python = vals["FWD"].split(" -P ")[0]  # PYTHONPATH=... and the interpreter
    # the caller's own path is kept for the project's checks; without ${...}, which fish does not know
    env = 'HARNESS_HOME=%s TOKENREAPER_PYTHONPATH="$PYTHONPATH" PYTHONPATH=' % shlex.quote(vals["HHOME"])
    command = "%s %s auto %s" % (python.replace("PYTHONPATH=", env, 1), AUTO, host)
    return {"hooks": [{"type": "command", "timeout": 1000, "statusMessage": "TokenReaper",
                       "command": vals["GUARD"] + command}]}


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _guard(path):
    if Path(path).name in FORBIDDEN:
        raise PermissionError("tokenReaper never touches %s" % path)


def values():
    """What the placeholders in the templates stand for. The token is the daemon's hook token, kept in a file only the
    user can read; the URL changes only with the port."""
    port = daemon.configured_port()
    py, repo = sys.executable, str(REPO)
    # -P: `-m` alone looks in the current folder first, so a project with its own json.py or harness/ would run its code
    # in our hooks
    fwd = "PYTHONPATH=%s %s -P -m harness.hookfwd" % (shlex.quote(repo), shlex.quote(py))
    # before a command that starts Python: with our folder deleted it does nothing, silently
    guard = "[ ! -r %s ] || " % shlex.quote(str(REPO / "harness" / "hookfwd.py"))
    full, token = daemon.ensure_token(), daemon.ensure_hook_token()
    return {"URL": "http://127.0.0.1:%d/api/hook/claude-code" % port, "TOKEN": token, "PROOF": daemon.proof(full),
            "FWD": fwd, "GUARD": guard, "PY": py, "REPO": repo, "HHOME": str(daemon.home()),
            "HOOK": light_hook(port, token, fwd, HOOK_WAIT), "HOOK_STOP": light_hook(port, token, fwd, STOP_WAIT)}


def _json_escaped(vals):
    """`vals` for a template that is JSON or TypeScript, where each placeholder stands inside quotes."""
    return {k: json.dumps(v)[1:-1] for k, v in vals.items()}


BASH = "/bin/bash"


def _bash_tcp():
    """True when /bin/bash has /dev/tcp (macOS and the common Linux builds do; some minimal builds do not): a connect
    to a closed loopback port is then refused, not 'No such file'."""
    if not os.access(BASH, os.X_OK):
        return False
    try:
        r = subprocess.run([BASH, "-c", "exec 3<>/dev/tcp/127.0.0.1/1"], capture_output=True, text=True, timeout=5,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return "No such file" not in r.stderr


def light_hook(port, tok, fwd, wait, how=None, host="codex"):
    """The command of every hook but SessionStart. It avoids starting Python, which costs time at each tool call.

    The first that works here is taken: bash with /dev/tcp (harness/hookfwd.sh), curl (`-q` ignores ~/.curlrc,
    `--noproxy '*'` keeps it on this machine whatever the proxy variables say), the Python forwarder.
    - The token comes from a header file only the user can read, never from the command line.
    - Every path fails open: no output, exit 0.
    - `wait` is how many seconds the daemon has to answer.
    - `exec`: the host's timeout then ends the forwarder itself, not a shell whose child lives on.
    - curl cannot check the header by which the daemon proves itself."""
    # shortcut: the curl fallback has no stall mark; add one if a build without /dev/tcp matters
    how = how or ("bash" if _bash_tcp() else "curl" if shutil.which("curl") else "python")
    if how == "python":
        return "%s %s 2>/dev/null || true" % (fwd, host)

    headers = daemon.home() / "hook.headers"
    proof = daemon.proof(daemon.ensure_token())
    want = "%s: %s\n%s: %s\n" % (daemon.TOKEN_HEADER, tok, daemon.PROOF_HEADER, proof)
    if not headers.exists() or headers.read_text() != want:
        daemon._write_atomic(headers, want)
    os.chmod(headers, 0o600)
    quoted = shlex.quote(str(headers))
    if how == "bash":
        script = shlex.quote(str(REPO / "harness" / "hookfwd.sh"))
        return "[ -r %s ] || exit 0; exec %s %s %d %d %s %s 2>/dev/null" % (
            script, BASH, script, port, wait, quoted, host)
    curl = shlex.quote(shutil.which("curl"))
    return ("%s -q -sf --noproxy '*' --max-time %d -H @%s -H 'Content-Type: application/json' --data-binary @- "
            "http://127.0.0.1:%d/api/hook/%s 2>/dev/null || true") % (curl, wait, quoted, port, host)


def render(text, vals):
    for k, v in vals.items():
        text = text.replace("{{%s}}" % k, v)
    return text


def _render_tree(src, dst, vals):
    if dst.exists():
        shutil.rmtree(dst)
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        out = dst / rel
        if p.is_dir():
            out.mkdir(parents=True, exist_ok=True)
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        text, use = p.read_text(), vals  # a quote in a path:
        if p.suffix == ".json":
            use = _json_escaped(vals)
        elif text.startswith("#!/bin/sh"):  # its placeholders stand between single quotes
            use = {k: v.replace("'", "'\\''") for k, v in vals.items()}
        text = render(text, use)
        daemon._write_atomic(out, text)  # 0600: some hold the hook token
        os.chmod(out, 0o700 if p.stat().st_mode & 0o100 else 0o600)


def _put(path, data, mode=None):
    """Replace a host's file by `data` with `mode` (0600 for a new one); a symlink stays and its target is replaced."""
    real = Path(os.path.realpath(path))
    tmp = real.with_name(real.name + ".reaper.tmp")
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(data)
            os.fchmod(f.fileno(), 0o600 if mode is None else mode)
        os.replace(tmp, real)
    except BaseException:
        tmp.unlink(missing_ok=True)  # a full disk: no partial file stays beside the user's settings
        raise


class Change:
    """One settings file: its bytes before (None: absent), backed up under $HARNESS_HOME/backup/<host>/."""

    def __init__(self, host, path):
        _guard(path)
        self.host, self.path = host, Path(path)
        self.before = self.path.read_bytes() if self.path.exists() else None
        self.mode = self.path.stat().st_mode & 0o7777 if self.path.exists() else None

    def write(self, data):
        bdir = daemon.home() / "backup" / self.host
        bdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup = bdir / (_sha(str(self.path).encode())[:12] + "-" + self.path.name)
        if self.before is not None:
            backup.write_bytes(self.before)
            os.chmod(backup, 0o600)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _put(self.path, data, self.mode)
        DONE.append(self)
        return {"path": str(self.path), "existed": self.before is not None, "mode": self.mode,
                "backup": str(backup) if self.before is not None else None, "written": _sha(data)}


DONE = []  # the Changes written by the install that is running


def _undo():
    """Put back every file the running install wrote (it failed half-way)."""
    while DONE:
        ch = DONE.pop()
        if ch.before is None:
            ch.path.unlink(missing_ok=True)
        else:
            _put(ch.path, ch.before, ch.mode)


def _json_or_none(b):
    if b is None:
        return {}
    try:
        d = json.loads(b.decode("utf-8").strip() or "{}")
    except (UnicodeDecodeError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _dump(d):
    return (json.dumps(d, indent=2) + "\n").encode()


# ---------- Claude Code ----------

def _claude():
    exe = shutil.which("claude")
    if not exe:
        raise ValueError("`claude` is not on PATH: Claude Code installs plugins only through its own CLI")
    return exe


def _cli(*args):
    exe = _claude()
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}  # a nested call from inside a session is allowed
    r = subprocess.run([exe, "plugin", *args], capture_output=True, text=True, timeout=CLI_TIMEOUT,
                       stdin=subprocess.DEVNULL, env=env)
    if r.returncode != 0:
        raise ValueError("claude plugin %s: exit %d: %s" % (" ".join(args), r.returncode,
                                                            (r.stderr or r.stdout).strip()[-300:]))
    return r.stdout


def _snap_paths(cdir):
    """The config files `claude plugin` may touch: settings.json and everything under plugins/ (never a credential
    file, never backups/ or the transcripts)."""
    out = [cdir / "settings.json"] if (cdir / "settings.json").is_file() else []
    plug = cdir / "plugins"
    if plug.is_dir():
        out += [p for p in plug.rglob("*") if p.name not in FORBIDDEN and not p.is_symlink()]
    return out


def _snapshot(cdir, store):
    """{relpath: {"dir"} | {"sha", "mode", "copy"}}; JSON files up to SNAP_COPY_MAX are copied into `store`."""
    snap = {}
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    for p in _snap_paths(cdir):
        rel = str(p.relative_to(cdir))
        if p.is_dir():
            snap[rel] = {"dir": True}
            continue
        b = p.read_bytes()
        e = {"sha": _sha(b), "mode": p.stat().st_mode & 0o7777}
        if p.suffix == ".json" and not _foreign(rel) and len(b) <= SNAP_COPY_MAX:
            c = store / e["sha"]
            c.write_bytes(b)
            os.chmod(c, 0o600)
            e["copy"] = str(c)
        snap[rel] = e
    return snap


def _ours(k):
    return isinstance(k, str) and MARKET in k.lower()


def _foreign(rel):
    """A file inside another plugin or marketplace: only settings.json and the lists right in plugins/ hold entries of several, and `claude plugin update` may have renewed the
    rest since."""
    return rel.count("/") > 1 and not _ours(rel)


def _strip_ours(x):
    """JSON with every key that names tokenReaper's marketplace removed and the containers left empty dropped."""
    if isinstance(x, dict):
        out = {}
        for k, v in x.items():
            if _ours(k):
                continue
            v = _strip_ours(v)
            if v in ({}, []) and x[k] not in ({}, []):
                continue  # emptied by the strip
            out[k] = v
        return out
    if isinstance(x, list):
        return [_strip_ours(v) for v in x if not (isinstance(v, str) and _ours(v))]
    return x


def _norm(b):
    """A JSON file as data with tokenReaper's entries and empty containers stripped (key order ignored); None if not
    JSON. Two files with the same _norm differ only by our entries or by formatting."""
    try:
        d = json.loads(b.decode("utf-8").strip() or "{}")  # an empty file is one with no settings
    except (UnicodeDecodeError, ValueError):
        return None
    return _drop_empty(_strip_ours(d))


def _drop_empty(x):
    if isinstance(x, dict):
        return {k: _drop_empty(v) for k, v in x.items() if _drop_empty(v) not in ({}, [])}
    if isinstance(x, list):
        return [_drop_empty(v) for v in x]
    return x


def _bookkeeping_only(d):
    """A file the install made whose content, our entries stripped, is no more than top-level scalars (a version
    number): nothing of the user's is in it."""
    return isinstance(d, dict) and all(not isinstance(v, (dict, list)) for v in d.values())


def claude_values(vals):
    """Command hooks, not `type: "http"`: with Claude Code's sandbox on, http hooks go through its proxy, which refuses
    127.0.0.1, and every one failed with a 403. They also check the daemon's proof header, which http hooks cannot."""
    port, token, fwd = daemon.configured_port(), vals["TOKEN"], vals["FWD"]
    return {**vals, "FWD": vals["GUARD"] + fwd, "HOOK": light_hook(port, token, fwd, HOOK_WAIT, host="claude-code"),
            "HOOK_STOP": light_hook(port, token, fwd, STOP_WAIT, host="claude-code")}


def _claude_install(vals):
    cdir = claude_dir()
    settings = cdir / "settings.json"
    _guard(settings)
    if settings.exists() and _json_or_none(settings.read_bytes()) is None:
        raise ValueError("%s is not a JSON object; left untouched" % settings)
    _claude()

    # Our plugin, as a marketplace of its own in a folder.
    market = daemon.home() / "claude-market"
    if market.exists():
        shutil.rmtree(market)
    (market / ".claude-plugin").mkdir(parents=True)
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps({
        "name": MARKET, "owner": {"name": "tokenReaper"},
        "plugins": [{"name": PLUGIN, "source": "./" + PLUGIN, "description": "tokenReaper compression"}]}, indent=2))
    root = market / PLUGIN
    _render_tree(HOSTS_SRC / "claude-code", root, {**claude_values(vals), "ROOT": str(root)})
    if team():
        for name in TEAM_FILES:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            daemon._write_atomic(root / name, render((TEAM_SRC / name).read_text(), _json_escaped(vals)))
    if auto_mode():
        hooks_file = root / "hooks/hooks.json"
        d = json.loads(hooks_file.read_text())
        d["hooks"]["UserPromptSubmit"].append(auto_hook(vals, "claude-code"))
        daemon._write_atomic(hooks_file, json.dumps(d, indent=2))

    snap = _snapshot(cdir, daemon.home() / "backup" / "claude-code" / "snap")
    rec = {"path": str(cdir), "snap": snap, "market": str(market), "had_plugins": (cdir / "plugins").is_dir()}
    try:
        _cli("marketplace", "add", str(market))
        _cli("install", PLUGIN_KEY)
    except (ValueError, OSError, subprocess.SubprocessError):
        _claude_restore({**rec, **_made(cdir, snap)})
        raise
    return [], [str(market)], {**rec, **_made(cdir, snap)}


def _made(cdir, snap):
    """What the install added: the new folders, and the new files that hold our entries. `reaper off` may delete those
    (empty folders; files with nothing left once ours is gone) and nothing else that carries no name of ours."""
    dirs, held = [], []
    for p in _snap_paths(cdir):
        rel = str(p.relative_to(cdir))
        if rel in snap:
            continue
        if p.is_dir():
            dirs.append(rel)
        elif _holds_ours(_json_or_none(p.read_bytes())):
            held.append(rel)
    return {"made_dirs": dirs, "held": held}


def _holds_ours(d):
    return d is not None and _strip_ours(d) != d


def _claude_uninstall(rec):
    """`claude plugin uninstall` + `marketplace remove` (each tolerated when already gone or when `claude` is no
    longer on PATH), then the snapshot restore."""
    if "held" not in rec:  # the record of an earlier version: look while our entries are still there
        had_plugins = any(k.startswith("plugins") for k in rec["snap"])
        rec = {**rec, **_made(Path(rec["path"]), rec["snap"]), "had_plugins": had_plugins}
    errors = []
    for args in (("uninstall", PLUGIN_KEY), ("marketplace", "remove", MARKET)):
        try:
            _cli(*args)
        except (ValueError, OSError, subprocess.SubprocessError) as e:
            errors.append(str(e))
    return _claude_restore(rec), errors


def _claude_restore(rec):
    """Put the config dir back as the snapshot had it. For each file now present:
    - in the snapshot, bytes differ, and the data differs only by our entries / formatting -> the old bytes back
      ("restored"); differs otherwise (edited since) -> only our entries stripped ("stripped");
    - not in the snapshot: a path naming our marketplace, or a JSON file that held our entries and holds nothing once
      they are stripped -> deleted ("removed"); anything else (another plugin's, the CLI's bookkeeping) stays.
    What other plugins and marketplaces keep in their folders stays as it is now, changed, new or gone.
    Folders that name our marketplace go, and folders the install made once they are empty."""
    cdir, snap = Path(rec["path"]), rec["snap"]
    made, held = rec.get("made_dirs", []), rec.get("held", [])
    done = []
    for p in sorted(_snap_paths(cdir), key=lambda q: -len(q.parts)):  # a folder after what it holds
        rel = str(p.relative_to(cdir))
        before = snap.get(rel)
        if p.is_dir():
            if before is None and _ours(rel):
                shutil.rmtree(p, ignore_errors=True)
            elif before is None and rel in made and not any(p.iterdir()):
                p.rmdir()
            continue
        if _foreign(rel):
            continue
        now = p.read_bytes()
        if before is None:
            left = _norm(now)
            held_ours = rel in held or _holds_ours(_json_or_none(now))
            if _ours(rel) or (left is not None and _bookkeeping_only(left) and held_ours):
                p.unlink()
                done.append({"path": str(p), "how": "removed"})
        elif "sha" in before and _sha(now) != before["sha"]:
            has_copy = before.get("copy") and Path(before["copy"]).exists()
            old = Path(before["copy"]).read_bytes() if has_copy else None
            old_data = _norm(old) if old is not None else None
            if old_data is not None and old_data == _norm(now):
                _put(p, old, before["mode"])
                done.append({"path": str(p), "how": "restored"})
            elif _norm(now) is not None:  # edited since install: keep the user's change, take ours out
                d = json.loads(now.decode("utf-8"))
                was = _json_or_none(old) if old_data is not None else {}
                new = _strip_ours(d)
                if isinstance(new, dict) and isinstance(was, dict):  # containers the CLI emptied and left behind
                    new = {k: v for k, v in new.items() if not (v in ({}, []) and k not in was)}
                if new != d:
                    _put(p, _dump(new), p.stat().st_mode & 0o7777)
                done.append({"path": str(p), "how": "stripped"})
    for rel, before in snap.items():  # a file the CLI deleted: back from its copy
        p = cdir / rel
        if "sha" in before and not _foreign(rel) and not p.exists() and before.get("copy") and Path(before["copy"]).exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(Path(before["copy"]).read_bytes())
            os.chmod(p, before["mode"])
            done.append({"path": str(p), "how": "restored"})
    plug = cdir / "plugins"
    if not rec.get("had_plugins", True) and plug.is_dir() and not any(plug.iterdir()):
        plug.rmdir()
    return done


WINDOW = "autoCompactWindow"  # Claude Code's own setting: it compacts a chat near this many tokens
WINDOW_MIN = 100_000


def window():
    """The context window set by us in Claude Code's settings, or None (also when the user has changed it since)."""
    n = _load_record().get("claude-code", {}).get("window")
    return n if n and (_json_or_none(_settings_bytes()) or {}).get(WINDOW) == n else None


def _settings_bytes():
    p = claude_dir() / "settings.json"
    return p.read_bytes() if p.exists() else None


def set_window(tokens):
    """Set Claude Code's context window, None: take ours out. A window the user set is never changed."""
    rec, p = _load_record(), claude_dir() / "settings.json"
    if "claude-code" not in rec:
        raise ValueError("tokenReaper is not installed in Claude Code (reaper on claude)")
    _guard(p)
    d = _json_or_none(_settings_bytes())
    if d is None:
        raise ValueError("%s is not a JSON object; left untouched" % p)
    ours = window()
    if tokens and d.get(WINDOW) is not None and not ours:
        raise ValueError("your own settings.json has %s %s; left as it is" % (WINDOW, d[WINDOW]))
    if ours:
        del d[WINDOW]
    if tokens:
        d[WINDOW] = tokens
    rec["claude-code"]["window"] = tokens
    # Our record is written before a window is set and after one is removed: a crash in between never leaves a setting
    # nobody owns.
    if tokens:
        _save_record(rec)
    if tokens or ours:
        _put(p, _dump(d), p.stat().st_mode & 0o7777 if p.exists() else None)
    if not tokens:
        _save_record(rec)


def _want_window():
    """Put the window reaper.json asks for (on by default) into Claude Code's settings; one of the user's own stays."""
    size = daemon.ModeStore().extra("window")
    if size and window() != size:
        try:
            set_window(size)
        except ValueError:
            pass


# ---------- Codex ----------

# An earlier version set this to 5000 in config.toml. It is only taken out now: with it Codex read files in more, smaller
# pieces.
CODEX_LIMIT = "tool_output_token_limit"


def _codex_install(vals):
    written = []
    ch = Change("codex", codex_dir() / "hooks.json")
    d = _json_or_none(ch.before)
    if d is None:
        raise ValueError("%s is not a JSON object; left untouched" % ch.path)
    template = (HOSTS_SRC / "codex" / "hooks.json").read_text()
    ours = json.loads(render(template, _json_escaped({**vals, "FWD": vals["GUARD"] + vals["FWD"]})))["hooks"]
    if auto_mode():
        ours["UserPromptSubmit"].append(auto_hook(vals, "codex"))
    hooks = d.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("%s: `hooks` is not an object; left untouched" % ch.path)
    for ev, entries in ours.items():
        hooks.setdefault(ev, [])
        if isinstance(hooks[ev], list):
            hooks[ev] = [e for e in hooks[ev] if not _is_ours(e)] + entries
    written.append(ch.write(_dump(d)))

    ch = Change("codex", codex_dir() / "config.toml")
    before = ch.before or b""
    text = _toml_strip(before.decode("utf-8"))
    if team():
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + _codex_team(vals)
    if text.encode() != before:
        written.append(ch.write(text.encode()))
    return written, [], None


def _codex_team(vals):
    """`reaper team` in Codex: the tool server, for `read_long` only. One call may wait for a whole reading, hence the
    time limit."""
    q = json.dumps  # a JSON string is a TOML string
    env = 'env = { PYTHONPATH = %s, HARNESS_HOME = %s, CODEX_HOME = %s, TOKENREAPER_LEAD = "codex" }' % (
        q(vals["REPO"]), q(vals["HHOME"]), q(str(codex_dir())))
    return "\n".join((
        TOML_BEGIN,
        "[mcp_servers.%s]" % PLUGIN,
        "command = " + q(vals["PY"]),
        'args = ["-P", "-m", "conductor", "mcp"]',
        env,
        "tool_timeout_sec = 900",
        TOML_END,
        ""))


def _is_ours(entry):
    """A hook entry of Codex that this or an earlier version wrote."""
    if not isinstance(entry, dict):
        return False
    marks = ("harness.hookfwd codex", "/api/hook/codex", "harness/hookfwd.sh", AUTO + " auto")
    commands = [str(h.get("command", "")) for h in entry.get("hooks", []) if isinstance(h, dict)]
    return any(mark in command for command in commands for mark in marks)


def _codex_hooks_strip(b):
    d = _json_or_none(b)
    if d is None:
        return None
    hooks = d.get("hooks")
    if isinstance(hooks, dict):
        for ev in list(hooks):
            if isinstance(hooks[ev], list):
                hooks[ev] = [e for e in hooks[ev] if not _is_ours(e)]
                if not hooks[ev]:
                    hooks.pop(ev)
        if not hooks:
            d.pop("hooks")
    return _dump(d)


def _toml_strip(text):
    """config.toml without our lines. Codex writes its own tables between our marks, so only what is ours goes: the
    marks, the limit, and our MCP server."""
    if TOML_BEGIN not in text:
        return text
    out = []
    in_our_table = False
    cut = False  # the line before was ours, or blank after ours
    last = ""
    for line in text.splitlines(keepends=True):
        s = line.strip()
        mark = s.startswith((TOML_BEGIN, TOML_END))
        if mark or s.startswith("["):
            in_our_table = not mark and bool(re.match(r"\[mcp_servers\.%s[.\]]" % PLUGIN, s))
        our_limit = last.startswith(TOML_BEGIN) and s.startswith(CODEX_LIMIT)
        if mark or in_our_table or our_limit:
            cut = True
        elif not cut or s:
            if cut:  # one blank line where ours were
                out = "".join(out).rstrip("\n").splitlines(keepends=True)
                out += ["\n\n"] if out else []
            out.append(line)
            cut = False
        last = s
    kept = "".join(out)
    if cut:  # ours were the last lines
        return kept.rstrip("\n") + ("\n" if out else "")
    return kept


# ---------- opencode ----------

def _opencode_install(vals):
    ch = Change("opencode", opencode_dir() / "plugins" / "tokenreaper.ts")
    made = [str(p) for p in ch.path.parents if not p.exists()]  # deepest first
    vals = {**vals, "URL": vals["URL"].replace("/claude-code", "/opencode")}
    text = render((HOSTS_SRC / "opencode" / "tokenreaper.ts").read_text(), _json_escaped(vals))
    was, ch.mode = ch.mode, 0o600  # it holds the hook token
    f = ch.write(text.encode())
    f["mode"] = was  # a file the user already had there gets its own mode back
    f["owned"] = True  # wholly ours: removed on uninstall even when edited since
    return [f], [], {"empty_dirs": made}


# ---------- Gemini CLI ----------

def _gemini_tree(b, path):
    """(text, root Node) of a settings.json, comments and all; ValueError when it is not what the CLI would read."""
    try:
        text = (b or b"").decode("utf-8")
        text = text if text.strip() else "{}\n"
        root = jsonc.parse(text)
    except ValueError as e:  # bytes that are not UTF-8 included
        raise ValueError("%s cannot be read as settings (%s); left untouched" % (path, e)) from None
    if not isinstance(root.value, dict):
        raise ValueError("%s is not a JSON object; left untouched" % path)
    hooks, servers = root.value.get("hooks", {}), root.value.get("mcpServers", {})
    known = (isinstance(hooks, dict) and isinstance(servers, dict)
             and all(isinstance(hooks.get(ev, []), list) for ev in GEMINI_EVENTS))
    if not known:
        raise ValueError("%s: `hooks` or `mcpServers` has an unknown shape; left untouched" % path)
    return text, root


GEMINI_EVENTS = ("SessionStart", "BeforeAgent", "BeforeTool", "AfterTool", "AfterAgent", "SessionEnd")
GEMINI_HOOK = "tokenreaper"  # the name `/hooks disable tokenreaper` takes


def _gemini_install(vals):
    ch = Change("gemini", gemini_dir() / "settings.json")
    made = [str(p) for p in ch.path.parents if not p.exists()]  # deepest first
    _gemini_tree(ch.before, ch.path)  # raises when we cannot edit it
    text = _gemini_strip(ch.before or b"").decode("utf-8")  # an entry of an earlier install, its record lost
    text, root = _gemini_tree(text.encode(), ch.path)

    port, token = daemon.configured_port(), vals["TOKEN"]
    # the CLI may filter a hook's environment, so the command names our folder itself
    fwd = "HARNESS_HOME=%s %s" % (shlex.quote(str(daemon.home())), vals["FWD"])
    vals = {**vals, "FWD": fwd, "HOOK": light_hook(port, token, fwd, HOOK_WAIT, host="gemini"),
            "HOOK_STOP": light_hook(port, token, fwd, STOP_WAIT, host="gemini")}
    ours = json.loads(render((HOSTS_SRC / "gemini" / "settings.json").read_text(), _json_escaped(vals)))

    if root.get("hooks") is None:
        text = jsonc.insert(text, (), {}, "hooks")
    for ev, entries in reversed(ours["hooks"].items()):
        if jsonc.parse(text).get("hooks", ev) is None:
            text = jsonc.insert(text, ("hooks",), entries, ev)
        else:
            for e in entries:
                text = jsonc.insert(text, ("hooks", ev), e)
    jsonc.parse(text)  # raises rather than write a file the CLI cannot read
    return [ch.write(text.encode())], [], {"empty_dirs": made}


def _is_gemini_ours(entry):
    hooks = entry.get("hooks") if isinstance(entry, dict) else None
    return isinstance(hooks, list) and any(isinstance(h, dict) and h.get("name") == GEMINI_HOOK for h in hooks)


def _gemini_strip(b):
    """settings.json without our hooks (and the MCP server of an earlier version), and without the containers that leaves
    empty; every other byte stays. None when it cannot be read any more."""
    try:
        text = b.decode("utf-8")
        if not text.strip():
            return b
        while True:  # one entry at a time: each cut moves the places of the others
            place = _gemini_ours(jsonc.parse(text))
            if place is None:
                return text.encode()
            text = jsonc.remove(text, *place)
            path = place[0]
            while path and (n := jsonc.parse(text).get(*path)) is not None and not n.kids:  # emptied by the cut
                parent = jsonc.parse(text).get(*path[:-1])
                text = jsonc.remove(text, path[:-1], _index(parent, path[-1]))
                path = path[:-1]
    except ValueError:
        return None


def _gemini_ours(root):
    """Where an entry of ours stands: (path of its container, index in it), or None."""
    place = None
    for ev in GEMINI_EVENTS:
        n = root.get("hooks", ev)
        for i, (_, _, kid) in enumerate(n.kids if n and isinstance(n.value, list) else ()):
            if _is_gemini_ours(kid.value):
                place = (("hooks", ev), i)
    server = root.get("mcpServers", PLUGIN)
    if place is None and server and isinstance(server.value, dict) and "harness.mcp" in (server.value.get("args") or ()):
        place = (("mcpServers",), _index(root.get("mcpServers"), PLUGIN))
    return place


def _index(node, key):
    return [k for k, _, _ in node.kids].index(key)


# how our entries are taken out of a file that was edited since, by the name of the file
STRIP = {"settings.json": _gemini_strip,
         "hooks.json": _codex_hooks_strip,
         "config.toml": lambda b: _toml_strip(b.decode("utf-8")).encode()}
# each returns (records of the files written, folders that are wholly ours, what else `uninstall` must know)
INSTALL = {"claude-code": _claude_install, "codex": _codex_install, "opencode": _opencode_install,
           "gemini": _gemini_install}


# ---------- public ----------

def _rendered_from(host):
    """Everything an install into `host` is made from, as one text: when it changes, the hooks must be written again."""
    vals = values()
    parts = [json.dumps(vals, sort_keys=True)]
    parts += [p.read_text() for p in sorted((HOSTS_SRC / host).rglob("*")) if p.is_file()]
    if host == "claude-code" and team():
        parts += [(TEAM_SRC / name).read_text() for name in TEAM_FILES]
    if host == "codex" and team():
        parts.append(_codex_team(vals))
    if host in ("codex", "claude-code") and auto_mode():
        parts.append(json.dumps(auto_hook(vals, host)))
    return "".join(parts)


def _unchanged(f):
    """The file of a record still holds exactly what we wrote."""
    p = Path(f["path"])
    return p.exists() and _sha(p.read_bytes()) == f["written"]


def install(host):
    """Install into one host (idempotent: an unchanged install is kept). Returns {"host", "files", "state"}."""
    rec = _load_record()
    cur = rec.get(host)
    port = daemon.configured_port()
    # `token` differs when the hooks were made for another folder or Python, by another version, or hold a token that is
    # no longer the daemon's.
    rendered_from = _rendered_from(host)
    secrets = daemon.ensure_hook_token() + daemon.proof(daemon.ensure_token())
    token = _sha((secrets + rendered_from).encode())
    if cur and cur.get("port", port) == port and cur.get("token") == token:
        if host == "claude-code":  # the CLI owns the files; reinstall only when the plugin is gone
            if Path(cur.get("claude", {}).get("market", "/nonexistent")).is_dir():
                _want_window()
                want({*wanted()} - {host})
                return {"host": host, "files": [], "state": "kept"}
        elif all(_unchanged(f) for f in cur["files"]):
            want({*wanted()} - {host})
            return {"host": host, "files": [f["path"] for f in cur["files"]], "state": "kept"}
    # Changed since, or left behind without a record: take ours out first, so no backup holds our entries.
    want({*wanted(), host})
    try:
        uninstall(host)
        rec = _load_record()
        DONE.clear()
        files, dirs, extra = INSTALL[host](values())
        rec[host] = {"files": files, "dirs": dirs, "port": port, "token": token}
        if extra:
            rec[host]["claude" if host == "claude-code" else "extra"] = extra
        _save_record(rec)
    except BaseException:
        _undo()
        if not cur or host not in detect():  # else the next update tries it again
            want({*wanted()} - {host})
        raise
    DONE.clear()
    want({*wanted()} - {host})
    if host == "claude-code":
        _want_window()
    return {"host": host, "files": [f["path"] for f in files], "state": "installed"}


def _take_out(host, f):
    """Undoes one written file, `f` being its record. Returns how: restored, removed, stripped or gone."""
    p = Path(f["path"])
    _guard(p)
    if not p.exists():
        return "gone"
    now = p.read_bytes()
    if _sha(now) == f["written"]:
        if not f["existed"]:
            p.unlink()
            return "removed"
        was = Path(f["backup"]).read_bytes()
        if p.name == "config.toml":
            # lines of an earlier version, left there when its records were deleted, do not come back
            was = STRIP[p.name](was) or was
        _put(p, was, f.get("mode"))
        return "restored"
    if f.get("owned"):
        p.unlink()  # the edited copy is kept beside the backups
        folder = daemon.home() / "backup" / host
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        (folder / (p.name + ".edited")).write_bytes(now)
        return "removed"
    new = STRIP[p.name](now)  # edited since install: only our entries go
    if new is not None and new != now:
        _put(p, new, p.stat().st_mode & 0o7777)
    return "stripped"


def _rewrite(path, data):
    """Writes what is left of a file after our entries went; nothing left: the file was ours, so it goes."""
    if data.strip() in (b"", b"{}"):
        path.unlink()
        return [{"path": str(path), "how": "removed"}]
    _put(path, data, path.stat().st_mode & 0o7777)
    return [{"path": str(path), "how": "stripped"}]


def _read(path):
    return path.read_bytes() if path.is_file() else b""


def _orphan(host):
    """Takes out entries of ours that no record names (~/.harness was deleted), found by their marks. Without this
    `reaper off` leaves them, and the next install backs them up as the user's own. Returns [{"path", "how"}]."""
    done = []
    if host == "codex":
        p = codex_dir() / "hooks.json"
        hooks = (_json_or_none(_read(p)) or {}).get("hooks")
        if isinstance(hooks, dict) and any(_is_ours(e) for v in hooks.values() if isinstance(v, list) for e in v):
            done += _rewrite(p, _codex_hooks_strip(_read(p)))
        p = codex_dir() / "config.toml"
        if TOML_BEGIN.encode() in _read(p):
            done += _rewrite(p, _toml_strip(_read(p).decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape"))
    elif host == "gemini":
        p = gemini_dir() / "settings.json"
        new = _gemini_strip(_read(p))
        if new is not None and new != _read(p):
            done += _rewrite(p, new)
    elif host == "opencode":
        p = opencode_dir() / "plugins" / "tokenreaper.ts"
        if _read(p).startswith(b"// tokenReaper"):
            p.unlink()
            done.append({"path": str(p), "how": "removed"})
    elif host == "claude-code":
        done = _claude_orphan()
    return done


def _claude_orphan():
    cdir = claude_dir()
    plug = cdir / "plugins"
    # (file, the object in it that holds our key, our key)
    places = ((cdir / "settings.json", "enabledPlugins", PLUGIN_KEY),
              (cdir / "settings.json", "extraKnownMarketplaces", MARKET),
              (plug / "installed_plugins.json", "plugins", PLUGIN_KEY),
              (plug / "known_marketplaces.json", None, MARKET))

    def holds(path, at, key):
        d = _json_or_none(_read(path)) or {}
        d = d.get(at) if at else d
        return isinstance(d, dict) and key in d

    found = [x for x in places if holds(*x)]
    if not found:
        return []
    for args in (("uninstall", PLUGIN_KEY), ("marketplace", "remove", MARKET)):
        try:
            _cli(*args)
        except (ValueError, OSError, subprocess.SubprocessError):
            pass  # gone already, or no `claude`: the entries are taken out below
    for path in {x[0] for x in places}:
        d = _json_or_none(_read(path))
        if not d:
            continue
        was = json.dumps(d)
        for _, at, key in (x for x in found if x[0] == path):
            inner = d.get(at) if at else d
            if isinstance(inner, dict):
                inner.pop(key, None)
                if at in ("enabledPlugins", "extraKnownMarketplaces") and not inner:
                    d.pop(at, None)  # the CLI leaves them empty
        # shortcut: with the record lost, a window of exactly our size is taken to be ours
        if path.name == "settings.json" and d.get(WINDOW) == daemon.ModeStore().extra("window"):
            del d[WINDOW]
        if json.dumps(d) != was:
            _put(path, _dump(d), path.stat().st_mode & 0o7777)
    for sub in ("cache", "marketplaces"):
        shutil.rmtree(plug / sub / MARKET, ignore_errors=True)
    return [{"path": str(path), "how": "stripped"} for path in sorted({x[0] for x in found})]


def _half_written(host):
    """Removes the file a killed run left beside a CLI's settings: in every other case `_put` has renamed it."""
    at = {"claude-code": claude_dir, "codex": codex_dir, "gemini": gemini_dir, "opencode": opencode_dir}[host]()
    for f in ("hooks.json", "config.toml", "settings.json", "plugins/tokenreaper.ts", "plugins/installed_plugins.json", "plugins/known_marketplaces.json"):
        with contextlib.suppress(OSError):
            os.unlink(os.path.realpath(at / f) + ".reaper.tmp")


def uninstall(host):
    """Restore one host's files. Returns {"host", "files": [{"path", "how"}], "state"}; how is restored, removed,
    stripped or gone."""
    _half_written(host)
    if host == "claude-code" and window():
        set_window(None)
    rec = _load_record()
    cur = rec.pop(host, None)
    if not cur:
        done = _orphan(host)
        return {"host": host, "files": done, "state": "uninstalled" if done else "absent"}
    done, errors = [], []
    if cur.get("claude"):
        restored, errors = _claude_uninstall(cur["claude"])
        done += list(reversed(restored))
    for f in reversed(cur["files"]):
        how = _take_out(host, f)
        done.append({"path": str(Path(f["path"])), "how": how})
    for d in cur.get("dirs", []):
        shutil.rmtree(d, ignore_errors=True)
    for d in cur.get("extra", {}).get("empty_dirs", []):
        try:
            os.rmdir(d)  # only when still empty
        except OSError:
            pass
    _save_record(rec)
    res = {"host": host, "files": list(reversed(done)), "state": "uninstalled"}
    if errors:
        res["errors"] = errors
    return res
