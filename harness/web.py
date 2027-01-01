"""The daemon's web side: the event log and its summary, the list of runs, the event stream, and the request handler with its Host, Origin
and token checks. 127.0.0.1 only, standard library only. In the development repository the engine's own server builds on it too."""
import hmac
import json
import mimetypes
import os
import re
import select
import signal
import socketserver
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import heredoc

STATIC = Path(__file__).resolve().parent.parent / "ui" / "static"  # the page: in the development repository only


def _append(buf, chunk):
    """Carry buffer growth for the SSE reader: in place, so a huge line read in many chunks is copied once (test seam)."""
    buf += chunk
    return buf


ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}\Z")  # \Z: `$` would also match before a trailing newline; 128: a legal file name
MAX_BODY = 1_000_000
MAX_KEY_BODY = 4096
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; font-src 'self'; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")


def iter_events(path):
    """Complete lines of the log that are JSON objects, streamed (never the whole file in memory); bad lines skipped."""
    try:
        f = open(path, "rb")
    except OSError:
        return
    with f:
        for line in f:
            if not line.endswith(b"\n"):
                return  # partial last line
            try:
                e = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(e, dict):
                yield e


def read_events(path):
    return list(iter_events(path))


def has_end(path):
    return any(e.get("type") == "end" for e in iter_events(path))


def append_line(path, obj):
    """Append one JSON line; first ends a partial last line (engine died mid-write) so the two never glue together."""
    with open(path, "a+b") as f:  # a+: readable, to look at the last byte
        end = f.seek(0, 2)
        if end and os.pread(f.fileno(), 1, end - 1) != b"\n":
            f.write(b"\n")
        f.write(json.dumps(obj).encode() + b"\n")


def check_tally(last):
    """{ran, exit0, skipped} from the last check_run per distinct cmd (`last`: cmd -> event)."""
    return {"ran": sum("exit" in c for c in last.values()), "exit0": sum(c.get("exit") == 0 for c in last.values()),
            "skipped": sum("skipped" in c for c in last.values())}


def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) != float("inf") else 0


def _dict(x):
    return x if isinstance(x, dict) else {}


def _finish_summary(e):
    try:
        return _dict(heredoc.loads(e.get("arguments"))).get("summary")
    except (ValueError, TypeError, RecursionError):
        return None


# what end_event reads, kept per event when finish() builds an end for a run that died (only the keys present)
KEEP_FOR_END = ("type", "usage", "provider", "name", "arguments", "usd", "input", "output", "cached", "cache_write", "thinking")


def end_event(evs, status, finish_summary=None, first_ts=None):
    """End event whose totals are the sums of what the log holds. Tolerates malformed events (a model can send bad
    finish arguments; a log can be damaged): a bad field counts as absent, never stops the end from being written."""
    evs = [e for e in evs if isinstance(e, dict)]
    t = lambda e: e.get("type")
    u = [_dict(e.get("usage")) for e in evs if t(e) == "response"]
    names = lambda *types: list(dict.fromkeys(e["provider"] for e in evs if t(e) in types and isinstance(e.get("provider"), str)))
    used = names("request")
    fin = [_finish_summary(e) for e in evs if t(e) == "tool_call" and e.get("name") == "finish"]
    ts = _num(evs[0].get("ts")) if first_ts is None and evs else _num(first_ts)
    # engine 0.40 logs its own counts on `usage` (and `billed`: a charged send with no reply), as its end sums them;
    # an older log has only response.usage
    own = [e for e in evs if t(e) in ("usage", "billed", "keep_warm")]  # keep_warm: a paid read, no reply
    n = lambda k: sum(_num(e.get(k)) for e in own)
    return {
        "status": status, "turns": len(u), "requests": sum(t(e) == "request" for e in evs),
        "input_tokens": n("input") if own else sum(_num(x.get("prompt_tokens")) for x in u),
        "output_tokens": n("output") if own else sum(_num(x.get("completion_tokens")) for x in u),
        "cached_tokens": n("cached") if own else sum(_num(_dict(x.get("prompt_tokens_details")).get("cached_tokens")) for x in u),
        "reasoning_tokens": n("thinking") if own else sum(_num(_dict(x.get("completion_tokens_details")).get("reasoning_tokens")) for x in u),
        "cache_write_tokens": n("cache_write"),
        "wall_s": round(time.time() - ts, 3) if ts else 0, "providers_used": used,
        "providers_sent": names("request", "keep_warm"),  # every provider the run's text went to, as the engine's end says it
        "handoffs": sum(t(e) == "handoff" for e in evs),
        "finish_summary": finish_summary or (fin[-1] if fin else None),
        "usd": round(float(sum(_num(e.get("usd")) for e in own)), 4),
    }


