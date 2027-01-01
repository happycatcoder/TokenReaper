"""`reaper bill` and `reaper saved`: what recorded Claude Code and Codex chats cost, and which cause each part has.

The numbers are the token counts in each CLI's own session files. Only counts, model names, effort levels and times
are read; no message text is kept, and nothing leaves the machine.

Both bills work in the same three steps. Claude Code: `requests` reads one file, `split` shares its cost out over CAUSES,
`bill` adds the files up. Codex: `codex_requests`, `codex_split` over CODEX_CAUSES, `codex_bill`. `saved` is on its own:
it reads the record of the tasks that small models did."""
import contextlib
import datetime
import json
import os
import shutil
import subprocess
import time
import tomllib
from pathlib import Path

# (start of the model name, $ per million input tokens, price of a cached read as a part of that). The first match counts,
# so a longer name stands before a shorter one. Output costs 5 x input; a cache write costs 1.25 x (kept 5 minutes) or
# 2 x (1 hour). https://platform.claude.com/docs/en/about-claude/pricing, read 2026-12-26
PRICES = (
    ("fable-5-2", 8, .025), ("fable-5-1", 10, .025), ("fable-5", 10, .1),
    ("mythos-5-2", 8, .025), ("mythos-5-1", 10, .025), ("mythos-5", 10, .1),
    ("opus-5-6", 4, .05), ("opus-5-5", 4, .05), ("opus-5", 5, .1),
    ("opus-4-1", 15, .1), ("opus-4-2", 15, .1), ("opus-4-", 5, .1),
    ("sonnet-5-6", 2, .05), ("sonnet-5-5", 2, .05), ("sonnet-5", 2, .1), ("sonnet-4", 3, .1),
    ("haiku-5-5", .1, .1), ("haiku-4-5", 1, .1),
)
CLAUDE_INPUT = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
LONG = 200_000  # tokens; what `reaper window 200k` would keep a chat under
CAUSES = ("start", "long", "expired", "work", "output")
# $ per million tokens: new input, cached input, output. Other models get the weights of STRONG and no sum in dollars.
CODEX_PRICES = {
    "gpt-6.3-astra": (8, .4, 40), "gpt-6.2-astra": (8, .4, 40), "gpt-6.2-sol": (2, .1, 10),
    "gpt-6.1-terra": (1, .05, 5), "gpt-6-luna": (.1, .01, .5),
}
CODEX_COUNTS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
STRONG = "gpt-6.2-sol"
DEFAULT = "gpt-6.3-astra"  # what Codex 0.174 starts with on a paid plan
CODEX_CAUSES = ("thinking", "writing", "new", "start", "history", "expired")
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")  # all else counts as "other": no text of a file is shown
CACHE_LIFE = 300  # seconds; a cache is kept at least this long
# what a damaged or unexpected line of a session file can raise; the line is skipped
BAD_LINE = (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError)


def price(model, size, fast=False):
    """($ per million input tokens, part of it for a cached read), or None for a model without a known price."""
    name = str(model).removeprefix("claude-")
    got = next(((usd, cached) for start, usd, cached in PRICES if name.startswith(start)), None)
    if got and name.startswith("haiku-5-5") and size > 100_000:
        got = (.5, got[1])
    return got and (got[0] * (2 if fast else 1), got[1])


def count(x):
    """`x` if it is a sane token count, else 0: the files are not ours and may hold anything."""
    return x if type(x) is int and 0 <= x < 10**12 else 0


def _seconds(timestamp):
    """`2026-12-28T10:00:00Z` as seconds since 1970."""
    return datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()


