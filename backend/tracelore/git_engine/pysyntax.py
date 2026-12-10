"""Python only: is a statement the same code before and after a commit, by its syntax tree?

Formatters (black, ruff format, autopep8) change layout but never the syntax tree; black checks
exactly that before writing a file. So if the statement holding a selected line has the same
tree in the commit's parent, the commit didn't change what that line does, however different the
text looks: parentheses added or dropped, a hex literal's case, a condition split over lines,
adjacent string literals merged.

Statements are aligned by position (difflib over each block's statements), never by searching
for an equal statement elsewhere: a statement that moved to another block or swapped places with
a sibling can mean something different, so it doesn't count as the same code.
"""

from __future__ import annotations

import ast
import difflib
import warnings

# Fields that hold nested statement lists. A statement's "header" is the node with these emptied.
_BLOCK_FIELDS = ("body", "orelse", "finalbody", "handlers", "cases")


def map_unchanged_lines(old_src: str, new_src: str,
                        lines: set[int]) -> tuple[dict[int, int] | None, bool]:
    """Map each of `lines` (1-based, in new_src) to its line in old_src.

    Returns (mapping, parsed). mapping is None if any line sits in a statement whose syntax tree
    differs; parsed is False if either version doesn't parse (then nothing is known)."""
    old_tree, new_tree = _parse(old_src), _parse(new_src)
    if old_tree is None or new_tree is None:
        return None, False
    mapping: dict[int, int] = {}
    for line in sorted(lines):
        old_line = _map_line(old_tree.body, new_tree.body, line)
        if old_line is None:
            return None, True
        mapping[line] = old_line
    return mapping, True


def _parse(src: str) -> ast.Module | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")      # e.g. SyntaxWarning for invalid escapes
            return ast.parse(src)
    except (SyntaxError, ValueError):
        return None


def _map_line(old_block: list[ast.AST], new_block: list[ast.AST], line: int) -> int | None:
    idx = next((i for i, n in enumerate(new_block) if _span(n)[0] <= line <= _span(n)[1]), None)
    if idx is None:
        return None
    j = _aligned_index(old_block, new_block, idx)
    if j is None:
        return None
    new, old = new_block[idx], old_block[j]
    if _dump(new) == _dump(old):
        return _map_within(old, new, line)
    if _header(new) != _header(old):
        return None
    # Same header, different body: follow the line into the nested block that holds it.
    for name in _BLOCK_FIELDS:
        new_children = getattr(new, name, None) or []
        if any(_span(c)[0] <= line <= _span(c)[1] for c in new_children):
            return _map_line(getattr(old, name, None) or [], new_children, line)
    # The line is in the header itself (e.g. `if (` ... `):`), which is unchanged.
    return _map_within(old, new, line)


def _aligned_index(old_block: list[ast.AST], new_block: list[ast.AST], idx: int) -> int | None:
    """Index of the statement in old_block at the same position as new_block[idx], aligning on
    headers so that insertions and deletions elsewhere in the block don't shift it."""
    old_keys, new_keys = [_header(n) for n in old_block], [_header(n) for n in new_block]
    matcher = difflib.SequenceMatcher(a=old_keys, b=new_keys, autojunk=False)
    opcodes = matcher.get_opcodes()
    # A statement that left one place in this block and arrived at another means the block was
    # reordered; the aligner would pair one of the swapped statements by chance, so refuse.
    gone = {k for tag, i1, i2, _j1, _j2 in opcodes if tag != "equal" for k in old_keys[i1:i2]}
    came = {k for tag, _i1, _i2, j1, j2 in opcodes if tag != "equal" for k in new_keys[j1:j2]}
    if gone & came:
        return None
    for tag, i1, _i2, j1, j2 in opcodes:
        if tag == "equal" and j1 <= idx < j2:
            return i1 + (idx - j1)
    return None


def _map_within(old: ast.AST, new: ast.AST, line: int) -> int:
    """Line in `old` matching `line` in `new`, for nodes with the same tree: walk both trees in
    step and use the smallest node in `new` that covers the line."""
    best: tuple[int, ast.AST, ast.AST] | None = None
    for n_new, n_old in zip(ast.walk(new), ast.walk(old), strict=False):
        if not hasattr(n_new, "lineno") or not hasattr(n_old, "lineno"):
            continue
        start, end = _span(n_new)
        if start <= line <= end and (best is None or end - start <= best[0]):
            best = (end - start, n_new, n_old)
    if best is None:
        return _span(old)[0]
    _, n_new, n_old = best
    o_start, o_end = _span(n_old)
    return min(o_start + (line - _span(n_new)[0]), o_end)


def _span(node: ast.AST) -> tuple[int, int]:
    start = node.lineno
    for dec in getattr(node, "decorator_list", []) or []:
        start = min(start, dec.lineno)
    return start, node.end_lineno or node.lineno


def _dump(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def _header(node: ast.AST) -> str:
    fields = {name: [] for name in _BLOCK_FIELDS if isinstance(getattr(node, name, None), list)}
    if not fields:
        return _dump(node)
    clone = type(node)(**{**{f: getattr(node, f, None) for f in node._fields}, **fields})
    return _dump(clone)
