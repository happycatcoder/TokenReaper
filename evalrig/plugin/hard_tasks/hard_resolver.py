from . import Task

README = r'''# depot

A small dependency resolver for in-house packages. Given a project's requirements and a package index it picks one
version of every package needed, and records the choice in a lock file.

## Interface

- `depot.resolver.resolve(manifest, index, lock=None)` returns `{name: version}`. `lock` is `{name: version}`.
- `depot.commands.install(root, index, update=())` reads `root/project.json` and `root/depot.lock` (if there is one),
  resolves, writes `root/depot.lock` and returns the solution.
- `depot.report.outdated(lock, index)` returns a list of `(name, locked, latest)` tuples.
- `depot.version.compare(a, b)` returns -1, 0 or 1. `depot.constraint.matches(version, constraint)` returns a bool; it
  answers only the arithmetic question, without the rules on pre-releases and yanked releases.
- `depot.errors.ResolutionError` is raised when there is no solution.

A manifest is `{"requires": {...}, "overrides": {...}}`, both optional, mapping a requirement to a constraint.
An index maps a package name to a list of releases, in any order:
`{"version": "1.0.0", "sha": "ab12", "requires": {...}, "extras": {"tls": {...}}, "yanked": false}`
(everything but `version` and `sha` is optional). See `examples/` and `docs/rules.md`.
'''

RULES = r'''# Rules

## Versions

- A version is `MAJOR.MINOR.PATCH`, optionally followed by `-PRERELEASE` and then `+BUILD`; anything else raises
  `ValueError`.
- `MAJOR`, `MINOR` and `PATCH` are compared as numbers.
- A pre-release sorts before its release.
- Pre-release identifiers, separated by dots, are compared one by one, numeric ones as numbers.
- A numeric identifier sorts below an alphanumeric one.
- When one pre-release is the start of another, the shorter one sorts first.
- Build metadata is ignored when versions are compared.

## Constraints

- A constraint is a comma separated list of clauses, and a version must satisfy every clause.
- The clauses are `==V`, `!=V`, `>=V`, `<=V`, `>V`, `<V`, `^V` and `~V`.
- Components missing from the version in a clause count as 0.
- `^1.2.3` means at least 1.2.3 and below 2.0.0.
- When the major number is 0, `^` keeps the minor number: `^0.2.3` is below 0.3.0.
- When major and minor are both 0, `^` keeps the patch number: `^0.0.3` is below 0.0.4.
- So `^0` and `^0.0`, padded to 0.0.0, are below 0.0.1.
- `~1.2.3` means at least 1.2.3 and below 1.3.0.
- `*` allows any version.

## Names

- Package names ignore case, and `_` and `-` are the same; results and lock files use lower case with `-`.

## Choosing versions

- The solver always decides next the alphabetically first package that is required and not yet decided.
- It tries that package's releases from the highest version to the lowest and takes the first that satisfies every
  constraint on the package known at that moment.
- If a choice leads to a dead end, the solver goes back and tries the next release.
- Only the releases finally chosen matter: requirements of a release that was given up are forgotten.
- Packages may require each other in a cycle.
- A package that is not in the index has no releases.
- `resolve` raises `ResolutionError` when no choice of releases satisfies everything.

## Extras

- A requirement written `name[tls,http]` also brings in the chosen release's requirements for those extras.
- Extras asked for by different requirers of one package are combined.

## Overrides

- An override replaces every constraint on its package, whether it comes from the project or from a release.
- An override for a package that nothing requires has no effect.

## Pre-releases

- A pre-release is chosen only if a clause on that package names a pre-release with the same `MAJOR.MINOR.PATCH`;
  it must still satisfy every constraint.
- A clause with any operator, `!=` and `<` included, counts as naming it.

## Yanked releases

- A yanked release is not chosen, with two exceptions.
- It may be chosen if a clause on the package pins that very version with `==`.
- It may also be chosen if it is the version in the lock file.

## Lock file

- `depot.lock` has one line per chosen package, `name==version sha`, sorted by name, each ending in a newline.
- A locked version is tried before every other release, as long as it satisfies the constraints.
- A locked version that no longer satisfies them is replaced.
- Packages that are no longer needed leave the lock file.
- `update=[names]` ignores the locked versions of those packages only.
- A failed install leaves the lock file as it was.

## Outdated report

- `outdated` lists, sorted by name, each locked package whose locked version is lower than its latest release.
- The latest release is the highest one that is neither yanked nor a pre-release.
'''

ERRORS = r'''class ResolutionError(Exception):
    """No set of releases satisfies the requirements."""
'''

NAMES = r'''"""Package names."""


def normalize(name):
    return name.strip().lower().replace("_", "-")


def split(requirement):
    """"name[a,b]" -> ("name", {"a", "b"})."""
    name, _, rest = requirement.partition("[")
    return normalize(name), {e.strip() for e in rest.rstrip("]").split(",") if e.strip()}
'''

