"""Safe wrappers around the git CLI.

Every call uses an argument list (never a shell string) and a timeout, so repository content and
user input can't be interpreted as shell commands.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_TIMEOUT_S = 60


class GitError(RuntimeError):
    """A git command failed or timed out."""


def run_git(repo: Path | str, args: list[str], timeout: float = DEFAULT_TIMEOUT_S) -> str:
    """Run `git -C <repo> <args...>` and return stdout."""
    cmd = ["git", "-C", str(repo), *args]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            # Decode as UTF-8 whatever the OS code page; bytes that aren't UTF-8 (old Latin-1
            # files, binaries) become U+FFFD instead of crashing.
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            # Never let repo config spawn editors, pagers or credential prompts.
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat"},
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git timed out after {timeout}s: {' '.join(args[:3])}") from exc
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or f"git exited with {result.returncode}")
    return result.stdout


@dataclass
class BlameLine:
    """One line of `git blame --line-porcelain` output."""

    sha: str
    orig_line: int          # line number in the commit that introduced it
    final_line: int         # line number at the blamed revision
    content: str
    author: str = ""
    author_mail: str = ""
    author_time: int = 0
    summary: str = ""
    orig_path: str = ""     # path in the introducing commit (differs after renames/moves)
    boundary: bool = False  # True if the line predates the history git could see
    extra: dict[str, str] = field(default_factory=dict)


def blame(
    repo: Path | str,
    path: str,
    start: int,
    end: int,
    rev: str = "HEAD",
    ignore_revs: Iterable[str] = (),
    detect_moves: bool = True,
    ignore_whitespace: bool = True,
    whole_file: bool = False,
) -> list[BlameLine]:
    """Blame lines [start, end] of `path` at `rev`.

    -w ignores whitespace; -M follows lines moved within the file; -C -C follows lines copied or
    moved from other files changed in the same commit (or the commit creating the file).

    whole_file blames every line and then keeps [start, end]. git only detects a moved or copied
    block of at least 20 (-M) or 40 (-C) alphanumeric characters, counted over the lines it is
    asked about, so `-L` on one or two lines hides most moves; the whole file doesn't.
    """
    if start < 1 or end < start:
        raise ValueError(f"invalid line range {start},{end}")
    args = ["blame", "--line-porcelain"]
    if not whole_file:
        args += ["-L", f"{start},{end}"]
    if ignore_whitespace:
        args.append("-w")
    if detect_moves:
        args += ["-M", "-C", "-C"]
    for sha in ignore_revs:
        args += ["--ignore-rev", sha]
    args += [rev, "--", path]
    lines = parse_line_porcelain(run_git(repo, args))
    if whole_file:
        lines = [b for b in lines if start <= b.final_line <= end]
        if not lines:
            raise GitError(f"{path} has no lines {start}-{end} at {rev}")
    return lines


def parse_line_porcelain(output: str) -> list[BlameLine]:
    """Parse `git blame --line-porcelain` output into BlameLine records."""
    lines: list[BlameLine] = []
    current: BlameLine | None = None
    for raw in output.splitlines():
        if current is None:
            parts = raw.split()
            # Header: <40-hex sha> <orig line> <final line> [<group size>]
            current = BlameLine(sha=parts[0], orig_line=int(parts[1]),
                                final_line=int(parts[2]), content="")
            continue
        if raw.startswith("\t"):
            current.content = raw[1:]
            lines.append(current)
            current = None
            continue
        key, _, value = raw.partition(" ")
        if key == "author":
            current.author = value
        elif key == "author-mail":
            current.author_mail = value.strip("<>")
        elif key == "author-time":
            current.author_time = int(value)
        elif key == "summary":
            current.summary = value
        elif key == "filename":
            current.orig_path = value
        elif key == "boundary":
            current.boundary = True
        else:
            current.extra[key] = value
    return lines
