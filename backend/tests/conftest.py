"""Test fixtures: build small throwaway git repos with known history."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

# Never read the developer's .env (real keys) into the test process; set before any import
# of tracelore.cli or tracelore.api.app, which load .env at import time.
os.environ["TRACELORE_DOTENV"] = "off"


class RepoBuilder:
    """Commits get explicit dates one minute apart, so no two commits share a second. With the
    clock's date, fast commits could share a timestamp, and git's history walks (blame, log -L,
    rename following) order commits by date, so ties made some tests flaky."""

    START = datetime(2021, 1, 1, 12, 0, tzinfo=UTC)

    def __init__(self, root: Path) -> None:
        self.root = root
        self._n = 0
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.name", "Test Author")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "commit.gpgsign", "false")

    def _git(self, *args: str, env: dict[str, str] | None = None) -> str:
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True, env=env).stdout.strip()

    def _commit(self, message: str) -> str:
        self._n += 1
        when = (self.START + timedelta(minutes=self._n)).isoformat()
        self._git("commit", "-q", "-m", message,
                  env={**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when})
        return self._git("rev-parse", "HEAD")

    def commit(self, files: dict[str, str | None], message: str) -> str:
        """Write files (path -> content; None deletes the file), commit them, return the SHA."""
        for rel, content in files.items():
            if content is None:
                self._git("rm", "-q", rel)
                continue
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
            self._git("add", rel)
        return self._commit(message)

    def mv(self, src: str, dst: str, message: str) -> str:
        (self.root / dst).parent.mkdir(parents=True, exist_ok=True)
        self._git("mv", src, dst)
        return self._commit(message)


@pytest.fixture
def make_repo(tmp_path: Path) -> Callable[[], RepoBuilder]:
    (tmp_path / "repo").mkdir()

    def _make() -> RepoBuilder:
        return RepoBuilder(tmp_path / "repo")

    return _make


@pytest.fixture(autouse=True)
def _metrics_to_tmp(tmp_path, monkeypatch):
    """Keep tests from appending to the developer's real .tracelore/metrics.jsonl."""
    monkeypatch.setenv("TRACELORE_METRICS_FILE", str(tmp_path / "metrics.jsonl"))
    monkeypatch.delenv("TRACELORE_METRICS", raising=False)


@pytest.fixture(autouse=True)
def _pin_llm_provider(monkeypatch):
    """Tests expect the Anthropic model names, whatever keys the developer has set."""
    monkeypatch.setenv("TRACELORE_LLM_PROVIDER", "anthropic")
    for var in ("TRACELORE_MODEL", "TRACELORE_VERIFIER_MODEL", "TRACELORE_JUDGE_MODEL",
                "TRACELORE_GEMINI_TIER", "TRACELORE_LLM", "TRACELORE_LLM_FIXTURES"):
        monkeypatch.delenv(var, raising=False)
