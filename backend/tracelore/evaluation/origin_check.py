"""Week 1 exit check: score the Origin Finder against plain `git blame` on hand-labeled lines.

Cases come from a CSV file with columns:
    repo,rev,path,start,end,expected_sha,note
`repo` is a local clone path. `expected_sha` can be a short SHA. Use `rev` to pin the revision you
labeled at, so results don't change when the repo gets new commits.
"""

from __future__ import annotations

import csv
import os
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from tracelore.git_engine import origin as origin_module
from tracelore.git_engine.git import GitError, parse_line_porcelain, run_git


@dataclass
class CaseResult:
    case_id: str
    expected: str
    baseline_sha: str
    tracelore_sha: str
    skipped: int
    error: str = ""
    strong_sha: str = ""        # git blame -w -M -C -C (whole file)
    strong_irf_sha: str = ""    # the same plus the repo's .git-blame-ignore-revs, if any
    tracelore_s: float = 0.0    # Origin Finder wall time (no line history)

    @property
    def strong_ok(self) -> bool:
        return _same(self.strong_sha, self.expected)

    @property
    def strong_irf_ok(self) -> bool:
        return _same(self.strong_irf_sha, self.expected)

    @property
    def baseline_ok(self) -> bool:
        return _same(self.baseline_sha, self.expected)

    @property
    def tracelore_ok(self) -> bool:
        return _same(self.tracelore_sha, self.expected)


def _same(sha: str, expected: str) -> bool:
    return bool(sha) and sha.startswith(expected.strip().lower())


def plain_blame_sha(repo: str, rev: str, path: str, start: int, end: int) -> str:
    """Baseline B0: `git blame` with no flags, the commit owning most of the lines."""
    out = run_git(repo, ["blame", "--line-porcelain", "-L", f"{start},{end}", rev, "--", path])
    return Counter(b.sha for b in parse_line_porcelain(out)).most_common(1)[0][0]


def strong_blame_sha(repo: str, rev: str, path: str, start: int, end: int,
                     ignore_revs_file: bool = False) -> str:
    """`git blame -w -M -C -C` over the whole file at `rev` (one-line `-L` ranges hide moves from
    git's copy detection), then the commit owning most of lines start..end. With
    ignore_revs_file, also pass the repo's .git-blame-ignore-revs as it was at `rev`."""
    args = ["blame", "-w", "-M", "-C", "-C", "--line-porcelain"]
    if ignore_revs_file:
        try:
            content = run_git(repo, ["show", f"{rev}:.git-blame-ignore-revs"])
        except GitError:
            content = ""
        revs = [ln.split("#", 1)[0].strip() for ln in content.splitlines()]
        for r in filter(None, revs):
            args += ["--ignore-rev", r]
    out = run_git(repo, [*args, rev, "--", path])
    owners = [b.sha for b in parse_line_porcelain(out) if start <= b.final_line <= end]
    return Counter(owners).most_common(1)[0][0]


def load_cases(csv_path: Path) -> list[dict[str, str]]:
    with open(csv_path, newline="") as f:
        rows = [r for r in csv.DictReader(f) if r.get("repo") and not r["repo"].startswith("#")]
    required = {"repo", "rev", "path", "start", "end", "expected_sha"}
    if rows and not required <= rows[0].keys():
        raise ValueError(f"CSV needs columns: {', '.join(sorted(required))}")
    return rows


def run_cases(rows: list[dict[str, str]]) -> list[CaseResult]:
    results = []
    for row in rows:
        repo = os.path.expandvars(os.path.expanduser(row["repo"]))   # allow ~/flask, $HOME/flask
        rev, path = row["rev"] or "HEAD", row["path"]
        start, end = int(row["start"]), int(row["end"] or row["start"])
        case_id = f"{Path(repo).name}:{path}:{start}-{end}"
        try:
            base = plain_blame_sha(repo, rev, path, start, end)
            t0 = time.perf_counter()
            # Looked up at call time so evaluation.synthetic.finder_from_rev can swap it.
            origin = origin_module.find_origin(repo, path, start, end, rev=rev,
                                               include_history=False)
            elapsed = time.perf_counter() - t0
            results.append(CaseResult(
                case_id, row["expected_sha"], base, origin.commit.sha, len(origin.skipped),
                strong_sha=strong_blame_sha(repo, rev, path, start, end),
                strong_irf_sha=strong_blame_sha(repo, rev, path, start, end,
                                                ignore_revs_file=True),
                tracelore_s=elapsed))
        except (GitError, ValueError) as exc:
            results.append(CaseResult(case_id, row["expected_sha"], "", "", 0, str(exc)))
    return results
