"""Every live_hard task, proved: both references pass all hidden checks, the given project fails where it should, a careless
variant fails exactly the check it forgets, and every check quotes a sentence the model was given.
HARD_ONLY=hard_x,hard_y limits the run to those tasks."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from evalrig.plugin import live_hard as hard, live_spec as spec

ONLY = os.environ.get("HARD_ONLY")
TASKS = {n: t for n, t in hard.TASKS.items() if not ONLY or n in ONLY.split(",")}


def graded(name, *layers):
    with tempfile.TemporaryDirectory() as t:
        for files in layers:
            spec.write(Path(t), files)
        return spec.grade(name, t, "live_hard")


def docs(t):
    return [v for k, v in t.files.items() if k.startswith("docs/") or k == "README.md"]


class LiveHard(unittest.TestCase):
    def test_ten_tasks_in_new_fields(self):
        if ONLY:
            self.skipTest("subset")
        self.assertEqual(len(hard.TASKS), 10)
        self.assertEqual(len({t.field for t in [*hard.TASKS.values(), *spec.TASKS.values()]}), 22)
        self.assertEqual(sorted(t.kind for t in hard.TASKS.values()), ["extension"] * 4 + ["maintenance"] * 6)

    def test_both_references_pass_every_check(self):
        for n, t in TASKS.items():
            for label, ref in (("ref", t.ref), ("ref2", t.ref2)):
                with self.subTest("%s %s" % (n, label)):
                    self.assertEqual(graded(n, t.files, ref).failed, [])
            with self.subTest(n + " differ"):
                self.assertNotEqual(t.ref, t.ref2)

    def test_given_project_fails_where_it_should(self):
        for n, t in TASKS.items():
            with self.subTest(n):
                failed = set(graded(n, t.files).failed)
                if t.kind == "maintenance":
                    self.assertTrue(2 <= len(t.silent) <= 3, t.silent)
                    self.assertLessEqual(set(t.silent), failed)
                    self.assertTrue(len(t.silent) + 3 <= len(failed) <= len(t.checks) // 2, sorted(failed))
                else:
                    self.assertTrue(len(t.checks) // 4 <= len(failed) < len(t.checks), sorted(failed))

    def test_careless_variant_fails_exactly_its_check(self):
        for n, t in TASKS.items():
            self.assertGreaterEqual(len(t.careless), 5, n)
            if t.kind == "maintenance":
                self.assertLessEqual(set(t.silent), {c[0] for c in t.careless}, n)
            for check, path, right, wrong in t.careless:
                with self.subTest("%s %s" % (n, check)):
                    text = {**t.files, **t.ref}[path]
                    self.assertEqual(text.count(right), 1)
                    self.assertEqual(graded(n, t.files, t.ref, {path: text.replace(right, wrong)}).failed, [check])

    def test_every_check_quotes_the_task(self):
        for n, t in TASKS.items():
            said = " ".join(" ".join([t.prompt, *t.files.values()]).split())
            names = [c for c, _, _ in t.checks]
            self.assertEqual(len(names), len(set(names)), n)
            for check, quote, _ in t.checks:
                with self.subTest("%s %s" % (n, check)):
                    self.assertIn(" ".join(quote.split()), said)

    def test_shape(self):
        for n, t in TASKS.items():
            with self.subTest(n):
                self.assertEqual(n, t.name)
                if t.kind == "maintenance":
                    self.assertTrue(12 <= len(t.files) <= 20, len(t.files))
                    self.assertTrue(1 <= len(docs(t)) <= 2, len(docs(t)))
                    self.assertTrue(25 <= len(t.checks) <= 40, len(t.checks))
                    self.assertTrue(set(t.ref) <= set(t.files))
                else:
                    self.assertTrue(2 <= len(docs(t)) <= 3, len(docs(t)))
                    self.assertTrue(30 <= len(t.checks) <= 45, len(t.checks))

    def test_visible_tests_pass(self):
        for n, t in TASKS.items():
            for label, ref in (("given", {}), ("ref", t.ref), ("ref2", t.ref2)):
                with self.subTest("%s %s" % (n, label)), tempfile.TemporaryDirectory() as d:
                    spec.write(Path(d), t.files)
                    spec.write(Path(d), ref)
                    p = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"], cwd=d,
                                       capture_output=True, text=True, timeout=5, env={"PATH": os.environ["PATH"]})
                    self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
