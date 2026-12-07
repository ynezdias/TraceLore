"""Read what a single commit changed in a file, as structured hunks."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from tracelore.git_engine.git import run_git

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    removed: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)

    def touches_new_lines(self, lines: set[int]) -> bool:
        """True if any of `lines` (numbered in the commit's version of the file) is in this hunk."""
        if self.new_count == 0:
            return False
        return any(self.new_start <= n < self.new_start + self.new_count for n in lines)


@dataclass
class FileChange:
    old_path: str | None   # None if the file was created in this commit
    new_path: str
    similarity: int | None = None   # rename similarity %, if a rename
    deleted: bool = False
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def is_rename(self) -> bool:
        return self.old_path is not None and self.old_path != self.new_path


def commit_changes(repo: Path | str, sha: str) -> list[FileChange]:
    """Every file change in commit `sha`, with renames detected. -U0 keeps only changed lines."""
    out = run_git(repo, ["show", "-M", "-U0", "--no-color", "--format=", sha])
    return parse_diff(out)


def find_change(changes: list[FileChange], path: str) -> FileChange | None:
    """The change to `path` (its path *in that commit*), or None if the commit didn't touch it."""
    for change in changes:
        if change.new_path == path and not change.deleted:
            return change
    return None


def parse_diff(text: str) -> list[FileChange]:
    changes: list[FileChange] = []
    current: FileChange | None = None
    hunk: Hunk | None = None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            a, b = _split_diff_header(line)
            current = FileChange(old_path=a, new_path=b)
            changes.append(current)
            hunk = None
        elif current is None:
            continue
        elif line.startswith("new file mode"):
            current.old_path = None
        elif line.startswith("deleted file mode"):
            current.deleted = True
        elif line.startswith("rename from "):
            current.old_path = line[len("rename from "):]
        elif line.startswith("rename to "):
            current.new_path = line[len("rename to "):]
        elif line.startswith("similarity index "):
            current.similarity = int(line[len("similarity index "):].rstrip("%"))
        elif m := _HUNK.match(line):
            hunk = Hunk(int(m[1]), int(m[2] or 1), int(m[3]), int(m[4] or 1))
            current.hunks.append(hunk)
        elif hunk is not None and line.startswith("-") and not line.startswith("---"):
            hunk.removed.append(line[1:])
        elif hunk is not None and line.startswith("+") and not line.startswith("+++"):
            hunk.added.append(line[1:])
    return changes


def _split_diff_header(line: str) -> tuple[str, str]:
    # "diff --git a/old b/new" (paths with spaces are handled well enough for the MVP)
    rest = line[len("diff --git "):]
    a, _, b = rest.partition(" b/")
    return a.removeprefix("a/"), b
