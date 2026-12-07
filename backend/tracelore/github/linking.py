"""Link a commit to its pull request, the review comments on its lines, and referenced issues."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tracelore.git_engine.git import GitError, run_git
from tracelore.github.client import GitHubClient

_REMOTE = re.compile(r"github\.com[:/](?P<owner>[\w.-]+)/(?P<name>[\w.-]+?)(?:\.git)?/?$")
_SQUASH = re.compile(r"\(#(\d+)\)\s*$")
_MERGE = re.compile(r"^Merge pull request #(\d+)")
_ISSUE_REF = re.compile(
    r"(?:\b(?P<kw>close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+)?(?<![\w/#])#(?P<num>\d+)\b",
    re.IGNORECASE,
)
MIN_MATCH_CHARS = 6   # ignore lines like ")" or "}" when matching review comments


@dataclass
class PullRequest:
    number: int
    title: str
    body: str
    url: str
    author: str
    merged_at: str | None
    link_method: str     # how we found it: commit_api | squash_subject | merge_commit


@dataclass
class IssueRef:
    number: int
    relation: str        # "closes" (fixes/closes/resolves #N) or "mentions"
    source: str          # where the reference was found: "commit" or "pr"


def parse_github_remote(url: str) -> str | None:
    """Turn an https or ssh GitHub remote URL into 'owner/name'."""
    m = _REMOTE.search(url.strip())
    return f"{m['owner']}/{m['name']}" if m else None


def repo_slug(repo: Path | str) -> str | None:
    try:
        return parse_github_remote(run_git(repo, ["remote", "get-url", "origin"]))
    except GitError:
        return None


def find_pull_request(
    client: GitHubClient, slug: str, sha: str, subject: str
) -> PullRequest | None:
    """Commit -> PR, in order: GitHub's commit-to-PR API, '(#N)' squash subject, merge message."""
    prs = client.get(f"/repos/{slug}/commits/{sha}/pulls") or []
    merged = [p for p in prs if p.get("merged_at")] or prs
    if merged:
        return _to_pr(merged[0], "commit_api")
    for pattern, method in ((_SQUASH, "squash_subject"), (_MERGE, "merge_commit")):
        if m := pattern.search(subject):
            data = client.get(f"/repos/{slug}/pulls/{m[1]}")
            if data:
                return _to_pr(data, method)
    return None


def _to_pr(data: dict[str, Any], method: str) -> PullRequest:
    return PullRequest(
        number=data["number"],
        title=data.get("title") or "",
        body=data.get("body") or "",
        url=data.get("html_url") or "",
        author=(data.get("user") or {}).get("login", ""),
        merged_at=data.get("merged_at"),
        link_method=method,
    )


def _squash(text: str) -> str:
    return "".join(text.split())


def review_comments_for_lines(
    client: GitHubClient, slug: str, pr_number: int, path: str, code_lines: list[str]
) -> list[dict[str, Any]]:
    """Review comments on `path` whose anchor lines contain one of the selected code lines.

    A review comment is anchored to the last line of its `diff_hunk`, so matching the selected
    code against the end of the hunk is robust to line numbers shifting between PR revisions.
    """
    keys = [k for k in (_squash(line) for line in code_lines) if len(k) >= MIN_MATCH_CHARS]
    if not keys:
        return []
    matches = []
    for c in client.get_all(f"/repos/{slug}/pulls/{pr_number}/comments"):
        if c.get("path") != path:
            continue
        tail = (c.get("diff_hunk") or "").splitlines()[-4:]
        anchor = _squash(" ".join(line[1:] for line in tail if line and line[0] in " +-"))
        if any(k in anchor for k in keys):
            matches.append(c)
    return matches


def issue_refs(text: str, source: str, exclude: set[int] = frozenset()) -> list[IssueRef]:
    """'#N' references in text. 'Fixes #12' -> closes; '#13' -> mentions. Ignores 'org/repo#14'."""
    found: dict[int, IssueRef] = {}
    for m in _ISSUE_REF.finditer(text or ""):
        n = int(m["num"])
        if n in exclude:
            continue
        relation = "closes" if m["kw"] else "mentions"
        if n not in found or relation == "closes":
            found[n] = IssueRef(n, relation, source)
    return list(found.values())
