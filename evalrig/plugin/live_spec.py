"""Twelve small coding tasks that careless work fails: six written against specification files, six multi-cause repairs. Each grader
runs its table of hidden checks in a process of its own, outside the work folder, so a run's row gives passed checks out of all.
The tasks, checks and reference solutions are in spec_tasks/; tests/test_live_spec.py proves them."""
import importlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from . import live_onoff as base

NAMES = ("spec_billing", "spec_lab", "spec_clinic", "spec_grades", "spec_energy", "spec_access",
         "repair_tiles", "repair_stock", "repair_audio", "repair_parcels", "repair_layout", "repair_sensor")
TASKS = {n: importlib.import_module(".spec_tasks." + n, __package__).T for n in NAMES}
ROOT = Path(__file__).resolve().parents[2]


class Result:
    """True when no check failed; live_codex puts `failed` and `total` in the row."""

    def __init__(self, failed, total):
        self.failed, self.total = failed, total

    def __bool__(self):
        return not self.failed


def write(d, files):
    for rel, text in files.items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(text, encoding="utf-8")


def grade(t, d, module="live_spec"):
    """Run the checks of task `t` (a key of `module`.TASKS) against the project in `d`."""
    checks = [n for n, _, _ in importlib.import_module("." + module, __package__).TASKS[t].checks]
    code = "import sys; sys.path.append(%r); from evalrig.plugin import %s as m, live_spec; live_spec.child(m.TASKS[%r], %r)" % (
        str(ROOT), module, t, str(Path(d).resolve()))
    try:
        p = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
        failed = json.loads(p.stdout.splitlines()[-1])
    except (subprocess.TimeoutExpired, IndexError, ValueError):
        failed = checks
    return Result(failed, len(checks))


def _alarm(*_):
    raise TimeoutError


def child(task, d):
    """In the grading process: run each check against the code in `d`."""
    sys.path.insert(0, d)
    os.chdir(d)  # a correct solution may open its data files relative to the project
    signal.signal(signal.SIGALRM, _alarm)
    failed = []
    for check, _, f in task.checks:
        signal.alarm(5)
        try:
            f()
        except BaseException:  # a SystemExit in the solution is a failed check too
            failed.append(check)
        finally:
            signal.alarm(0)
    print("\n" + json.dumps(failed))


def register(tasks, module):
    """Put `tasks` in live_onoff.TASKS, graded by their checks."""
    def one(t):
        def build(d):
            write(d, t.files)
            return t.prompt
        return build, lambda d, reply: grade(t.name, d, module)
    base.TASKS.update({n: one(t) for n, t in tasks.items()})


register(TASKS, "live_spec")
