"""Phase 1 evidence gathering: from an Origin to a tiered, cited list of evidence.

Tiers (lower is stronger):
  1  direct on the lines   - origin commit + its diff, review comments anchored to these lines
  2  direct on the change  - the origin PR, issues it closes or mentions; the PR behind a block
                             change, and issues it closes (checked against the close date)
  3  contextual            - PR conversation, later and earlier commits on the lines
  4  inferred              - reserved for weaker matches (text search, time proximity)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from tracelore.git_engine.diff import commit_changes, find_change
from tracelore.git_engine.git import run_git
from tracelore.git_engine.origin import Origin
from tracelore.github.client import GitHubClient
from tracelore.github.linking import (
    IssueRef,
    PullRequest,
    find_pull_request,
    issue_refs,
    repo_slug,
    review_comments_for_lines,
)

TIER_NAMES = {1: "direct on lines", 2: "direct on change", 3: "contextual", 4: "inferred"}
MAX_EXCERPT = 1500
MAX_ISSUES = 10
MAX_PR_COMMENTS = 20
CLOSE_WINDOW_DAYS = 3   # a "closes #N" claim must match the issue really closing near merge time


@dataclass
class Evidence:
    id: str              # stable ID the answer cites, e.g. "pr:4812", "review_comment:991"
    kind: str            # commit | pull_request | review_comment | pr_comment | issue
    tier: int
    relation: str        # introduced_by | introduced_in | reviewed_in | closes | mentions | ...
    title: str
    excerpt: str = ""
    url: str = ""
    author: str = ""
    date: str = ""
    provenance: str = ""  # git | github | agent (filled in from `kind` when left empty)


@dataclass
class EvidenceReport:
    slug: str | None
    pull_request: PullRequest | None
    evidence: list[Evidence] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    origin_message: str = ""   # full message of the origin commit (confidence rules read it)


def _clip(text: str | None) -> str:
    text = (text or "").strip()
    return text if len(text) <= MAX_EXCERPT else text[:MAX_EXCERPT] + " …"


def gather_evidence(
    repo: Path | str,
    origin: Origin,
    client: GitHubClient | None,
    include_review_comments: bool = True,
) -> EvidenceReport:
    """include_review_comments=False is an evaluation ablation: skip line-anchored comments."""
    slug = repo_slug(repo)
    sha = origin.commit.sha
    base = f"https://github.com/{slug}" if slug else ""
    message = run_git(repo, ["show", "-s", "--format=%B", sha]).strip()

    report = EvidenceReport(slug=slug, pull_request=None, origin_message=message)
    ev = report.evidence
    ev.append(Evidence(
        id=f"commit:{sha[:12]}", kind="commit", tier=1, relation="introduced_by",
        title=origin.commit.subject, excerpt=_clip(message + "\n\n" + _origin_diff(repo, origin)),
        url=f"{base}/commit/{sha}" if base else "", author=origin.commit.author,
        date=origin.commit.date,
    ))

    for s in origin.structural:
        ev.append(Evidence(
            id=f"commit:{s.commit.sha[:12]}", kind="commit", tier=1, relation="restructured_by",
            title=s.commit.subject, excerpt=_clip(run_git(repo, ["show", "-s", "--format=%B",
                                                                   s.commit.sha])),
            url=f"{base}/commit/{s.commit.sha}" if base else "", author=s.commit.author,
            date=s.commit.date,
        ))

    # history is newest first: commits before the origin in the list came later.
    skipped = {s.commit.sha for s in origin.skipped} | {s.commit.sha for s in origin.structural}
    shas = [h.sha for h in origin.history]
    split = shas.index(sha) if sha in shas else len(shas)
    others = [h for h in origin.history if h.sha != sha and h.sha not in skipped]
    messages = commit_messages(repo, [h.sha for h in others])
    for h in others:
        later = shas.index(h.sha) < split
        relation = "modified_by" if later else "earlier_version"
        if later and h.subject.lower().startswith("revert"):
            relation = "reverted_by"
        ev.append(Evidence(id=f"commit:{h.sha[:12]}", kind="commit", tier=3,
                           relation=relation, title=h.subject,
                           excerpt=_clip(messages.get(h.sha, "")),
                           url=f"{base}/commit/{h.sha}" if base else "",
                           author=h.author, date=h.date))

    if not slug or client is None:
        report.notes.append("GitHub not available for this repo: only git evidence was used")
        return _sorted(report)

    pr = find_pull_request(client, slug, sha, origin.commit.subject)
    report.pull_request = pr
    if pr is not None:
        ev.append(Evidence(id=f"pr:{pr.number}", kind="pull_request", tier=2,
                           relation="introduced_in", title=pr.title, excerpt=_clip(pr.body),
                           url=pr.url, author=pr.author, date=(pr.merged_at or "")[:10]))
        code = [b.content for b in origin.lines]
        anchored = (review_comments_for_lines(client, slug, pr.number, origin.path_at_origin, code)
                    if include_review_comments else [])
        for c in anchored:
            ev.append(Evidence(id=f"review_comment:{c['id']}", kind="review_comment", tier=1,
                               relation="reviewed_in", title=f"Review comment on PR #{pr.number}",
                               excerpt=_clip(c.get("body")), url=c.get("html_url", ""),
                               author=(c.get("user") or {}).get("login", ""),
                               date=(c.get("created_at") or "")[:10]))
        comments = client.get_all(f"/repos/{slug}/issues/{pr.number}/comments", max_pages=1)
        for c in comments[:MAX_PR_COMMENTS]:
            ev.append(Evidence(id=f"pr_comment:{c['id']}", kind="pr_comment", tier=3,
                               relation="discussed_in", title=f"Comment on PR #{pr.number}",
                               excerpt=_clip(c.get("body")), url=c.get("html_url", ""),
                               author=(c.get("user") or {}).get("login", ""),
                               date=(c.get("created_at") or "")[:10]))

    restructure_prs: list[PullRequest] = []
    for s in origin.structural:
        spr = find_pull_request(client, slug, s.commit.sha, s.commit.subject)
        if spr and (not pr or spr.number != pr.number):
            restructure_prs.append(spr)
            ev.append(Evidence(id=f"pr:{spr.number}", kind="pull_request", tier=2,
                               relation="restructured_in", title=spr.title,
                               excerpt=_clip(spr.body), url=spr.url, author=spr.author,
                               date=(spr.merged_at or "")[:10]))

    if pr is None:
        if any(e.relation == "restructured_in" for e in ev):
            report.notes.append("No pull request found for the origin commit, so its own "
                                "rationale is only in its commit message; the block-change "
                                "PR explains why the line sits in its current block")
        else:
            report.notes.append("No pull request found for the origin commit; "
                                "the commit message is the only discussion on record")

    exclude = ({pr.number} if pr else set()) | {p.number for p in restructure_prs}
    origin_when = (pr.merged_at if pr else None) or origin.commit.date
    # (reference, the PR it came from when that is a block-change PR, when that change merged)
    refs: list[tuple[IssueRef, PullRequest | None, str | None]] = [
        (r, None, origin_when) for r in issue_refs(message, "commit", exclude)]
    if pr:
        refs += [(r, None, origin_when) for r in issue_refs(pr.body, "pr", exclude)]
    for spr in restructure_prs:
        when = spr.merged_at or next((s.commit.date for s in origin.structural), None)
        refs += [(r, spr, when) for r in issue_refs(spr.body, "pr", exclude)]
    seen: set[int] = set()
    # The origin's own references first, then the block-change PRs'; closing ones first.
    for ref, spr, when in sorted(refs, key=lambda x: (x[1] is not None,
                                                      x[0].relation != "closes")):
        if ref.number in seen or len(seen) >= MAX_ISSUES:
            continue
        seen.add(ref.number)
        data = client.get(f"/repos/{slug}/issues/{ref.number}")
        if not data:
            continue
        kind = "pull_request" if "pull_request" in data else "issue"
        closed_then = _closed_near(data.get("closed_at"), when)
        if spr is not None:
            # Explains the current placement, not the origin: tier 2 only when the block-change
            # PR closes it and it really closed when that PR merged.
            relation = "mentioned_in_restructure_pr"
            tier = 2 if ref.relation == "closes" and closed_then else 3
        else:
            tier, relation = 2, ref.relation
            if relation == "closes" and not closed_then:
                # e.g. "closes #3193" written for another repo: keep it, but don't trust it.
                tier, relation = 3, "claims_to_close"
                report.notes.append(f"#{ref.number} is referenced as closed, but it didn't "
                                    f"close when this change merged; treated as weak evidence")
        ev.append(Evidence(id=f"{'pr' if kind == 'pull_request' else 'issue'}:{ref.number}",
                           kind=kind, tier=tier, relation=relation,
                           title=data.get("title") or "", excerpt=_clip(data.get("body")),
                           url=data.get("html_url", ""),
                           author=(data.get("user") or {}).get("login", ""),
                           date=(data.get("created_at") or "")[:10]))
    return _sorted(report)


def _closed_near(closed_at: str | None, when: str | None) -> bool:
    if not closed_at or not when:
        return False
    gap = date.fromisoformat(closed_at[:10]) - date.fromisoformat(when[:10])
    return abs(gap.days) <= CLOSE_WINDOW_DAYS


def _origin_diff(repo: Path | str, origin: Origin) -> str:
    """The lines the origin commit added to the selected range, as diff text."""
    change = find_change(commit_changes(repo, origin.commit.sha), origin.path_at_origin)
    if change is None:
        return ""
    wanted = {b.orig_line for b in origin.lines}
    hunks = [h for h in change.hunks if h.touches_new_lines(wanted)]
    return "\n".join(f"+{line}" for h in hunks for line in h.added)


def commit_messages(repo: Path | str, shas: list[str]) -> dict[str, str]:
    """Full messages for several commits in one git call."""
    if not shas:
        return {}
    out = run_git(repo, ["show", "-s", "--format=%x1e%H%x1f%B", *shas])
    messages = {}
    for record in out.split("\x1e"):
        full, sep, body = record.partition("\x1f")
        if sep:
            messages[full.strip()] = body.strip()
    return messages


def _sorted(report: EvidenceReport) -> EvidenceReport:
    for e in report.evidence:
        if not e.provenance:
            e.provenance = "git" if e.kind in ("commit", "file") else "github"
    report.evidence.sort(key=lambda e: e.tier)   # stable: keeps gathering order inside a tier
    return report
