"""The one admit point. Every model call (and every engine run of model-written text)
passes `admit` before it runs. `tools._path` stays as the Local executor's own fail-safe. The run's
`Policy` (its permission mode, set in `CURRENT` by the run) adds the mode rules: hacker runs everything as before,
developer asks before the commands of `ASKS`, intern asks one plan approval before its first change or command."""
import contextvars
import os
import re
import threading

BADPATH = re.compile(r"[\n\r\0]")  # a newline split the writer's stage line and removed another file
BADPATH_TEXT = "error: refused: the path contains a newline, carriage return or NUL byte"
PATH_TOOLS = ("read", "write", "edit", "search")
IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def bad_path(name, args):
    """BADPATH_TEXT when a path tool names a path holding a newline, carriage return or NUL (both executors); an error text
    too for one no file system call can carry (half of a surrogate pair)."""
    if name not in PATH_TOOLS:
        return None
    path = str(args.get("path") or "")
    try:
        os.fsencode(path)
    except UnicodeError:
        return f"error: path is not valid text: {path!a}"
    return BADPATH_TEXT if BADPATH.search(path) else None


def in_view(path, roots=()):
    """True when `path` is an absolute path under one of `roots` (read-only views)."""
    return os.path.isabs(path) and any(os.path.normpath(path).startswith(r.rstrip("/") + "/") for r in roots if r)


def image_escapes(path, root, roots=(), links=()):
    """The image rule (lexical; a symlink may lead out, as tools._path catches for other reads): True when `path`
    leaves `root` and is not `in_view`. Under a linked folder only when its resolved path is (a symlink
    out of a link root is refused)."""
    rel = os.path.relpath(os.path.join(root, path), root)
    real = os.path.realpath(os.path.join(root, path))
    linked = any(real.startswith(os.path.realpath(r).rstrip("/") + "/") for r in links)
    return (rel == ".." or rel.startswith(".." + os.sep)) and not in_view(path, roots) and not linked


HELD = {"changed": "not written: {path} was changed by another run in this folder (run {run}, {age} s ago) after you last "
                   "read it; read it again, then write",
        "inflight": "not written: {path} is being written by another run in this folder (run {run}, {age} s ago); read "
                    "it again, then write"}


def admit(name, args, cwd, ex, roots=(), source="model", vision=False, held=None):
    """-> ("run", ""), ("refuse", text) or ("ask", reason, text): the path rules, then the mode rules of the
    run's Policy (`CURRENT`; none outside a run: the path rules alone). `roots`: read-only view roots for images;
    `vision`: the model can view an image (only then does a read of one go through the image rule). A call with missing
    or wrong arguments runs, so tools.call reports them as before; so do finish and the graph tools.
    `held` (path relative to cwd -> (run, "changed" or "inflight", age s)), filled by the caller from the live sibling
    runs: a write or edit of a held path is not made."""
    pol = CURRENT.get()
    got = _paths(name, args, cwd, ex, roots, source, vision, held)
    return got if pol is None or got[0] != "run" else pol.rules(name, args, source)


def _paths(name, args, cwd, ex, roots, source, vision, held):
    from . import tools
    if source != "model" or name not in PATH_TOOLS or tools._arg_error(name, args):
        return "run", ""
    if bad := bad_path(name, args):
        return "refuse", bad
    if held and name in ("write", "edit"):
        rel = os.path.normpath(str(args.get("path")))
        if rel in held:
            run, kind, age = held[rel]
            return "refuse", HELD[kind].format(path=args.get("path"), run=run, age=int(age))
    path = str(args.get("path") or ("." if name == "search" else ""))
    if name == "read":
        ext = os.path.splitext(path)[1].lower()
        if ext == ".pdf" and vision or ext in IMAGES and not vision:
            return "run", ""  # the image branch answers with its own text
        if ext in IMAGES:
            return ("refuse", f"error: path escapes working directory: {path}") \
                if image_escapes(path, ex.root(cwd), roots, getattr(ex, "links", ())) else ("run", "")
    if isinstance(ex, tools.Local):
        try:  # writes never under a linked folder; reads also under the state root's
            tools._path(cwd, path, ex.reads() if name == "read" else ex.links if name == "search" else (),
                        ex.links if name in ("read", "search") else ())
        except (ValueError, RuntimeError) as e:  # RuntimeError: a loop of links, Python 3.12 and older
            pol = CURRENT.get()
            nxt = f"; write it under {ex.root(cwd)} instead" if name in ("write", "edit") and pol and pol.asks else ""
            return "refuse", f"error: {type(e).__name__}: {e}{nxt}"
    return "run", ""


