"""Every live_spec task, proved: the reference passes all hidden checks, the given project fails, a careless variant of the
reference fails exactly the check it forgets, and every check quotes a sentence the model was given."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from evalrig.plugin import live_spec as spec



def graded(name, *layers):
    with tempfile.TemporaryDirectory() as t:
        for files in layers:
            spec.write(Path(t), files)
        return spec.grade(name, t)


def visible(name, *layers):
    with tempfile.TemporaryDirectory() as t:
        for files in layers:
            spec.write(Path(t), files)
        return subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"], cwd=t,
                              capture_output=True, text=True, timeout=5, env={"PATH": os.environ["PATH"]})


class LiveSpec(unittest.TestCase):
    def test_reference_passes_every_check(self):
        for n, t in spec.TASKS.items():
            with self.subTest(n):
                self.assertEqual(graded(n, t.files, t.ref).failed, [])

    def test_given_project_fails(self):
        for n, t in spec.TASKS.items():
            with self.subTest(n):
                r = graded(n, t.files)
                self.assertGreaterEqual(len(r.failed), r.total // 2 if n.startswith("spec") else 6, r.failed)

    def test_careless_variant_fails_exactly_its_check(self):
        for n, t in spec.TASKS.items():
            for check, path, right, wrong in t.careless:
                with self.subTest("%s %s" % (n, check)):
                    text = {**t.files, **t.ref}[path]
                    self.assertEqual(text.count(right), 1)
                    self.assertEqual(graded(n, t.files, t.ref, {path: text.replace(right, wrong)}).failed, [check])

    def test_every_check_quotes_the_task(self):
        for n, t in spec.TASKS.items():
            said = " ".join(" ".join([t.prompt, *t.files.values()]).split())
            names = [c for c, _, _ in t.checks]
            self.assertEqual(len(names), len(set(names)), n)
            for check, quote, _ in t.checks:
                with self.subTest("%s %s" % (n, check)):
                    self.assertIn(" ".join(quote.split()), said)

    def test_shape(self):
        self.assertEqual(len({t.field for t in spec.TASKS.values()}), 12)
        for n, t in spec.TASKS.items():
            with self.subTest(n):
                if n.startswith("spec"):
                    docs = [v for k, v in t.files.items() if k.startswith("docs/") and k.endswith(".md")]
                    self.assertTrue(docs and all(60 <= len(d.splitlines()) <= 200 for d in docs), [len(d.splitlines()) for d in docs])
                    self.assertTrue(12 <= len(t.checks) <= 25, len(t.checks))
                else:
                    self.assertTrue(6 <= len(t.files) <= 15, len(t.files))
                self.assertTrue(set(t.ref) <= set(t.files))

    def test_visible_tests_pass_with_the_reference(self):
        for n, t in spec.TASKS.items():
            with self.subTest(n):
                p = visible(n, t.files, t.ref)
                self.assertEqual(p.returncode, 0, p.stderr)

    def test_registered_and_nothing_hidden_in_the_work_folder(self):
        with tempfile.TemporaryDirectory() as t:
            build, holds = spec.base.TASKS["spec_lab"]
            self.assertIn("docs/plate_analysis.md", build(Path(t)))
            got = {p.relative_to(t).as_posix() for p in Path(t).rglob("*") if p.is_file()}
            self.assertEqual(got, set(spec.TASKS["spec_lab"].files))
            self.assertFalse(holds(Path(t), ""))


if __name__ == "__main__":
    unittest.main()