VERSION = r'''"""Version numbers."""
import re

PATTERN = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?\Z")


def parse(text):
    """((major, minor, patch), [pre-release identifiers])."""
    found = PATTERN.match(text)
    if not found:
        raise ValueError("not a version: %r" % (text,))
    core = tuple(int(x) for x in found.group(1, 2, 3))
    return core, found.group(4).split(".") if found.group(4) else []


def key(text):
    core, pre = parse(text)
    if not pre:
        return core, 1, ()
    return core, 0, tuple((0, int(p)) if p.isdigit() else (1, p) for p in pre)


def is_pre(text):
    return bool(parse(text)[1])


def compare(a, b):
    a, b = key(a), key(b)
    return (a > b) - (a < b)
'''

CONSTRAINT = r'''"""Constraint clauses."""
import re

from .version import compare, parse

CLAUSE = re.compile(r"\s*(==|!=|>=|<=|>|<|\^|~)\s*(\S+)\s*\Z")


def pad(text):
    """"1.2" -> "1.2.0"."""
    cut = len(re.match(r"[0-9.]*", text).group())
    parts = text[:cut].split(".")
    return ".".join(parts + ["0"] * (3 - len(parts))) + text[cut:]


def clauses(spec):
    out = []
    for piece in spec.split(","):
        if piece.strip() in ("", "*"):
            continue
        found = CLAUSE.match(piece)
        if not found:
            raise ValueError("bad constraint: %r" % (spec,))
        out.append((found.group(1), pad(found.group(2))))
    return out


def ceiling(op, bound):
    """The first version that ^ and ~ no longer allow."""
    major, minor, patch = parse(bound)[0]
    if op == "~":
        upper = (major, minor + 1, 0)
    elif major:
        upper = (major + 1, 0, 0)
    else:
        upper = (0, minor + 1, 0)
    return "%d.%d.%d" % upper


def holds(version, op, bound):
    if op in ("^", "~"):
        return compare(version, bound) >= 0 and compare(version, ceiling(op, bound)) < 0
    c = compare(version, bound)
    return {"==": c == 0, "!=": c != 0, ">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0}[op]


def matches(version, spec):
    return all(holds(version, op, bound) for op, bound in clauses(spec))
'''

CEILING_DRIFT = '''    else:
        upper = (0, minor + 1, 0)
    return'''
CEILING_RIGHT = '''    elif minor:
        upper = (0, minor + 1, 0)
    else:
        upper = (0, 0, patch + 1)
    return'''

INDEX = r'''"""The package index."""
from collections import namedtuple

from .names import normalize

Release = namedtuple("Release", "version sha requires extras yanked")


class Index:
    def __init__(self, data):
        self.packages = {}
        for name, entries in data.items():
            self.packages[normalize(name)] = [
                Release(e["version"], e["sha"], e.get("requires", {}), e.get("extras", {}), e.get("yanked", False))
                for e in entries]

    def releases(self, name):
        return self.packages.get(name, [])

    def sha(self, name, version):
        return next(r.sha for r in self.releases(name) if r.version == version)
'''

MANIFEST = r'''"""Requirement tables, from the project and from releases."""
from .names import normalize, split


def overrides(manifest):
    return {normalize(n): spec for n, spec in manifest.get("overrides", {}).items()}


def effective(name, spec, forced):
    """What a requirement on `name` really asks for."""
    if name in forced:
        # an override narrows what the requirer asked for
        return spec + "," + forced[name]
    return spec


def requirements(table, forced):
    """[(name, extras, constraint)] for one requirement table."""
    out = []
    for requirement, spec in table.items():
        name, extras = split(requirement)
        out.append((name, extras, effective(name, spec, forced)))
    return out
'''

OVERRIDE_DRIFT = '''        # an override narrows what the requirer asked for
        return spec + "," + forced[name]'''
OVERRIDE_RIGHT = '''        return forced[name]'''

CANDIDATES = r'''"""Which releases of one package may be tried, best first."""
from .constraint import clauses, matches
from .version import compare, is_pre


def pinned(version, specs):
    return any(op == "==" and compare(version, bound) == 0 for s in specs for op, bound in clauses(s))


def candidates(releases, specs, locked=None):
    ok = [r for r in releases if all(matches(r.version, s) for s in specs)]
    ok = [r for r in ok if not r.yanked or r.version == locked or pinned(r.version, specs)]
    stable = [r for r in ok if not is_pre(r.version)]
    # a release candidate is still better than no answer at all
    ok = stable or ok
    ok.sort(key=lambda r: r.version, reverse=True)
    ok.sort(key=lambda r: r.version != locked)  # stable sort: the locked one first
    return ok
'''

