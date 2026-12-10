"""Read-only tools for the phase 2 agent (plan section 5).

Every tool validates its input before touching git or GitHub: SHAs must be hex, paths must be
relative and can't start with "-", and git always gets an argument list. No tool fetches an
arbitrary URL. Each result is added to the evidence list under a stable ID the answer can cite.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from tracelore.git_engine.git import GitError, run_git
from tracelore.git_engine.origin import line_history
from tracelore.github.client import GitHubClient, GitHubError
from tracelore.pipeline.evidence import Evidence, _clip, commit_messages

MAX_OUTPUT = 8000
MAX_FILE_LINES = 200
_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _schema(props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(props),
            "additionalProperties": False}


_INT = {"type": "integer"}
_STR = {"type": "string"}

TOOLS: list[dict[str, Any]] = [
    {"name": "get_issue", "strict": True,
     "description": "Fetch a GitHub issue (or PR) of this repository by number: title, state, "
                    "body and its first comments. Use it to follow a #N reference.",
     "input_schema": _schema({"number": _INT})},
    {"name": "get_pr_discussion", "strict": True,
     "description": "Fetch a pull request's body, review comments and conversation by number.",
     "input_schema": _schema({"number": _INT})},
    {"name": "get_commit", "strict": True,
     "description": "Fetch a commit's full message, author, date and list of changed files.",
     "input_schema": _schema({"sha": _STR})},
    {"name": "get_commit_diff", "strict": True,
     "description": "Fetch the diff a commit made to one file (path as of that commit).",
     "input_schema": _schema({"sha": _STR, "path": _STR})},
    {"name": "get_file_at_commit", "strict": True,
     "description": f"Read lines of a file as it was at a commit (at most {MAX_FILE_LINES} "
                    "lines per call), to see the code around the selection at that time.",
     "input_schema": _schema({"path": _STR, "sha": _STR, "start_line": _INT, "end_line": _INT})},
    {"name": "search_history", "strict": True,
     "description": "Find commits that added or removed a string (regex=false, like git log -S) "
                    "or changed lines matching a regex (regex=true, like git log -G). Optionally "
                    "limit to a path; pass an empty string for the whole repo. Returns up to 15 "
                    "commits. Matches are weak (inferred) evidence.",
     "input_schema": _schema({"pattern": _STR, "regex": {"type": "boolean"}, "path": _STR})},
    {"name": "get_line_history", "strict": True,
     "description": "List every commit that touched a line range of a file at a revision, "
                    "newest first (git log -L).",
     "input_schema": _schema({"path": _STR, "start_line": _INT, "end_line": _INT, "sha": _STR})},
]


class ToolError(ValueError):
    """Bad tool input or a failed lookup; reported back to the model as an error result."""


def _sha(value: Any) -> str:
    if not isinstance(value, str) or not _SHA.match(value):
        raise ToolError("sha must be 7-40 hexadecimal characters")
    return value.lower()


def _path(value: Any, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not allow_empty):
        raise ToolError("path must be a non-empty string")
    if (value.startswith(("-", "/", "\\")) or ".." in Path(value).parts or ":" in value
            or len(value) > 300):
        raise ToolError("path must be a relative path inside the repository")
    return value


def _int(value: Any, name: str, low: int = 1) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < low:
        raise ToolError(f"{name} must be an integer >= {low}")
    return value


class ToolBox:
    def __init__(self, repo: Path | str, slug: str | None, github: GitHubClient | None,
                 evidence: list[Evidence]) -> None:
        self.repo = repo
        self.slug = slug
        self.github = github
        self.evidence = evidence
        self.base = f"https://github.com/{slug}" if slug else ""

    # -- helpers ---------------------------------------------------------------------------

    def _known(self, eid: str) -> Evidence | None:
        return next((e for e in self.evidence if e.id == eid), None)

    def _add(self, ev: Evidence) -> str:
        """Add evidence unless it's already there (never downgrade a stronger tier)."""
        if self._known(ev.id) is None:
            ev.provenance = "agent"
            self.evidence.append(ev)
        return ev.id

    def _gh(self) -> tuple[GitHubClient, str]:
        if self.github is None or not self.slug:
            raise ToolError("GitHub is not available for this repository")
        return self.github, self.slug

    def _commit_ev(self, sha: str, tier: int, relation: str) -> Evidence:
        out = run_git(self.repo, ["show", "-s", "--format=%H%x1f%an%x1f%as%x1f%s%x1f%B", sha])
        full, author, day, subject, body = out.split("\x1f", 4)
        return Evidence(id=f"commit:{full[:12]}", kind="commit", tier=tier, relation=relation,
                        title=subject, excerpt=_clip(body), author=author, date=day,
                        url=f"{self.base}/commit/{full}" if self.base else "")

    # -- dispatch --------------------------------------------------------------------------

    def run(self, name: str, args: dict[str, Any]) -> tuple[str, bool, list[str]]:
        """Run a tool. Returns (output text, is_error, evidence IDs it added or touched)."""
        handler = getattr(self, f"tool_{name}", None)
        if handler is None or name not in {t["name"] for t in TOOLS}:
            return f"Unknown tool: {name}", True, []
        try:
            text, ids = handler(**args)
        except TypeError:
            return "Wrong arguments for this tool", True, []
        except (ToolError, GitError, GitHubError) as exc:
            return f"Error: {exc}", True, []
        if len(text) > MAX_OUTPUT:
            text = text[:MAX_OUTPUT] + "\n… (truncated)"
        listed = ", ".join(ids) if ids else "none"
        return (f"<tool_output evidence_ids=\"{listed}\">\n{text}\n</tool_output>\n"
                f"Cite these as: {listed}"), False, ids

    # -- tools -----------------------------------------------------------------------------

    def tool_get_issue(self, number: int) -> tuple[str, list[str]]:
        gh, slug = self._gh()
        n = _int(number, "number")
        data = gh.get(f"/repos/{slug}/issues/{n}")
        if not data:
            raise ToolError(f"#{n} not found in {slug}")
        is_pr = "pull_request" in data
        eid = f"{'pr' if is_pr else 'issue'}:{n}"
        comments = gh.get_all(f"/repos/{slug}/issues/{n}/comments", max_pages=1)[:10]
        thread = "\n\n".join(f"[{(c.get('user') or {}).get('login', '?')}, "
                             f"{(c.get('created_at') or '')[:10]}] {c.get('body') or ''}"
                             for c in comments)
        body = data.get("body") or ""
        self._add(Evidence(id=eid, kind="pull_request" if is_pr else "issue", tier=3,
                           relation="followed_reference", title=data.get("title") or "",
                           excerpt=_clip(body + ("\n\nComments:\n" + thread if thread else "")),
                           url=data.get("html_url", ""),
                           author=(data.get("user") or {}).get("login", ""),
                           date=(data.get("created_at") or "")[:10]))
        text = (f"#{n} {data.get('title')} ({data.get('state')}, opened "
                f"{(data.get('created_at') or '')[:10]}, closed "
                f"{(data.get('closed_at') or 'never')[:10]})\n\n{body}\n\nComments:\n{thread}")
        return text, [eid]

    def tool_get_pr_discussion(self, number: int) -> tuple[str, list[str]]:
        gh, slug = self._gh()
        n = _int(number, "number")
        pr = gh.get(f"/repos/{slug}/pulls/{n}")
        if not pr:
            raise ToolError(f"PR #{n} not found in {slug}")
        ids = [self._add(Evidence(
            id=f"pr:{n}", kind="pull_request", tier=3, relation="followed_reference",
            title=pr.get("title") or "", excerpt=_clip(pr.get("body")), url=pr.get("html_url", ""),
            author=(pr.get("user") or {}).get("login", ""), date=(pr.get("merged_at") or "")[:10],
        ))]
        parts = [f"PR #{n}: {pr.get('title')}\n{pr.get('body') or ''}"]
        reviews = gh.get_all(f"/repos/{slug}/pulls/{n}/comments", max_pages=1)[:10]
        talk = gh.get_all(f"/repos/{slug}/issues/{n}/comments", max_pages=1)[:10]
        for kind, items in (("review_comment", reviews), ("pr_comment", talk)):
            for c in items:
                who = (c.get("user") or {}).get("login", "?")
                where = f" on {c.get('path')}" if c.get("path") else ""
                ids.append(self._add(Evidence(
                    id=f"{kind}:{c['id']}", kind=kind, tier=3, relation="discussed_in",
                    title=f"{kind.replace('_', ' ').capitalize()} on PR #{n}{where}",
                    excerpt=_clip(c.get("body")), url=c.get("html_url", ""), author=who,
                    date=(c.get("created_at") or "")[:10])))
                parts.append(f"[{kind}:{c['id']} by {who}{where}] {c.get('body') or ''}")
        return "\n\n".join(parts), ids

    def tool_get_commit(self, sha: str) -> tuple[str, list[str]]:
        sha = _sha(sha)
        ev = self._commit_ev(sha, 3, "related_commit")
        eid = self._add(ev)
        stat = run_git(self.repo, ["show", "--stat", "--format=", sha])
        return (f"{ev.title}\n{ev.author}, {ev.date}\n\n{ev.excerpt}\n\nFiles:\n{stat}"), [eid]

    def tool_get_commit_diff(self, sha: str, path: str) -> tuple[str, list[str]]:
        sha, path = _sha(sha), _path(path)
        diff = run_git(self.repo, ["show", "--format=", "--no-color", "-U3", sha, "--", path])
        if not diff.strip():
            raise ToolError(f"commit {sha[:12]} did not change {path}")
        ev = self._commit_ev(sha, 3, "related_commit")
        known = self._known(ev.id)
        if known is None:
            ev.excerpt = _clip(ev.excerpt + "\n\n" + diff)
        eid = self._add(ev)
        return diff, [eid]

    def tool_get_file_at_commit(self, path: str, sha: str, start_line: int, end_line: int,
                                ) -> tuple[str, list[str]]:
        path, sha = _path(path), _sha(sha)
        start, end = _int(start_line, "start_line"), _int(end_line, "end_line")
        if end < start:
            raise ToolError("end_line must be >= start_line")
        end = min(end, start + MAX_FILE_LINES - 1)
        lines = run_git(self.repo, ["show", f"{sha}:{path}"]).splitlines()
        if start > len(lines):
            raise ToolError(f"{path} has only {len(lines)} lines at {sha[:12]}")
        end = min(end, len(lines))
        snippet = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(start, end + 1))
        full = run_git(self.repo, ["rev-parse", "--verify", f"{sha}^{{commit}}"]).strip()
        eid = f"file:{full[:12]}:{path}#L{start}-L{end}"
        self._add(Evidence(id=eid, kind="file", tier=3, relation="code_context",
                           title=f"{path} lines {start}-{end} at {full[:12]}",
                           excerpt=_clip(snippet),
                           url=f"{self.base}/blob/{full}/{path}#L{start}-L{end}" if self.base
                           else ""))
        return snippet, [eid]

    def tool_search_history(self, pattern: str, regex: bool, path: str) -> tuple[str, list[str]]:
        if not isinstance(pattern, str) or not 0 < len(pattern) <= 200:
            raise ToolError("pattern must be 1-200 characters")
        path = _path(path, allow_empty=True)
        args = ["log", f"-G{pattern}" if regex else f"-S{pattern}", "-n15",
                "--format=%H%x1f%an%x1f%as%x1f%s"]
        if path:
            args += ["--", path]
        out = run_git(self.repo, args, timeout=30)
        rows = [line.split("\x1f", 3) for line in out.splitlines() if line.count("\x1f") == 3]
        if not rows:
            return "No commits matched.", []
        messages = commit_messages(self.repo, [r[0] for r in rows])
        ids, lines = [], []
        for full, author, day, subject in rows:
            eid = self._add(Evidence(
                id=f"commit:{full[:12]}", kind="commit", tier=4, relation="possibly_related_to",
                title=subject, excerpt=_clip(messages.get(full, "")), author=author, date=day,
                url=f"{self.base}/commit/{full}" if self.base else ""))
            ids.append(eid)
            lines.append(f"{eid}  {day}  {author}  {subject}")
        return "\n".join(lines), ids

    def tool_get_line_history(self, path: str, start_line: int, end_line: int, sha: str,
                              ) -> tuple[str, list[str]]:
        path, sha = _path(path), _sha(sha)
        start, end = _int(start_line, "start_line"), _int(end_line, "end_line")
        if end < start:
            raise ToolError("end_line must be >= start_line")
        commits = line_history(self.repo, path, start, end, rev=sha, limit=20)
        messages = commit_messages(self.repo, [c.sha for c in commits])
        ids, lines = [], []
        for c in commits:
            eid = self._add(Evidence(
                id=f"commit:{c.sha[:12]}", kind="commit", tier=3, relation="line_history",
                title=c.subject, excerpt=_clip(messages.get(c.sha, "")), author=c.author,
                date=c.date, url=f"{self.base}/commit/{c.sha}" if self.base else ""))
            ids.append(eid)
            lines.append(f"{eid}  {c.date}  {c.author}  {c.subject}")
        return "\n".join(lines) or "No commits touched those lines.", ids
