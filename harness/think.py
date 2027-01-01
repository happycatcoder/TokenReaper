"""The underthinking guard. Pure: fed the run's events (the agent's log fan-out, or a recorded
log), no I/O, no import of the engine's loop.

A decisive moment (the plan request, a non-zero exit of the engine's run of the check, an attached fact, a verifier defect, the plateau rung 2, a gate
rejection for wrong work) is answered by the next reply with a tool call. That reply is thin when its thinking is below
max(floor, FRAC x this run's median over earlier non-trivial replies) and its action is a read, a repeat of an earlier
command family, or ignores what the moment named. A thin reply gets the nudge appended to its newest tool result (take()),
once per moment: the plan moment has one allowance of its own, the others at most MOST per run. The nudge
names its moment (request and cause); moments wait for a reply with a tool call. Wording: key `nudge` (WORDING)."""
import os
import re
from statistics import median

from . import heredoc, memory, observe

# Sonnet 5.5: a note that asks the model to write out what a result rules out is declined
# (HTTP 200, stop_reason refusal, category reasoning_extraction) and ended the run. Every wording names an action for
# the next command and asks for no text about the model's reasoning (tests/test_lane040f2.py NudgeWording).
NUDGE = ("[engine: about {what}: make your next command test a method that fits what that result leaves open, not a "
         "repeat of the last one]")
# key `nudge`: `plan` the text above (default), `commit` falsification-first wording; `legacy` the
# older guard's rules (the plan moment inside MOST, moments dropped by a reply without a call) with an action wording:
# its first text was the declined one, so its bodies are no longer byte-identical to that version's
WORDING = {"plan": NUDGE, "commit": "[engine: about {what}: commit to one method and make your next command one whose "
                                    "result could prove it wrong]",
           "legacy": "[engine: make your next command test a method that fits what the last result leaves open, not a "
                     "repeat of the last one]"}
# a host session: facts only, nothing is asked of the model
WORDING["host"] = "After {what}, the next command {why}."
WHY = {"read": "only reads", "repeat": "repeats an earlier kind of command", "ignores": "does not use what that named",
       "thin plan": "is very short"}
# what each moment kind is called in the nudge ("fact:" + the attach cause is the engine fact line of that cause)
CAUSE = {"plan": "your results up to request {n}",
         "engine": "the engine's run of the check at request {n}",  # a non-zero exit of the engine's own run
         "defect": "the verifier defect at request {n}", "plateau": "the plateau note at request {n}",
         "reject": "the finish rejection at request {n}", "loop": "the same-result note at request {n}",
         "check": "the failed check at request {n}"}
FACT = "the engine fact at request {n} ({cause})"
FRAC = 0.5  # share of the run's own median below which a reply to a decisive moment counts as thin
MIN_N = 3  # non-trivial replies before the run median counts (one sample is noise)
MOST = 3  # nudges per run for the moments after the plan (the plan moment has its own single allowance)
READS = ("read", "search", "list", "glob", "grep", "ls")  # tool names that only show something
# the gate rejections that say the work is wrong: those that raise the effort plus the verifier's and the keys-off check-failed one
# (tests/test_think.py holds the two in step)
WRONG = ("failed", "regressed", "provided", "stub", "tampered", "verify", "check failed in the finish turn")
NAMED = re.compile(r"`([^`\s][^`]{0,78})`|(?<![\w./-])/[\w./-]*/([\w.-]+\.\w{1,12})\b")  # path starts only


def args(call):
    a = (call.get("function") or {}).get("arguments")
    try:
        a = heredoc.loads(a) if isinstance(a, str) else a
    except ValueError:
        return {}
    return a if isinstance(a, dict) else {}


def trivial(cmd):
    """A shell command that only shows or searches something: every segment a view and nothing written."""
    c = str(cmd or "")
    if not c.strip() or any(r.search(c) for r in memory.WRITE_RE):
        return False
    return all(observe.viewish(observe.probe(s)[0]) for s in observe._segments(c, True))


def families(calls):
    """(action class "read" | "act", the command families of the non-trivial calls)."""
    fams, act = set(), False
    for c in calls:
        name, a = (c.get("function") or {}).get("name"), args(c)
        if "command" in a:
            if not trivial(a["command"]):
                act = True
                fams.add(observe.probe(str(a["command"]), legacy=False)[0])
        elif name not in READS:
            act = True
            fams.add(f"{name}:{a.get('path', '')}")
    return ("act" if act else "read"), fams