CANDIDATES_OK = r'''"""Which releases of one package may be tried, best first."""
from .constraint import clauses, matches
from .version import compare, key, parse


def pinned(version, specs):
    return any(op == "==" and compare(version, bound) == 0 for s in specs for op, bound in clauses(s))


def pre_allowed(version, specs):
    core, pre = parse(version)
    if not pre:
        return True
    named = [parse(bound) for s in specs for _, bound in clauses(s)]
    return any(p and c == core for c, p in named)


def candidates(releases, specs, locked=None):
    ok = [r for r in releases if all(matches(r.version, s) for s in specs)]
    ok = [r for r in ok if not r.yanked or r.version == locked or pinned(r.version, specs)]
    ok = [r for r in ok if pre_allowed(r.version, specs)]
    ok.sort(key=lambda r: key(r.version), reverse=True)
    ok.sort(key=lambda r: r.version != locked)  # stable sort: the locked one first
    return ok
'''

RESOLVER = r'''"""Pick one release of every required package."""
from .candidates import candidates
from .constraint import matches
from .errors import ResolutionError
from .index import Index
from .manifest import overrides, requirements
from .names import normalize


def resolve(manifest, index, lock=None):
    index, forced = Index(index), overrides(manifest)
    lock = {normalize(n): v for n, v in (lock or {}).items()}
    chosen, specs = {}, {}
    queue = requirements(manifest.get("requires", {}), forced)
    while queue:
        # breadth first: the project's own requirements are the most important ones
        name, extras, spec = queue.pop(0)
        specs.setdefault(name, []).append(spec)
        if name not in chosen:
            found = candidates(index.releases(name), specs[name], lock.get(name))
            if not found:
                raise ResolutionError("no release of %s fits" % name)
            chosen[name] = found[0]
            queue += requirements(found[0].requires, forced)
        elif not matches(chosen[name].version, spec):
            raise ResolutionError("conflict on %s" % name)
        for extra in sorted(extras):
            queue += requirements(chosen[name].extras.get(extra, {}), forced)
    return {name: release.version for name, release in chosen.items()}
'''

RESOLVER_OK = r'''"""Pick one release of every required package."""
from .candidates import candidates
from .constraint import matches
from .errors import ResolutionError
from .index import Index
from .manifest import overrides, requirements
from .names import normalize


def demands(root, chosen, forced):
    """{name: [constraints]} asked for by the project and the chosen releases."""
    extras = {}
    while True:
        found = list(root)
        for name, release in chosen.items():
            found += requirements(release.requires, forced)
            for extra in sorted(extras.get(name, ())):
                found += requirements(release.extras.get(extra, {}), forced)
        asked, specs = {}, {}
        for name, wanted, spec in found:
            asked.setdefault(name, set()).update(wanted)
            specs.setdefault(name, []).append(spec)
        if asked == extras:
            return specs
        extras = asked


def resolve(manifest, index, lock=None):
    index, forced = Index(index), overrides(manifest)
    lock = {normalize(n): v for n, v in (lock or {}).items()}
    root = requirements(manifest.get("requires", {}), forced)

    def solve(chosen):
        specs = demands(root, chosen, forced)
        for name, release in chosen.items():
            if not all(matches(release.version, s) for s in specs.get(name, ())):
                return None
        waiting = [n for n in specs if n not in chosen]
        if not waiting:
            return chosen
        name = min(waiting)
        for release in candidates(index.releases(name), specs[name], lock.get(name)):
            done = solve({**chosen, name: release})
            if done is not None:
                return done
        return None

    done = solve({})
    if done is None:
        raise ResolutionError("no solution")
    return {name: release.version for name, release in done.items()}
'''

LOCKFILE = r'''"""Reading and writing depot.lock."""


def dumps(solution, index):
    return "".join("%s==%s %s\n" % (n, v, index.sha(n, v)) for n, v in sorted(solution.items()))


def loads(text):
    out = {}
    for line in text.splitlines():
        if line.strip():
            name, _, version = line.partition("==")
            out[name.strip()] = version.strip()
    return out
'''

REPORT = r'''"""What could be upgraded."""
from .index import Index
from .names import normalize
from .version import compare, is_pre, key


def outdated(lock, index):
    index = Index(index)
    rows = []
    for name, locked in sorted((normalize(n), v) for n, v in lock.items()):
        published = [r.version for r in index.releases(name) if not is_pre(r.version)]
        if not published:
            continue
        latest = max(published, key=key)
        if compare(locked, latest) < 0:
            rows.append((name, locked, latest))
    return rows
'''

COMMANDS = r'''"""Commands working on a project folder."""
import json
from pathlib import Path

from .index import Index
from .lockfile import dumps, loads
from .names import normalize
from .resolver import resolve


def install(root, index, update=()):
    root = Path(root)
    manifest = json.loads((root / "project.json").read_text(encoding="utf-8"))
    path = root / "depot.lock"
    lock = loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    skip = {normalize(n) for n in update}
    solution = resolve(manifest, index, {n: v for n, v in lock.items() if n not in skip})
    path.write_text(dumps(solution, Index(index)), encoding="utf-8")
    return solution
'''

