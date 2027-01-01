"""Python file skeleton and single-symbol reads, so the model need not read whole files."""
import ast

DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _walk(node, prefix="", depth=0):
    """Yield (qualname, depth, node) for every class/def below node, in source order."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, DEFS):
            qual = prefix + child.name
            yield qual, depth, child
            yield from _walk(child, qual + ".", depth + 1)
        else:
            yield from _walk(child, prefix, depth)


def _start(node):
    return min([node.lineno] + [d.lineno for d in node.decorator_list])


def _parse(source):
    try:
        return ast.parse(source), None
    except (SyntaxError, ValueError) as e:
        return None, f"error: not parseable as Python: {e}"


def _signature(node, lines):
    first = node.body[0]
    body = _start(first) if isinstance(first, DEFS) else first.lineno  # a decorated first member starts earlier
    end = body - 1 if body > node.lineno else node.lineno
    text = " ".join(l for l in lines[node.lineno - 1:end] if not l.lstrip().startswith("#"))
    if body == node.lineno:  # one-liner `def f(): pass`: cut the body off
        text = text[:text.rfind(":", 0, first.col_offset + 1) + 1] or text
    return " ".join(text.split())


def outline(source):
    """One line per class/def: 'start-end<TAB>indent signature  # doc'. Starts with the line count."""
    tree, err = _parse(source)
    if err:
        return err
    lines = source.splitlines()
    out = [f"{len(lines)} lines"]
    for _, depth, node in sorted(_walk(tree), key=lambda t: _start(t[2])):
        doc = (ast.get_docstring(node) or "").strip().split("\n")[0]
        sig = "    " * depth + _signature(node, lines) + (f"  # {doc}" if doc else "")
        out.append(f"{_start(node)}-{node.end_lineno}\t{sig}")
    return "\n".join(out)


def spans(source, name):
    """(qualname, start, end) of every symbol whose qualname or last component equals name."""
    tree, _ = _parse(source)
    if tree is None:
        return []
    return [(q, _start(n), n.end_lineno) for q, _, n in _walk(tree) if name in (q, q.rsplit(".", 1)[-1])]


def read_symbol(source, name):
    """Numbered source lines (read-tool format) of every match, separated by '--'."""
    tree, err = _parse(source)
    if err:
        return err
    found = spans(source, name)
    if not found:
        names = [q for q, _, _ in _walk(tree)][:40]
        return f"error: no symbol {name!r}; symbols: " + ", ".join(names)
    lines = source.splitlines()
    return "\n--\n".join("\n".join(f"{i}\t{lines[i - 1]}" for i in range(s, e + 1)) for _, s, e in found)