def _middle(numbers):
    return sorted(numbers)[len(numbers) // 2] if numbers else 0


def _shares(costs, whole):
    """{name: cost} as parts of `whole`."""
    return {name: round(cost / whole, 3) if whole else 0 for name, cost in costs.items()}


def recent(paths, since=0.0):
    """[(changed at, path)] of the regular files changed after `since`, newest first. A file that cannot be looked at is
    left out."""
    out = []
    for p in paths:
        try:
            if p.is_file() and (at := p.stat().st_mtime) >= since:
                out.append((at, p))
        except OSError:
            continue
    return sorted(out, reverse=True, key=lambda x: x[0])


# ---------- Claude Code ----------


def requests(path, seen):
    """The model requests of one session file, in order: {u: usage, model, at, compacted, new}.

    `seen` holds the ids of files read before. A resumed chat repeats the requests of the old one; those have `new`
    False: they still tell how large the start of the chat was, but are not counted twice."""
    out, compacted = {}, False
    with open(path, errors="replace") as f:
        for line in f:
            if '"compact_boundary"' in line:
                compacted = True
            if '"usage"' not in line:
                continue
            try:
                entry = json.loads(line)
                message = entry["message"]
                key, usage = message["id"], message["usage"]
                at = _seconds(entry["timestamp"])
            except BAD_LINE:
                continue
            if entry.get("type") != "assistant" or not isinstance(usage, dict) or not isinstance(key, str):
                continue
            old = out.get(key)  # one request is several lines; the last holds the final count
            model = message.get("model")
            out[key] = {"u": usage, "model": model if isinstance(model, str) else None, "at": at,
                        "compacted": old["compacted"] if old else compacted, "new": key not in seen}
            compacted = False
    seen.update(out)
    return list(out.values())


def split(rows, since=0):
    """{cause: dollars at list price} of one chat's requests after `since`, and how many of them have no known price."""
    total, unknown = dict.fromkeys(CAUSES, 0.0), 0
    base = None  # size of the chat's first request: its fixed start
    before, last = 0, (None, 0)  # size, then model and time, of the request before
    for r in rows:
        counted = r["new"] and r["at"] >= since
        cost = total if counted else dict.fromkeys(CAUSES, 0.0)  # the others go nowhere, but move base, before and last
        usage = r["u"]
        new, write, read = (count(usage.get(k)) for k in CLAUDE_INPUT)
        size = new + write + read
        p = price(r["model"], size, usage.get("speed") == "fast")
        if not size or not p:
            unknown += bool(size) and counted
            continue
        cached_usd = p[0] * p[1] / 1e6  # for one token
        cost["output"] += 5 * count(usage.get("output_tokens")) * p[0] / 1e6

        # What was sent for the first time, or written to the cache once more, has one cause.
        made = usage.get("cache_creation")
        hour = min(write, count(made.get("ephemeral_1h_input_tokens"))) if isinstance(made, dict) else 0
        sent = (new + 1.25 * (write - hour) + 2 * hour) * p[0] / 1e6
        if base is None:
            base = size
            cost["start"] += sent
        else:
            # a switch of the model or a quick rewrite is no expiry
            same_chat = not r["compacted"] and r["model"] == last[0]
            paused = r["at"] - last[1] > CACHE_LIFE
            expired = same_chat and paused and read < .5 * before and write > .4 * before
            cost["expired" if expired else "work"] += sent

        # What came from the cache is the start first, then the chat up to LONG, then what lies beyond.
        start = min(read, base, LONG)
        cost["start"] += start * cached_usd
        cost["long"] += max(0, read - LONG) * cached_usd
        cost["work"] += (min(read, LONG) - start) * cached_usd
        before, last = size, (r["model"], r["at"])
    return total, unknown


def bill(folder, days=7, budget=20.0):
    """The split over the chats changed in the last `days`, newest first, for at most `budget` seconds."""
    since, began = time.time() - days * 86400, time.monotonic()
    files = recent(folder.rglob("*.jsonl") if folder.is_dir() else (), since)
    d = {"days": days, "files": len(files), "read": 0, "requests": 0, "unpriced": 0}
    total, seen, starts = dict.fromkeys(CAUSES, 0.0), set(), []
    for _, path in files:
        if time.monotonic() - began > budget:
            break
        d["read"] += 1
        try:
            rows = requests(path, seen)
        except OSError:
            continue
        cost, unknown = split(rows, since)
        d["requests"] += sum(r["new"] and r["at"] >= since for r in rows)
        d["unpriced"] += unknown
        if "subagents" not in path.parts:
            sizes = (sum(count(r["u"].get(k)) for k in CLAUDE_INPUT) for r in rows)
            if first := next(filter(None, sizes), 0):
                starts.append(first)
        for cause, usd in cost.items():
            total[cause] += usd
    whole = sum(total.values())
    return {**d, "usd_list": round(whole, 2), "share": _shares(total, whole), "start_tokens": _middle(starts)}


# ---------- Codex ----------


@contextlib.contextmanager
def lines(path):
    """The lines of a session file; Codex packs older ones with zstd. OSError when this machine cannot unpack them."""
    if path.suffix != ".zst":
        with open(path, errors="replace") as f:
            yield f
        return
    try:
        from compression import zstd  # Python 3.14
    except ImportError:
        tool = shutil.which("zstd")
        if not tool:
            raise OSError("no zstd")
        with subprocess.Popen([tool, "-dcq", "--", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              encoding="utf-8", errors="replace") as p:
            yield p.stdout
        if p.returncode:
            raise OSError("zstd failed")
        return
    try:
        with zstd.open(path, "rt", encoding="utf-8", errors="replace") as f:
            yield f
    except (zstd.ZstdError, EOFError) as e:
        raise OSError("bad zstd file") from e


def codex_requests(path, seen):
    """The model requests of one Codex session file, in order, and whether the file is a subagent's.

    `seen` holds the counts of requests read before. A forked chat repeats the old ones with new times; those have `new`
    False."""
    out, compacted, subagent = [], False, False
    model, effort = None, "other"  # they hold for all requests until the next turn_context
    turn, turn_id = 0, None
    before = None  # the running total of the last count: Codex may write the same one twice
    with lines(path) as f:
        for line in f:
            if not any(k in line for k in ('"token_count"', '"turn_context"', '"compacted"', '"session_meta"')):
                continue
            try:
                entry = json.loads(line)
                kind, p = entry.get("type"), entry.get("payload")
                if kind == "compacted":
                    compacted = True
                elif kind == "session_meta":
                    subagent = subagent or p.get("thread_source") == "subagent"
                elif kind == "turn_context":
                    model = p.get("model") if isinstance(p.get("model"), str) else None
                    effort = p.get("effort") if p.get("effort") in EFFORTS else "other"
                    if p.get("turn_id") is None or p.get("turn_id") != turn_id:
                        turn, turn_id = turn + 1, p.get("turn_id")
                elif p.get("type") == "token_count" and p.get("info"):
                    total, last = p["info"]["total_token_usage"], p["info"]["last_token_usage"]
                    if total == before:
                        continue
                    before = total
                    counts = tuple(count(last.get(k)) for k in CODEX_COUNTS)
                    key = tuple(count(total.get(k)) for k in CODEX_COUNTS) + counts
                    at = _seconds(entry["timestamp"])
                    size, cached, output, thinking = counts
                    if size or output:
                        # shortcut: two chats with the very same eight counts count once; use Codex's request id if it
                        # gets one everywhere
                        out.append({"in": size, "cached": min(cached, size), "out": output,
                                    "think": min(thinking, output), "model": model, "effort": effort, "turn": turn,
                                    "at": at, "compacted": compacted, "new": key not in seen, "key": key})
                        compacted = False
            except BAD_LINE:
                continue
    seen.update(r["key"] for r in out)
    return out, subagent


def codex_split(rows, since=0):
    """[(request, {cause: cost in $ at the model's own price or the weights of STRONG})] of one chat's new requests after
    `since`. Thinking and writing are Codex's own counts. Two things are estimates: that the cached part is the fixed
    start first, and what counts as expired."""
    out, base, prev = [], None, None
    for r in rows:
        new_usd, cached_usd, out_usd = (x / 1e6 for x in CODEX_PRICES.get(r["model"], CODEX_PRICES[STRONG]))
        size, cached = r["in"], r["cached"]
        base = size if base is None else base
        lost = 0
        if prev:
            # Expired: after a pause, under half of the last request is cached, though the chat did not shrink, nothing
            # was compacted and the model is the same. Only the input beyond what was added counts as sent again.
            added = size - prev["in"]
            same_chat = not r["compacted"] and r["model"] == prev["model"] and added >= 0
            if same_chat and r["at"] - prev["at"] > CACHE_LIFE and cached < .5 * prev["in"]:
                lost = max(0, size - cached - added)
        prev = r
        if r["new"] and r["at"] >= since:
            start = min(cached, base)
            out.append((r, {
                "thinking": r["think"] * out_usd, "writing": (r["out"] - r["think"]) * out_usd,
                "new": (size - cached - lost) * new_usd, "start": start * cached_usd,
                "history": (cached - start) * cached_usd, "expired": lost * new_usd}))
    return out


def codex_bill(folder, days=7, budget=20.0):
    """The split over the Codex chats under `folder` (its `sessions`) changed in the last `days`, newest first, for at
    most `budget` seconds."""
    since, began = time.time() - days * 86400, time.monotonic()
    folder = folder / "sessions"
    found = folder.rglob("rollout-*.jsonl*") if folder.is_dir() else ()
    files = recent((p for p in found if p.suffix in (".jsonl", ".zst")), since)
    d = {"days": days, "files": len(files), "read": 0, "unread": 0, "requests": 0, "chats": 0, "unpriced": 0}
    total, efforts, usd = dict.fromkeys(CODEX_CAUSES, 0.0), {}, 0.0
    seen, starts, prompts = set(), [], []  # `prompts`: how many requests each prompt of the user took
    for _, path in files:
        if time.monotonic() - began > budget:
            break
        d["read"] += 1
        try:
            rows, subagent = codex_requests(path, seen)
        except OSError:
            d["unread"] += 1
            continue
        got, per_turn = codex_split(rows, since), {}
        for r, costs in got:
            request_usd = sum(costs.values())
            efforts[r["effort"]] = efforts.get(r["effort"], 0.0) + request_usd
            if r["model"] in CODEX_PRICES:
                usd += request_usd
            else:
                d["unpriced"] += 1
            per_turn[r["turn"]] = per_turn.get(r["turn"], 0) + 1
            for cause, part in costs.items():
                total[cause] += part
        d["requests"] += len(got)
        if got and not subagent:  # a subagent's "prompts" are not the user's
            d["chats"] += 1
            starts.append(rows[0]["in"])
            prompts += per_turn.values()
    whole = sum(total.values())
    return {**d, "usd_list": round(usd, 2), "share": _shares(total, whole), "effort": _shares(efforts, whole),
            "start_tokens": _middle(starts), "requests_per_prompt": _middle(prompts)}


# ---------- tasks done by small models ----------

def own_model():
    """The model the user's plain Codex runs on, for comparisons; STRONG when we have no price for the one they set."""
    try:
        with open(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml", "rb") as f:
            name = tomllib.load(f).get("model") or DEFAULT
    except (OSError, ValueError):
        name = DEFAULT
    return name if name in CODEX_PRICES else STRONG


def cost(used, model=None):
    """Dollars at list price of [[model, input, cached input, output]], or of the same tokens on `model`. None when a
    model has no known price."""
    if any((model or m) not in CODEX_PRICES for m, *_ in used):
        return None
    parts = []
    for m, size, cached, output in used:
        new_usd, cached_usd, out_usd = CODEX_PRICES[model or m]
        parts.append(((size - cached) * new_usd + cached * cached_usd + output * out_usd) / 1e6)
    return sum(parts)


def saved(path, days=7):
    """What the tasks of `reaper auto` and `reaper do` in the last `days` cost, and what the same tokens cost on the model
    the user's Codex runs on."""
    d = {"days": days, "tasks": 0, "usd_list": 0.0, "usd_strong": 0.0, "model": own_model()}
    try:
        tasks = path.read_text().splitlines()
    except OSError:
        tasks = []
    for line in tasks:
        try:
            task = json.loads(line)
            if task["at"] >= time.time() - days * 86400 and (now := cost(task["used"])):
                strong = cost(task["used"], d["model"])
                d["tasks"] += 1
                d["usd_list"] += now
                d["usd_strong"] += strong
        except (ValueError, KeyError, TypeError):
            continue
    return d