# never read for a model, whatever the host's own permission rules say (a helper runs outside them)
SECRET_FILES = ("auth.json", ".credentials.json", ".claude.json", "oauth_creds.json", "google_accounts.json", "gemini-credentials.json",
                "mcp-oauth-tokens.json", ".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials", "id_rsa", "id_ed25519",
                "id_ecdsa", "id_dsa", ".envrc",
                "tetherd.token", "tetherd.hook", "hook.headers", ".pgpass", ".my.cnf", ".htpasswd", ".vault-token", ".s3cfg", ".boto",
                ".terraformrc", ".dockerconfigjson", ".yarnrc.yml", "kubeconfig", "application_default_credentials.json", "credentials.toml",
                "credentials.json", "wp-config.php", ".dev.vars", "local.settings.json", "key.json", "keys.json", "tokens.json", "master.key", "pgpass.conf")
_DATA = r"\.(?:txt|json|ya?ml|toml|ini|cfg|conf|config|csv|tsv|xml|properties|plist|db|sqlite)"
SECRET_NAME = re.compile(r"(?:service[-_]?account|client[-_]?secret|firebase-adminsdk|.*[-_]firebase-adminsdk).*\.json|.*[-_.]key\.json"
                         r"|(?:.*[-_.])?(?:passwords?|passwd|secrets?|credentials?|creds?|(?:api|private|secret)[-_]?keys?)" + _DATA + r"|(?:secrets?|api[-_]?keys?)\.py|(?:.*[-_.])?tokens?\.txt"
                         r"|(?:access|auth|api|bot|refresh)[-_]?tokens?" + _DATA + r"|(?:.*[-_])?secrets?\.(?:h|hpp)|.*\.(?:env|pem|key|p12|pfx|jks|keystore|kdbx|ppk|tfvars|tfvars\.json)"
                         r"|terraform\.tfstate.*|\.env[-._~].*|id_(?:rsa|dsa|ecdsa|ed25519)(?!.*\.pub$).*", re.S)
SECRET_DIRS = {".aws", ".kube", ".docker", ".ssh", ".gnupg", ".git", ".azure", "secrets"}
SECRET_UNDER = {(".config", "gcloud"), (".config", "gh"), ("gh", "hosts.yml")}


def secret_file(path):
    """`path` names a file that usually holds credentials, or one in a folder that does."""
    parts = path.rstrip("/").lower().split("/")  # macOS opens `.ENV` as `.env`
    name = parts[-1]
    return (name in SECRET_FILES or bool(SECRET_NAME.fullmatch(name)) or not SECRET_DIRS.isdisjoint(parts[:-1])
            or not SECRET_UNDER.isdisjoint(zip(parts, parts[1:])))


