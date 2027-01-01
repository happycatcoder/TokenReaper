"""Client of the desktop backend's hand-off ("Hand-off"), for the conductor and the open-host MCP server.
Loopback only and no keys: the backend holds the routing, the caps and the way to the keychain. Every function returns
text for a model and whether it failed; none raises for a backend that is off, gone or refusing.

    text, failed = desktopcall.ask("conductor", task, files=["src/a.py"], cwd=project)
    text, failed = desktopcall.status(job_id)          # after an answer that says `running`"""
import http.client
import json
import os
import stat
from pathlib import Path

from .policy import secret_file

HEADER = "X-TokenReaper-Token"
FILES_MAX, FILE_CHARS = 20, 400_000
OFF = ("the tokenReaper desktop app is not running, so no API model can be reached; the user opens the app and turns on "
       "hand-off in Settings, Routing")


def home():
    return Path(os.environ.get("HARNESS_HOME") or Path.home() / ".harness")


def _load(name):
    try:
        d = json.loads((home() / name).read_text())
    except (OSError, ValueError, RecursionError):
        return {}
    return d if isinstance(d, dict) else {}


def offered():
    """{"ask", "research"}: what the user turned on, read from the backend's files (no request)."""
    s, on = _load("routing.json"), bool(_load("desktop.json").get("port"))
    ask = on and s.get("handoff") is True and bool(s.get("models"))
    return {"ask": ask, "research": ask and s.get("research") is True}


def read_files(paths, cwd):
    """[{path, text}] for project files; ValueError for one outside `cwd`, not a regular text file, or too much text."""
    if paths is None:
        return []
    if not isinstance(paths, list) or len(paths) > FILES_MAX or not all(isinstance(p, str) and p and "\0" not in p for p in paths):
        raise ValueError("files must be a list of at most %d paths" % FILES_MAX)
    root, out, left = os.path.realpath(cwd), [], FILE_CHARS
    for p in paths:
        real = os.path.realpath(os.path.join(root, p))
        if os.path.commonpath([root, real]) != root:
            raise ValueError("file %r is outside the project" % p)
        rel = os.path.relpath(real, root)  # the folders above the project say nothing about its files
        if secret_file(os.path.relpath(os.path.join(root, p), root)) or secret_file(rel):  # what is sent goes to a provider
            raise ValueError("file %r holds credentials and is not sent" % p)
        try:  # one open file is checked and read: a name can point elsewhere a moment later
            with open(os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size > left:
                    raise ValueError("file %r is not a file, or the files hold more than %d characters" % (p, FILE_CHARS))
                text = f.read(left + 1)
            if os.path.realpath(os.path.join(root, p)) != real or not os.path.samestat(st, os.lstat(real)) or len(text) > left:
                raise ValueError("file %r changed while it was read" % p)
        except UnicodeDecodeError:
            raise ValueError("file %r is not readable text" % p)
        except OSError:
            raise ValueError("file %r is not a file that can be read" % p)
        left -= len(text)
        out.append({"path": rel, "text": text})
    return out


def _call(method, path, body=None, timeout=70):
    d = _load("desktop.json")
    if not isinstance(d.get("port"), int) or not isinstance(d.get("token"), str):
        return OFF, True
    c = http.client.HTTPConnection("127.0.0.1", d["port"], timeout=timeout)
    try:
        c.request(method, path, None if body is None else json.dumps(body),
                  {HEADER: d["token"], "Content-Type": "application/json"})
        r = c.getresponse()
        got = json.loads(r.read())
    except ConnectionRefusedError:
        return OFF, True
    except (OSError, ValueError, http.client.HTTPException) as e:
        return "the tokenReaper desktop app did not answer (%s)" % type(e).__name__, True
    finally:
        c.close()
    if r.status != 200 or not isinstance(got, dict):
        return "hand-off refused: %s" % (got.get("error") if isinstance(got, dict) else r.status), True
    if got.get("status") == "running":
        return "[tokenReaper hand-off] job %s: running. Ask for its status with this id." % got.get("id"), False
    return "[tokenReaper hand-off] job %s: %s%s\n%s" % (
        got.get("id"), got.get("status"), " by " + str(got["provider"]) if got.get("provider") else "", got.get("text")), \
        got.get("status") != "done"


def ask(source, task, files=None, model=None, cwd=None, kind="ask", wait=20, **extra):
    """Hand `task` to an API model the user allowed. `source`: "conductor" or an open host's name."""
    try:
        got = read_files(files, cwd or os.getcwd())
    except ValueError as e:
        return str(e), True
    return _call("POST", "/api/handoff", {"from": source, "kind": kind, "task": task, "files": got, "model": model,
                                          "wait": wait, **extra})


def status(id, cancel=False, wait=20):
    if not isinstance(id, str) or not id.isalnum():
        return "id must be the id of a hand-off", True
    if cancel:
        return _call("POST", "/api/handoff/%s/cancel" % id, {})
    return _call("GET", "/api/handoff/%s?wait=%d" % (id, wait))