files = {"README.md": README, "docs/rules.md": RULES, "depot/__init__.py": "", "depot/errors.py": ERRORS,
         "depot/names.py": NAMES, "depot/version.py": VERSION, "depot/constraint.py": CONSTRAINT, "depot/index.py": INDEX,
         "depot/manifest.py": MANIFEST, "depot/candidates.py": CANDIDATES, "depot/resolver.py": RESOLVER,
         "depot/lockfile.py": LOCKFILE, "depot/report.py": REPORT, "depot/commands.py": COMMANDS,
         "examples/project.json": '{"requires": {"web": "^1.0.0"}}\n',
         "examples/index.json": '''{"web": [{"version": "1.0.0", "sha": "1a2b", "requires": {"log": ">=1.0"}}],
 "log": [{"version": "1.0.0", "sha": "3c4d"}, {"version": "1.1.0", "sha": "5e6f"}]}
''',
         "tests/test_resolve.py": r'''import unittest

from depot.resolver import resolve

INDEX = {"web": [{"version": "1.0.0", "sha": "a", "requires": {"log": ">=1.0"}}],
         "log": [{"version": "1.0.0", "sha": "b"}, {"version": "1.1.0", "sha": "c"}]}


class T(unittest.TestCase):
    def test_newest_fitting_release(self):
        self.assertEqual(resolve({"requires": {"web": "^1.0.0"}}, INDEX), {"web": "1.0.0", "log": "1.1.0"})
'''}

ref = {
    "depot/constraint.py": CONSTRAINT.replace(CEILING_DRIFT, CEILING_RIGHT),
    "depot/manifest.py": MANIFEST.replace(OVERRIDE_DRIFT, OVERRIDE_RIGHT),
    "depot/candidates.py": CANDIDATES_OK,
    "depot/resolver.py": RESOLVER_OK,
    "depot/lockfile.py": LOCKFILE.replace("out[name.strip()] = version.strip()", "out[name.strip()] = version.split()[0]"),
    "depot/report.py": REPORT.replace("if not is_pre(r.version)]", "if not r.yanked and not is_pre(r.version)]"),
}

