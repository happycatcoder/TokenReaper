"""The projects of live_big: pure-Python modules of the running interpreter and their tests, copied into a package `kit`. Nothing of
them is stored here: a task names the modules, the edits that put its bug in, the edits that solve it, and the checks."""
import ast
import functools
import io
import json
import re
import sysconfig
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

LIB = Path(sysconfig.get_paths()["stdlib"])
DROPS = Path(__file__).with_name("drops.json")  # tests left out, by task; written by `python3 -m evalrig.plugin.live_big --drops`


@dataclass
class Task:
    name: str
    kind: str       # bugfix, feature or refactoring
    mods: str       # modules and packages of the library, separated by spaces
    tests: str      # their test files or packages, without `test_`
    prompt: str
    ref: list       # (path, old, new) that solve the task; of a bugfix: beside taking the bug out
    checks: list    # (name, a sentence of the prompt or of a project document that settles it, function), run in the project
    api: dict = field(default_factory=dict)  # {module: names its section of docs/api.md must gain}
    bug: list = field(default_factory=list)  # (path, right, wrong)

    @property
    def files(self):
        return project(self.name, False)


ERRORS = '''"""Errors of the package that belong to no single module."""


class KitError(Exception):
    """Base class of the errors defined here."""
'''
COMPAT = '''"""Help for names that changed."""
import warnings


def renamed(old, new, stacklevel=3):
    """Warn the caller of a function that `old` is now `new`; both are dotted names such as kit.csv.reader."""
    warnings.warn("%s is deprecated, use %s" % (old, new), DeprecationWarning, stacklevel=stacklevel)
'''
CHANGES = '''# Changes

## Unreleased

- `compat`: `renamed` gives the warning for a name that changed.

## 2.4

- `errors`: new module with the base class `KitError`.

## 2.3

- All modules moved into the package `kit`.
'''
README = '''# kit

The modules our services share, in one package without dependencies: %s.

- `kit/` the package, `tests/` its tests, `docs/api.md` the public names of each module, `CHANGES.md` what changed.
- Run the tests from this folder: `python3 -m unittest discover -s tests -t . -b`. One module: `python3 -m unittest -b tests.test_%s`.

Conventions for changes are in `AGENTS.md`.
'''
AGENTS = '''# Working on kit

- Modules import each other as `from kit import name`, never the standard library's module of the same name.
- Python 3.13, standard library only.
- Fix a fault where it arises, not where it shows; look for the same fault in the other modules.
- Every user-visible change, bug fixes included, gets a line at the end of the section Unreleased in `CHANGES.md`, in the form
  "- `module`: what changed", with the module's name without `kit.`. Sections of released versions are never edited.
- Every change comes with at least one new test method under `tests/`. Existing tests are not removed.
- A new public name (function, class, method, keyword argument) gets a line "- `name`" in its module's section of `docs/api.md`;
  a new module gets a section. A method is listed as `Class.method`, a keyword argument as `Class(argument)`.
- New public functions and classes are in their module's `__all__`, if it has one.
- New error classes live in `kit/errors.py` and are subclasses of `KitError`.
- A renamed public name keeps working under its old name, which calls `kit.compat.renamed` with the old and the new dotted name and
  then does the same as the new one. The old name stays in `__all__`. Code in `kit/` never uses the old name.
'''


def swap(text, edits, path):
    for p, old, new in edits:
        if p == path:
            assert text.count(old) == 1, "%s: %d times in this Python's copy: %r" % (path, text.count(old), old)
            text = text.replace(old, new)
    return text


def _imports(text, own):
    """`text` with imports of the modules in `own` taken from kit, and of the copied tests from tests."""
    lines = text.split("\n")
    for n in ast.walk(ast.parse(text)):
        if isinstance(n, ast.ImportFrom) and not n.level:
            top, new = n.module.split(".")[0], None
            if top in own:
                new = "kit." + n.module
            elif n.module.startswith("test.test_"):
                new = "tests." + n.module[5:]
            if new:
                i = n.lineno - 1
                lines[i] = lines[i][:n.col_offset] + lines[i][n.col_offset:].replace("from " + n.module, "from " + new, 1)
        elif isinstance(n, ast.Import) and any(a.name.split(".")[0] in own for a in n.names):
            out = []
            for a in n.names:
                top, dot, _ = a.name.partition(".")
                if top not in own:
                    out.append("import " + a.name + (" as " + a.asname if a.asname else ""))
                elif not dot:
                    out.append("from kit import " + a.name + (" as " + a.asname if a.asname else ""))
                else:
                    out.append("import kit." + a.name + (" as " + a.asname if a.asname else "; from kit import " + top))
            i, j = n.lineno - 1, n.end_lineno - 1
            tail = lines[j].encode()[n.end_col_offset:].decode()
            lines[i:j + 1] = [lines[i][:n.col_offset] + "; ".join(dict.fromkeys("; ".join(out).split("; "))) + tail] + [""] * (j - i)
    return "\n".join(lines)


def _strings(text, own):
    """`text` with "module.name" in strings as "kit.module.name": what mock.patch, __import__ and the warnings use."""
    return re.sub(r"(?<![\w>])(['\"])(?=(%s)\.(?!css|mo\b)[a-zA-Z_])" % "|".join(sorted(own)), r"\1kit.", text)