# the permission modes. Hacker: nothing asks, no byte or token changes (benchmarks, traps, replays).
MODES = ("hacker", "developer", "intern")
CURRENT = contextvars.ContextVar("harness_policy", default=None)  # the running run's Policy (the run sets and resets it)
# git, its global options (at most 32: `git -c git -c ...` starts one match per word), then the subcommand; no text fits two
# ways, so a long command cannot make the match exponential
_GIT = r"\bgit(?:\s+(?:-[cC]\s+\S+|(?!-[cC]\s)-[\w-]+(?:=\S+)?)){0,32}\s+"
# developer's list, wording only (a courtesy check, not a barrier): matched on each segment of the
# command as verify reads it (segments, bare, the strings of `sh -c` and `eval`, a heredoc into a shell);
# one ask per command, its reason the first match in this order
ASKS = (("push", re.compile(_GIT + r"push\b")),
        ("commit", re.compile(_GIT + r"commit\b")),
        ("install", re.compile(r"(?<![\w.-])(?:pip3?|uv\s+pip|npm|pnpm|yarn|apt|apt-get|brew|cargo|gem|go)"
                               r"(?:\s+-\S+)*\s+(?:install|add|i)\b")),
        ("download", re.compile(r"(?<![\w.-])(?:curl|wget)\b|" + _GIT + r"(?:clone|fetch|pull)\b|"
                                r"(?<![\w.-])pip3?\s+download\b")))
SHELLS = re.compile(r"(?:^|[\s;&|(])(?:ba|da|z|k)?sh(?:\s+-\S+)*\s*(?:<<|$)")  # a heredoc fed to a shell: its body runs
ASK_TEXT = {"push": "push", "commit": "commit", "install": "package install", "download": "download"}


def asks(command):
    """The reason the developer list gives for `command` (push, commit, install, download), or None."""
    from .observe import HEREDOC
    from .verify import SHELL_STR, bare, segments
    hits = set()

    def walk(c, depth):
        for seg in segments(c):
            hits.update(r for r, rx in ASKS if rx.search(bare(seg)))
            if depth < 3:  # nested strings: bounded
                for m in SHELL_STR.finditer(seg):
                    walk(m[1][1:-1], depth + 1)
                for m in HEREDOC.finditer(seg):
                    if SHELLS.search(seg[seg.rfind("\n", 0, m.start()) + 1:m.start()] + "<<"):
                        walk(m[4], depth + 1)
    walk(str(command), 0)
    return next((r for r, _ in ASKS if r in hits), None)


class Policy:
    """One run's permission mode and what the user approved so far (`done`: intern's "plan"). `rules` holds the mode
    rules; `admit` (module) runs the path rules first. Engine runs (`source` "engine") are never waited for: an ask is a
    refusal there, and the caller skips the run with that reason."""

    def __init__(self, mode, workspace, state_root, remote=False, untrusted=False):
        if mode not in MODES:
            raise ValueError(f"mode: {mode!r}: one of {', '.join(MODES)}")
        self.mode, self.workspace, self.remote = mode, workspace, remote
        self.asks, self.done = mode != "hacker", set()
        # a task built from fetched pages; developer asks intern's plan approval too
        self.untrusted = bool(untrusted)

    def profile(self, grant=None):
        """The sandbox spec of this mode (sandbox.profile, linux_spec), None for hacker (the floor alone)
        and for the remote executor (the task container is the boundary). `grant`: the reason of the ask the user just
        allowed: that one command runs with the network on (push, download, install) or `.git` writable (commit, push,
        download: fetch and pull write it). Every asking mode: the PROTECT paths read-only, network off,
        intern also without the system temp folders."""
        if not self.asks or self.remote:
            return None
        gitro = self.mode == "developer" and grant not in ("commit", "push", "download")
        return {"ro": ([".git"] if gitro else []) + list(PROTECT), "net": self.mode == "developer" and grant in (
            "push", "download", "install"), "tmp": self.mode != "intern"}

    def approve(self, what):
        self.done.add(what)

    def protects(self, path):
        """The PROTECT entry `path` (relative to the workspace, or absolute) is or lies under, as written or through a link
        in the workspace, letter case ignored (macOS folders ignore it); None for every other path."""
        if not isinstance(path, str) or not path:
            return None
        ws = os.path.abspath(self.workspace)
        full = os.path.normpath(os.path.join(ws, path))
        for base, p in ((ws, full), (os.path.realpath(ws), os.path.realpath(full))):
            rel = os.path.relpath(p, base).replace(os.sep, "/").casefold()  # outside: "../..", which no PROTECT entry is
            if hit := next((q for q in PROTECT if rel == q.casefold() or rel.startswith(q.casefold() + "/")), None):
                return hit
        return None

    def admit(self, name, args, cwd, ex, **kw):
        """`admit` under this policy (the run's CURRENT for the call's length)."""
        tok = CURRENT.set(self)
        try:
            return admit(name, args, cwd, ex, **kw)
        finally:
            CURRENT.reset(tok)

    def rules(self, name, args, source="model"):
        if not self.asks:
            return "run", ""
        if name == "lookup":  # developer and intern have no network
            return "refuse", f"refused: {self.mode} mode has no network, so no lookup"
        if name in ("write", "edit") and not self.remote and (hit := self.protects(args.get("path"))):
            return "refuse", PROTECTED_TEXT.format(path=args.get("path"), hit=hit, mode=self.mode)
        got = None
        plan_first = self.mode == "intern" or self.untrusted
        if plan_first and name in ("write", "edit", "shell") and "plan" not in self.done:
            got = ("ask", "plan", "")
        elif self.mode == "developer" and name == "shell" and (why := asks(args.get("command", ""))):
            got = ("ask", why, str(args.get("command", "")))
        if got is None:
            return "run", ""
        if source != "model":
            return "refuse", f"not run: {self.mode} mode asks before " + (
                ASK_TEXT[got[1]] if got[1] in ASK_TEXT else "the first change or command, and the plan is not approved")
        return got


