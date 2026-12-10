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
from tracelore.git_engine.git import GitError, run_git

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
# Languages where Prettier adds or drops statement-ending semicolons without changing behavior.
SEMICOLON_OPTIONAL = (".js", ".jsx", ".ts", ".tsx")
_CLOSERS = (")", "]", "}")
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

    # Weak signal + lenient check: formatters add or remove trailing commas before a closing
    # bracket, and Prettier adds or drops semicolons in JS/TS. Only trust that when the commit
    # looks like a formatter run: `x = 1,` vs `x = 1` makes a tuple, and a dropped semicolon can
    # change meaning in JS (automatic semicolon insertion), so neither is safe on its own.
    if hints:
        semis = path.endswith(SEMICOLON_OPTIONAL)
        old_path = change.old_path or path
        new_text = _file_at(repo, sha, path)
        old_text = _file_at(repo, f"{sha}^", old_path)
        if all(_tokens_equal(h, path, lenient=True, semicolons=semis,
                             after_old=_next_token(old_text, h.old_start, h.old_count, path),
                             after_new=_next_token(new_text, h.new_start, h.new_count, path))
               for h in hunks):
            what = "trailing commas or semicolons" if semis else "trailing commas"
            return Verdict(COSMETIC, f"formatter change (only {what} differ)", hints)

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


def _tokens_equal(
    h: Hunk,
    path: str,
    lenient: bool = False,
    semicolons: bool = False,
    after_old: str | None = None,
    after_new: str | None = None,
) -> bool:
    """Same code tokens before and after. `lenient` forgives commas right before a closing
    bracket; `after_old`/`after_new` are the first code token after the hunk in each version of
    the file, so a comma whose bracket is on an unchanged line is still seen as trailing.
    `semicolons` also forgives semicolons (JS/TS formatter runs)."""
    before = code_tokens("\n".join(h.removed), path)
    after = code_tokens("\n".join(h.added), path)
    # Comment-only lines have no code tokens; don't call those cosmetic by default.
    if not before and not after:
        return False
    if lenient:
        before = _drop_trailing_commas(before, after_old)
        after = _drop_trailing_commas(after, after_new)
    if semicolons:
        before = [t for t in before if t != ";"]
        after = [t for t in after if t != ";"]
    return before == after


def _drop_trailing_commas(tokens: list[str], following: str | None = None) -> list[str]:
    """Remove commas that come right before a closing bracket. `following` is the token after
    the last one (from outside the hunk); None means unknown, so a final comma is kept."""
    out = []
    for i, tok in enumerate(tokens):
        nxt = tokens[i + 1] if i + 1 < len(tokens) else following
        if tok == "," and nxt in _CLOSERS:
            continue
        out.append(tok)
    return out


def _file_at(repo: Path | str, rev: str, path: str) -> str | None:
    try:
        return run_git(repo, ["show", f"{rev}:{path}"])
    except GitError:
        return None


def _next_token(text: str | None, start: int, count: int, path: str) -> str | None:
    """The first code token after a -U0 hunk side (`start`,`count`), or None at end of file.
    With count 0, `start` is the line *before* the change."""
    if text is None:
        return None
    rest = text.splitlines()[start if count == 0 else start - 1 + count:]
    for i in range(0, len(rest), 20):           # tokenize a few lines at a time
        toks = code_tokens("\n".join(rest[i:i + 20]), path)
        if toks:
            return toks[0]
    return None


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