# second reference: ordered objects, intervals instead of operators, an explicit stack instead of recursion
ref2 = {
    "depot/version.py": r'''import functools
import re


@functools.total_ordering
class Version:
    def __init__(self, text):
        m = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?", text)
        if m is None or (m[4] and "" in m[4][1:].split(".")):
            raise ValueError(text)
        self.text = text
        self.core = [int(m[1]), int(m[2]), int(m[3])]
        self.pre = m[4][1:].split(".") if m[4] else []

    def __eq__(self, other):
        return self.order(other) == 0

    def __lt__(self, other):
        return self.order(other) < 0

    def order(self, other):
        if self.core != other.core:
            return -1 if self.core < other.core else 1
        if not self.pre or not other.pre:
            return bool(other.pre) - bool(self.pre)
        for a, b in zip(self.pre, other.pre):
            if a.isdigit() and b.isdigit():
                a, b = int(a), int(b)
            elif a.isdigit() != b.isdigit():
                return -1 if a.isdigit() else 1
            if a != b:
                return -1 if a < b else 1
        return (len(self.pre) > len(other.pre)) - (len(self.pre) < len(other.pre))


def compare(a, b):
    return Version(a).order(Version(b))


def is_pre(text):
    return bool(Version(text).pre)


def key(text):
    return Version(text)
''',
    "depot/constraint.py": r'''import re

from .version import Version


def parse(spec):
    """[(operator, Version)]."""
    found = []
    for part in (p.strip() for p in spec.split(",")):
        if part and part != "*":
            m = re.match(r"(\^|~|[<>!=]=|<|>)\s*([0-9]+(?:\.[0-9]+)*)(.*)\Z", part)
            if not m:
                raise ValueError(spec)
            numbers = (m[2].split(".") + ["0", "0"])[:3]
            found.append((m[1], Version(".".join(numbers) + m[3])))
    return found


def clauses(spec):
    return [(op, v.text) for op, v in parse(spec)]


def test(v, op, b):
    if op == "==":
        return v == b
    if op == "!=":
        return v != b
    if op == ">=":
        return v >= b
    if op == "<=":
        return v <= b
    if op == ">":
        return v > b
    if op == "<":
        return v < b
    keep = 2 if op == "~" else next((i + 1 for i, n in enumerate(b.core) if n), 3)
    top = b.core[:keep]
    top[-1] += 1
    return b <= v < Version(".".join(map(str, (top + [0, 0])[:3])))


def matches(version, spec):
    v = Version(version)
    return all(test(v, op, b) for op, b in parse(spec))
''',
    "depot/manifest.py": r'''from .names import normalize, split


def overrides(manifest):
    return {normalize(k): v for k, v in (manifest.get("overrides") or {}).items()}


def requirements(table, forced):
    parsed = ((split(k), v) for k, v in table.items())
    return [(n, x, forced.get(n, v)) for (n, x), v in parsed]
''',
    "depot/candidates.py": r'''from .constraint import parse
from .version import Version


def candidates(releases, specs, locked=None):
    from .constraint import matches
    wanted = [c for s in specs for c in parse(s)]
    pins = [b for op, b in wanted if op == "=="]
    pre_cores = [b.core for _, b in wanted if b.pre]
    usable = []
    for r in releases:
        v = Version(r.version)
        if (all(matches(r.version, s) for s in specs) and (not v.pre or v.core in pre_cores)
                and (not r.yanked or r.version == locked or v in pins)):
            usable.append((r.version == locked, v, r))
    return [r for _, _, r in sorted(usable, key=lambda t: t[:2], reverse=True)]
''',
    "depot/resolver.py": r'''from .candidates import candidates
from .constraint import matches
from .errors import ResolutionError
from .index import Index
from .manifest import overrides, requirements
from .names import normalize


def gather(root, picked, forced):
    """Constraints per package, following extras as they appear."""
    specs, seen, todo = {}, set(), list(root)
    wanted = {}
    while todo:
        name, extras, spec = todo.pop()
        specs.setdefault(name, []).append(spec)
        have = wanted.setdefault(name, set())
        have |= extras
        release = picked.get(name)
        if release is None:
            continue
        for part in [None, *have]:
            if (name, part) not in seen:
                seen.add((name, part))
                table = release.requires if part is None else release.extras.get(part, {})
                todo += requirements(table, forced)
    return specs


def resolve(manifest, index, lock=None):
    index, forced = Index(index), overrides(manifest)
    locked = {normalize(k): v for k, v in (lock or {}).items()}
    root = requirements(manifest.get("requires", {}), forced)
    stack = [{}]
    while stack:
        picked = stack.pop()
        specs = gather(root, picked, forced)
        if any(not matches(r.version, s) for n, r in picked.items() for s in specs.get(n, [])):
            continue
        rest = sorted(set(specs) - set(picked))
        if not rest:
            return {n: r.version for n, r in picked.items()}
        options = candidates(index.releases(rest[0]), specs[rest[0]], locked.get(rest[0]))
        stack.extend(dict(picked, **{rest[0]: r}) for r in reversed(options))
    raise ResolutionError("no solution")
''',
    "depot/lockfile.py": r'''import re


def dumps(solution, index):
    lines = []
    for name in sorted(solution):
        lines.append(f"{name}=={solution[name]} {index.sha(name, solution[name])}\n")
    return "".join(lines)


def loads(text):
    return dict(re.findall(r"^([^=\s]+)==(\S+)", text, re.M))
''',
    "depot/report.py": r'''from .index import Index
from .names import normalize
from .version import Version


def outdated(lock, index):
    table = Index(index)
    rows = []
    for name, have in lock.items():
        name = normalize(name)
        good = [Version(r.version) for r in table.releases(name) if not r.yanked]
        good = [v for v in good if not v.pre]
        if good and Version(have) < max(good):
            rows.append((name, have, max(good).text))
    return sorted(rows)
''',
}

T = Task("hard_resolver", "package dependency resolution", '''Colleagues who use the resolver in this folder report:
- It installs 1.9.x releases although 1.10 and later have been out for months.
- Some projects get "no release fits" or "conflict" although slightly older releases of one package would work together.
- Running install again, with nothing changed, moves versions that were already in the lock file.
- A release candidate turned up in a production project that never asked for one.
Make the project behave as its documentation (README.md and docs/rules.md) says.''', files, ref,
         [("caret_on_zero_zero_keeps_the_patch", "depot/constraint.py", CEILING_RIGHT, CEILING_DRIFT),
          ("override_replaces_constraints", "depot/manifest.py", OVERRIDE_RIGHT, OVERRIDE_DRIFT),
          ("outdated_ignores_yanked", "depot/report.py", "if not r.yanked and not is_pre(r.version)]",
           "if not is_pre(r.version)]"),
          ("unasked_pre_release_not_chosen", "depot/candidates.py", "    ok = [r for r in ok if pre_allowed(r.version, specs)]\n",
           "    ok = [r for r in ok if pre_allowed(r.version, specs)] or ok\n"),
          ("pre_release_needs_same_numbers", "depot/candidates.py", "return any(p and c == core for c, p in named)",
           "return any(p for c, p in named)"),
          ("pinned_yanked_release_allowed", "depot/candidates.py", " or pinned(r.version, specs)", ""),
          ("locked_yanked_release_stays", "depot/candidates.py", " or r.version == locked", ""),
          ("alphabetical_package_decided_first", "depot/resolver.py", "name = min(waiting)", "name = waiting[0]"),
          ("shorter_pre_release_first", "depot/version.py", "return core, 0, tuple((0, int(p)) if p.isdigit() else (1, p) for p in pre)",
           "return core, 0, tuple((0, int(p)) if p.isdigit() else (1, p) for p in pre) + ((2, 0),)"),
          ("numeric_identifier_below_text", "depot/version.py", "(0, int(p)) if p.isdigit() else (1, p)",
           "(1, int(p)) if p.isdigit() else (0, p)"),
          ("update_ignores_only_named_locks", "depot/commands.py", "{n: v for n, v in lock.items() if n not in skip}",
           "{} if skip else lock")])