# one redaction, called at three writers only: the history append of a tool
# result, `log` (every event) and `tools.spill`. Never on the raw output the engine's own checks read.
REDACTED = "[redacted]"
SECRET_MIN = 12  # a shorter value is not redacted: it would hide common words and numbers
LOADED = set()  # values of keys the engine loaded (keys.get_key adds them)
# a secret key of AWS looks like any 40 characters, so only the name before it tells: `aws_secret_access_key = "..."`, `"SecretAccessKey": "..."`
_ASSIGNED = r"""[\\"'\]]{0,4}[ \t]*(?:=>|[:=])[ \t]*[\\"']{0,2}[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])"""
KEY_SHAPES = re.compile(  # each begins with a plain letter: then Python skips quickly to where one can start.
    # local executor only: a benchmark task about secret strings keeps its bytes under Harbor
    r"sk-ant-[\w-]+|sk-or-v1-[\w-]+|sk-[\w-]{32,}|gsk_\w+|AIza[\w-]{35}|nvapi-[\w-]+|gh[pousr]_\w+|AKIA[A-Z0-9]{16}"
    r"|github_pat_\w{20,}|gl(?:pat|dt|rt|ptt|cbt|soat|ft|imt|agent|oas)-[\w-]{20,}|npm_[A-Za-z0-9]{36}|hf_[A-Za-z0-9]{30,}|pypi-[\w-]{50,}|ASIA[A-Z0-9]{16}|sk_(?:live|test)_\w{16,}|rk_(?:live|test)_\w{16,}"
    r"|whsec_[\w+/=]{20,}|SG\.(?<![\w-]SG\.)[\w-]{16,}+\.[\w-]{16,}|ya29\.[\w-]{20,}|eyJ(?<![\w-]eyJ)[\w-]{10,}+\.eyJ[\w-]{10,}+\.[\w-]{10,}"
    r"|xox[abprs]-[\w-]+|xapp-[\w-]+|https://hooks\.slack\.com/(?:services|workflows|triggers)/[\w/-]+|GOCSPX-[\w-]{20,}"
    r"|aws(?:_secret_(?:access_)?key|SecretAccessKey)" + _ASSIGNED + r"|AWS_SECRET_(?:ACCESS_)?KEY" + _ASSIGNED + r"|secretAccessKey" + _ASSIGNED + r"|SecretAccessKey" + _ASSIGNED +
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|[\s\S]*)")
_count = threading.local()


