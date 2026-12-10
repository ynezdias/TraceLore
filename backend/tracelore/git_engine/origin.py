"""The Origin Finder: walk back past cosmetic commits to the change that gave lines meaning."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from tracelore.git_engine.classifier import Verdict, classify_commit, is_indent_sensitive
from tracelore.git_engine.git import BlameLine, GitError, blame, run_git

MAX_HOPS = 8


@dataclass
class CommitInfo:
    sha: str
    author: str
    date: str        # YYYY-MM-DD
    subject: str


@dataclass
class SkippedCommit:
    commit: CommitInfo
    verdict: Verdict


@dataclass
class Origin:
    commit: CommitInfo
    verdict: Verdict
    path_at_origin: str
    lines: list[BlameLine]
    skipped: list[SkippedCommit] = field(default_factory=list)
    # Commits that kept the text but moved it into a different block (newest first).
    structural: list[SkippedCommit] = field(default_factory=list)
    history: list[CommitInfo] = field(default_factory=list)   # git log -L, newest first
    notes: list[str] = field(default_factory=list)            # limitations worth showing


def find_origin(
    repo: Path | str,
    path: str,
    start: int,
    end: int,
    rev: str = "HEAD",
    max_hops: int = MAX_HOPS,
    include_history: bool = True,
    classify: bool = True,
    whole_file: bool = True,
) -> Origin:
    """Find the commit that gave lines [start, end] of `path` their current meaning.

    classify=False turns the cosmetic-commit classifier off (an evaluation ablation): the origin is
    then simply the commit `git blame -w -M -C -C` returns, after the repo's ignore-revs.

    whole_file (v3) blames the whole file at each hop and keeps the selected lines, so git's move
    and copy detection (-M, -C -C) sees whole blocks; whole_file=False blames only the selected
    lines (v2 and earlier), which is faster on big files but misses most moves.
    """
    ignored: list[str] = load_ignore_revs(repo, rev)
    skipped: list[SkippedCommit] = []
    structural: list[SkippedCommit] = []
    cur_path, cur_rev, cur_start, cur_end = path, rev, start, end

    for _ in range(max_hops + 1):
        # In Python/YAML, indentation is meaning, so don't let blame hide whitespace changes.
        lines = blame(repo, cur_path, cur_start, cur_end, rev=cur_rev, ignore_revs=ignored,
                      ignore_whitespace=not is_indent_sensitive(cur_path), whole_file=whole_file)
        sha = Counter(b.sha for b in lines).most_common(1)[0][0]
        own = [b for b in lines if b.sha == sha]
        path_then = own[0].orig_path or cur_path

        if own[0].boundary or _is_root(repo, sha):
            verdict = Verdict("meaningful", "first commit in the repository's history")
            break
        if sha in ignored:
            # git couldn't attribute the lines any further back than this commit.
            verdict = Verdict("meaningful", "earliest commit git can attribute these lines to")
            break
        if not classify:
            verdict = Verdict("meaningful", "cosmetic-commit classifier disabled")
            break

        verdict = classify_commit(repo, sha, path_then, {b.orig_line for b in own})
        if verdict.is_structural and len(skipped) + len(structural) < max_hops:
            # Record it, then keep walking to where the text itself came from.
            structural.append(SkippedCommit(commit_info(repo, sha), verdict))
            ignored.append(sha)
            continue
        if not verdict.is_cosmetic or len(skipped) + len(structural) >= max_hops:
            break
        skipped.append(SkippedCommit(commit_info(repo, sha), verdict))
        if verdict.moved_from:
            # git lost track of the lines; continue from the file they came from.
            cur_path, old_lines = verdict.moved_from
            cur_rev, cur_start, cur_end = f"{sha}^", min(old_lines), max(old_lines)
        else:
            ignored.append(sha)

    history: list[CommitInfo] = []
    notes: list[str] = []
    if include_history:
        try:
            history = line_history(repo, path, start, end, rev)
        except GitError as exc:
            # History is context, not the answer: don't fail the trace over it.
            notes.append(f"line history unavailable: {exc}")

    return Origin(
        commit=commit_info(repo, sha),
        verdict=verdict,
        path_at_origin=path_then,
        lines=own,
        skipped=skipped,
        structural=structural,
        history=history,
        notes=notes,
    )


def line_history(repo: Path | str, path: str, start: int, end: int, rev: str = "HEAD",
                 limit: int = 50) -> list[CommitInfo]:
    """Every commit that touched lines [start, end], newest first (git log -L)."""
    out = run_git(repo, ["log", f"-L{start},{end}:{path}", "-s", f"-n{limit}",
                         "--format=%x1e%H%x1f%an%x1f%as%x1f%s", rev])
    commits = []
    for record in out.split("\x1e"):
        record = record.strip()
        if record:
            sha, author, date, subject = record.split("\x1f", 3)
            commits.append(CommitInfo(sha, author, date, subject))
    return commits


def commit_info(repo: Path | str, sha: str) -> CommitInfo:
    out = run_git(repo, ["show", "-s", "--format=%H%x1f%an%x1f%as%x1f%s", sha]).strip()
    full, author, date, subject = out.split("\x1f", 3)
    return CommitInfo(full, author, date, subject)


def load_ignore_revs(repo: Path | str, rev: str = "HEAD") -> list[str]:
    """SHAs from the repo's own .git-blame-ignore-revs file, if it has one."""
    try:
        text = run_git(repo, ["show", f"{rev}:.git-blame-ignore-revs"])
    except GitError:
        return []
    shas = []
    for line in text.splitlines():
        token = line.split("#", 1)[0].strip()
        if token:
            shas.append(token)
    return shas


def _is_root(repo: Path | str, sha: str) -> bool:
    return len(run_git(repo, ["rev-list", "--parents", "-n1", sha]).split()) == 1