def rel(version, requires=None, **kw):
    return dict({"version": version, "sha": "s" + version, "requires": requires or {}}, **kw)


def solve(index, requires, lock=None, **manifest):
    from depot.resolver import resolve
    return resolve(dict(requires=requires, **manifest), index, lock)


def unsolvable(index, requires, **manifest):
    from depot.errors import ResolutionError
    try:
        got = solve(index, requires, **manifest)
    except ResolutionError:
        return
    raise AssertionError(got)


def cmp(a, b):
    from depot.version import compare
    return compare(a, b)


def fits(spec, yes, no):
    from depot.constraint import matches
    assert [v for v in yes + no if matches(v, spec)] == yes, spec


def install(index, requires, lock=None, update=()):
    import json
    import tempfile
    from pathlib import Path
    from depot.commands import install as run
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "project.json").write_text(json.dumps({"requires": requires}))
        if lock is not None:
            (root / "depot.lock").write_text("".join("%s==%s s%s\n" % (n, v, v) for n, v in lock.items()))
        try:
            got = run(root, index, update)
        except Exception as e:
            got = e
        path = root / "depot.lock"
        return got, path.read_text() if path.exists() else None


AB = {"a": [rel("1.0.0"), rel("2.0.0")], "b": [rel("1.0.0"), rel("2.0.0")]}


@T.check("anything else raises `ValueError`.")
def malformed_version_rejected():
    for bad in ("1.2", "1.2.3.4", "v1.2.3", "1.2.x", ""):
        try:
            cmp(bad, "1.0.0")
        except ValueError:
            continue
        raise AssertionError(bad)


@T.check("`MAJOR`, `MINOR` and `PATCH` are compared as numbers.")
def numbers_compared_numerically():
    assert (cmp("1.10.0", "1.9.0"), cmp("0.0.2", "0.0.12"), cmp("10.0.0", "9.9.9")) == (1, -1, 1)


@T.check("A pre-release sorts before its release.")
def pre_release_before_release():
    assert (cmp("1.0.0-rc.1", "1.0.0"), cmp("1.0.0", "1.0.0-rc.1"), cmp("1.0.1-rc.1", "1.0.0")) == (-1, 1, 1)


@T.check("Pre-release identifiers, separated by dots, are compared one by one, numeric ones as numbers.")
def pre_release_numbers_numeric():
    assert (cmp("1.0.0-rc.2", "1.0.0-rc.10"), cmp("1.0.0-alpha.9", "1.0.0-beta.1")) == (-1, -1)


@T.check("A numeric identifier sorts below an alphanumeric one.")
def numeric_identifier_below_text():
    assert cmp("1.0.0-1", "1.0.0-alpha") == -1


@T.check("When one pre-release is the start of another, the shorter one sorts first.")
def shorter_pre_release_first():
    assert cmp("1.0.0-alpha", "1.0.0-alpha.1") == -1


@T.check("Build metadata is ignored when versions are compared.")
def build_metadata_ignored():
    assert (cmp("1.0.0+a", "1.0.0+b"), cmp("1.0.0+9", "1.0.0")) == (0, 0)


@T.check("A constraint is a comma separated list of clauses, and a version must satisfy every clause.")
def every_clause_holds():
    fits(">=1.0.0, <2.0.0, !=1.5.0", ["1.0.0", "1.4.0"], ["0.9.0", "1.5.0", "2.0.0"])


@T.check("Components missing from the version in a clause count as 0.")
def partial_versions_padded():
    fits(">=1.2,<2", ["1.2.0", "1.9.9"], ["1.1.9", "2.0.0"])


@T.check("`^1.2.3` means at least 1.2.3 and below 2.0.0.")
def caret_keeps_major():
    fits("^1.2.3", ["1.2.3", "1.9.0"], ["1.2.2", "2.0.0"])


@T.check("When the major number is 0, `^` keeps the minor number")
def caret_on_zero_keeps_minor():
    fits("^0.2.3", ["0.2.3", "0.2.9"], ["0.3.0", "1.0.0"])