MARKS_LOCK = threading.Lock()
MARKS = {}  # events.jsonl path -> byte offsets of lines 0, 256, 512, ... (append-only files, so offsets stay valid)


def watch(path):
    """Return (wait, close). wait(timeout) blocks until the file grows. One kqueue per stream (macOS/BSD: no
    CPU while a run is idle); elsewhere a short sleep."""
    if not hasattr(select, "kqueue"):
        return (lambda timeout: time.sleep(min(0.2, timeout))), (lambda: None)
    fd, kq = os.open(path, os.O_RDONLY), select.kqueue()
    kq.control([select.kevent(fd, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                              select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME)], 0, 0)  # registered before the first read: no lost wakeup

    def close():
        kq.close()
        os.close(fd)
    return (lambda timeout: kq.control(None, 1, timeout)), close


EDIT_RE = re.compile(r"write|edit|patch|replace|create|apply", re.I)
# Event files without `start.task` (older engines): what the engine appends to the user's message there (folder
# listing, start-of-run look, resume notes, toolkit, linked folders). The user's words end before the first of these.
APPENDIX = ("\n\nFiles: ", "\n\n[start-of-run look]", "\n\n[earlier work", "\n\n[An earlier run", "\n\n== toolkit ==",
            "\n\n[engine: ")
# What `start.task` holds besides the user's words: the note `run --resume` adds at its end (harness/handoff.py EARLIER)...
RESUMED = re.compile(r"(?:\n\n\[An earlier run worked on this task[^\]]*\])+\s*\Z")
# ...and the wrapper the engine's server puts around a research follow-up (Runs.create).
EARLIER_ANSWER, FOLLOW_UP = "Earlier answer in this conversation:\n\n", "\n\nFollow-up:\n"


def own_text(start):
    """The task as the user wrote it: `start.task`, else (an older event file) the start event's last user message up to
    the first engine appendix; "" if none."""
    task = (start or {}).get("task")
    if isinstance(task, str):
        task = RESUMED.sub("", task)
        return (task.rsplit(FOLLOW_UP, 1)[-1] if task.startswith(EARLIER_ANSWER) else task).strip()
    msgs = (start or {}).get("messages")
    user = next((m.get("content") for m in reversed(msgs) if isinstance(m, dict) and m.get("role") == "user"),
                "") if isinstance(msgs, list) else ""
    user = user if isinstance(user, str) else ""
    cut = min([i for i in (user.find(a) for a in APPENDIX) if i >= 0], default=len(user))
    return user[:cut].strip()


FOLDS = {}  # events.jsonl path -> [inode, head, offset, state]: a live run's log is folded on from where the last look ended
FOLD_LOCK = threading.Lock()


def summarize_log(path):
    """The listing's facts of a log, streamed: start event, end status, edit/check counts. A log that only grew (it is
    append-only) is read from where the last call stopped, so a poll costs its new lines and not all of them."""
    fold = {"start": None, "end": None, "paths": set(), "checks": 0, "edits": False, "last": {}}
    try:
        f = open(path, "rb") if path else None
    except OSError:
        f = None
    if f:
        with f, FOLD_LOCK:
            st, head, pos = os.fstat(f.fileno()), f.readline(4096), 0
            old = FOLDS.get(str(path))
            if old and old[:2] == [st.st_ino, head] and old[2] <= st.st_size:
                pos, fold = old[2:]
            f.seek(pos)
            for line in f:
                if not line.endswith(b"\n"):
                    break  # partial last line: read once it is whole
                pos += len(line)
                try:
                    e = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(e, dict):
                    _fold(fold, e)
            if head.endswith(b"\n"):  # until then nothing tells this log from another one at its place
                FOLDS[str(path)] = [st.st_ino, head, pos, fold]
            return _facts(fold)
    return _facts(fold)


def _fold(fold, e):
    t = e.get("type")
    if t == "start" and fold["start"] is None:  # the first start wherever it sits (engine 0.40 logs other lines first)
        fold["start"] = e
    if t == "end":
        fold["end"] = e.get("status") if isinstance(e.get("status"), str) else "error"
    elif t == "verify":
        fold["checks"] += bool(e.get("passed"))
    elif t == "check_run":  # what check_tally reads of the last one per cmd
        fold["last"][str(e.get("cmd"))] = {k: e[k] for k in ("exit", "skipped") if k in e}
    elif t == "tool_call" and EDIT_RE.search(str(e.get("name", ""))):
        fold["edits"] = True
        try:
            p = heredoc.loads(e.get("arguments")).get("path")
        except (ValueError, AttributeError, TypeError, RecursionError):
            return
        if isinstance(p, str):
            fold["paths"].add(p)


