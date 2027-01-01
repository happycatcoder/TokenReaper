"""The model capability record, its validation, the pure feature resolver and the table printed by `python3 -m
harness features <provider>`. Imports neither agent nor provider. The engine reads capabilities only through the
helpers here (wire, can, ramps, explicit, hot, cpt, context_size, hard_window, out_limit), never from `api`, `patient`,
`context`, `vision` or `price_cache`."""
import fcntl
import json
import math
import os
import time
import urllib.parse
from pathlib import Path

THINK_OUT = 64000  # the provider module's THINK_OUT (a test asserts it): max_tokens with adaptive thinking
PLACEHOLDER = 24000  # every undeclared window; today's default context
DEFAULT_OUT = 4096
SMALL = 4096  # below this output limit a reply is cut and the prompt says so
RAMP = ("low", "medium", "high")  # the effort ramp's levels
OK = "user declared"  # source of a toml key without one

_B, _I, _F = bool, int, float
# leaf -> allowed values: a type, a tuple of literals, or ("opt", ...) = also None. "unverified" is a literal where allowed.
SCHEMA = {
    "wire": ("anthropic", "openai"), "window": _I, "out_max": _I,
    "cache.kind": ("none", "implicit", "explicit"), "cache.ttl_s": ("opt", _I), "cache.min_prefix": ("opt", _I),
    "cache.read_mult": ("opt", _F), "cache.write_mult": ("opt", _F), "cache.free_tier": _B,
    "server_edit.tool_results": _B, "server_edit.thinking": _B, "stream": _B,
    "thinking.kind": ("none", "hidden", "adaptive", "levels"),
    "thinking.off": ("between_tools", "disabled", "effort_none", "template", "never", "always"),
    "thinking.shares_out": _B, "replay": ("never", "required", "allowed"),
    "effort.levels": list, "effort.ceiling": ("opt", str), "effort.path": (None, "output_config.effort", "reasoning_effort"),
    "effort.per_message": (True, False, "unverified"),
    "parallel.supported": (True, False, "unverified"), "parallel.off": ("opt", str),
    "forced_choice": (True, False, "unverified"),
    "tool_args": ("reliable", "server_rejects", "unreliable", "unverified"),
    "refusal": ("stop_reason", "message_refusal", "content_filter", "unverified"),
    "vision": _B, "trains_on_data": (True, False, "unverified"), "cpt": _F,
}
LEGACY = {"api": "caps.wire", "context": "window_cap", "vision": "caps.vision",
          "patient": "removed (profile keys prove, hot, window_view)", "trains_on_data": "caps.trains_on_data"}
# measured fields -> validator; window_class is printed and never raises a window
MEASURED = {"cpt": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 1.0 <= v <= 8.0,
            "parallel": lambda v: isinstance(v, bool), "forced_choice": lambda v: isinstance(v, bool),
            "cache_hit": lambda v: isinstance(v, bool),
            "tool_args": lambda v: v in ("reliable", "server_rejects", "unreliable"),
            "json_ok_rate": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1,
            "empty_rate": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1,
            "window_class": lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0}


def merge(base, over):
    """`base` with `over`'s leaves laid over it (nested dicts merged), a new dict."""
    return {k: merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v for k, v in {**base, **over}.items()}


def leaf(c, key):
    """c["a.b"] from the nested record; KeyError names the missing key."""
    for k in key.split("."):
        c = c[k]
    return c


def _ok(v, spec):
    if spec in (_B, _I, _F, str, list):
        if spec is _F:
            return isinstance(v, (int, float)) and not isinstance(v, bool)
        if spec is _I:
            return isinstance(v, int) and not isinstance(v, bool) and v > 0
        return isinstance(v, spec)
    if isinstance(spec, tuple) and spec[:1] == ("opt",):
        return v is None or _ok(v, spec[1])
    return any(v == s and type(v) is type(s) for s in spec)


def _nullable(spec):
    return isinstance(spec, tuple) and (spec[:1] == ("opt",) or None in spec)


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


