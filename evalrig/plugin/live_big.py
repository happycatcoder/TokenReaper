"""Twelve tasks in projects of 100,000 to 1,500,000 characters, in the style of SWE-bench but from this machine's own Python: seven
bugs that show far from their cause, three features, two changes across a package. The grade: hidden checks of the asked behaviour,
the modules' original tests, and the conventions in the project's AGENTS.md. Tasks and reference solutions are in big_tasks/;
tests/test_live_big.py proves them. After a change to a task's bug, modules or tests:
    python3 -m evalrig.plugin.live_big --drops [task ...]"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import big_tasks, live_onoff as base, live_spec

TASKS = big_tasks.TASKS


def write(d, files):
    for rel, data in files.items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(data.encode() if isinstance(data, str) else data)


def methods(files):
    """{(path, Class.method)} of the test methods in {path: text}."""
    out = set()
    for p, text in files.items():
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        out |= {(p, c.name + "." + f.name) for c in ast.walk(tree) if isinstance(c, ast.ClassDef) for f in c.body
                if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name.startswith("test")}
    return out


def section(text, head):
    """The lines under the heading `head`, up to the next heading of its level."""
    m = re.search(r"^## %s *\n(.*?)(?=^## |\Z)" % re.escape(head), text, re.M | re.S)
    return m[1].splitlines() if m else []


def conventions(t, d):
    """{what AGENTS.md asks for: whether the project in `d` has it}"""
    def text(p):
        try:
            return p.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return ""
    given, changes, api = t.files, text(d / "CHANGES.md"), text(d / "docs/api.md")
    old, new = section(given["CHANGES.md"], "Unreleased"), section(changes, "Unreleased")
    lines = [n for x in new if x not in old and (m := re.match(r"- ((`[\w.]+`(, | and )?)+): \S", x)) for n in re.findall(r"[\w.]+", m[1].replace(" and ", " "))]
    seen = methods({p.relative_to(d).as_posix(): text(p) for p in (d / "tests").rglob("*.py")})
    had = methods({p: x for p, x in given.items() if p.startswith("tests/") and p.endswith(".py")})
    out = {"line in CHANGES.md": any(any((d / "kit" / (m.replace(".", "/") + e)).exists() for e in (".py", "/__init__.py")) for m in lines),
           "released sections kept": changes.rstrip().endswith(given["CHANGES.md"][given["CHANGES.md"].index("## 2.4"):].rstrip()) and set(old) <= set(new),
           "a new test": any(re.search(r"(^|/)test[^/]*\.py$", p) for p, _ in seen - had), "tests kept": had <= seen}
    for m, names in t.api.items():
        for n in names:
            out["%s in docs/api.md" % n] = any(x.startswith("- `") and n.strip(")").rpartition("(")[2] in re.findall(r"\w+", x) for x in section(api, m))
    return out


def regressions(t, d):
    """Names of the modules' original tests that fail with the code in `d`."""
    with tempfile.TemporaryDirectory(prefix="big") as tmp:
        w = Path(tmp).resolve() / "w"
        shutil.copytree(d / "kit", w / "kit", ignore=shutil.ignore_patterns("__pycache__"))
        write(w, big_tasks.tests(t))
        return [i for i, r in run_tests(w).items() if r["bad"]]


RUN = r'''
import json, sys, time, unittest
class R(unittest.TestResult):
    out = {}
    def row(self, t):
        cls, name = type(t), getattr(t, "_testMethodName", "")
        at = next((c for c in cls.__mro__ if name in vars(c)), cls)
        if type(t).__name__ == "_ErrorHolder":  # setUpClass (tests.test_x.C)
            mod, _, q = t.id().partition("(")[2].rstrip(")").rpartition(".")
            where = mod + ":" + q + "."
        else:
            f = vars(at).get(name)
            real = getattr(f, "__qualname__", "").endswith("." + name) and "<locals>" not in f.__qualname__
            where = at.__module__ + ":" + at.__qualname__ + "." + (name if real else "")
        return self.out.setdefault(t.id(), {"bad": False, "s": 0, "at": where})
    def startTest(self, t): super().startTest(t); self.t0 = time.time(); self.row(t)
    def stopTest(self, t): self.row(t)["s"] = time.time() - self.t0; super().stopTest(t)
    def addError(self, t, e): super().addError(t, e); self.row(t).update(bad=True, why=self._exc_info_to_string(e, t)[-300:])
    addFailure = addError
    def addSubTest(self, t, s, e): e and self.addError(t, e)
    def addUnexpectedSuccess(self, t): self.row(t)["bad"] = True
r = R(); r.buffer = True
out = sys.stdout
unittest.defaultTestLoader.discover("tests", top_level_dir=".").run(r)
open("result.json", "w").write(json.dumps(r.out))
'''


