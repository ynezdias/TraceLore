"""Cloning public GitHub repositories, safely.

Only https://github.com/OWNER/NAME URLs are accepted, and the clone URL is rebuilt from the parsed
owner and name rather than passed through. Clones skip checkout (TraceLore reads files with
`git show REV:PATH`), so no repository file is ever written to disk as a working tree, and no repo
code, hook or install step runs.
"""

from __future__ import annotations

import re
from pathlib import Path

from tracelore.git_engine.git import GitError, run_git
from tracelore.github.client import GitHubClient, GitHubError

_URL = re.compile(r"^https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/"
                  r"([A-Za-z0-9_.][A-Za-z0-9_.-]{0,99}?)"
                  r"(?:\.git)?/?$")
CLONE_TIMEOUT_S = 600
MAX_REPO_KB = 1_000_000          # about 1 GB, the plan's size cap
MAX_FILE_BYTES = 512 * 1024


class RepoError(ValueError):
    pass


def parse_repo_url(url: str) -> tuple[str, str]:
    m = _URL.match((url or "").strip())
    if not m or m[1] in (".", "..") or m[2] in (".", ".."):
        raise RepoError("Enter a public GitHub repository URL, like https://github.com/pallets/flask")
    return m[1], m[2]


def check_repo(github: GitHubClient | None, owner: str, name: str) -> None:
    """Refuse private, missing or oversized repos before cloning (when GitHub is reachable)."""
    if github is None:
        return
    try:
        data = github.get(f"/repos/{owner}/{name}")
    except GitHubError:
        return   # can't check; the clone itself will fail if the repo doesn't exist
    if not data:
        raise RepoError(f"github.com/{owner}/{name} was not found (or is private)")
    if data.get("private"):
        raise RepoError("Private repositories are not supported yet")
    if (data.get("size") or 0) > MAX_REPO_KB:
        raise RepoError(f"Repository is larger than {MAX_REPO_KB // 1000} MB")


def clone_or_update(owner: str, name: str, dest: Path) -> tuple[str, str]:
    """Clone (or fetch) the default branch. Returns (default branch, HEAD SHA)."""
    url = f"https://github.com/{owner}/{name}.git"
    if (dest / ".git").exists() or (dest / "HEAD").exists():
        branch = run_git(dest, ["symbolic-ref", "--short", "HEAD"]).strip()
        run_git(dest, ["fetch", "--quiet", "--no-tags", "--update-head-ok", "origin",
                       f"+refs/heads/{branch}:refs/heads/{branch}"], timeout=CLONE_TIMEOUT_S)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            run_git(dest.parent, ["clone", "--quiet", "--no-checkout", "--single-branch",
                                  "--no-tags", url, dest.name], timeout=CLONE_TIMEOUT_S)
        except GitError as exc:
            raise RepoError(f"Clone failed: {exc}") from exc
        branch = run_git(dest, ["symbolic-ref", "--short", "HEAD"]).strip()
    head = run_git(dest, ["rev-parse", "HEAD"]).strip()
    return branch, head


def list_files(repo: Path, rev: str) -> list[str]:
    out = run_git(repo, ["ls-tree", "-r", "--name-only", "-z", rev])
    return [p for p in out.split("\0") if p]


def read_file(repo: Path, rev: str, path: str) -> str:
    if not path or path.startswith(("-", "/")) or ".." in Path(path).parts:
        raise RepoError("Invalid path")
    size = run_git(repo, ["cat-file", "-s", f"{rev}:{path}"]).strip()
    if int(size) > MAX_FILE_BYTES:
        raise RepoError(f"File is larger than {MAX_FILE_BYTES // 1024} KB")
    text = run_git(repo, ["show", f"{rev}:{path}"])
    if "\0" in text:
        raise RepoError("Binary file")
    return text


def resolve(repo: Path, rev: str) -> str:
    if not rev or rev.startswith("-"):
        raise RepoError("Invalid revision")
    try:
        return run_git(repo, ["rev-parse", "--verify", f"{rev}^{{commit}}"]).strip()
    except GitError as exc:
        raise RepoError(f"Unknown revision {rev}") from exc