_S, _P, _N = (lambda v: isinstance(v, str) and bool(v.strip())), (lambda v: _num(v) and v > 0), (lambda v: type(v) is int and v > 0)
ENTRY = {  # field: (test, what a good value is, required): what every entry needs whatever its capabilities
    **{k: (_S, "a non-empty string", 1) for k in ("name", "base_url", "model")}, "rpm": (_P, "a positive number", 1),
    **{k: (_P, "a positive number", 0) for k in ("timeout", "stall_s")},
    **{k: (_N, "a positive integer", 0) for k in ("rpd", "tpm", "tpd", "otpm", "strikes")},
    **{k: (lambda v: isinstance(v, (list, tuple)) and len(v) == 2 and all(_num(x) and x >= 0 for x in v),
           "two non-negative numbers", 0) for k in ("price", "price_cache")},
    "price_long": (lambda v: isinstance(v, (list, tuple)) and len(v) == 2 and _num(v[0]) and v[0] > 0 and _num(v[1]) and v[1] >= 1,
                   "a positive token count and a factor of at least 1", 0),  # a long-prompt tier never lowers the bill
    **{k: (lambda v: v is None or isinstance(v, dict) and all(v.get(x) is None or _N(v[x]) for x in ("max_tokens", "max_completion_tokens"))
        and all(v.get(x) is None or isinstance(v[x], dict) for x in ("thinking", "output_config")),
           "a table (max_tokens a positive integer, thinking and output_config tables)", 0) for k in ("body", "body_think", "body_lean")},
    "think_floor": (lambda v: v is None or type(v) is int and v >= 0, "a non-negative integer", 0),
    "usd_cap": (lambda v: _num(v) and v >= 0, "a non-negative number", 0)}


def _name(p, i):
    return p["name"] if _S(p.get("name")) else f"entry {i}"  # the one label of an entry in every message


def _entry_problems(entries):
    """One message per problem, `<entry>: <field>: <problem>`; a wrong type, a bool or a non-finite number is one."""
    bad, seen = [], {}
    for i, p in enumerate(entries, 1):
        if not isinstance(p, dict):
            bad.append(f"entry {i}: not a table")
            continue
        if _S(p.get("name")):
            seen.setdefault(p["name"], []).append(i)
        bad += [f"{_name(p, i)}: {k}: " + ("missing or " if need else "") + f"not {what}"
                for k, (ok, what, need) in ENTRY.items() if (need or k in p) and not ok(p.get(k))]
    return bad + [f"{n}: name: used by entries {', '.join(map(str, at))}" for n, at in seen.items() if len(at) > 1]


def _paid_problems(entries):
    """An entry that sends to a paid catalog account (its host, or its key's variable) must say so: without `paid` a run that
    names no provider uses it, without `price` nothing holds or counts what it spends."""
    from .catalog import CATALOG

    def host(p):
        try:
            return urllib.parse.urlsplit(str(p.get("base_url") or "")).hostname
        except ValueError:  # no address: the config loader refuses it by the provider's name
            return None
    paid = [c for c in CATALOG if c.get("paid")]
    hosts, envs = {host(c) for c in paid}, {c["api_key_env"] for c in paid}
    return [f"{_name(p, i)}: paid: it uses a paid account; add paid = true and price = [input, output] (USD per 1M tokens)"
            for i, p in enumerate(entries, 1) if isinstance(p, dict) and (host(p) in hosts or p.get("api_key_env") in envs)
            and not (p.get("paid") is True and p.get("price") and any(p["price"]))]


