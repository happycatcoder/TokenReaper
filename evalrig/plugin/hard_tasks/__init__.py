"""One module per task of live_hard (hard_*.py), each with `T = Task(...)`. Only `files` reaches the work folder.

Task(name, field, prompt, files, ref, careless) is spec_tasks.Task; `ref` overlays `files`, `careless` is
[(check it must fail, path, text in ref, what a careless solver writes)], `@T.check("sentence")` adds a hidden check.
Also set on each T: `kind` ("maintenance" or "extension"), `ref2` (a second reference in another style, overlaying
`files`) and `silent` (maintenance only: checks of the behaviours broken without a symptom that names them)."""
from ..spec_tasks import Task  # noqa: F401
