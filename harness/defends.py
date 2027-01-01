"""A comment that defends behaviour the task calls broken. Pure: the caller reads the files; bounded, and
nothing on any failure. The spec's exceptions, rules paired with their code, and a finish review were built here and in
hostchecks.py too, and removed: they repaired no answer Codex got wrong in three graded runs."""
import re

TEXT_MAX = 200_000  # characters read from one text
NOTE_MAX = 300

STRING = re.compile(r'"(?:[^"\\\n]|\\.)*+"?')  # an open quote is consumed once: no quadratic retry
ACRONYMS = {"API", "CLI", "SDK", "URL", "URI", "HTTP", "HTTPS", "JSON", "YAML", "CSV", "XML", "HTML", "UI", "ID", "OK", "CPU",
            "THE", "NOT", "AND", "TODO", "NOTE"}
ACRONYM = re.compile(r"\b[A-Z]{2,}[A-Z0-9]*\b|\b[a-z0-9]+(?:_[a-z0-9]+)+\b|\b[A-Z]?[a-z]+[A-Z]\w*")
NUMBERED = re.compile(r"^\s*(\d+)(?:\t|:|-|\s*\|)\s?")  # nl, cat -n, rg -n and grep -n line numbers

BROKEN = re.compile(r"\b(?:broken|wrong(?:ly)?|incorrect(?:ly)?|fail(?:s|ing|ed|ure|ures)?|bugs?|buggy|regressions?|"
                    r"crash(?:es|ing|ed)?|flaky|not work(?:ing)?|doesn't work|misbehav\w*)\b", re.I)
DEFENCE = re.compile(r"\b(?:sufficient(?:ly)? for|suffices|is sufficient|good enough|close enough|by design|intentional(?:ly)?|"
                     r"on purpose|deliberate(?:ly)?|matters? more than|(?:is|are) (?:fine|ok|okay|acceptable)|"
                     r"known limitation|simplification|for simplicity|safe to ignore|can be ignored|not a bug|"
                     r"negligible|no need to|expected behaviou?r)\b", re.I)
SLASHED_CODE = (".js", ".jsx", ".ts", ".tsx", ".c", ".h", ".cc", ".cpp", ".java", ".go", ".rs", ".swift", ".kt", ".cs",
                ".php", ".scala", ".css")
HASH_CODE = (".py", ".sh", ".rb", ".pl", ".r", ".toml", ".yaml", ".yml", ".cfg", ".ini", ".mk")
DASH_CODE = (".sql", ".lua", ".hs")
CODE = SLASHED_CODE + (".py", ".sh", ".rb", ".pl", ".r", ".sql", ".lua", ".hs")


def _comments(path, text):
    """(line number, text) of each comment line and docstring line."""
    low = path.lower()
    slash, hashed = low.endswith(SLASHED_CODE), low.endswith(HASH_CODE)
    mark = "//|/\\*" if slash else "#" if hashed else "--" if low.endswith(DASH_CODE) else None
    if not mark:
        return
    lead = re.compile(r"(?:^|(?<=\s))(?:%s)" % mark)
    until = None
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if until:
            yield n, s.lstrip("* ")
            if until in s:
                until = None
            continue
        if low.endswith(".py") and (q := re.match(r"[rRbBuU]?(\"\"\"|''')", s)):
            yield n, s[q.end():]
            until = None if q[1] in s[q.end():] else q[1]
            continue
        if slash and s.startswith("*"):
            yield n, s.lstrip("* ")
            continue
        bare = STRING.sub('""', re.sub(r"'(?:[^'\\\n]|\\.){0,200}'", "''", line))  # a marker inside a string is none
        if m := lead.search(bare):
            yield n, bare[m.end():].strip() if '""' not in bare[m.end():] else line[line.find(m[0]) + len(m[0]):].strip()
            if m[0] == "/*" and "*/" not in bare[m.end():]:
                until = "*/"


def defence_note(command_output, path, task):
    """One note (at most NOTE_MAX characters) for the file `path` as `command_output` first displays it: a comment that
    defends the current behaviour, in a task that says something is wrong. Comment and task must share an acronym or a
    code identifier: a large code base defends many choices on other subjects, and a task that names a module or folder
    does not make those its subject. "" otherwise."""
    try:
        if not BROKEN.search(task[:TEXT_MAX]):
            return ""
        lines = command_output[:TEXT_MAX].splitlines()
        found = [NUMBERED.match(x) for x in lines]
        numbers = [int(m[1]) if m else None for m in found]
        if sum(m is not None for m in found) > len(lines) / 2:
            lines = [x[m.end():] if m else x for x, m in zip(lines, found)]
        else:
            numbers = []  # unnumbered output may start anywhere: no line is claimed
        asked = set(ACRONYM.findall(task[:TEXT_MAX])) - ACRONYMS
        comments = list(_comments(path, "\n".join(lines)))
        for i, (n, c) in enumerate(comments):
            if not DEFENCE.search(c):
                continue
            first = n
            if i and c[:1].islower() and comments[i - 1][0] == n - 1:  # the sentence began on the line above
                first, c = n - 1, comments[i - 1][1].strip() + " " + c
            last = n
            for m, more in comments[i + 1:i + 3]:  # the rest of a sentence that runs on (a wrapped line may be blank)
                if m > last + 2 or c.rstrip().endswith((".", "*/", '"""', "'''")) or not more[:1].islower():
                    break
                last, c = m, c + " " + more
            if not asked.intersection(ACRONYM.findall(c)):
                continue
            at = ":%d" % numbers[first - 1] if numbers and numbers[first - 1] else ""
            head = "%s%s says: '" % (path, at)
            text = " ".join(c.rstrip("*/\"' ").split())
            room = NOTE_MAX - len(head) - 1
            return head + (text if len(text) <= room else text[:max(0, room - 3)] + "...") + "'"
        return ""
    except Exception:
        return ""