def holds_key(text):
    """`text` holds what looks like a real key; `sk-ant-xxx` in an example is too short for one."""
    return any(len(m[0]) >= 20 for m in KEY_SHAPES.finditer(text))


def secret_values():
    """The exact values redacted everywhere: loaded keys, and environment values whose names the child filter drops
    (sandbox.secret), each of SECRET_MIN characters or more; longest first, so a value inside another goes with it. The path of
    something that exists (HARNESS_HOME, GITHUB_WORKSPACE) is no secret: hidden, the model could not open its own spill file."""
    from . import sandbox
    keys = sandbox._key_envs()
    vals = {v for v in LOADED if len(v) >= SECRET_MIN}
    env = (os.environ.get(k, "") for k in os.environ if sandbox.secret(k, keys))  # each value read is decoded again: only theirs
    vals |= {v for v in env if len(v) >= SECRET_MIN and not (os.path.isabs(v) and os.path.exists(v))}
    return sorted(vals, key=len, reverse=True)


def redact(text, shapes=True, values=None):
    """`text` with each secret value, and with `shapes` (the local executor) each KEY_SHAPES match, replaced by REDACTED;
    the replacements are added to this thread's count (`redacted`). `values`: secret_values(), read once for many texts."""
    if not isinstance(text, str) or not text:
        return text
    n = 0
    for v in secret_values() if values is None else values:
        if v in text:
            n += text.count(v)
            text = text.replace(v, REDACTED)
    if shapes:
        text, k = KEY_SHAPES.subn(REDACTED, text)
        n += k
    if n:
        _count.n = getattr(_count, "n", 0) + n
    return text