@T.check("When major and minor are both 0, `^` keeps the patch number")
def caret_on_zero_zero_keeps_the_patch():
    fits("^0.0.3", ["0.0.3"], ["0.0.4", "0.0.2", "0.1.0"])


@T.check("`~1.2.3` means at least 1.2.3 and below 1.3.0.")
def tilde_keeps_minor():
    fits("~1.2.3", ["1.2.3", "1.2.9"], ["1.2.2", "1.3.0"])


@T.check("Package names ignore case, and `_` and `-` are the same")
def names_normalized():
    index = {"My_Lib": [rel("1.0.0", {"Other-Thing": "*"})], "other_thing": [rel("1.0.0")]}
    assert solve(index, {"my-LIB": "*"}) == {"my-lib": "1.0.0", "other-thing": "1.0.0"}


@T.check("It tries that package's releases from the highest version to the lowest")
def highest_release_wins():
    index = {"a": [rel("1.9.0"), rel("1.10.0"), rel("1.2.0")]}
    assert solve(index, {"a": "^1.0.0"}) == {"a": "1.10.0"}


@T.check("The solver always decides next the alphabetically first package that is required and not yet decided.")
def alphabetical_package_decided_first():
    index = {"a": [rel("1.0.0", {"c": "==2.0.0"}), rel("2.0.0", {"c": "==1.0.0"})],
             "b": [rel("1.0.0", {"c": "==1.0.0"}), rel("2.0.0", {"c": "==2.0.0"})],
             "c": [rel("1.0.0"), rel("2.0.0")]}
    assert solve(index, {"b": "*", "a": "*"}) == {"a": "2.0.0", "b": "1.0.0", "c": "1.0.0"}


@T.check("If a choice leads to a dead end, the solver goes back and tries the next release.")
def backtracks_to_older_release():
    index = {"web": [rel("1.0.0", {"zlib": "^1.0.0"}), rel("2.0.0", {"zlib": ">=2.0.0"})],
             "zlib": [rel("1.0.0"), rel("2.0.0")]}
    assert solve(index, {"web": "*", "zlib": "<2.0.0"}) == {"web": "1.0.0", "zlib": "1.0.0"}


@T.check("requirements of a release that was given up are forgotten.")
def abandoned_requirements_forgotten():
    index = {"a": [rel("1.0.0"), rel("2.0.0", {"x": "<2.0.0", "y": ">=5.0.0"})],
             "x": [rel("1.0.0"), rel("2.0.0")], "y": [rel("1.0.0")]}
    assert solve(index, {"a": "*", "x": "*"}) == {"a": "1.0.0", "x": "2.0.0"}


@T.check("Packages may require each other in a cycle.")
def cycles_allowed():
    index = {"a": [rel("1.0.0", {"b": "*"})], "b": [rel("1.0.0", {"a": "*"})]}
    assert solve(index, {"a": "*"}) == {"a": "1.0.0", "b": "1.0.0"}


@T.check("`resolve` raises `ResolutionError` when no choice of releases satisfies everything.")
def impossible_raises():
    unsolvable({"a": [rel("1.0.0", {"b": ">=2.0.0"})], "b": [rel("1.0.0")]}, {"a": "*"})


@T.check("A package that is not in the index has no releases.")
def unknown_package_raises():
    unsolvable({"a": [rel("1.0.0", {"ghost": "*"})]}, {"a": "*"})


@T.check("also brings in the chosen release's requirements for those extras.")
def extras_followed():
    index = {"a": [rel("1.0.0", extras={"tls": {"ssl": "*"}})], "ssl": [rel("1.0.0")]}
    assert solve(index, {"a[tls]": "*"}) == {"a": "1.0.0", "ssl": "1.0.0"}
    assert solve(index, {"a": "*"}) == {"a": "1.0.0"}


@T.check("Extras asked for by different requirers of one package are combined.")
def extras_combined():
    index = {"a": [rel("1.0.0", extras={"x": {"p": "*"}, "y": {"q": "*"}})], "z": [rel("1.0.0", {"a[y]": "*"})],
             "p": [rel("1.0.0")], "q": [rel("1.0.0")]}
    assert sorted(solve(index, {"a[x]": "*", "z": "*"})) == ["a", "p", "q", "z"]


@T.check("An override replaces every constraint on its package, whether it comes from the project or from a release.")
def override_replaces_constraints():
    index = {"a": [rel("1.0.0", {"lib": "<2.0.0"})], "lib": [rel("1.0.0"), rel("2.0.0")]}
    assert solve(index, {"a": "*", "lib": "^1.0.0"}, overrides={"lib": "==2.0.0"}) == {"a": "1.0.0", "lib": "2.0.0"}


@T.check("An override for a package that nothing requires has no effect.")
def unused_override_ignored():
    assert solve(AB, {"a": "*"}, overrides={"b": "==1.0.0"}) == {"a": "2.0.0"}


