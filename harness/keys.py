"""API key lookup: env var (or the launcher's key file) first, then the macOS Keychain (service "harness"), then a
provider's `extra_keys` (failover on a rate limit or quota). Values are never logged."""
import getpass
import json
import os
import shutil
import subprocess
import sys


def _keychain_on():
    return sys.platform == "darwin" and not os.environ.get("HARNESS_NO_KEYCHAIN")


def _security(*args):
    return subprocess.run(["security", *args], capture_output=True, text=True)


def extras(provider):
    """The provider's `extra_keys`, more keychain items read at runtime and tried in order after its own key
    when it is rate limited or out of quota: each a service name (account: this user) or {"service": ..., "account": ...}.
    -> [(account, service)]; a malformed entry raises ValueError (a config mistake is never skipped silently)."""
    out = []
    for e in provider.get("extra_keys") or ():
        e = {"service": e} if isinstance(e, str) else e
        svc, acct = (e.get("service"), e.get("account") or getpass.getuser()) if isinstance(e, dict) else (None, None)
        if not (isinstance(svc, str) and svc.strip() and isinstance(acct, str) and "\0" not in svc + acct):
            raise ValueError("extra_keys of %s: each entry is a keychain service name or {service, account}" % provider.get("name"))
        out.append((acct, svc))
    return out


def slots(provider):
    """How many keys the provider may have: its own (slot 0) and one per `extra_keys` entry."""
    return 1 + len(extras(provider))


_MEM = {}  # api_key_env -> key, held in memory only: the environment copy is removed on first read


def _keyfile():
    """HARNESS_KEYFILE names a 0600 JSON {env: key} the launcher left for this process: read once, deleted. The key is never in
    the exec-time environment, which any same-user process reads through sysctl KERN_PROCARGS2 whatever os.environ holds later
    (the Seatbelt profiles deny that read, sandbox.PROCS; a command run without one could still make it)."""
    f = os.environ.pop("HARNESS_KEYFILE", None)
    if f:
        try:
            with open(f) as h:
                got = json.load(h)
            _MEM.update({k: v for k, v in got.items() if isinstance(v, str)} if isinstance(got, dict) else {})
        except (OSError, ValueError):
            pass
        try:
            os.unlink(f)
        except OSError:
            pass


UNSENDABLE = set()  # names of providers whose key holds a character no HTTP header can carry (they are reported as missing)


def _clean(provider, v):
    """A key as a header carries it: white space around it (a pasted newline) is no part of it; one that still holds a space, a
    control or a non-ASCII character is no key (None): http.client's refusal of it would print it, escaped, past the redaction."""
    v = (v or "").strip()
    ok = v.isascii() and v.isprintable() and " " not in v
    (UNSENDABLE.discard if ok else UNSENDABLE.add)(provider.get("name"))
    if v and not ok:
        from .policy import LOADED
        LOADED.update(v.split())
    return v if v and ok else None


def get_key(provider, slot=0):
    """Slot 0: the provider's key, from its environment variable (removed from os.environ here, so no child inherits it) or
    the launcher's key file, else the keychain (service "harness", account = its account or name). Slot n: its n-th
    `extra_keys` item, from the keychain only. None when absent or the keychain is off. Each value found is added to
    policy.LOADED (redacted from every record); none is ever stored elsewhere. See `_clean`."""
    _keyfile()
    env = provider.get("api_key_env")
    if slot:
        acct, svc = extras(provider)[slot - 1]
        if not _keychain_on():
            return None
        r = _security("find-generic-password", "-a", acct, "-s", svc, "-w")
        v = r.stdout.strip() or None if r.returncode == 0 else None
    elif env and os.environ.get(env):
        v = _MEM[env] = os.environ.pop(env)
    elif env and _MEM.get(env):
        v = _MEM[env]
    elif not _keychain_on():
        return None
    else:
        r = _security("find-generic-password", "-s", "harness", "-a", provider.get("account") or provider["name"], "-w")
        v = r.stdout.strip() or None if r.returncode == 0 else None
    if v := _clean(provider, v):
        from .policy import LOADED
        LOADED.add(v)
    return v


def _q(v):  # `security -i` token: double-quoted, backslash escapes " and \
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def set_key(account, value):
    if "\n" in value or "\r" in value:
        raise ValueError("key value must not contain a newline")
    line = "add-generic-password -U -s harness -a " + _q(account) + " -w " + _q(value) + "\n"
    # the secret goes over stdin so it never appears in argv or the environment
    return subprocess.run(["security", "-i"], input=line, capture_output=True, text=True).returncode == 0


def delete_key(account):
    return _security("delete-generic-password", "-s", "harness", "-a", account).returncode == 0


# ---------- the plugin's own keys (conductor/team.py): the macOS keychain, or `secret-tool` on Linux ----------

def store():
    """"keychain", "secret-tool", or None where no secret store can be used."""
    if os.environ.get("HARNESS_NO_KEYCHAIN"):
        return None
    return "keychain" if sys.platform == "darwin" else "secret-tool" if shutil.which("secret-tool") else None


def _secret_tool(verb, account, *args, value=None):
    return subprocess.run(["secret-tool", verb, *args, "service", "harness", "account", account], input=value or "",
                          capture_output=True, text=True)


def save(account, value):
    if store() == "secret-tool":
        return _secret_tool("store", account, "--label=tokenReaper " + account, value=value).returncode == 0
    return set_key(account, value)


def load(account):
    where = store()
    if not where:
        return None
    r = _secret_tool("lookup", account) if where == "secret-tool" else _security("find-generic-password", "-s", "harness", "-a", account, "-w")
    return r.stdout.strip() or None if r.returncode == 0 else None


def drop(account):
    return _secret_tool("clear", account).returncode == 0 if store() == "secret-tool" else delete_key(account)