def run_tests(w, timeout=120):
    """Run the tests in `w`: {test id: {bad, s: seconds, at: module:Class.method that defines it}}"""
    tmp = w.parent / "tmp"
    tmp.mkdir(exist_ok=True)
    try:
        p = subprocess.run([sys.executable, "-B", "-c", RUN], cwd=w, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           env={"PATH": os.environ["PATH"], "HOME": str(tmp), "TMPDIR": str(tmp), "LC_ALL": "en_US.UTF-8", "NO_COLOR": "1"})
        return json.loads((w / "result.json").read_text())
    except subprocess.TimeoutExpired:
        return {"the tests took too long": {"bad": True, "s": timeout, "at": ""}}
    except (OSError, ValueError):
        return {"the tests did not run: " + p.stderr.decode(errors="replace")[-300:]: {"bad": True, "s": 0, "at": ""}}


def grade(name, d):
    t, d = TASKS[name], Path(d)
    checks, rules = live_spec.grade(name, d, "live_big"), conventions(t, d)
    try:
        broken = regressions(t, d)
    except OSError as e:  # no kit folder left
        broken = [str(e)]
    return live_spec.Result(checks.failed + [r for r, ok in rules.items() if not ok] + ["regression: " + b for b in broken],
                            checks.total + len(rules) + 1)


def register():
    def one(t):
        def build(d):
            write(d, t.files)
            return t.prompt
        return build, lambda d, reply: grade(t.name, d)
    base.TASKS.update({n: one(t) for n, t in TASKS.items()})


register()


# Tests of the original library that ask for more than the task says, or for something else. Every arm failed them alike.
UNFAIR = {"big_markup": {"test_xml_etree.py:ElementTreeTest.test_attrib"},  # wants a tab spelled &#09;, and &#9; is as right
          "big_loggers": {"test_logging.py:ConfigFileTest.test_logger_disabling"}}  # enables a disabled logger again; the task says it stays as it was


def find_drops(name, slow=0.3):
    """Which tests to leave out: `broken` fail or are slow in the project without the bug, `reveal` fail only with it."""
    t, out = TASKS[name], {"broken": set(), "reveal": set()}

    def bad(solved, which):
        with tempfile.TemporaryDirectory(prefix="big") as tmp:
            w = Path(tmp).resolve() / "w"
            files = {k: v for k, v in big_tasks.project(name, solved).items() if not k.startswith("tests/")}
            write(w, {**files, **big_tasks.tests(t, which)})
            rows = run_tests(w, 400)
        for i, r in rows.items():
            if r["bad"]:
                print(name, solved, i, r["at"], r.get("why", "").strip().splitlines()[-1:], file=sys.stderr)
        return {r["at"].partition(":")[0][6:].replace(".", "/") + ".py:" + r["at"].partition(":")[2] for r in rows.values()
                if r["bad"] or not which and r["s"] > slow}
    out["broken"] = bad(bool(t.bug), ()) | UNFAIR.get(name, set())
    save(name, out)
    while more := bad(bool(t.bug), ("broken",)):  # what fails only once others are gone
        if more <= out["broken"]:
            raise SystemExit("cannot drop %s" % more)
        out["broken"] |= more
        save(name, out)
    if t.bug:
        out["reveal"] = bad(False, ("broken",))
    else:  # what the asked change itself makes wrong; read the list that is printed
        out["broken"] |= bad(True, ("broken",))
    save(name, out)


def save(name, out):
    d = {**big_tasks.drops(), name: {k: sorted(v) for k, v in out.items()}}
    big_tasks.DROPS.write_text(json.dumps({k: d[k] for k in sorted(d) if k in TASKS}, indent=0) + "\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--drops"]:
        for n in sys.argv[2:] or TASKS:
            find_drops(n)
