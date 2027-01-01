"""Every live_big task, proved: the given project fails its grade while its own tests pass, the reference passes everything, a bug
repaired in only one of its files still fails, every check quotes the task, and a second build gives the same files.
BIG_ONLY=big_x,big_y limits the run to those tasks."""
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from evalrig.plugin import big_tasks, live_big as big, live_onoff, live_spec

ONLY = os.environ.get("BIG_ONLY")
NAMES = [n for n in big.TASKS if not ONLY or n in ONLY.split(",")]
READY = sys.version_info[:3] == (3, 13, 2) and (big_tasks.LIB / "test/test_argparse.py").exists()


def digest():
    h = hashlib.sha256()
    for n in NAMES:
        for p, x in big.TASKS[n].files.items():
            h.update(p.encode() + b"\0" + (x.encode() if isinstance(x, str) else x) + b"\0")
    return h.hexdigest()


def prove(name):
    """(failed checks of the given project, its failing tests, how many it has, failed checks of the reference, of half repairs)"""
    t = big.TASKS[name]
    given, solved = t.files, big_tasks.project(name, True)
    with tempfile.TemporaryDirectory(prefix="big") as tmp:
        tmp = Path(tmp).resolve()
        big.write(tmp / "given/w", given)
        big.write(tmp / "solved", solved)
        rows = big.run_tests(tmp / "given/w")
        half = {}
        for p in {"kit/" + b[0] for b in t.bug} if len({b[0] for b in t.bug}) > 1 else ():
            d = tmp / ("half%d" % len(half))
            big.write(d, {**solved, p: given[p]})
            half[p] = live_spec.grade(name, d, "live_big").failed
        return big.grade(name, tmp / "given/w").failed, [i for i, r in rows.items() if r["bad"]], len(rows), big.grade(name, tmp / "solved").failed, half


@unittest.skipUnless(READY, "the tasks are made from the source of Python 3.13.2 with its test package; a later one gives other files")
class LiveBig(unittest.TestCase):
    def test_proof(self):
        with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
            for n, (failed, broken, count, ref, half) in zip(NAMES, pool.map(prove, NAMES)):
                t = big.TASKS[n]
                with self.subTest(n):
                    self.assertEqual(broken, [], "visible tests")
                    self.assertGreater(count, 100)
                    self.assertEqual(ref, [], "reference")
                    self.assertTrue({c for c, _, _ in t.checks} & set(failed), "the asked behaviour is not there yet")
                    self.assertIn("a new test", failed)
                    for p, still in half.items():
                        self.assertTrue(still, "only %s left broken" % p)

    def test_shape(self):
        if ONLY:
            self.skipTest("subset")
        kinds = [t.kind for t in big.TASKS.values()]
        self.assertEqual([kinds.count(k) for k in ("bugfix", "feature", "refactoring")], [7, 3, 2])
        sizes = [sum(len(x) for p, x in t.files.items() if p.endswith(".py")) for t in big.TASKS.values()]
        self.assertTrue(all(100_000 <= s <= 1_500_000 for s in sizes), sizes)
        self.assertEqual([sum(a <= s < b for s in sizes) for a, b in ((0, 300_000), (300_000, 800_000), (800_000, 9e9))], [4, 5, 3], sizes)
        self.assertGreaterEqual(sum(len({b[0] for b in t.bug}) > 1 for t in big.TASKS.values()), 3)
        self.assertLessEqual(set(big.TASKS), set(live_onoff.TASKS))

    def test_every_check_quotes_the_task(self):
        for n in NAMES:
            t = big.TASKS[n]
            said = " ".join(" ".join([t.prompt, *(x for p, x in t.files.items() if isinstance(x, str) and not p.startswith("tests/"))]).split())
            self.assertEqual(len(t.checks), len({c for c, _, _ in t.checks}), n)
            for check, quote, _ in t.checks:
                with self.subTest("%s %s" % (n, check)):
                    self.assertIn(" ".join(quote.split()), said)

    def test_same_project_twice(self):
        code = "import sys; sys.path[:0] = %r; import test_live_big; print(test_live_big.digest())" % [str(live_spec.ROOT), str(Path(__file__).parent)]
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": "7"})
        self.assertEqual(p.stdout.strip(), digest(), p.stderr[-500:])


if __name__ == "__main__":
    unittest.main()
