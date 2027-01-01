"""The whole suite, one process per test file, several at a time, the slowest first; files that measure time run alone at the end.
    python3 tests/run_all.py [-j N] [name ...]      a name selects the files that contain it
Exit code 1 when a file fails. Logs and the times that order the next run: tests/__pycache__/run_all/."""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "__pycache__" / "run_all"
ALONE = {"test_reaper_gate", "test_reaper_hooks", "test_reaper_audit", "test_reaper_budget", "test_reaper_memory", "test_reaper_release"}  # they check milliseconds, which other work on the machine changes


def run(name):
    t0 = time.monotonic()
    with open(OUT / (name + ".log"), "w") as f:
        rc = subprocess.run([sys.executable, "-m", "unittest", name], cwd=HERE, stdout=f, stderr=f, stdin=subprocess.DEVNULL,
                            env={**os.environ, "PYTHONPATH": "%s%s%s" % (HERE.parent, os.pathsep, HERE), "HARNESS_NO_KEYCHAIN": "1"}).returncode
    return name, rc, round(time.monotonic() - t0, 1)


def main():
    a = argparse.ArgumentParser()
    a.add_argument("-j", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    a.add_argument("names", nargs="*")
    a = a.parse_args()
    signal.signal(signal.SIGINT, signal.default_int_handler)  # `&` and nohup make a program ignore these, and the tests that send them
    signal.signal(signal.SIGHUP, signal.SIG_DFL)  # would inherit that
    if subprocess.run(["python3", "-m", "pytest", "--version"], capture_output=True).returncode:  # the finish-check tests call it so
        print("pytest is missing for `python3` (python3 -m pip install pytest): test_reaper_checks, test_reaper_gate and test_reaper_matrix will fail", flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    times = OUT / "times.json"
    try:
        took = json.loads(times.read_text())
    except (OSError, ValueError):
        took = {}
    names = [p.stem for p in HERE.glob("test_*.py") if not a.names or any(n in p.stem for n in a.names)]
    names.sort(key=lambda n: -took.get(n, 1e9))  # a long file started last would be waited for by itself
    t0, bad = time.monotonic(), []

    def note(r):
        name, rc, s = r
        took[name] = s
        if rc:
            bad.append(name)
            print("FAILED %s (%.0f s): %s" % (name, s, OUT / (name + ".log")), flush=True)
            if os.environ.get("CI"):  # the log is gone with the machine
                print((OUT / (name + ".log")).read_text(errors="replace")[-12000:], flush=True)
    with ThreadPoolExecutor(a.j) as pool:
        for r in pool.map(run, [n for n in names if n not in ALONE]):
            note(r)
    for n in names:
        if n in ALONE:
            note(run(n))
    times.write_text(json.dumps(took))
    print("%d files, %d failed, %.0f s" % (len(names), len(bad), time.monotonic() - t0))
    return bool(bad) or not names


if __name__ == "__main__":
    sys.exit(main())
