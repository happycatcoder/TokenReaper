"""What the conductor (`reaper team`, `auto`, `do`) remembers on this machine, in files under $HARNESS_HOME:

- conductor.json: the user's settings, such as the on/off switch;
- conductor-rest.json: which CLI hit a rate limit, and until when it is left alone."""
import json
import os
import re
import tempfile
import time
from pathlib import Path

from harness import osdep

REST_DEFAULT = 3600.0  # seconds a CLI rests when its message names no time
TIMEOUT_DEFAULT = 1800.0  # seconds for one piece of work
# How a used-up limit reads: Codex's messages and opencode's error types (provider.free-limit, .budget-limit, .quota, ...).
# A full disk ("disk quota exceeded") is not one.
LIMITED = re.compile(
    r"rate.?limit|usage.?limit|spend limit|too many requests"
    r"|(?:http(?:/[\d.]+)?|status|error code)(?:[ _-]?(?:code|status))?[\"'\s:=(]{1,4}429\b"
    r"|insufficient.?quota|(?<!disk )quota.?exceeded|exceeded your (?:current )?quota"
    r"|provider\.[a-z-]*(?:limit|quota)", re.I)
UNITS = {"day": 86400, "hour": 3600, "minute": 60, "second": 1}


def home():
    return Path(os.environ.get("HARNESS_HOME") or Path.home() / ".harness")


def _read(name):
    try:
        d = json.loads((home() / name).read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _write(name, data):
    """Written beside it and then moved into place, so nobody reads half a file."""
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=home())
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    osdep.replace(tmp, home() / name)


def config():
    return _read("conductor.json")


def enabled():
    return not osdep.WINDOWS and config().get("enabled") is True  # anything else, a missing or damaged file included, is off


def set_enabled(on):
    _write("conductor.json", dict(config(), enabled=bool(on)))


def reads():
    """The user wants a long text offered to a worker before Claude reads it. On unless turned off;
    nothing is sent anywhere before the user turns the conductor itself on."""
    return config().get("reads") is not False


def set_reads(on):
    _write("conductor.json", dict(config(), reads=bool(on)))


def timeout():
    t = config().get("timeout")
    return float(t) if isinstance(t, (int, float)) and t > 0 else TIMEOUT_DEFAULT


def retry_after(text):
    """Seconds named by a limit message ('try again in 2 hours 5 minutes'), else REST_DEFAULT."""
    named = re.search(r"(?:try again|retry|resets?)\s+(?:in|after)\s+(.{0,80})", text, re.I)
    if not named:
        return REST_DEFAULT
    times = re.findall(r"(\d+)\s*(day|hour|minute|second)", named[1], re.I)
    seconds = sum(int(number) * UNITS[unit.lower()] for number, unit in times)
    return float(seconds or REST_DEFAULT)


def rest(cli, seconds):
    """Leave `cli` alone for so long."""
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(home() / "conductor-rest.lock", "w") as lock:  # threads and the servers of other sessions write it too
        osdep.lock(lock)
        until = {**_read("conductor-rest.json"), cli: time.time() + seconds}
        _write("conductor-rest.json", until)


def resting(cli):
    """The time the CLI's rest ends, or None."""
    until = _read("conductor-rest.json").get(cli)
    return until if isinstance(until, (int, float)) and until > time.time() else None
