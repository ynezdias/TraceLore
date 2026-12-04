from __future__ import annotations

import pytest

from tracelore.git_engine import GitError, blame, parse_line_porcelain

ORIGINAL = "def fetch():\n    retries = 3\n    return retries\n"
REINDENTED = "def fetch():\n        retries = 3\n        return retries\n"


def test_blame_returns_introducing_commit(make_repo):
    r = make_repo()
    sha = r.commit({"app.py": ORIGINAL}, "Add fetch with retry limit")
    result = blame(r.root, "app.py", 2, 2)
    assert len(result) == 1
    assert result[0].sha == sha
    assert result[0].content.strip() == "retries = 3"
    assert result[0].summary == "Add fetch with retry limit"


def test_whitespace_only_commit_is_ignored(make_repo):
    r = make_repo()
    origin = r.commit({"app.py": ORIGINAL}, "Add fetch with retry limit")
    r.commit({"app.py": REINDENTED}, "Reformat")
    assert blame(r.root, "app.py", 2, 2)[0].sha == origin


def test_rename_is_followed(make_repo):
    r = make_repo()
    origin = r.commit({"app.py": ORIGINAL}, "Add fetch with retry limit")
    r.mv("app.py", "pkg/client.py", "Move into package")
    line = blame(r.root, "pkg/client.py", 2, 2)[0]
    assert line.sha == origin
    assert line.orig_path == "app.py"


def test_ignore_rev_skips_a_commit(make_repo):
    r = make_repo()
    origin = r.commit({"app.py": ORIGINAL}, "Add fetch")
    noisy = r.commit({"app.py": ORIGINAL.replace("retries = 3", "retries = 3  # noqa")},
                     "Lint: add noqa")
    assert blame(r.root, "app.py", 2, 2)[0].sha == noisy
    assert blame(r.root, "app.py", 2, 2, ignore_revs=[noisy])[0].sha == origin


def test_invalid_range_rejected(make_repo):
    r = make_repo()
    r.commit({"app.py": ORIGINAL}, "Add fetch")
    with pytest.raises(ValueError):
        blame(r.root, "app.py", 3, 1)


def test_missing_file_raises_git_error(make_repo):
    r = make_repo()
    r.commit({"app.py": ORIGINAL}, "Add fetch")
    with pytest.raises(GitError):
        blame(r.root, "nope.py", 1, 1)


def test_parse_line_porcelain_handles_boundary_and_tabs():
    sha = "a" * 40
    output = (
        f"{sha} 1 1 1\n"
        "author Ada\nauthor-mail <ada@example.com>\nauthor-time 1700000000\n"
        "summary Initial\nboundary\nfilename x.py\n"
        "\tcode\twith tab\n"
    )
    [line] = parse_line_porcelain(output)
    assert line.boundary and line.author_mail == "ada@example.com"
    assert line.content == "code\twith tab"