def redact_all(obj, shapes=True, values=None):
    """`redact` on every string of an event's fields (dicts, lists and tuples walked; keys kept)."""
    values = secret_values() if values is None else values
    if isinstance(obj, str):
        return redact(obj, shapes, values)
    if isinstance(obj, dict):
        return {k: redact_all(v, shapes, values) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(redact_all(v, shapes, values) for v in obj)
    return obj


# what the plugin writes to disk also loses passwords and tokens written out as such. Stored records only:
# `redact` above, which shapes what a model sees, leaves code like `password = input()` alone and does not use these.
_STORED = [(re.compile(p, re.I), r) for p, r in (
    # NAME=value, name: value, "name": "value"; a call or an index on the right is code, not a secret
    (r"""((?:pass(?:word|wd|phrase)|passwd|pwd|secret|token(?![a-z])|api[_-]?key|access[_-]?key)(?:[_-]?(?:access|key|value))*"""
     r"""(?:\\*["'])?[ \t]*(?::=|=>|=(?!=)|:(?!:))[ \t]*)(?!(?:none|null|true|false|str|string)\b)"""
     r"""(?:(\\*["'])[^"'\\\n]{3,}|[^\s"'`,;&|()<>\[\]{}\\$]{3,}+(?![(\[]))""", r"\1\2" + REDACTED),
    (r"""(authorization(?:\\*["'])?[ \t]*[:=][ \t]*(?:\\*["'])?(?:(?:bearer|basic|token)[ \t]+)?)(?!bearer\b|basic\b)[^\s"'`\\,;$]+""",
     r"\1" + REDACTED),
    (r"(\bbearer[ \t]+)[A-Za-z0-9._~+/=-]{8,}", r"\1" + REDACTED),
    (r"""(://[^\s/:@"']*:)[^\s/"']+(?=@)""", r"\1" + REDACTED),
    (r"""(--(?:password|passwd|token|secret|api-key)[= \t])(?![-$])[^\s"'\\]+""", r"\1" + REDACTED),
    # DB_PASS=x (capitals only: `tests_pass: 1500` is a count) and curl's `-u name:password`
    (r"""((?-i:[A-Z0-9]_PASS)=(?:\\*["'])?)[^\s"'`,;\\$]{3,}""", r"\1" + REDACTED),
    (r"""(\bcurl\b[^\n|;&]{0,500}?\s(?:-u|--user)[ \t=]*["']?[^\s:"'$]+:)[^\s"'$]+""", r"\1" + REDACTED),
    # as typed into a prompt: "the password is X"
    (r"""(\b(?:password|passwd|passphrase)[ \t]+is:?[ \t]+)(?!(?:not|a|an|the|in|wrong|missing|required|empty|incorrect|stored|set)\b)"""
     r"""[^\s"'`,;\\]+""", r"\1" + REDACTED))]
_HINTS = ("pass", "pwd", "secret", "token", "key", "authorization", "bearer", "://", "curl")


def redact_stored(obj):
    """`redact_all` for a record going to disk: keys and values, and the written-out secrets of _STORED."""
    if isinstance(obj, str):
        obj = redact(obj)
        low = obj.lower()
        if any(h in low for h in _HINTS):
            for rx, to in _STORED:
                obj = rx.sub(to, obj)
        return obj
    if isinstance(obj, dict):
        return {k: redact_stored(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(redact_stored(v) for v in obj)
    return obj


def redacted(reset=False):
    """Replacements made on this thread since the last reset; `reset` starts a new count (a run's start)."""
    n = getattr(_count, "n", 0)
    if reset:
        _count.n = 0
    return n


# text from a command or a file that starts a line the way the engine's own
# lines do gets `| ` before it; the engine's lines are appended after, so a line the engine reads as its own (a defect, a
# leftover process, an install hint, the tail verify strips) can only be one it wrote
ENGINE_LINE = re.compile(r"^(?=\[engine|\[auto-test|\[tests pass\]|DEFECT|WHERE:|METHOD:|\[the original tests"
                         r"|\[still running from this call:|\[output passed|\[(?:module )?\S+ is not installed:"
                         r"|\[removed )",
                         re.M)


def neutralise(text):
    """`text` with `| ` before each line that starts like an engine line (idempotent: `| [engine` starts like none)."""
    return ENGINE_LINE.sub("| ", text) if isinstance(text, str) and text else text


# hacker may change these; the run's summary says so.
PROTECTED = (".git/config", ".git/hooks")
# what runs code when the user opens or uses the folder; in developer and intern the
# file tools refuse them (Policy.rules) and the profile keeps them read-only (Policy.profile)
PROTECT = (".git/config", ".git/hooks", ".gitattributes", ".envrc", ".vscode/tasks.json", ".vscode/settings.json", ".idea")
PROTECTED_TEXT = ("error: refused: {path} is under {hit}, which {mode} mode keeps read-only (git, editor and shell settings "
                  "run code when the user opens the folder); leave it as it is and change the files the task names")


def protected(cwd):
    """{relative path: sha256 or link target} of the workspace's .git/config and every entry under .git/hooks."""
    import hashlib
    out = {}
    for rel in PROTECTED:
        top = os.path.join(cwd, rel)
        if os.path.isdir(top) and not os.path.islink(top):
            paths = [os.path.join(d, n) for d, _, names in os.walk(top) for n in names]
        else:
            paths = [top] if os.path.lexists(top) else []
        for p in paths:
            try:
                if os.path.islink(p):
                    out[os.path.relpath(p, cwd)] = "-> " + os.readlink(p)
                else:
                    with open(p, "rb") as f:
                        out[os.path.relpath(p, cwd)] = hashlib.sha256(f.read()).hexdigest()
            except OSError:
                pass
    return out


def protected_changed(before, cwd):
    """The protected paths added, removed or changed since `before` (protected()), sorted."""
    now = protected(cwd)
    return sorted(k for k in before.keys() | now.keys() if before.get(k) != now.get(k))
