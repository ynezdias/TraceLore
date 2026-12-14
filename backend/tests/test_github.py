from __future__ import annotations

import httpx
import pytest

from tracelore.git_engine.origin import find_origin
from tracelore.github import GitHubClient, GitHubError
from tracelore.github.linking import (
    find_pull_request,
    issue_refs,
    parse_github_remote,
    review_comments_for_lines,
)
from tracelore.pipeline.evidence import gather_evidence

CODE = "def fetch(url):\n    retries = 3\n    return retries\n"


class FakeGitHub:
    """Routes 'GET /path' to canned JSON, records requests, and supports ETags."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        body = self.routes.get(request.url.path)
        if body is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if isinstance(body, list) and request.url.params.get("page", "1") != "1":
            body = []
        return httpx.Response(200, json=body, headers={"etag": '"v1"'})

    def client(self, tmp_path) -> GitHubClient:
        return GitHubClient(token="t", cache_dir=tmp_path / "cache",
                            transport=httpx.MockTransport(self))


def test_parse_github_remote():
    assert parse_github_remote("https://github.com/pallets/flask.git") == "pallets/flask"
    assert parse_github_remote("git@github.com:pallets/flask.git") == "pallets/flask"
    assert parse_github_remote("https://gitlab.com/a/b.git") is None


def test_issue_refs_closes_mentions_and_cross_repo():
    refs = issue_refs("Fixes #12. See #13 and other/repo#14, ref #7", "pr", exclude={7})
    assert [(r.number, r.relation) for r in refs] == [(12, "closes"), (13, "mentions")]


def test_etag_cache_serves_304(tmp_path):
    fake = FakeGitHub({"/repos/a/b/pulls/1": {"number": 1}})
    gh = fake.client(tmp_path)
    assert gh.get("/repos/a/b/pulls/1") == {"number": 1}
    assert gh.get("/repos/a/b/pulls/1") == {"number": 1}
    assert fake.seen[1].headers["if-none-match"] == '"v1"'
    assert gh.cache_hits == 1


def test_error_without_cache_raises(tmp_path):
    def boom(request):
        return httpx.Response(500, text="oops")
    gh = GitHubClient(cache_dir=tmp_path, transport=httpx.MockTransport(boom))
    with pytest.raises(GitHubError):
        gh.get("/repos/a/b")


def test_pr_found_by_api_then_squash_subject_fallback(tmp_path):
    pr = {"number": 7, "title": "Add retry", "merged_at": "2024-01-02T00:00:00Z",
          "html_url": "https://github.com/a/b/pull/7", "user": {"login": "ada"}, "body": ""}
    fake = FakeGitHub({"/repos/a/b/commits/abc/pulls": [pr], "/repos/a/b/pulls/7": pr})
    gh = fake.client(tmp_path)
    assert find_pull_request(gh, "a/b", "abc", "Add retry").link_method == "commit_api"
    found = find_pull_request(gh, "a/b", "zzz", "Add retry (#7)")
    assert found.number == 7 and found.link_method == "squash_subject"
    assert find_pull_request(gh, "a/b", "zzz", "No reference") is None


def test_review_comments_matched_by_anchor_code(tmp_path):
    comments = [
        {"id": 1, "path": "client.py", "body": "Why 3?",
         "diff_hunk": "@@ -0,0 +1,2 @@\n+def fetch(url):\n+    retries = 3"},
        {"id": 2, "path": "other.py", "body": "x", "diff_hunk": "+    retries = 3"},
        {"id": 3, "path": "client.py", "body": "nit", "diff_hunk": "+    return retries"},
    ]
    fake = FakeGitHub({"/repos/a/b/pulls/7/comments": comments})
    got = review_comments_for_lines(fake.client(tmp_path), "a/b", 7, "client.py",
                                    ["    retries = 3"])
    assert [c["id"] for c in got] == [1]


def test_gather_evidence_tiers_end_to_end(make_repo, tmp_path):
    r = make_repo()
    r._git("remote", "add", "origin", "https://github.com/a/b.git")
    sha = r.commit({"client.py": CODE}, "Add retry for S3 timeouts (#7)\n\nFixes #5")
    pr = {"number": 7, "title": "Add retry", "merged_at": "2024-01-02T00:00:00Z",
          "html_url": "https://github.com/a/b/pull/7", "user": {"login": "ada"},
          "body": "S3 times out under load. Related to #6."}
    fake = FakeGitHub({
        f"/repos/a/b/commits/{sha}/pulls": [],
        "/repos/a/b/pulls/7": pr,
        "/repos/a/b/pulls/7/comments": [
            {"id": 99, "path": "client.py", "body": "Should this back off?",
             "html_url": "u99", "user": {"login": "bob"},
             "diff_hunk": "@@ -0,0 +1,2 @@\n+def fetch(url):\n+    retries = 3"}],
        "/repos/a/b/issues/7/comments": [{"id": 50, "body": "LGTM", "html_url": "u50"}],
        "/repos/a/b/issues/5": {"title": "S3 timeouts", "body": "Requests time out",
                                "html_url": "u5", "closed_at": "2024-01-02T00:05:00Z"},
        "/repos/a/b/issues/6": {"title": "Earlier PR", "pull_request": {}, "html_url": "u6"},
    })
    report = gather_evidence(r.root, find_origin(r.root, "client.py", 2, 2), fake.client(tmp_path))

    got = [(e.tier, e.id, e.relation) for e in report.evidence]
    assert got == [
        (1, f"commit:{sha[:12]}", "introduced_by"),
        (1, "review_comment:99", "reviewed_in"),
        (2, "pr:7", "introduced_in"),
        (2, "issue:5", "closes"),
        (2, "pr:6", "mentions"),
        (3, "pr_comment:50", "discussed_in"),
    ]
    assert report.pull_request.link_method == "squash_subject"
    assert "+    retries = 3" in report.evidence[0].excerpt
    assert report.evidence[0].url == f"https://github.com/a/b/commit/{sha}"


def test_no_pr_is_reported_honestly(make_repo, tmp_path):
    r = make_repo()
    r._git("remote", "add", "origin", "git@github.com:a/b.git")
    sha = r.commit({"client.py": CODE}, "Add retry")
    fake = FakeGitHub({f"/repos/a/b/commits/{sha}/pulls": []})
    report = gather_evidence(r.root, find_origin(r.root, "client.py", 2, 2), fake.client(tmp_path))
    assert report.pull_request is None
    assert any("commit message is the only" in n for n in report.notes)


def test_non_github_repo_uses_git_only(make_repo):
    r = make_repo()
    r.commit({"client.py": CODE}, "Add retry")
    report = gather_evidence(r.root, find_origin(r.root, "client.py", 2, 2), client=None)
    assert [e.kind for e in report.evidence] == ["commit"]
    assert report.notes


def test_history_split_into_later_and_earlier_commits(make_repo):
    r = make_repo()
    first = r.commit({"client.py": CODE}, "Add retry")
    origin = r.commit({"client.py": CODE.replace("3", "5")}, "Raise retries")
    later = r.commit({"client.py": CODE.replace("3", "7")}, "Raise again")
    report = gather_evidence(r.root, find_origin(r.root, "client.py", 2, 2, rev=origin),
                             client=None)
    assert [e.id for e in report.evidence][0] == f"commit:{origin[:12]}"
    rel = {e.id: e.relation for e in report.evidence[1:]}
    assert rel == {f"commit:{first[:12]}": "earlier_version"}
    report = gather_evidence(r.root, find_origin(r.root, "client.py", 2, 2), client=None)
    assert report.evidence[0].id == f"commit:{later[:12]}"
    assert {e.relation for e in report.evidence[1:]} == {"earlier_version"}


@pytest.mark.parametrize("before, after, line", [
    # into an existing block
    ("def f(x):\n    if x:\n        a()\n    b(x, retries=3)\n",
     "def f(x):\n    if x:\n        a()\n        b(x, retries=3)\n", 4),
    # out of an existing block
    ("def f(x):\n    if x:\n        a()\n        b(x, retries=3)\n",
     "def f(x):\n    if x:\n        a()\n    b(x, retries=3)\n", 4),
])
def test_reindent_origin_keeps_where_the_text_was_written(make_repo, before, after, line):
    # v3 answers with the re-indent commit; the commit that wrote the text must still be cited.
    from tracelore.agent.synthesis import build_timeline

    r = make_repo()
    written = r.commit({"app.py": before}, "Add b with retries")
    moved = r.commit({"app.py": after}, "Reformat")
    origin = find_origin(r.root, "app.py", line, line)
    assert origin.commit.sha == moved
    report = gather_evidence(r.root, origin, client=None)
    rel = {e.id: e.relation for e in report.evidence}
    assert rel[f"commit:{written[:12]}"] == "earlier_version"
    kinds = {t.source_ids[0]: t.kind for t in build_timeline(origin, report.evidence)}
    assert kinds[f"commit:{written[:12]}"] == "earlier"


def test_closes_claim_downgraded_when_issue_did_not_close_then(make_repo, tmp_path):
    r = make_repo()
    r._git("remote", "add", "origin", "https://github.com/a/b.git")
    sha = r.commit({"client.py": CODE}, "Add retry (#7)")
    pr = {"number": 7, "title": "Add retry", "merged_at": "2024-01-02T00:00:00Z",
          "html_url": "u7", "user": {"login": "ada"}, "body": "closes #3"}
    fake = FakeGitHub({
        f"/repos/a/b/commits/{sha}/pulls": [pr],
        "/repos/a/b/pulls/7/comments": [],
        "/repos/a/b/issues/7/comments": [],
        "/repos/a/b/issues/3": {"title": "Unrelated 2019 issue", "html_url": "u3",
                                "closed_at": "2019-05-01T00:00:00Z"},
    })
    report = gather_evidence(r.root, find_origin(r.root, "client.py", 2, 2), fake.client(tmp_path))
    issue = next(e for e in report.evidence if e.id == "issue:3")
    assert (issue.tier, issue.relation) == (3, "claims_to_close")
    assert any("#3" in n for n in report.notes)


def test_no_pr_note_points_to_block_change_pr(make_repo, tmp_path):
    r = make_repo()
    r._git("remote", "add", "origin", "https://github.com/a/b.git")
    origin = r.commit({"app.py": "def f(x):\n    a()\n    y = 1\n    b()\n"}, "Add f")
    fix = r.commit({"app.py": "def f(x):\n    a()\n    if x:\n        b()\n"},
                   "Only call b when x is set (#9)")
    pr = {"number": 9, "title": "Only call b when x is set", "body": "b() crashed without x",
          "merged_at": "2024-01-02T00:00:00Z", "html_url": "u9", "user": {"login": "ada"}}
    fake = FakeGitHub({
        f"/repos/a/b/commits/{origin}/pulls": [],
        f"/repos/a/b/commits/{fix}/pulls": [],
        "/repos/a/b/pulls/9": pr,
    })
    report = gather_evidence(r.root, find_origin(r.root, "app.py", 4, 4), fake.client(tmp_path))
    assert report.pull_request is None
    assert ("pr:9", "restructured_in") in [(e.id, e.relation) for e in report.evidence]
    assert any("block-change" in n for n in report.notes)
    assert not any("only discussion on record" in n for n in report.notes)


def test_ask_prints_the_timeline_with_the_earlier_version(make_repo, monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from tracelore import cli

    monkeypatch.setenv("TRACELORE_METRICS_FILE", str(tmp_path / "metrics.jsonl"))
    r = make_repo()
    written = r.commit({"app.py": "def f(x):\n    if x:\n        a()\n    b(x, retries=3)\n"},
                       "Add b with retries")
    moved = r.commit({"app.py": "def f(x):\n    if x:\n        a()\n        b(x, retries=3)\n"},
                     "Only call b when x is set")
    res = CliRunner().invoke(cli.app, ["ask", "app.py:4", "--repo", str(r.root),
                                       "--no-llm", "--no-github"], terminal_width=200)
    assert res.exit_code == 0, res.output
    timeline = res.output[res.output.index("Timeline"):]
    assert f"commit:{written[:12]}" in timeline and f"commit:{moved[:12]}" in timeline
    assert timeline.index("earlier") < timeline.index("origin")
