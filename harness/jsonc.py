"""JSON with comments, read and edited in place: what a user's settings file needs (Gemini CLI reads its settings.json
through a comment stripper). An edit inserts or cuts whole members of an object or items of a list and leaves every other
byte, comments included, as it was. Standard library only; bad input raises ValueError."""
import json
import re

SKIP = re.compile(r"(?:[ \t\r\n]+|//[^\n]*|/\*[\s\S]*?\*/)*")
STRING = re.compile(r'"(?:[^"\\\x00-\x1f]|\\.)*"')
SCALAR = re.compile(r"-?\d[\d.eE+-]*|true|false|null")
DEPTH = 200


class Node:
    """A value and where it stands: text[start:end]. `kids`: [(key or None, member start, Node)] of a container."""
    __slots__ = ("value", "start", "end", "kids")

    def __init__(self, value, start, end, kids=None):
        self.value, self.start, self.end, self.kids = value, start, end, kids

    def get(self, *path):
        """The node at a path of object keys, or None (a repeated key: the last, as a parser reads it)."""
        n = self
        for k in path:
            n = next((c for key, _, c in reversed(n.kids or ()) if key == k), None) if isinstance(n.value, dict) else None
            if n is None:
                return None
        return n


def _value(t, i, depth):
    if depth > DEPTH:
        raise ValueError("nested too deeply")
    c = t[i:i + 1]
    if c and c in "{[":
        obj, kids, out = c == "{", [], {} if c == "{" else []
        j = SKIP.match(t, i + 1).end()
        while t[j:j + 1] != "]}"[obj]:
            at, key = j, None
            if obj:
                m = STRING.match(t, j)
                if not m:
                    raise ValueError("expected a key at character %d" % j)
                key = json.loads(m[0])
                j = SKIP.match(t, m.end()).end()
                if t[j:j + 1] != ":":
                    raise ValueError("expected ':' at character %d" % j)
                j = SKIP.match(t, j + 1).end()
            n = _value(t, j, depth + 1)
            kids.append((key, at, n))
            if obj:
                out[key] = n.value
            else:
                out.append(n.value)
            j = SKIP.match(t, n.end).end()
            if t[j:j + 1] == ",":
                j = SKIP.match(t, j + 1).end()
            elif t[j:j + 1] != "]}"[obj]:
                raise ValueError("expected ',' at character %d" % j)
        return Node(out, i, j + 1, kids)
    m = STRING.match(t, i) or SCALAR.match(t, i)
    if not m:
        raise ValueError("expected a value at character %d" % i)
    return Node(json.loads(m[0]), i, m.end())


def parse(text):
    """The document's root Node. A trailing comma is accepted."""
    i = SKIP.match(text, 1 if text.startswith("\ufeff") else 0).end()
    n = _value(text, i, 0)
    if SKIP.match(text, n.end).end() != len(text):
        raise ValueError("text after the value at character %d" % n.end)
    return n


def loads(text):
    return parse(text).value


def _indent(text, at):
    """The blanks that start the line holding text[at]."""
    line = text[text.rfind("\n", 0, at) + 1:at]
    return line[:len(line) - len(line.lstrip(" \t"))]


def insert(text, path, value, key=None):
    """`text` with one member (`key`) or list item put first in the container at `path`."""
    n = parse(text).get(*path)
    if n is None or n.kids is None or (key is None) != isinstance(n.value, list):
        raise ValueError("no container at %s" % "/".join(path))
    pad = _indent(text, n.start) + "  "
    body = json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\n" + pad)
    item = "\n" + pad + ("%s: " % json.dumps(key) if key is not None else "") + body
    rest = text[n.start + 1:]
    if n.kids:
        return text[:n.start + 1] + item + "," + ("" if rest[:1] in "\r\n" else "\n" + pad) + rest
    return text[:n.start + 1] + item + ("" if rest.lstrip(" \t")[:1] in ("\r", "\n") else "\n" + pad[:-2]) + rest


def remove(text, path, index):
    """`text` without the member or item number `index` of the container at `path`, with its comma and its own line."""
    kids = parse(text).get(*path).kids
    _, start, kid = kids[index]
    after = SKIP.match(text, kid.end).end()
    if text[after:after + 1] == ",":
        end = after + 1
    else:
        end = kid.end
        if index:  # the last one: the comma before it goes
            comma = SKIP.match(text, kids[index - 1][2].end).end()
            text = text[:comma] + text[comma + 1:]
            start, end = start - 1, end - 1
    start = len(text[:start].rstrip(" \t"))
    if re.match(r"[ \t]*\r?\n", text[end:end + 10_000]):  # its line is left empty (else the newline may end a // comment)
        start = len(re.sub(r"\r?\n$", "", text[max(0, start - 2):start])) + max(0, start - 2)
    return text[:start] + text[end:]