def check(entries, catalog=False, legacy=True):
    """ValueError listing every problem as `<entry>: <key>: <problem>`. An entry without a `caps` record is a problem.
    catalog=True: every leaf needs a `src` and `window_cap` is required; a toml entry's missing src reads "user declared",
    a nullable leaf it leaves out (toml has no null) is set to None
    and a missing window_cap leaves today's pool formula alone (legacy_context). legacy rejects the old
    top-level keys with their "moved to" text: no engine code reads them any more."""
    bad = _entry_problems(entries) + _paid_problems(entries)
    for i, p in enumerate(entries, 1):
        if not isinstance(p, dict):
            continue  # listed by _entry_problems
        n, c = _name(p, i), p.get("caps")
        if legacy:
            bad += [f"{n}: {k}: moved to {t}" for k, t in LEGACY.items() if k in p and p[k] is not None]
        if not isinstance(c, dict):  # an older config is told exactly what to add
            need = ", ".join(k for k, s in SCHEMA.items() if catalog or not _nullable(s))
            bad.append(f"{n}: caps: missing; add caps = {{...}} with {need} (example: harness/harness.example.toml)")
            continue
        for k, spec in SCHEMA.items():
            try:
                v = leaf(c, k)
            except (KeyError, TypeError):
                if not catalog and _nullable(spec) and isinstance(c.get(k.split(".")[0], {}), dict) and "." in k:
                    c.setdefault(k.split(".")[0], {})[k.split(".")[1]] = None  # toml has no null: left out = None
                    continue
                bad.append(f"{n}: {k}: missing")
                continue
            if not _ok(v, spec):
                bad.append(f"{n}: {k}: bad value {v!r}")
            if catalog and k not in (c.get("src") or {}):
                bad.append(f"{n}: {k}: no src")
        known = {*SCHEMA, "src"} | {k.split(".")[0] for k in SCHEMA}
        bad += [f"{n}: {k}: unknown key" for k in c if k not in known]
        wc = p.get("window_cap")
        if (catalog or wc is not None) and not (isinstance(wc, int) and not isinstance(wc, bool) and wc > 0):
            bad.append(f"{n}: window_cap: missing or not a positive int")
        try:  # cross-checks, only when the leaves they read are valid
            ce, lv = c["effort"]["ceiling"], c["effort"]["levels"]
            if ce is not None and ce not in lv:
                bad.append(f"{n}: effort.ceiling: {ce!r} not in effort.levels")
            if p.get("replay_thinking") and c["replay"] != "allowed":
                bad.append(f"{n}: replay: replay_thinking needs replay 'allowed'")
            mo = (p.get("body") or {})
            lim = mo.get("max_tokens") or mo.get("max_completion_tokens")
            if lim and lim > c["out_max"]:
                bad.append(f"{n}: out_max: body limit {lim} above out_max {c['out_max']}")
            ck = c["cache"]
            for key, part in (("read_mult", 0), ("write_mult", 1)):
                if p.get("price_cache") and p.get("price") and ck[key] is not None and \
                        abs(p["price"][0] * ck[key] - p["price_cache"][part]) > 1e-9:
                    bad.append(f"{n}: cache.{key}: {ck[key]} x price does not match price_cache")
            for key in ("ttl_s", "min_prefix", "read_mult", "write_mult"):
                if ck[key] is None and ck["kind"] != "none" and not str((c.get("src") or {}).get(f"cache.{key}", "")).startswith("unverified"):
                    bad.append(f"{n}: cache.{key}: null needs cache.kind none or an unverified src")
        except (KeyError, TypeError, IndexError, AttributeError):
            pass  # the missing key or bad pair is already listed
    if bad:
        raise ValueError("capability records invalid:\n  " + "\n  ".join(bad))


def src(p, key):
    return ((p.get("caps") or {}).get("src") or {}).get(key, OK)


def out_limit(p, mode=None):
    """(tokens, source): body (+ body_<mode>) max_tokens or max_completion_tokens, else 4,096 "engine default"."""
    b = {**(p.get("body") or {}), **((p.get(f"body_{mode}") or {}) if mode else {})}
    for k in ("max_tokens", "max_completion_tokens"):
        if b.get(k):
            return b[k], f"body {k}"
    return DEFAULT_OUT, "engine default"


def reply_room(p, think=False, boosted=False):
    """The hard-window reply room: body max_tokens or 4,096 (max_completion_tokens is not read); THINK_OUT when `think`
    and the body's thinking type is between_tools; at least body_think's max_tokens; doubled when boosted."""
    b = p.get("body") or {}
    out = b.get("max_tokens") or DEFAULT_OUT
    if think and (b.get("thinking") or {}).get("type") == "between_tools":
        out = max(out, THINK_OUT)
    out = max(out, (p.get("body_think") or {}).get("max_tokens") or 0)  # a think or hot request's room
    return out * (2 if boosted else 1)