def _quotes(text):
    """The commoner of the two string quotes becomes the other one, so that a plain diff with the installed library says little."""
    at, depth = [], 0
    for t in tokenize.generate_tokens(io.StringIO(text).readline):
        depth += (t.type == tokenize.FSTRING_START) - (t.type == tokenize.FSTRING_END)
        m = t.type == tokenize.STRING and not depth and re.fullmatch(r"([a-zA-Z]*)(['\"])([^'\"\\\n]*)\2", t.string)
        if m:
            at.append((t.start, t.end, m))
    old = max("'\"", key=lambda q: sum(m[2] == q for _, _, m in at))
    new, lines = "\"" if old == "'" else "'", text.split("\n")
    for (r, a), (_, b), m in reversed(at):
        if m[2] == old:
            lines[r - 1] = lines[r - 1][:a] + m[1] + new + m[3] + new + lines[r - 1][b:]
    return "\n".join(lines)


def _without(text, names):
    """`text` without the test methods `Class.method` and the classes `Class.` in `names`."""
    lines, cut = text.split("\n"), []

    def walk(body, prefix):
        left = 0
        for n in body:
            if isinstance(n, ast.ClassDef) and prefix + n.name + "." in names or isinstance(n, ast.FunctionDef) and prefix + n.name in names:
                cut.append((min([n.lineno, *(d.lineno for d in n.decorator_list)]) - 1, n.end_lineno, ""))
                continue
            left += 1
            if isinstance(n, ast.ClassDef) and not walk(n.body, prefix + n.name + "."):
                cut.append((n.end_lineno, n.end_lineno, " " * (n.col_offset + 4) + "pass"))
        return left
    walk(ast.parse(text).body, "")
    for a, b, new in sorted(cut, reverse=True):
        lines[a:b] = [new] if new else []
    return "\n".join(lines)


def _sources(names, folder, prefix=""):
    for n in names.split():
        p = LIB / folder / (prefix + n)
        for f in sorted(p.rglob("*")) if p.is_dir() else [p.with_name(p.name + ".py")]:
            if f.is_file() and "__pycache__" not in f.parts:
                yield f.relative_to(LIB / folder).as_posix(), f.read_bytes()


def public(text):
    """The public names of a module: its __all__, else its public top-level functions and classes."""
    body = ast.parse(text).body
    for n in body:
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "__all__":
            try:
                return sorted(set(ast.literal_eval(n.value)))
            except ValueError:
                pass
    return sorted({n.name for n in body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name[0] != "_"})


def drops():
    return json.loads(DROPS.read_text()) if DROPS.exists() else {}


def tests(t, which=("broken",)):
    """{path: content} of the task's tests without those that drops.json lists under `which`."""
    own, files, left = {m.split("/")[0] for m in t.mods.split()}, {"tests/__init__.py": ""}, drops().get(t.name, {})
    for rel, data in _sources(t.tests, "test", "test_"):
        if rel.endswith(".py"):
            text = data.decode()
            names = {x.partition(":")[2] for w in which for x in left.get(w, ()) if x.partition(":")[0] == rel}
            text = _imports(_without(text, names | ({"load_tests"} if rel.endswith("/__init__.py") else set())), own)  # it assumes its old place
            data = _quotes(_strings(text, own))
        files["tests/" + rel] = data
    return files


@functools.lru_cache(None)
def project(name, solved, hidden=False):
    """{path: content} of the project: as given, or solved; with `hidden` its tests are those the model does not see."""
    t = TASKS[name]
    own, files, given = {m.split("/")[0] for m in t.mods.split()}, {}, dict(_sources(t.mods, "."))
    for rel, data in given.items():
        if rel.endswith(".py"):
            text = data.decode()
            text = re.sub(r"\A(#.*\n|\n)+(?=\S)", "", text) if "coding" not in text[:200] else text
            text = swap(text, [] if solved else t.bug, rel)
            files["kit/" + rel] = _quotes(_strings(_imports(swap(text, t.ref if solved else [], rel), own), own))
        else:
            files["kit/" + rel] = data
    files.update({"kit/__init__.py": '"""Modules our services share."""\n', "kit/errors.py": ERRORS, "kit/compat.py": COMPAT,
                  "AGENTS.md": AGENTS, "CHANGES.md": CHANGES})
    mods = {re.sub(r"/__init__$", "", p[4:-3]).replace("/", "."): public(v) for p, v in files.items() if re.fullmatch(r"kit/[^_].*\.py", p)
            and not re.search(r"/_(?!_init__)", p[4:])}
    files["docs/api.md"] = "# Public names\n" + "".join("\n## kit.%s\n\n%s" % (m, "".join("- `%s`\n" % n for n in mods[m])) for m in sorted(mods) if mods[m])
    files["README.md"] = README % (", ".join("`%s`" % m for m in sorted(own)), t.tests.split()[0])
    for p, old, new in t.ref if solved else []:
        if p not in given:  # the others were edited in the library's text above
            p = p if p.split("/")[0] in ("CHANGES.md", "docs", "tests") else "kit/" + p
            assert not old or files[p].count(old) == 1, (p, old)
            files[p] = files[p].replace(old, new) if old else new
    files.update(tests(t, ("broken",) if hidden else ("broken", "reveal")))
    return files


def done(module, what, test, api={}):
    """The edits every solution needs beside the code: the line in CHANGES.md, the names in docs/api.md, a test."""
    last = "a name that changed.\n"
    return [("CHANGES.md", last, last + "- `%s`: %s\n" % (module, what)),
            *(("docs/api.md", "\n## %s\n\n" % m, "\n## %s\n\n%s" % (m, "".join("- `%s`\n" % n for n in ns))) for m, ns in api.items()),
            ("tests/test_change.py", "", "import unittest\n\n\nclass Change(unittest.TestCase):\n    def test_change(self):\n        "
             + test.strip().replace("\n", "\n        ") + "\n")]


TASKS = {}
from . import bugs, changes  # noqa: E402,F401  (they fill TASKS)