def _facts(fold):
    return {"start": fold["start"], "end": fold["end"], "files": len(fold["paths"]), "checks": fold["checks"],
            "edits": fold["edits"], "check_runs": check_tally(fold["last"])}


def _meta(d):
    """A run's meta.json as a dict ({} when missing, unreadable or not an object)."""
    try:
        m = json.loads((d / "meta.json").read_text())
    except (OSError, ValueError, RecursionError):
        return {}
    return m if isinstance(m, dict) else {}


def _proc_start(pid):
    """Process start time, whole seconds since the epoch, or None (no such process). `ps -o lstart` works on macOS and Linux."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5,
                             env={**os.environ, "LC_ALL": "C"}).stdout.strip()
        return int(time.mktime(time.strptime(out, "%a %b %d %H:%M:%S %Y"))) if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _engine_pid(out):
    """Pid from <out>/engine.pid ("pid start_s") when that process is alive and its start time
    matches within 2 s, so a reused pid is never signalled; else None. Absent file = no engine running there."""
    try:
        pid, start = (int(float(x)) for x in (out / "engine.pid").read_text().split()[:2])
    except (OSError, ValueError):
        return None
    now = _proc_start(pid) if pid > 1 else None
    return pid if now is not None and abs(now - start) <= 2 else None


def _wait_pid(pid, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if _proc_start(pid) is None:
            return True
        time.sleep(0.1)
    return False


def _killpg(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


class Runs:
    """The runs in a folder: their logs, their list, and the end of one. The engine's server adds the starting."""

    def __init__(self, root, runs):
        self.root, self.dir = Path(root), Path(runs)
        self.lock = threading.Lock()
        self.cache = {}  # run id -> ((mtime_ns, size), summarize_log result)
        self.live = {}  # id -> {"stop": Event, "proc": Popen | None}

    def append(self, rid, **ev):
        """Append one event unless the run already ended; returns whether written."""
        with self.lock:
            path = self.dir / rid / "events.jsonl"
            if not path.is_file() or has_end(path):  # a removed run folder is never recreated
                return False
            append_line(path, {"ts": time.time(), **ev})
            return True

    def finish(self, rid, status, error=None):
        """Idempotently close a run: optional error event, then end event with summed totals."""
        if error and not self.append(rid, type="error", message=error):
            return
        with self.lock:
            path = self.dir / rid / "events.jsonl"
            if not path.is_file():
                return
            first, evs = None, []  # keep only what the totals need: request bodies can make a log huge
            for e in iter_events(path):
                first = e.get("ts") if first is None else first
                if e.get("type") == "end":
                    return
                if e.get("type") in ("response", "request", "keep_warm", "tool_call", "handoff", "usage", "billed"):
                    evs.append({k: e[k] for k in KEEP_FOR_END if e.get(k) is not None})
            s = end_event(evs, status, first_ts=first)
            append_line(path, {"ts": time.time(), "type": "end", **s})
            (self.dir / rid / "summary.json").write_text(json.dumps(s, indent=2))

    STOP_WAIT_S = 10

    QUIET_S = 1800  # a run without an engine.pid (a demo) that wrote nothing for this long

    def _lost(self, rid, st):
        """True when nothing is left that could write this run's end: not started by this server, and its engine.pid names
        a process that is gone; without that file (or with one whose number another process may have now) only after a
        long silence, since the run may still be working."""
        if rid in self.live:
            return False
        quiet = time.time() - st.st_mtime > self.QUIET_S
        try:
            pid = int((self.dir / rid / "engine.pid").read_text().split()[0])
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except (OSError, ValueError, IndexError, OverflowError):
            return quiet
        return quiet and _proc_start(pid) is not None and _engine_pid(self.dir / rid) is None

    def stop(self, rid, wait=True):
        """SIGTERM the engine group; the engine writes its own end (status cancelled) on SIGTERM. Wait for it to exit
        (bounded, then SIGKILL) so finish() sees that end and never adds a second one; finish() writes ours only if none."""
        entry = self.live.get(rid)
        if entry:
            entry["stop"].set()
            proc = entry["proc"]
            if proc and proc.poll() is None:
                _killpg(proc, signal.SIGTERM)
                if not wait:
                    return
                try:
                    proc.wait(self.STOP_WAIT_S)
                except subprocess.TimeoutExpired:
                    _killpg(proc, signal.SIGKILL)
                    proc.wait()
        elif wait and ID_RE.match(rid) and (pid := _engine_pid(self.dir / rid)):  # engine from an earlier server
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(pid, sig)  # the engine leads its own session (start_new_session)
                except (ProcessLookupError, PermissionError):
                    try:
                        os.kill(pid, sig)
                    except (ProcessLookupError, PermissionError):
                        break
                if _wait_pid(pid, self.STOP_WAIT_S):
                    break
        self.finish(rid, "stopped")

    def stop_all(self):
        """Server exit: stop every live run like POST /stop, wait for all of them STOP_WAIT_S in total, then SIGKILL any
        engine group still alive. A run whose own Stop is still under way is waited for too."""
        # only engines still running: a group reaped earlier may be empty and its id reused by an unrelated process
        live = [(rid, e) for rid, e in list(self.live.items())
                if (e["proc"].poll() is None if e["proc"] else not e["stop"].is_set())]
        for rid, e in live:
            if not e["stop"].is_set():
                self.stop(rid, wait=False)  # signal all first, then wait once in total
        end = time.monotonic() + self.STOP_WAIT_S
        for rid, e in live:
            if e["proc"]:
                try:
                    e["proc"].wait(max(0.1, end - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass
                _killpg(e["proc"], signal.SIGKILL)  # also reaps children left behind by an engine that already exited
                e["proc"].wait()
            self.finish(rid, "stopped")

    def notes(self, rid):
        return [e for e in read_events(self.dir / rid / "inbox.jsonl") if isinstance(e, dict)]

    def listing(self):
        rows, seen = [], set()
        for d in self.dir.iterdir() if self.dir.is_dir() else []:
            if not d.is_dir() or not ID_RE.match(d.name):
                continue
            seen.add(d.name)
            log = d / "events.jsonl"
            try:
                st = log.stat()
                sig = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue  # no log: no run (or a folder removed while listing)
            hit = self.cache.get(d.name)
            if hit and hit[0] == sig:
                info = hit[1]
            else:
                info = summarize_log(log)
                self.cache[d.name] = (sig, info)
            if info["end"] is None and self._lost(d.name, st):
                try:
                    self.finish(d.name, "error", "the run ended without saying so (its engine was killed, or the computer went down)")
                except OSError:  # a folder that cannot be written now
                    pass
                info = {**info, "end": "error"}  # the log now says the same: the next look reads it there
            start = info["start"]
            task = own_text(start)  # the user's words, not the engine's folder look or notes
            if not task:
                task = ""
                try:
                    task = (d / "task.md").read_text(errors="replace")
                except OSError:
                    pass
            try:
                summary = json.loads((d / "summary.json").read_text(), parse_constant=lambda _: None)  # NaN is not JSON to a browser
                summary = summary if isinstance(summary, dict) else None
            except (OSError, ValueError, RecursionError):
                summary = None
            try:
                meta = _meta(d)
                parent, access, main, shell_off = (v if isinstance(v := meta.get(k), str) else None for k in ("parent", "mode", "main", "shell_off"))
                links = meta.get("links") or []
                if not main and start and isinstance(start.get("main"), str):  # `run --main RUN_DIR` from the CLI
                    m = Path(start["main"])
                    main = m.name if m.parent.resolve() == self.dir.resolve() and ID_RE.match(m.name) else None
                if start and isinstance(start.get("links"), list):
                    links = start["links"]  # the engine's own record wins (entries may carry shell_can_write)
                links = links if isinstance(links, list) else []
                links = [l if isinstance(l, dict) and isinstance(l.get("path"), str) else {"path": l} for l in links
                         if isinstance(l, str) or (isinstance(l, dict) and isinstance(l.get("path"), str))]
            except AttributeError:
                parent = access = main = shell_off = None
                links = []
            started = _num(start.get("ts")) if start else 0
            if not started:
                try:
                    started = d.stat().st_mtime
                except OSError:
                    continue  # removed while listing
            scratch = start and (d / "workspace").is_dir() and start.get("cwd") == str((d / "workspace").resolve())
            mode = None if not start else "code" if start.get("allow_shell") or info["edits"] or (start.get("cwd") and not scratch) else "chat"
            rows.append({"id": d.name, "task": task, "status": info["end"] or "running",
                         "started": started, "summary": summary,
                         "mode": mode, "files": info["files"], "checks": info["checks"], "check_runs": info["check_runs"],
                         "cwd": (cwd := None if not start or scratch or not isinstance(start.get("cwd"), str) or "\0" in start["cwd"] else os.path.realpath(start["cwd"])),
                         "cwd_gone": bool(cwd) and not os.path.isdir(cwd),
                         "parent": parent, "main": main, "links": links, "access": access, "shell_off": shell_off})
        for k in set(self.cache) - seen:  # bound the cache: drop deleted runs (pop: another listing may prune it first)
            self.cache.pop(k, None)
        with MARKS_LOCK:  # resume offsets of logs that no longer exist
            for k in [k for k in MARKS if not os.path.exists(k[0])]:
                del MARKS[k]
        with FOLD_LOCK:
            for k in [k for k in FOLDS if not os.path.exists(k)]:
                del FOLDS[k]
        return sorted(rows, key=lambda r: r["started"], reverse=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "HarnessUI"
    timeout = 60  # socket timeout: a client that stalls mid-request (short body, no request line) cannot hold a thread forever

    def log_message(self, *a):
        pass  # never log: request lines can carry the SSE token in ?t=

    def end_headers(self):
        self.send_header("Content-Security-Policy", CSP)
        super().end_headers()

    def own_origins(self):
        port = self.server.server_address[1]
        return f"http://127.0.0.1:{port}", f"http://localhost:{port}"

    def authed(self, query=False):
        """X-TokenReaper-Token header (or ?t= where EventSource needs it) equals this server's startup token."""
        got = self.headers.get("X-TokenReaper-Token")
        if got is None and query:
            got = (parse_qs(urlparse(self.path).query).get("t") or [None])[0]
        return got is not None and hmac.compare_digest(got.encode(), self.server.token.encode())

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def err(self, code, msg):
        self.send_json({"error": msg}, code)

    def parts(self):
        """The path's segments, decoded; [None] (no such page) for an address that does not parse."""
        try:
            return [unquote(p) for p in urlparse(self.path).path.split("/")[1:]]
        except ValueError:
            return [None]

    def bad_host(self):  # blocks DNS rebinding: a hostile page resolving its own name to 127.0.0.1
        port = self.server.server_address[1]
        return self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}")

    # these three are for the engine's server: the daemon starts and steers no engine runs
    def handoff(self, method, p):
        self.err(404, "not found")

    def more_get(self, p):
        self.err(404, "not found")

    def more_post(self, p, raw):
        self.err(404, "not found")

    def do_GET(self):
        p = self.parts()
        if p[:2] == ["api", "handoff"]:
            return self.handoff("GET", p)
        if self.bad_host():
            return self.err(403, "bad host")
        R = self.server.runs
        if p and p[0] == "api" and not self.authed(query=len(p) == 4 and p[:2] == ["api", "runs"] and p[3] == "events"):
            return self.err(403, "missing or wrong token")
        try:
            if p == ["api", "runs"]:
                return self.send_json(R.listing())
            if len(p) == 4 and p[:2] == ["api", "runs"] and p[3] == "notes":
                if not ID_RE.match(p[2]):
                    return self.err(400, "bad run id")
                return self.send_json(R.notes(p[2]))
            if len(p) == 4 and p[:2] == ["api", "runs"] and p[3] == "events":
                if not ID_RE.match(p[2]):
                    return self.err(400, "bad run id")
                if not (R.dir / p[2] / "events.jsonl").is_file():
                    return self.err(404, "no such run")
                return self.sse(R.dir / p[2] / "events.jsonl")
            if p and p[0] == "api":
                return self.more_get(p)
            self.static(p)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError as e:  # a folder that went away or cannot be read
            self.failed(e)

    def static(self, p):
        if None in p:
            return self.err(404, "not found")
        rel = "/".join(p) or "index.html"
        if "\0" in rel:
            return self.err(404, "not found")
        try:
            f = (STATIC / rel).resolve()
            ok = f.is_relative_to(STATIC.resolve()) and f.is_file()
        except OSError:  # a name longer than the file system takes
            ok = False
        if not ok:
            return self.err(404, "not found")
        body = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", (mimetypes.guess_type(f.name)[0] or "application/octet-stream")
                         + ("; charset=utf-8" if f.suffix in (".html", ".js", ".css", ".mjs", ".json", ".svg") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def sse(self, path):
        try:
            start = max(0, int(self.headers.get("Last-Event-ID", "")) + 1)  # a negative id would index marks from the end
        except ValueError:
            start = 0
        try:
            f = open(path, "rb")
        except OSError:
            return self.err(404, "no such run")
        try:
            ino = os.fstat(f.fileno()).st_ino
            wait, close = watch(path)
        except OSError:
            f.close()
            return self.err(404, "no such run")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        # byte offset of every 256th line, so a resume seeks instead of re-reading. Keyed by inode and by the log's first
        # line: a log removed and created again under the same path can get the same inode back (Linux reuses them at
        # once), but its first line (the engine's first event, with its time) differs; the log is append-only, so the
        # first line never changes. Until the first line is complete the offsets are not shared.
        head = f.readline(4096)
        f.seek(0)
        with MARKS_LOCK:
            marks = MARKS.setdefault((str(path), ino, head), [0]) if head.endswith(b"\n") else [0]
        idx = min(start // 256, len(marks) - 1) * 256
        pos = done = marks[idx // 256]  # done = byte offset of the first line not yet consumed
        buf, beat = bytearray(), time.time()  # bytearray: a huge line arriving in many chunks is not re-copied per chunk
        try:
            with f:
                while True:
                    f.seek(pos)
                    chunk = f.read(65536)
                    if chunk:
                        pos += len(chunk)
                        buf = _append(buf, chunk)
                        if b"\n" not in chunk:
                            continue
                        lines = buf.split(b"\n")
                        buf = lines.pop()  # partial last line, carried to the next chunk
                        for line in lines:
                            done += len(line) + 1
                            if (idx + 1) % 256 == 0:
                                with MARKS_LOCK:  # two streams of one run must not both append the same mark
                                    if len(marks) == (idx + 1) // 256:
                                        marks.append(done)
                            e = None
                            if line.strip() and (idx >= start or b'"end"' in line):
                                try:
                                    e = json.loads(line)
                                except (ValueError, RecursionError):
                                    pass
                            if isinstance(e, dict):  # only JSON objects reach the client; ids stay line indexes
                                if idx >= start and (b"NaN" in line or b"Infinity" in line):  # Python writes and reads them, no browser does
                                    line = json.dumps(json.loads(line, parse_constant=lambda _: None)).encode()
                                if idx >= start:
                                    self.wfile.write(b"id: %d\ndata: %s\n\n" % (idx, line.strip().replace(b"\r", b" ")))  # a raw CR is JSON whitespace, but ends an SSE line
                                    beat = time.time()
                                if e.get("type") == "end":
                                    self.wfile.write(b"event: done\ndata: {}\n\n")
                                    return self.wfile.flush()
                            idx += 1
                        continue
                    self.wfile.flush()
                    try:
                        gone = os.stat(path).st_ino != ino
                    except OSError:
                        gone = True
                    if gone:
                        return  # run folder removed or log replaced: close; the client's reconnect then gets 404
                    if time.time() - beat >= 15:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        beat = time.time()
                    wait(max(0.1, 15 - (time.time() - beat)))
        finally:
            close()

    def do_POST(self):
        if self.parts()[:2] == ["api", "handoff"]:
            return self.handoff("POST", self.parts())
        if self.bad_host() or self.headers.get("Origin") not in self.own_origins():  # a missing Origin is refused too
            return self.err(403, "cross-origin request refused")
        if not self.authed():
            return self.err(403, "missing or wrong token")
        if self.headers.get_content_type() != "application/json":
            return self.err(415, "Content-Type must be application/json")
        p = self.parts()
        try:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0:
                return self.err(400, "bad Content-Length")
            if n > (MAX_KEY_BODY if p == ["api", "keys"] else MAX_BODY):
                return self.err(413, "body too large")
            raw = self.rfile.read(n) if n else b""
            self.more_post(p, raw)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError as e:  # a full disk, a run folder that went away: said, not a dropped connection
            self.failed(e)

    sent = False  # a status line went out: a failure after it cannot be said as another one

    def send_response(self, *a, **k):
        self.sent = True
        super().send_response(*a, **k)

    def failed(self, e):
        if not self.sent:
            self.err(500, f"the server could not do that: {e.strerror or type(e).__name__}")


class _Server(ThreadingHTTPServer):
    request_queue_size = 128  # default 5: a page load fetches ~15 modules at once and macOS resets the overflow

    def server_bind(self):
        """Without HTTPServer's lookup of this machine's name: nothing reads it, and where the name service does not answer it takes over 30 seconds."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