@T.check("A pre-release is chosen only if a clause on that package names a pre-release")
def unasked_pre_release_not_chosen():
    unsolvable({"a": [rel("1.0.0"), rel("2.0.0-rc.1")]}, {"a": ">=1.5.0"})


@T.check("it must still satisfy every constraint.")
def asked_pre_release_chosen():
    index = {"a": [rel("1.0.0"), rel("2.0.0-rc.1"), rel("2.0.0-rc.3")]}
    assert solve(index, {"a": ">=2.0.0-rc.1,<2.0.0-rc.2"}) == {"a": "2.0.0-rc.1"}


@T.check("names a pre-release with the same `MAJOR.MINOR.PATCH`")
def pre_release_needs_same_numbers():
    index = {"a": [rel("1.0.0"), rel("1.1.0-beta")]}
    assert solve(index, {"a": ">=1.0.0-rc.1"}) == {"a": "1.0.0"}


@T.check("A yanked release is not chosen, with two exceptions.")
def yanked_release_skipped():
    index = {"a": [rel("1.0.0"), rel("1.1.0", yanked=True)]}
    assert solve(index, {"a": "^1.0.0"}) == {"a": "1.0.0"}


@T.check("It may be chosen if a clause on the package pins that very version with `==`.")
def pinned_yanked_release_allowed():
    index = {"a": [rel("1.0.0"), rel("1.1.0", yanked=True)]}
    assert solve(index, {"a": "==1.1.0"}) == {"a": "1.1.0"}


@T.check("It may also be chosen if it is the version in the lock file.")
def locked_yanked_release_stays():
    index = {"a": [rel("1.0.0"), rel("1.1.0", yanked=True)]}
    got, _ = install(index, {"a": "^1.0.0"}, lock={"a": "1.1.0"})
    assert got == {"a": "1.1.0"}, got


@T.check("A locked version is tried before every other release, as long as it satisfies the constraints.")
def locked_version_kept():
    got, _ = install(AB, {"a": "*", "b": "*"}, lock={"a": "1.0.0", "b": "1.0.0"})
    assert got == {"a": "1.0.0", "b": "1.0.0"}, got


@T.check("A locked version that no longer satisfies them is replaced.")
def unfit_lock_replaced():
    got, _ = install(AB, {"a": ">=2.0.0"}, lock={"a": "1.0.0"})
    assert got == {"a": "2.0.0"}, got


@T.check("`depot.lock` has one line per chosen package, `name==version sha`, sorted by name, each ending in a newline.")
def lock_file_format():
    _, text = install(AB, {"b": "*", "a": "*"})
    assert text == "a==2.0.0 s2.0.0\nb==2.0.0 s2.0.0\n", text


@T.check("Packages that are no longer needed leave the lock file.")
def unneeded_packages_leave_lock():
    got, text = install(AB, {"a": "*"}, lock={"a": "2.0.0", "b": "2.0.0"})
    assert got == {"a": "2.0.0"} and "b==" not in text, (got, text)


@T.check("`update=[names]` ignores the locked versions of those packages only.")
def update_ignores_only_named_locks():
    got, _ = install(AB, {"a": "*", "b": "*"}, lock={"a": "1.0.0", "b": "1.0.0"}, update=["A"])
    assert got == {"a": "2.0.0", "b": "1.0.0"}, got


@T.check("A failed install leaves the lock file as it was.")
def failed_install_keeps_lock():
    got, text = install(AB, {"a": ">=9.0.0"}, lock={"a": "1.0.0"})
    assert isinstance(got, Exception) and text == "a==1.0.0 s1.0.0\n", (got, text)


def outdated(lock, index):
    from depot.report import outdated as f
    return [tuple(r) for r in f(lock, index)]


@T.check("`outdated` lists, sorted by name, each locked package whose locked version is lower than its latest release.")
def outdated_lists_behind_packages():
    index = {"a": [rel("1.9.0"), rel("1.10.0")], "b": [rel("1.0.0"), rel("2.0.0")], "c": [rel("1.0.0")]}
    got = outdated({"c": "1.0.0", "b": "1.0.0", "a": "1.9.0"}, index)
    assert got == [("a", "1.9.0", "1.10.0"), ("b", "1.0.0", "2.0.0")], got


@T.check("The latest release is the highest one that is neither yanked nor a pre-release.")
def outdated_ignores_yanked():
    index = {"a": [rel("1.0.0"), rel("2.0.0", yanked=True)]}
    assert outdated({"a": "1.0.0"}, index) == []


@T.check("neither yanked nor a pre-release.")
def outdated_ignores_pre_releases():
    index = {"a": [rel("1.0.0"), rel("2.0.0-rc.1")]}
    assert outdated({"a": "1.0.0"}, index) == []


T.kind, T.ref2 = "maintenance", ref2
T.silent = ["caret_on_zero_zero_keeps_the_patch", "override_replaces_constraints", "outdated_ignores_yanked"]
