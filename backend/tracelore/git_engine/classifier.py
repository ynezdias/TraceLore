"""Decide whether a commit's change to some lines was cosmetic or meaningful.

A cosmetic change doesn't alter what the code does: whitespace, quote style, comments, a pure
rename or move. The Origin Finder skips cosmetic commits to reach the change that gave the lines
their meaning.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from pygments.lexers import TextLexer, get_lexer_for_filename
from pygments.token import Comment, String, Token
from pygments.util import ClassNotFound

from tracelore.git_engine.diff import FileChange, Hunk, commit_changes, find_change
from tracelore.git_engine.git import run_git

COSMETIC = "cosmetic"
MEANINGFUL = "meaningful"
STRUCTURAL = "structural"   # same text, re-indented into a different block (Python/YAML)

_FORMAT_MSG = re.compile(
    r"\b(format|formatting|reformat|lint|black|prettier|isort|ruff|gofmt|rustfmt|whitespace|"
    r"style|rename|move)\b",
    re.IGNORECASE,
)
# Languages where leading whitespace is syntax: re-indenting can change which block a line is in.
INDENT_SENSITIVE = (".py", ".pyi", ".yml", ".yaml")
_BOT_AUTHOR = re.compile(r"(\[bot\]|dependabot|renovate|pre-commit-ci|github-actions)", re.I)


@dataclass
class Verdict:
    kind: str                     # COSMETIC or MEANINGFUL
    reason: str
    hints: list[str] = field(default_factory=list)   # weak signals, shown to the user
    # Set when the lines were moved here from another file: (old path, old line numbers).
    # The Origin Finder continues from that file at the commit's parent.
    moved_from: tuple[str, list[int]] | None = None

    @property
    def is_cosmetic(self) -> bool:
        return self.kind == COSMETIC

    @property
    def is_structural(self) -> bool:
        return self.kind == STRUCTURAL


def classify_commit(repo: Path | str, sha: str, path: str, lines: set[int]) -> Verdict:
    """Classify what commit `sha` did to `lines` of `path`.

    `path` and `lines` are as they were *in that commit* (blame's filename and orig_line).
    """
    hints = _weak_hints(repo, sha)
    changes = commit_changes(repo, sha)
    change = find_change(changes, path)
    if change is None:
        return Verdict(MEANINGFUL, "commit does not modify this file", hints)

    hunks = [h for h in change.hunks if h.touches_new_lines(lines)]
    if not hunks:
        if change.is_rename:
            return Verdict(COSMETIC, f"file renamed from {change.old_path}", hints)
        return Verdict(MEANINGFUL, "lines not in a changed hunk", hints)

    if all(not h.removed for h in hunks):
        moved = _find_move_source(changes, change, hunks, lines, path)
        if moved:
            return Verdict(COSMETIC, f"moved from {moved[0]} with the same code", hints,
                           moved_from=moved)
        return Verdict(MEANINGFUL, "lines introduced by this commit", hints)

    if is_indent_sensitive(path) and _selected_lines_reindented(hunks, lines):
        if hints:
            return Verdict(COSMETIC, "re-indented by a formatter", hints)
        return Verdict(STRUCTURAL, "re-indented into a different block", hints)

    if all(_whitespace_equal(h) for h in hunks):
        return Verdict(COSMETIC, "whitespace-only change", hints)

    if all(_tokens_equal(h, path) for h in hunks):
        return Verdict(COSMETIC, "formatting-only change (same code tokens)", hints)

    # Weak signal + lenient check: formatters add or remove trailing commas. Only trust that
    # when the commit looks like a formatter run, since `x = 1,` vs `x = 1` can change meaning.
    if hints and all(_tokens_equal(h, path, lenient=True) for h in hunks):
        return Verdict(COSMETIC, "formatter change (only trailing commas differ)", hints)

    return Verdict(MEANINGFUL, "code changed", hints)


def _find_move_source(
    changes: list[FileChange], change: FileChange, hunks: list[Hunk], lines: set[int], path: str
) -> tuple[str, list[int]] | None:
    """If every selected line was removed from one other file in this commit with the same code
    tokens, return (that file, the old line numbers). Catches renames git missed because the file
    was also edited, and code moved between files."""
    wanted: dict[int, list[str]] = {}
    for h in hunks:
        for n in lines:
            if h.new_start <= n < h.new_start + h.new_count:
                wanted[n] = _line_key(h.added[n - h.new_start], path)
    if not wanted or not any(wanted.values()):
        return None

    for other in changes:
        if other is change or other.old_path is None:
            continue
        removed = [
            (h.old_start + i, _line_key(text, other.old_path))
            for h in other.hunks
            for i, text in enumerate(h.removed)
        ]
        mapped = []
        for n, key in sorted(wanted.items()):
            matches = [old for old, k in removed if k == key]
            if not matches:
                break
            mapped.append(min(matches, key=lambda old, n=n: abs(old - n)))
        else:
            return other.old_path, mapped
    return None


def _line_key(text: str, path: str) -> list[str]:
    """What a line has to match to count as the same line: code tokens, or text for comments."""
    return code_tokens(text, path) or text.split()


def is_indent_sensitive(path: str) -> bool:
    return path.endswith(INDENT_SENSITIVE)


def _selected_lines_reindented(hunks: list[Hunk], lines: set[int]) -> bool:
    """True if every selected line kept its text but changed its indentation in this commit,
    even when the commit also added or removed other lines around it (e.g. a new try: block)."""
    found = False
    for h in hunks:
        for n in lines:
            if not h.new_start <= n < h.new_start + h.new_count:
                continue
            new = h.added[n - h.new_start]
            if not new.strip():
                continue
            twins = [old for old in h.removed if old.strip() == new.strip()]
            if not twins or all(_indent(old) == _indent(new) for old in twins):
                return False
            found = True
    return found


def _indent(line: str) -> int:
    return len(line.expandtabs(8)) - len(line.expandtabs(8).lstrip())


def _whitespace_equal(h: Hunk) -> bool:
    return "".join("".join(h.removed).split()) == "".join("".join(h.added).split())


def _tokens_equal(h: Hunk, path: str, lenient: bool = False) -> bool:
    before = code_tokens("\n".join(h.removed), path)
    after = code_tokens("\n".join(h.added), path)
    if lenient:
        before, after = _drop_trailing_commas(before), _drop_trailing_commas(after)
    # Comment-only lines have no code tokens; don't call those cosmetic by default.
    if not before and not after:
        return False
    return before == after


def _drop_trailing_commas(tokens: list[str]) -> list[str]:
    """Remove commas that come right before a closing bracket or at the end of the hunk."""
    out = []
    for i, tok in enumerate(tokens):
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if tok == "," and (nxt is None or nxt in (")", "]", "}")):
            continue
        out.append(tok)
    return out


def code_tokens(text: str, path: str) -> list[str]:
    """Token values that affect behavior: drops whitespace and comments, normalizes quotes."""
    try:
        lexer = get_lexer_for_filename(path, stripnl=False)
    except ClassNotFound:
        lexer = TextLexer(stripnl=False)

    out: list[str] = []
    in_string = False
    for ttype, value in lexer.get_tokens(text):
        if ttype in Comment or not value.strip():
            continue
        if ttype in String:
            piece = value.strip("'\"`")
            if in_string:
                out[-1] += piece          # join split string tokens into one value
            else:
                out.append(piece)
                in_string = True
            continue
        in_string = False
        if ttype in Token.Text:
            out.extend(value.split())
        else:
            out.append(value.strip())
    return out


def _weak_hints(repo: Path | str, sha: str) -> list[str]:
    author, _, subject = run_git(repo, ["show", "-s", "--format=%an%x1f%s", sha]).strip().partition(
        "\x1f"
    )
    hints = []
    if _BOT_AUTHOR.search(author):
        hints.append(f"bot author ({author})")
    if _FORMAT_MSG.search(subject):
        hints.append("formatting/refactor commit message")
    return hints