def size(msg, measure):
    """Thinking tokens of a reply: the provider's estimate, or the proxy (visible text plus call arguments, chars // 3)
    for providers that show no thinking. None: unknown: a reply with no thinking block, or
    no output count, carries no think_tok, and unknown is not 0 (adaptive thinking may skip a block)."""
    if measure == "thinking":
        t = msg.get("think_tok")
        return int(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else None
    return (len(msg.get("content") or "") + sum(len(str((c.get("function") or {}).get("arguments") or ""))
                                                 for c in msg.get("tool_calls") or ())) // 3


def named(text):
    """What a moment's text names: backticked words and the base names of absolute paths (the attached helper)."""
    return {(a or b).strip() for a, b in NAMED.findall(str(text or ""))} - {""}


def deeper(levels, outs, thinking):
    """(switch, why) for the next Anthropic request: the think body only when its max_tokens is larger and neither the
    effort nor the thinking config changes. levels/outs/thinking: (plain, think) pairs from the pool and the record."""
    if levels[0] != levels[1]:
        return False, f"think body would change effort {levels[0]} -> {levels[1]}"
    if thinking[0] != thinking[1]:
        return False, "think body would change the thinking config"
    if not (outs[1] or 0) > (outs[0] or 0):
        return False, f"no larger think body (max_tokens {outs[0]})"
    return True, f"max_tokens {outs[0]} -> {outs[1]}, effort {levels[0]} kept"


class Guard:
    """Event-fed. take() hands the agent the nudge for the reply just judged (once); drain() the events to log."""

    def __init__(self, measure="thinking", floor=0, wrong=WRONG, frac=FRAC, min_n=MIN_N, most=MOST, wording="plan"):
        self.measure, self.floor, self.wrong = measure, floor if measure == "thinking" else 0, set(wrong)
        self.frac, self.min_n, self.most = frac, min_n, most
        self.wording, self.text = wording, WORDING[wording]  # an unknown wording raises: the agent's safe() turns the guard off
        self.n, self.epoch, self.fired, self.recovered, self.planned = 0, 0, 0, 0, 0
        self.req = None  # the newest request's number as model-facing texts name it (memory.req_no)
        self.samples, self.seen, self.greens, self.red_epoch = [], set(), set(), None
        self.moments, self.due, self.watch, self.out = [("plan", "", None)], None, None, []

    def mark(self, kind, text="", request=None):
        """A decisive moment: its kind, the text it showed, the request whose result carried it (default: the newest)."""
        self.moments.append((kind, text, self.at() if request is None else request))

    def at(self):
        """The number of the newest request (its `request` event; without one, the replies judged so far)."""
        return self.n if self.req is None else self.req

    def check(self, key, ok, epoch):
        """A check result -> True when it is a moment: a green check turned red, or the first red after an edit."""
        if ok:
            self.greens.add(key)
            return False
        hit = key in self.greens or (epoch > 0 and epoch != self.red_epoch)
        self.greens.discard(key)
        self.red_epoch = epoch
        return hit

    def event(self, e):
        t = e.get("type")
        if t == "request":
            self.req = memory.req_no(e, self.at())
        elif t == "response" and not e.get("refused"):  # a refused send is no reply (it was judged as one)
            self.reply(e.get("message") or {})
        elif t == "check_run" and e.get("exit") is not None:  # only the engine's own run of the check
            if self.check(str(e.get("cmd")), e.get("exit") == 0, self.epoch):
                self.mark("engine")
        elif t == "change" and not (e.get("repeat") or e.get("rerun") or e.get("same_content")):
            self.epoch += 1
        elif t == "toolkit" and e.get("step") == "attach":
            self.mark("fact:" + str(e.get("cause")), e.get("text") or "", e.get("request"))
        elif t == "memory_attach" and "same_result" in (e.get("kind") or ()):  # a loop, nothing named
            self.mark("loop")
        elif t == "verify" and e.get("name") == "defect" and e.get("sent"):
            self.mark("defect", e.get("text") or "")
        elif t == "verify" and e.get("name") == "ladder" and e.get("rung") == 2:
            self.mark("plateau")
        elif t == "verify" and e.get("name") == "completion_gate" and e.get("passed") is False and e.get("detail") in self.wrong:
            self.mark("reject")

    def reply(self, msg):
        """Judge one reply; record it as a sample (non-trivial replies only)."""
        self.n, self.due = self.n + 1, None
        calls = msg.get("tool_calls") or []
        think = size(msg, self.measure)
        cls, fams = families(calls)
        if think is None:  # no count is never judged thin, never a sample, never a recovery
            if self.watch is not None:
                self.watch = None
                self.out.append({"step": "after", "request": self.at(), "think": None, "unknown": True})
            if calls:
                moments, self.moments = self.moments, []
                if cls == "read" and moments and moments[0][0] == "plan":  # as below: the plan waits for a reply that acts
                    self.moments, moments = [moments[0]], moments[1:]
                if moments:
                    self.out.append({"step": "unknown", "request": self.at(), "moment": "+".join(k for k, _, _ in moments),
                                     "measure": self.measure, "why": "the reply carries no thinking count"})
                self.seen |= fams if cls == "act" else set()
            elif self.wording == "legacy":
                self.moments = []
            return
        if self.watch is not None:  # the reply to a nudge: did it think more and change method?
            w, self.watch = self.watch, None
            more, changed = think > w["think"], cls == "act" and bool(fams - w["seen"])
            self.recovered += more and changed
            self.out.append({"step": "after", "request": self.at(), "think": think, "nudged_think": w["think"],
                             "thought_more": more, "changed_method": changed, "recovered": more and changed})
        if not calls:  # the overthinking guard's case, never judged; its moments wait for a call
            self.moments = [] if self.wording == "legacy" else self.moments
            return
        moments, self.moments = self.moments, []
        if cls == "read" and moments and moments[0][0] == "plan":
            # the plan moment is judged at the first reply that acts (writes a file or runs a
            # non-read command); read-only replies before it never fire it (2 of 2 passing trials of one task fired on a read)
            self.moments, moments = [moments[0]], moments[1:]
        plan = bool(moments) and moments[0][0] == "plan"
        if moments and (self.fired < self.most if self.wording == "legacy" else not self.planned if plan else
                        self.fired - self.planned < self.most):  # the plan's own allowance
            med = median(self.samples) if len(self.samples) >= self.min_n else None
            line = self.floor if plan or med is None else max(self.floor, self.frac * med)
            text = " ".join(x for _, x, _ in moments)
            uses = named(text)
            blob = " ".join(str((c.get("function") or {}).get("arguments") or "") for c in calls)
            why = ("read" if cls == "read" else "repeat" if fams <= self.seen else
                   "ignores" if uses and not any(u in blob for u in uses) else "thin plan" if plan else None)
            if self.wording == "host" and (why in ("read", "thin plan") or why == "repeat" and any(
                    (c.get("function") or {}).get("name") in ("write", "edit") for c in calls)):
                why = None  # looking, or editing a file again, is the ordinary next step: a note there is noise
            if think < line and (med is None or think <= med) and why:
                what = " and ".join(FACT.format(n=r, cause=k[5:]) if k.startswith("fact:") else
                                    CAUSE.get(k, "the note at request {n}").format(n=self.at() if k == "plan" else r)
                                    for k, _, r in moments)
                self.due = {"step": "fire", "moment": "+".join(k for k, _, _ in moments), "request": self.at(), "think": think,
                            "median": med, "floor": self.floor, "measure": self.measure, "action": cls, "why": why,
                            "wording": self.wording, "plan": plan, "line": self.text.format(what=what, why=WHY[why])}
        if cls == "act":
            self.samples.append(think)
            self.seen |= fams

    def take(self, **extra):
        """The nudge for the reply just judged, once (None when it was not thin); logs the firing."""
        d, self.due = self.due, None
        if d is None:
            return None
        self.fired, self.planned = self.fired + 1, self.planned + d.pop("plan")
        self.watch = {"think": d["think"], "seen": set(self.seen)}
        self.out.append({**d, **extra})
        return d["line"]

    def drain(self):
        out, self.out = self.out, []
        return out

    def summary(self):
        return {"fired": self.fired, "recovered": self.recovered, "wording": self.wording}
