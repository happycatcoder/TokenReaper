"""One question to one API model on the user's own free key: a single https POST, no retry, no tools.

The caller (the MCP server) is loopback-only (netguard), so the request is made by a short-lived child process,
`python3 -P -m conductor.api`. It gets provider and text on stdin and reads the key itself; the key is never in argv, a log or a
message. Hosts and models come from the engine's catalog, in code; the user's settings choose the model name only
(`{"models": {"gemini": "..."}}` in $HARNESS_HOME/conductor.json). A provider is used only after `reaper keys set`."""
import http.client
import json
import math
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from harness import condense, desktopcall, policy, sandbox

from . import run, state

# provider -> (entry in harness/catalog.py, output token cap, what is known about training on the free tier; checked 2026-12)
PROVIDERS = {
    "gemini": ("gemini-3.5-flash-lite", 8192, "may train on what you send: Google says free-tier text is used to improve its products"),
    "nvidia": ("nvidia-nemotron-ultra", 2048, "may train on what you send: we could not confirm that it does not"),
    "groq": ("groq-gpt-oss-120b", 4096, "says it keeps no prompts by default (30 days for abuse checks); training is not mentioned"),
    "openrouter": ("openrouter-nemotron-ultra", 4096, "may train on what you send: its terms say some models store or train on input"),
}
MODEL = re.compile(r"[A-Za-z0-9@][\w./:@-]{0,99}", re.ASCII)
READ_TIMEOUT, DEADLINE = 120, 300.0  # seconds: for one read, and for the whole call
REPLY_MAX = 2_000_000  # bytes
REST_MAX = 86400.0
SAID = {400: "the request was refused; the text may be too long for it", 401: "the key was refused", 403: "the key was refused",
        404: "it does not know the model", 413: "the text is too long for it"}
CHILD = ("-P", "-m", "conductor.api")


def account(name):
    return "reaper-" + name  # its own entry: the Harness engine's keys are neither used nor changed


def entry(name):
    from harness.catalog import CATALOG
    return next(p for p in CATALOG if p["name"] == PROVIDERS[name][0])


def chosen():
    """{provider: "keychain" | "env"}: those the user set up with `reaper keys set`, in the order they are tried."""
    d = state.config().get("api")
    return {n: d[n] for n in PROVIDERS if d.get(n) in ("keychain", "env")} if isinstance(d, dict) else {}


def model(name):
    d = state.config().get("models")
    m = d.get(name) if isinstance(d, dict) else None
    return m if isinstance(m, str) and MODEL.fullmatch(m) else entry(name)["model"]


# ---------- in the child ----------

def connect(host):
    """TLS with the certificate and host name checked. No proxy is used."""
    return http.client.HTTPSConnection(host, timeout=READ_TIMEOUT, context=ssl.create_default_context())


