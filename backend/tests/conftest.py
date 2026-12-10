"""Test fixtures: build small throwaway git repos with known history."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

# Never read the developer's .env (real keys) into the test process; set before any import
# of tracelore.cli or tracelore.api.app, which load .env at import time.
os.environ["TRACELORE_DOTENV"] = "off"


class RepoBuilder:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.name", "Test Author")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "commit.gpgsign", "false")

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict[str, str], message: str) -> str:
        """Write files (path -> content), commit them, and return the new SHA."""
        for rel, content in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
            self._git("add", rel)
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD")

    def mv(self, src: str, dst: str, message: str) -> str:
        (self.root / dst).parent.mkdir(parents=True, exist_ok=True)
        self._git("mv", src, dst)
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD")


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
