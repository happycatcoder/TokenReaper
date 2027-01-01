"""Observation masking: what is sent to the model, derived from the full transcript.

Context protocol (one set of rules for every provider and every rebuild of the history):
- P1 Current view. For every key file, the newest full view of it is in every request, unmasked.
- P2 One copy. An older full view of the same file is always masked, whatever the budget, with a
  placeholder that says a newer view exists.
- P3 Current test result. The newest engine test output is in every request, unmasked.
- P4 No dangling pointer. A result may be replaced by a pointer only to something that is pinned.
- P5 Honest placeholder. A placeholder never tells the model to re-run or re-read something the protocol
  keeps in view.
- P6 Survives rebuilds. Compaction, a fresh attempt and a handover keep P1 and P3.
A key file is one whose full text is at most PIN tokens (the caller's setting) (len // 4). If all pinned views together exceed a
third of the context budget, the files touched longest ago lose their pin first and fall back to the window.
The agent decides what is pinned (`pin`) and what is stale; this module only applies it.
"""
import json
import re

from . import condense, heredoc, images

IMAGE_TOKENS = 1600  # a flat estimate for one image; base64 length says nothing about model tokens
# (turns, chars, head, tail): a result over `chars` and more than `turns` assistant turns old keeps its first
# `head` and last `tail` chars (carried results were about 15% of 0.19 input tokens)
CLIP = (3, 3000, 1200, 600)
CLIPPED = "\n[... {} chars cut here; run the command again or read the file again to see them ...]\n"


OWN = ("image", "blocks", "think_tok", "said")  # each may be there without the others


def bare(m):
    """m without engine-only keys (an attached image, stored thinking blocks): what a text-only measure or provider sees."""
    return {k: v for k, v in m.items() if k not in OWN} if any(k in m for k in OWN) else m


SHOWN = "\n[the same picture as the result of call {} above; it is not sent twice]"


def image_tokens(ms, before=(), family=None):
    """The tokens of the pictures `ms` send, each distinct picture (by sha256) once and none already in
    `before`: an image's own count (images.count for the model `family`; none known: the highest, never the lowest),
    IMAGE_TOKENS when it has none."""
    seen = {m["image"].get("sha") for m in before if m.get("image")} - {None}
    n = 0
    for m in ms:
        if img := m.get("image"):
            if img.get("sha") in seen:
                continue
            seen.add(img.get("sha")) if img.get("sha") else None
            n += images.count(img, family) or IMAGE_TOKENS
    return n


def shown(messages):
    """Each picture once per request. A later message whose image (same sha256) an earlier message of the
    same request still carries loses its picture and says which call showed it. No duplicate: the same list back."""
    first, out = {}, None
    for i, m in enumerate(messages):
        s = (m.get("image") or {}).get("sha")
        if s is None:
            continue
        if s in first:
            out = out if out is not None else list(messages)
            out[i] = {**bare(m), "content": (m.get("content") or "") + SHOWN.format(first[s])}
        else:
            first[s] = m.get("tool_call_id")
    return messages if out is None else out


def placeholder(content):
    """Stand-in for an old result; keeps its first line, where the exit status is."""
    return f"[output omitted: {len(content)} chars] {content.split(chr(10), 1)[0][:80]}".rstrip()


def _shrink(m, ids):
    """Copy of assistant message m with big write/edit arguments and long shell commands of the calls in `ids`
    replaced; (message, chars saved)."""
    calls, total = [], 0
    for c in m.get("tool_calls") or []:
        f = c["function"]
        try:
            a = heredoc.loads(f["arguments"])
        except ValueError:
            a = None
        saved = 0
        if f["name"] in ("write", "edit", "shell") and c.get("id") in ids and isinstance(a, dict):
            for k in ("content", "old", "new"):
                v = a.get(k)
                if f["name"] != "shell" and isinstance(v, str) and len(ph := f"[{len(v)} chars omitted]") < len(v):
                    a[k], saved = ph, saved + len(v) - len(ph)
            v = a.get("command")
            if f["name"] == "shell" and isinstance(v, str) and len(v) > 200:
                a["command"] = (ph := v[:120] + f" [{len(v)} chars omitted]")
                saved += len(v) - len(ph)
            if saved:
                c = {**c, "function": {**f, "arguments": json.dumps(a)}}
        calls.append(c)
        total += saved
    return ({**m, "tool_calls": calls} if total else m), total