def legacy_context(entries):
    """Today's pool formula: int(0.8 * min tpm) else 24,000, then the max with every window_cap above
    24,000 (exactly the entries that declared `context`)."""
    tpms = [p["tpm"] for p in entries if "tpm" in p]
    n = int(0.8 * min(tpms)) if tpms else PLACEHOLDER
    return max([n] + [p["window_cap"] for p in entries if (p.get("window_cap") or 0) > PLACEHOLDER])


def context_size(p, entries):
    """Status quo: today's pool formula, bounded by p's own window_cap (per member). A toml entry without
    window_cap keeps the pool formula unbounded, as before for an entry without `context`."""
    n = legacy_context(entries)
    return min(p["window_cap"], n) if p.get("window_cap") else n


def hard_window(p, entries, think=False, boosted=False):
    return int(0.95 * context_size(p, entries)) - reply_room(p, think, boosted)


def caps_path():
    return Path(os.environ.get("HARNESS_HOME") or Path.home() / ".harness") / "caps.json"


SPEED_KEEP = 20  # the newest samples a speed record keeps (its medians are over these)


def _median(xs):
    xs = sorted(xs)
    return None if not xs else xs[len(xs) // 2] if len(xs) % 2 else round((xs[len(xs) // 2 - 1] + xs[len(xs) // 2]) / 2, 3)


def record_speed(name, model, samples, path=None, today=None):
    """Merge one run's speed samples [first-byte s or None, output tokens/s, how] into `name`'s caps.json
    record as `speed`: {model, n, ttfb_s, out_tps, how, measured_at, samples} (medians of the newest SPEED_KEEP; how
    "stream", "whole" or "mixed"), under caps.json.lock, the file replaced whole. Another model id starts it afresh.
    Data only: measured() never reads it and nothing chooses by it. Returns the record's speed."""
    path = Path(path) if path else caps_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text())
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {}
        rec = data.get(name) if isinstance(data.get(name), dict) else {}
        old = rec.get("speed") if isinstance(rec.get("speed"), dict) and rec["speed"].get("model") == model else {}
        keep = [list(x) for x in (old.get("samples") if isinstance(old.get("samples"), list) else [])
                if isinstance(x, list) and len(x) == 3] + [list(x) for x in samples]
        keep = keep[-SPEED_KEEP:]
        hows = {x[2] for x in keep if isinstance(x[2], str)}
        sp = {"model": model, "n": len(keep), "ttfb_s": _median([x[0] for x in keep if isinstance(x[0], (int, float))]),
              "out_tps": _median([x[1] for x in keep if isinstance(x[1], (int, float))]),
              "how": hows.pop() if len(hows) == 1 else "mixed",
              "measured_at": today or time.strftime("%Y-%m-%d", time.gmtime()), "samples": keep}
        data[name] = {**rec, "speed": sp}
        tmp = path.with_name(path.name + f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, path)
    return sp