def rest_after(header, body):
    """Seconds to leave the provider alone after a 429."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*", header or "") or re.search(r"(?:retry|try again) in (\d+(?:\.\d+)?)s\b", body, re.I)
    return min(REST_MAX, max(1.0, math.ceil(float(m[1])) if m else state.retry_after(body)))


def post(name, key, text):
    """{"text"} or {"error", "rest"?}. A message never quotes the provider's reply: some repeat part of the key in it."""
    e, use = entry(name), model(name)
    u = urlsplit(e["base_url"])
    if u.scheme != "https":
        return {"error": "%s has no https address" % name}
    body = {"max_tokens": PROVIDERS[name][1], **(e.get("body", {}) if use == e["model"] else {}),
            "model": use, "messages": [{"role": "user", "content": text}]}
    if "max_completion_tokens" in body:  # one of the two names, never both
        del body["max_tokens"]
    else:
        body["max_tokens"] = PROVIDERS[name][1]
    c = connect(u.hostname)
    try:
        c.request("POST", u.path + "/chat/completions", json.dumps(body),
                  {"Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "tokenReaper"})
        r = c.getresponse()
        raw = r.read(REPLY_MAX + 1)
    except (OSError, http.client.HTTPException) as x:
        return {"error": "%s could not be reached (%s)" % (name, type(x).__name__)}
    finally:
        c.close()
    if r.status == 429:
        return {"error": "%s says its limit is reached" % name, "rest": rest_after(r.getheader("Retry-After"), raw[:20000].decode("utf-8", "replace"))}
    if 300 <= r.status < 400:
        return {"error": "%s answered with a redirect, which is not followed" % name}
    if r.status != 200:
        return {"error": "%s answered HTTP %d: %s (model %s)" % (name, r.status, SAID.get(r.status, "no answer"), use)}
    if len(raw) > REPLY_MAX:
        return {"error": "the reply of %s is too large" % name}
    try:
        choice = json.loads(raw)["choices"][0]
        said = choice["message"]["content"]
    except (ValueError, LookupError, TypeError, RecursionError):
        return {"error": "%s sent a reply that cannot be read" % name}
    if not isinstance(said, str) or not said.strip():
        return {"error": "%s sent an empty answer" % name}
    return {"text": said + ("\n[cut: the output limit was reached]" if choice.get("finish_reason") == "length" else ""), "model": use}


def main():
    try:
        req = json.load(sys.stdin)
        name = req["provider"]
        source = chosen().get(name)
        from harness import keys
        value = os.environ.get(entry(name)["api_key_env"]) if source == "env" else keys.load(account(name)) if source else None
        key = keys._clean({"name": name}, value)
        policy.LOADED.update({key} - {None})  # every redaction below knows it
        res = post(name, key, req["text"]) if key else {"error": "no usable key for %s; the user runs `reaper keys set %s`" % (name, name)}
    except Exception as e:  # a traceback could hold the key
        res = {"error": "the call failed (%s)" % type(e).__name__}
    print(json.dumps(policy.redact_all(res)))
    return 0


# ---------- in the server ----------

def text_for(task, files, cwd):
    """What is sent: the task and the text of the files, after the secret-file, project and size checks, keys redacted."""
    if not isinstance(task, str) or not task.strip() or len(task) > desktopcall.FILE_CHARS:
        raise run.Failed("task must be non-empty text of at most %d characters" % desktopcall.FILE_CHARS)
    try:
        got = desktopcall.read_files(files, cwd)
    except ValueError as e:
        raise run.Failed(str(e))
    return policy.redact("\n\n".join([task] + ["File %s:\n%s" % (f["path"], f["text"]) for f in got]))


class Ask(run.Job):
    """A run.Job whose worker is an API model: it changes nothing, so there is no work tree to compare."""

    def __init__(self, provider, prompt, cwd):
        super().__init__("api:" + provider, prompt, cwd, min(DEADLINE, state.timeout()))
        self.provider = provider

    def ask(self):
        env = run.child_env(**{sandbox.TAG: self.tag, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})  # holds no provider's key
        name = entry(self.provider)["api_key_env"]
        if chosen().get(self.provider) == "env" and name in os.environ:
            env[name] = os.environ[name]
        with tempfile.TemporaryFile() as inp, tempfile.TemporaryFile() as out:
            inp.write(json.dumps({"provider": self.provider, "text": self.prompt}).encode())
            inp.seek(0)
            self.check_stop()
            self.arm()
            proc = subprocess.Popen([sys.executable, *CHILD], stdin=inp, stdout=out, stderr=subprocess.DEVNULL, env=env,
                                    cwd="/", start_new_session=True)
            try:
                self.tell(proc.pid)
                while proc.poll() is None:
                    self.check_stop()
                    time.sleep(0.05)
            finally:
                run.kill_group(proc, self.grace)
                self.disarm()
            out.seek(0)
            try:
                res = json.loads(out.read())
            except ValueError:
                raise run.Failed("the call ended without an answer")
        if res.get("rest"):
            raise run.Limited(res["error"], res["rest"])
        if res.get("error"):
            raise run.Failed(res["error"])
        return res

    def run(self):
        try:
            head, text = "done", ""
            try:
                res = self.ask()
                text = policy.redact(condense.content(res["text"])[0])
                cut = condense.headtail(text, 6000, 2000)
                if cut:
                    text = cut + "\n(whole answer: %s)" % run.save(self.id + ".txt", text)
                text = "answer of %s (its own words, unverified, to the end):\n%s" % (res["model"], text)
            except run.Limited as e:
                state.rest(self.cli, e.seconds)
                head, text = "rate-limited", "%s\nIt is skipped for %d s; not retried." % (e, e.seconds)
            except run.Failed as e:
                head, text = "failed", str(e)
            except Exception as e:  # never a dead thread that stays "running"
                head, text = "failed", "error: " + type(e).__name__
            self.report = "%s %s job %s: %s\n%s" % (run.LABEL, self.cli, self.id, head, text)
        finally:
            self.done.set()


if __name__ == "__main__":
    sys.exit(main())
