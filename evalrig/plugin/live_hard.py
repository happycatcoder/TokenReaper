"""Ten harder tasks than live_spec: six maintenance jobs where documented behaviours drifted without a symptom, and four new
features that the project's existing rules also govern. Graded like live_spec; tests/test_live_hard.py proves them."""
import importlib
from pathlib import Path

from . import live_spec

NAMES = sorted(p.stem for p in (Path(__file__).parent / "hard_tasks").glob("hard_*.py"))
TASKS = {n: importlib.import_module(".hard_tasks." + n, __package__).T for n in NAMES}
live_spec.register(TASKS, "live_hard")