def speed(name, model, path=None):
    """`name`'s speed record without its samples, or None (none, unreadable, or for another model)."""
    try:
        raw = json.loads((Path(path) if path else caps_path()).read_text())
        sp = raw[name]["speed"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {k: v for k, v in sp.items() if k != "samples"} if isinstance(sp, dict) and sp.get("model") == model else None


def measured(path=None, errors=None):
    """{provider: {"model", "measured_at", "fields": validated, "dropped": [reasons]}} from $HARNESS_HOME or ~/.harness
    caps.json; absent -> {} ("probe: never"). A corrupt file is ignored: {} and, with an `errors` list, its
    reason appended. A bad field is dropped with its reason."""
    f = Path(path) if path else caps_path()
    try:
        raw = json.loads(f.read_text())
        if not isinstance(raw, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        return {}
    except Exception as e:
        if errors is not None:
            errors.append(f"{f}: {type(e).__name__}: {e}"[:200])
        return {}
    out = {}
    for name, r in raw.items():
        if not isinstance(r, dict) or not isinstance(r.get("fields"), dict):
            continue
        good, dropped = {}, []
        for k, v in r["fields"].items():
            if k in MEASURED and MEASURED[k](v):
                good[k] = v
            else:
                dropped.append(f"{k}={v!r}: " + ("unknown field" if k not in MEASURED else "invalid value"))
        out[name] = {"model": r.get("model"), "measured_at": r.get("measured_at"), "fields": good, "dropped": dropped}
    return out


def _effective(p, meas):
    """(caps with measured values over declared, {leaf: "measured <date>"}, notes). Another model id is ignored."""
    c = json.loads(json.dumps(p["caps"]))
    m = (meas or {}).get(p.get("name"))
    use, notes = {}, []
    if m:
        if m["model"] != p.get("model"):
            notes.append(f"measured values ignored: measured for model {m['model']!r}, entry is {p.get('model')!r}")
        else:
            tag = f"measured {m['measured_at']}"
            for k, v in m["fields"].items():
                tgt = {"cpt": ("cpt",), "tool_args": ("tool_args",), "forced_choice": ("forced_choice",),
                       "parallel": ("parallel", "supported")}.get(k)
                if k == "cpt" and v > c["cpt"]:  # a higher rate counts fewer tokens: a larger effective window
                    notes.append(f"measured cpt {v} above the declared {c['cpt']}: declared {c['cpt']} kept (never enlarges a window)")
                    continue
                if tgt:
                    d = c
                    for x in tgt[:-1]:
                        d = d[x]
                    d[tgt[-1]] = v
                    use[".".join(tgt)] = tag
            notes += [f"measured field dropped: {d}" for d in m["dropped"]]
            if "window_class" in m["fields"]:
                notes.append(f"measured window_class {m['fields']['window_class']:,} (printed only, never raises a window)")
    return c, use, notes


def wire(p):
    """caps.wire of p; None for an entry without a record (a Pool built with no provider)."""
    return (p.get("caps") or {}).get("wire")


def explicit(p):
    """The engine places cache breakpoints for p (cache.kind explicit), and defers effort changes."""
    return p["caps"]["cache"]["kind"] == "explicit"


def uncached(p):
    """p has no prompt cache (cache.kind none): a request's bytes may change from one request to the next at no cost
    (token cut: the lean tool schemas). False for any cache, and for an entry without a record."""
    return ((p.get("caps") or {}).get("cache") or {}).get("kind") == "none"


def hot(p):
    """Resolver `hot`: explicit cache and a body_think profile (Opus): a think switch would drop the cache."""
    return explicit(p) and bool(p.get("body_think"))


def cpt(p, meas=None):
    """Chars per token start value: measured for this model id, else declared."""
    return (_effective(p, meas)[0] if meas else p["caps"])["cpt"]


def fixed(p, think=False):
    """The body sends between_tools thinking (configured state) and the `think` switch does not lift it: that
    setting forbids an effort change."""
    return not think and ((p.get("body") or {}).get("thinking") or {}).get("type") == "between_tools"


def ramps(p, think=False):
    """Resolver `ramp` without the controller: >= 2 RAMP levels at or below the ceiling, thinking not none,
    effort not fixed by the body's between_tools thinking. Equals the earlier hard-coded rule on every catalog entry
    (test_caps_engine)."""
    c = p["caps"]
    return c["thinking"]["kind"] != "none" and len(ladder(c)) >= 2 and not fixed(p, think)


def can(p, key, meas=None):
    """The capability alone, no controller: clear, clear_thinking, think, recall, vision, per_message."""
    c = _effective(p, meas)[0] if meas else p["caps"]
    return {"clear": c["server_edit"]["tool_results"],
            "clear_thinking": c["server_edit"]["thinking"] and c["thinking"]["kind"] == "adaptive",
            "think": c["thinking"]["off"] == "between_tools",
            "recall": c["replay"] in ("allowed", "required"),
            "vision": c["vision"] and c["wire"] in ("anthropic", "openai"),  # both wires carry images
            "per_message": c["effort"]["per_message"] is True}[key]


def ladder(c):
    """RAMP levels the entry declares, at or below its ceiling."""
    top = c["effort"]["ceiling"]
    lim = RAMP.index(top) if top in RAMP else len(RAMP) - 1 if top is None else -1
    return [x for x in RAMP if x in c["effort"]["levels"] and RAMP.index(x) <= lim]


def body_level(p):
    """The effort level p's body carries (configured state): output_config.effort or reasoning_effort, absent "high"
    (the provider module's default)."""
    b = p.get("body") or {}
    v = (b.get("output_config") or {}).get("effort") or b.get("reasoning_effort")
    return v if v in RAMP else "high" if v is None else v


def top_effort(p):
    """The entry's effort ceiling, the top of its declared ladder (never above high); None without one."""
    lad = ladder(p["caps"])
    return lad[-1] if lad else None


def start_level(p, want=None):
    """The ramp's start level, constant for the run: `want` (cfg start_effort, a RAMP level) clamped to the
    ceiling; else the entry's catalog start_effort (Sonnet 5.5: medium); else the ceiling on an
    explicit cache (an effort change rewrites it), else low."""
    top = top_effort(p) or "high"
    own = p.get("start_effort")
    lvl = want if want in RAMP else own if own in RAMP else top if explicit(p) else "low"
    return lvl if RAMP.index(lvl) <= RAMP.index(top) else top


def engine_ladder(p):
    """The ladder the effort ramp climbs: the declared ladder, capped at the body's level unless the cache is explicit
    (there the ceiling; Opus reaches high). Not built: an OpenAI-wire ramp cannot rise above its body's `low`."""
    if explicit(p):
        return ladder(p["caps"])
    top = body_level(p)
    lim = RAMP.index(top) if top in RAMP else -1
    return [x for x in ladder(p["caps"]) if RAMP.index(x) <= lim]


def underthink(p, think=True):
    """(measure, floor, reason) of the underthinking guard for p. "thinking": the Anthropic wire shows
    thinking blocks (the provider's think_tok), floor = the record's think_floor; "proxy": no thinking shown, visible text
    plus call arguments, relative to the run's median only; None: no capability record, nothing measurable (guard off).
    `think`: the run's `think` key; a body whose thinking is between_tools sends thinking off unless it is on
    (off is off for the guard too)."""
    c = (p or {}).get("caps")
    if not c or c.get("wire") not in ("anthropic", "openai"):
        return None, 0, "no capability record: neither thinking nor reply size measurable, guard off"
    typ = ((p.get("body") or {}).get("thinking") or {}).get("type")
    off = typ == "disabled" or typ == "between_tools" and not (think and can(p, "think"))
    if c["wire"] == "anthropic" and c["thinking"]["kind"] != "none" and not off:
        fl = int(p.get("think_floor") or 0)
        return "thinking", fl, f"thinking tokens at a decisive moment below max(floor {fl:,}, half the run median): one line"
    return "proxy", 0, "no thinking shown: visible text + call arguments (chars // 3) against half the run median: one line"


def resolve(p, ctl, cfg=None, meas=None):
    """Pure: -> {"header": {...}, "features": [{key, state on|off|degraded|pending 073, reason, needs, source}],
    "notes": [...], "thresholds": {...}}. `ctl` is key -> bool (callers always pass a controller). `cfg["provider"]` is the pool the context is computed in (default: p alone)."""
    c, used, notes = _effective(p, meas)
    pool = (cfg or {}).get("provider") or [p]
    f, src_ = [], lambda *ks: next((used[k] for k in ks if k in used), "declared")

    def row(key, state, reason, needs, source="declared"):
        f.append({"key": key, "state": state, "reason": reason, "needs": needs, "source": source})

    def gated(key, ck):  # (state, reason) when the controller key does not allow the feature, else None
        return None if ctl(ck) else ("off", "controller key off")

    def keyed(key, ck, needs, fn, source="declared"):
        g = gated(key, ck)
        row(key, *(g or fn()), needs, source)

    kind, think_ok = c["cache"]["kind"], c["thinking"]["off"] == "between_tools"
    row("cache_marks", *{"explicit": ("on", "explicit breakpoints placed"),
                         "implicit": ("degraded", "prefix kept byte-stable, no markers")}.get(kind, ("off", "no cache")),
        "cache.kind")
    keyed("window_view", "window", "cache.kind, key window", lambda: ("on", "cache explicit") if kind == "explicit"
          else ("off", "masked view: cache not explicit"))
    keyed("clear", "clear", "server_edit.tool_results, key clear", lambda: ("on", "server clears old tool results")
          if c["server_edit"]["tool_results"] else ("off", "no server clearing: engine compaction only"))
    row("clear_thinking", "pending 073", "server_edit.thinking " + ("true" if can(p, "clear_thinking", meas) else "false or not adaptive")
        + "; 073 item 3 decides when it is sent", "server_edit.thinking, adaptive thinking")
    keyed("think", "think", "thinking.off between_tools, key think", lambda: ("on", "adaptive thinking switch")
          if think_ok else ("off", f"thinking {c['thinking']['kind']}/{c['thinking']['off']}: no adaptive switch"))

    def recall():
        r = c["replay"]
        return ("on", "thinking blocks replayed") if r == "allowed" else \
            ("degraded", "signature replay only") if r == "required" else ("off", "replay never")
    g = gated("recall", "recall")
    row("recall", *(g if g and not p.get("replay_thinking") else recall()), "replay, key recall or replay_thinking")

    lad, run_ = ladder(c), engine_ladder({**p, "caps": c})

    def ramp():
        if c["thinking"]["kind"] == "none":
            return "off", "no thinking"
        if len(lad) < 2:
            return "off", f"single level {lad[0] if lad else (c['effort']['levels'] or ['none'])[0]}"
        if fixed(p, ctl("think")):
            return "off", "effort fixed: body thinking between_tools and key think off"
        route = "; route next request"  # no deferral, a cached provider too
        if len(run_) < 2:  # not built: stated
            return "degraded", (f"ladder {', '.join(run_) or 'none'}: effort cannot rise above the body's level {body_level(p)} "
                                f"(declared {', '.join(lad)}); S4, rising on this entry, is NOT BUILT" + route)
        return "on", "ladder " + ", ".join(run_) + route
    keyed("ramp", "ramp", "effort.levels, ceiling, thinking", ramp)
    want = ((cfg or {}).get("start_effort") or ((cfg or {}).get("controller") or {}).get("start_effort"))
    keyed("start_effort", "ramp", "effort.ceiling, cache.kind, cfg start_effort", lambda: ("off", "no ramp: the body's level")
          if not any(x["key"] == "ramp" and x["state"] in ("on", "degraded") for x in f) else
          ("on", f"{start_level({**p, 'caps': c}, want)} (ceiling {top_effort({**p, 'caps': c})}; "
                 + ("cfg start_effort" if want in RAMP else "catalog start_effort" if p.get("start_effort") in RAMP
                    else "explicit cache: constant for the run" if kind == "explicit"
                    else "cache not explicit: 0.33.0 start") + ")"))
    lean_n = (p.get("body_lean") or {}).get("max_tokens")
    row("overthink", "on", "an all-thinking cut reply: next request lean" + (f" (max_tokens {lean_n:,})" if lean_n else
        " (no body_lean: the plain body)") + ", RUNAWAY line; a second in a row: prose finish; no boost", "body_lean")
    def deepen():
        m, _, why = underthink({**p, "caps": c}, bool(ctl("think")))
        return ("off", why) if m is None else ("on" if m == "thinking" else "degraded", why)
    keyed("underthink", "deepen", "wire, thinking, think_floor, key deepen", deepen)
    row("effort_route", "pending 073", ("per_message true: not built here" if c["effort"]["per_message"] is True else
                                        "per_message unverified; ") + "raise on the next request"
        + " (076 C6)", "effort.per_message, cache.kind")
    hot = kind == "explicit" and bool(p.get("body_think"))
    row("hot", "on" if hot else "off", "cache explicit and body_think" if hot else
        ("cache not explicit" if kind != "explicit" else "think toggles per request"), "cache.kind, body_think")
    r = c["refusal"]
    keyed("refusal", "refusal", "refusal", lambda: ("on", f"refusal arrives as {r}") if r in ("stop_reason", "message_refusal")
          else ("degraded", "counted, not acted on"))
    v = c["vision"]
    row("vision", *(("on", "image reads accepted") if v and c["wire"] in ("anthropic", "openai") else  # both wires
                    ("off", "model does not accept images")),
        "vision, wire")
    n, how = out_limit(p)
    row("small_out", *(("on", f"reply cut at {n} tokens ({how})") if n < SMALL else ("off", f"output limit {n} >= {SMALL:,}")),
        "out_limit")
    ta = c["tool_args"]
    row("tool_args", *(("on", f"tool_args {ta}") if ta in ("reliable", "server_rejects") else
                       ("degraded", "bad arguments answered with an error and counted")), "tool_args", src_("tool_args"))
    fc = c["forced_choice"]
    row("forced_choice", *(("on", "tool_choice works") if fc is True else
                           ("on", "unverified: body kept") if fc == "unverified" else
                           ("degraded", "tool_choice dropped from body_lean")), "forced_choice", src_("forced_choice"))
    for k in ("write_echo", "prove"):
        row(k, *(("on", "declared in profile") if p.get(k) else ("off", "declared in profile")), "profile")
    row("prompts", "on", "A (status quo)", "none")
    from .agent import CONTROLLER  # the delivery keys and their values (agent imports this module: at call time)
    cc = (cfg or {}).get("controller") or {}
    val = lambda k: cc.get(k, CONTROLLER[k])  # noqa: E731
    keyed("offers", "offers", "key offers", lambda: ("on", "the start message lists toolkit offers (0.37.0)"))
    if ctl is not None and not ctl("offers"):
        f[-1]["reason"] = "helpers copied, the start message lists no offers"
    keyed("nudge", "deepen", "key nudge, key deepen", lambda: ("on", f"wording {val('nudge')}"))
    keyed("same_result", "same_result", "key same_result, key memory", lambda: (
        "on", "one measured output line repeated over changed actions: one memory line"))
    keyed("c2wide", "c2wide", "key c2wide, key toolkit", lambda: ("on" if ctl("toolkit") else "off",
          "c2 reads a bare first-line base and 'L no part' rows" if ctl("toolkit") else "needs toolkit"))
    keyed("premises", "premises", "key premises", lambda: ("on", "evidence and red moments for the run's own check; "
          "the budget line names the hard stop; still-missing after an install attempt"))
    keyed("enumerate", "enumerate", "key enumerate, key verify, key toolkit", lambda: (
        "on" if ctl("verify") and ctl("toolkit") else "off", "point (b) runs vary.py reference-only after a c1 fact"
        if ctl("verify") and ctl("toolkit") else "needs verify and toolkit"))
    row("notes", "on", "after: one text block after the turn's tool results" if val("notes") == "after" else
        f"{val('notes')}: inside the tool results (0.37.0)", "key notes")

    think_on = any(x["key"] == "think" and x["state"] == "on" for x in f)
    ctx, hw = context_size(p, pool), hard_window(p, pool, think_on)
    meas_m = (meas or {}).get(p.get("name"))
    header = {"provider": p.get("name"), "model": p.get("model"), "wire": c["wire"], "trains_on_data": c["trains_on_data"],
              "window": c["window"], "out_max": c["out_max"], "window_cap": p.get("window_cap"), "context": ctx, "hard_window": hw,
              "think": think_on, "cpt": c["cpt"], "cpt_source": src_("cpt"),
              "probe": (meas_m or {}).get("measured_at") or "never"}
    return {"header": header, "features": f, "notes": notes,
            "thresholds": {"small_out_below": SMALL, "ramp_levels_min": 2, "ramp_ladder": run_, "reply_room": reply_room(p, think_on)}}


def _n(v):
    return f"{v:,}" if isinstance(v, int) and not isinstance(v, bool) else str(v)


def table(res):
    """Lines for the CLI and the features event."""
    h = res["header"]
    t = h["trains_on_data"]
    tr = "UNVERIFIED" if t == "unverified" else "TRUE" if t else "false"
    ph = " (placeholder)" if h["window"] == PLACEHOLDER else ""
    out = [f"provider {h['provider']} ({h['model']})", f"wire {h['wire']}", f"trains_on_data {tr}",
           f"window {_n(h['window'])} (declared{ph})", f"out_max {_n(h['out_max'])}",
           f"window_cap {_n(h['window_cap'])} owner bound (status quo)", f"context {_n(h['context'])}",
           f"hard window {_n(h['hard_window'])} (think {'on' if h['think'] else 'off'})",
           f"cpt {h['cpt']} ({h['cpt_source']})", f"probe {h['probe']}"]
    out += [f"{x['key']:<15}{x['state']:<12}{x['reason']}  [{x['needs']}; {x['source']}]" for x in res["features"]]
    return out + [f"note: {x}" for x in res["notes"]]