def reads(messages, docs, root=""):
    """The tool-call ids of the newest result of each distinct call that reads one of `docs` (condense.doc_read,
    relative arguments under `root`); pinned by the caller, so they are never clipped, masked or compacted."""
    last = {}
    for m in messages if docs else ():
        for c in m.get("tool_calls") or []:
            f = c["function"]
            try:
                a = heredoc.loads(f["arguments"])
            except ValueError:
                continue
            if isinstance(a, dict) and condense.doc_read(f["name"], a, docs, root):
                last[(f["name"], f["arguments"])] = c.get("id")
    return list(last.values())


def mask(messages, keep_tokens, total_tokens=None, pin=(), stale=None, low=None, clip=None):
    """Mask the oldest tool results so the kept ones fit `keep_tokens` (len // 4; the newest is always kept) and,
    when given, the whole view fits `total_tokens`. Results r_0..r_(k-1) become placeholders and the write/edit
    arguments and long shell commands of the calls that produced them shrink, and so does the prose of an assistant
    turn whose calls are all masked. k only grows as the transcript grows, so masked text is
    identical on every later call and the prompt prefix stays cache-stable. With `low` (a low watermark below
    `keep_tokens`) results are elided in batches: once the kept ones pass `keep_tokens`, enough of the oldest go to
    bring them down toward `low`, so the prefix stays byte-stable between batches, not just between requests.
    Results whose id is in `pin` are never masked and do not count against `keep_tokens`; results in `stale`
    (id -> path) are always masked, first. With `clip` (CLIP's shape) an old long unpinned result is cut
    to its head and tail first; its age only grows, so the cut is the same on every later call.
    Returns (view, masked_count, chars_saved).
    """
    pin, stale = set(pin), stale or {}
    clipped, cut = 0, 0
    if clip:
        turns, over, head, tail = clip
        asst = [i for i, m in enumerate(messages) if m["role"] == "assistant"]
        out = []
        for i, m in enumerate(messages):
            c = m.get("content")
            if (m["role"] == "tool" and isinstance(c, str) and len(c) > over and m.get("tool_call_id") not in pin
                    and m.get("tool_call_id") not in stale and sum(a > i for a in asst) > turns):
                m = {**m, "content": c[:head] + CLIPPED.format(len(c) - head - tail) + c[-tail:]}
                clipped, cut = clipped + 1, cut + len(c) - len(m["content"])
            out.append(m)
        messages = out
    tool_idx = [i for i, m in enumerate(messages) if m["role"] == "tool"]
    old_views = {i for i in tool_idx if (t := messages[i].get("tool_call_id")) in stale and t not in pin}
    free = [i for i in tool_idx if i not in old_views and messages[i].get("tool_call_id") not in pin]
    sizes = [len(messages[i]["content"]) // 4 + image_tokens([messages[i]]) for i in free]

    def build(k):
        old = set(free[:k]) | old_views
        ids = {messages[i].get("tool_call_id") for i in old}
        view, count, saved = [], 0, 0
        for i, m in enumerate(messages):
            if i in old_views:
                ph = f"[older view of {stale[m['tool_call_id']]}; the current one is further down]"
                view.append({**bare(m), "content": ph})
                count, saved = count + 1, saved + max(0, len(m["content"]) - len(ph))  # a short view may grow
                continue
            if i in old and (len(ph := placeholder(m["content"])) < len(m["content"]) or "image" in m):
                view.append({**bare(m), "content": ph})  # a short image note still drops its picture
                count, saved = count + 1, saved + max(0, len(m["content"]) - len(ph))
                continue
            if m["role"] == "assistant":
                calls = m.get("tool_calls") or []
                m, s = _shrink(m, ids)
                saved += s
                if calls and all(c.get("id") in ids for c in calls) and len(m.get("content") or "") > 300:
                    m, saved = {**m, "content": m["content"][:200] + " [cut]"}, saved + len(m["content"]) - 206
            view.append(m)
        return view, count, saved

    # the newest result is kept: when it is pinned or stale, every free one may go
    res, n = (list(messages), 0, 0), len(free) + bool(tool_idx and tool_idx[-1] not in free)
    # shortcut: O(n^2) in tool results, fine under ~200; make incremental if profiles show it
    if low is None:
        k0 = next((k for k in range(n) if sum(sizes[k:]) <= keep_tokens), n - 1)
    else:  # elide a multiple of keep - low tokens: k0 moves only when the total crosses the next multiple
        over, b = sum(sizes) - keep_tokens, max(keep_tokens - low, 1)
        m = -(-over // b) * b if over > 0 else 0
        k0 = next((k for k in range(n) if sum(sizes[:k]) >= m), n - 1)
    for k in range(max(k0, 0), max(n, 1)):
        res = build(k)
        if total_tokens is None or _tok(res[0]) <= total_tokens:
            break
    return (res[0], res[1] + clipped, res[2] + cut) if clip else res


def _tok(m):
    """len // 4 of the JSON of a message or a list of them; an image counts IMAGE_TOKENS, never its base64. Stored thinking
    blocks (signatures included) count in place of the text and tool calls they replay."""
    ms = m if isinstance(m, list) else [m]
    seen = [{k: v for k, v in bare(x).items() if k not in ("content", "tool_calls")} if x.get("blocks") else bare(x)
            for x in ms]
    return (len(json.dumps(seen if ms is m else seen[0])) // 4 + image_tokens(ms)
            + sum(len(json.dumps(x["blocks"])) // 4 for x in ms if x.get("blocks")))


def _chars(ms):
    return len(json.dumps([bare(m) for m in ms]))


class Size:
    """One size estimate of a request in provider tokens, replayed thinking counted once. The
    rate (chars per token) comes from `sample`: visible chars (bare view JSON + tool defs JSON) over the reported input
    minus the replayed thinking that body carried, the latest valid sample winning. `view` anchors on the last answered
    request: while the messages it held are a prefix of `view` (same messages, same JSON length) the estimate is the
    reported input plus the reply (its reported output when its blocks replay, else its visible chars / rate) plus the
    newer messages' visible chars / rate; otherwise (all visible chars + defs) / rate + carried + IMAGE_TOKENS per image."""

    def __init__(self, start):
        self.start, self.got, self.at = start, None, None  # start rate; latest valid sample; anchor

    def rate(self):
        return self.got or self.start

    def sample(self, chars, reported, carried):
        """A rate from one answered request; kept only in [1, 8] chars per token (else a usage report to distrust)."""
        if reported - carried > 0 and 1.0 <= (r := chars / (reported - carried)) <= 8.0:
            self.got = r
            return r
        return None

    def anchor(self, view, inp, out, replays):
        """After an answered request: the view it sent (messages and their bare JSON lengths), the reported input and
        output, and whether the reply's stored blocks will be replayed."""
        self.at = ([(m, len(json.dumps(bare(m)))) for m in view], inp, out, replays)

    def reset(self):
        self.at = None

    def view(self, view, defs_chars, carried):
        r = self.rate()
        if self.at:
            held, inp, out, replays = self.at
            if len(view) > len(held) and all((a is b or a == b) and len(json.dumps(bare(b))) == n
                                             for (a, n), b in zip(held, view)):
                reply, new = view[len(held)], view[len(held) + 1:]
                return (inp + (out if replays else _chars([reply]) / r) + (_chars(new) - 2) / r
                        + image_tokens(new, [m for m, _ in held]))
        return (_chars(view) + defs_chars) / r + carried + image_tokens(view)


MARK = "[{} earlier steps were removed to fit the context window. The task above and the files on disk are current.]"


YOUNG = 3  # newest steps a batch never touches
# chars of one dropped reply's text, and of all of them, that a compaction marker keeps (the probe's markers held
# engine state only: one fact was re-derived 4 times after compactions)
NOTE_EACH, NOTES_MAX = 1000, 6000
THINK_TAG = re.compile(r"<think(?:ing)?>.*?(?:</think(?:ing)?>|\Z)", re.S)


def spoken(m):
    """What a reply says in words: its notes between tool calls (`said`), then its text."""
    return "\n".join(t for t in (m.get("said"), m.get("content")) if isinstance(t, str) and t.strip()).strip()


def notes(msgs, each=NOTE_EACH, total=NOTES_MAX):
    """The model's own reply texts among `msgs` (assistant prose only: never a tool call, a tool result or
    reasoning), oldest first, each cut to `each` chars; over `total` chars the newest are kept."""
    texts = [t[:each] for m in msgs if m.get("role") == "assistant"
             and (t := " ".join(THINK_TAG.sub("", spoken(m)).split())) and t != "[cut off]"]
    out, n = [], 0
    for t in reversed(texts):
        if n + len(t) > total:
            break
        out.append(t)
        n += len(t)
    return out[::-1]


def compact(view, total_tokens, state=None, pin=(), low=None, slim=False, ceiling=None, mark=None, notes_head=None):
    """Over `total_tokens`: remove the oldest whole groups (assistant message plus its results) after the first user
    message, oldest first, until the view is at most `low` (default 3/4 of total_tokens). A group holding a result
    in `pin` and the newest group are never removed. One constant marker stands where they were. Nothing is
    summarised. `state` remembers the cut so later calls remove the same messages (byte-stable prefix).
    With `slim`, bodies go first: groups older than the newest YOUNG are slimmed (write/edit/script arguments and
    pictures become stubs, text results stay) and whole groups are removed only if that is not enough.
    With `ceiling` (each compaction rewrites the cached prefix; an ML task's 13 wrote 288k of 536k cache-write
    tokens), while the view is at most `ceiling` a compaction is skipped when it would remove under a quarter of the
    view, or when the view has grown less than half of `total_tokens - low` since the last compaction.
    With `mark` (the engine-state digest, a format string with `{k}` for the count of steps removed, or a
    callable returning it, called at most once and only for a new marker) the marker is that digest, fixed at the
    compaction that made it, so the prefix stays byte-stable until the next one.
    With `notes_head` the marker also carries the reply texts of every removed step (`notes`) under that heading,
    only while the marker stays smaller than what it replaces; a later compaction removes the earlier steps again, so
    their notes fold into the new marker under the same cap."""
    start = next((i for i, m in enumerate(view) if m["role"] == "user"), len(view)) + 1
    heads = [i for i in range(start, len(view)) if i == start or view[i]["role"] == "assistant"]
    groups = list(zip(heads, heads[1:] + [len(view)]))  # a user message travels with the group before it
    low = total_tokens * 3 // 4 if low is None else low
    pinned = lambda a, b: any(view[y].get("tool_call_id") in pin for y in range(a, b))

    def cut(end, v):
        drop = [x for a, b in groups if b <= end and not pinned(a, b) for x in range(a, b)]
        if not drop:
            return v, None
        k = sum(view[x]["role"] == "assistant" for x in drop)
        frozen = state.get("mark") if state and state.get("end") == end and state.get("mark") else None
        text, replaced = frozen or (lazy() or MARK).format(k, k=k), sum(_tok(view[x]) for x in drop)
        if not frozen and notes_head and (got := notes([view[x] for x in drop])):
            full = text + "\n" + notes_head + "\n" + "\n".join("- " + t for t in got)
            text = full if _tok({"role": "user", "content": full}) < replaced else text  # checked: smaller than what it replaces
        mark = {"role": "user", "content": text}
        gone = set(drop)
        return (v[:start] + [mark] + [v[x] for x in range(start, end) if x not in gone] + v[end:],
                {"dropped_messages": len(drop), "note_tokens": _tok(mark), "replaced_tokens": replaced})

    def build(sl, end):
        v = list(view)
        for a, b in groups:
            if a < sl and not pinned(a, b):
                for x in range(a, b):
                    m = view[x]
                    if m["role"] == "assistant":
                        v[x] = _shrink(m, {c.get("id") for c in m.get("tool_calls") or []})[0]
                    elif "image" in m:
                        v[x] = {**bare(m), "content": "[image omitted: read the file again to see it]"}
        out, info = cut(end, v)
        if slim:
            changed = {id(v[x]) for x in range(len(v)) if v[x] is not view[x]}
            n = sum(id(x) in changed for x in out)
            if n or info:
                info = {**(info or {"dropped_messages": 0, "note_tokens": 0, "replaced_tokens": _tok(view) - _tok(out)}),
                        "slimmed_messages": n}
        return out, info

    got = []  # `mark` may be a callable (the engine's marker costs a live probe): built once, when needed

    def lazy():
        if not got:
            got.append(mark() if callable(mark) else mark)
        return got[0]
    st = state or {}
    end = st.get("end", start)
    if end not in heads:  # the list was rebuilt: start over
        end = start
        st.pop("size", None)
    size = st.get("size")  # the view's size right after the last compaction
    sl = st.get("slim", start) if slim else start
    sl = sl if sl in heads else start
    out, info = build(sl, end)
    if heads and (before := _tok(out)) > total_tokens:
        kept = (out, info, sl, end)
        if slim and len(heads) >= YOUNG and heads[-YOUNG] > sl:
            sl = heads[-YOUNG]
            out, info = build(sl, end)
        target = (total_tokens + low) // 2 if slim else low
        while end < (sl if slim else heads[-1]) and _tok(out) > target:
            end = heads[heads.index(end) + 1]
            out, info = build(sl, end)
        if ceiling is not None and before <= ceiling and (
                _tok(out) > before * 3 // 4 or size is not None and before < size + (total_tokens - low) // 2):
            out, info, sl, end = kept
        elif (sl, end) != kept[2:]:
            st["size"] = _tok(out)
    if state is not None:
        if mark and info and (state.get("end") != end or not state.get("mark")):  # a new compaction (or a cut kept
            # without its marker): its digest is fixed until the next one
            state["mark"] = next((m["content"] for m in out[start:start + 1]), None)
        state["end"] = end
        if slim:
            state["slim"] = sl
        if "size" in st:  # `st` is a fresh dict when `state` was empty
            state["size"] = st["size"]
    return out, info
