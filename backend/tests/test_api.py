from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from tests.test_agent import _documented_repo, json_response, schema_of
from tracelore.agent.schema import SYNTHESIS_SCHEMA, VERIFIER_SCHEMA
from tracelore.api import app as api
from tracelore.api.db import Repository, make_sessionmaker
from tracelore.api.repos import RepoError, parse_repo_url
from tracelore.llm import ScriptedLLM
from tracelore.metrics import metrics_path


class InlineExecutor:
    """Runs background jobs at once so tests need no sleeps."""

    def submit(self, fn, *args):
        fn(*args)


@pytest.fixture
def client(tmp_path, monkeypatch):
    state = api.app.state
    saved = (state.sessions, state.llm_factory, state.github_factory, state.executor)
    state.sessions = make_sessionmaker(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    state.executor = InlineExecutor()
    state.llm_factory = lambda: None
    state.github_factory = lambda: None
    yield TestClient(api.app)
    state.sessions, state.llm_factory, state.github_factory, state.executor = saved


def _add_repo(path) -> str:
    with api.sessions()() as s:
        s.add(Repository(id="r1", url="https://github.com/a/b", owner="a", name="b",
                         clone_path=str(path), status="ready", default_branch="main"))
        s.commit()
    return "r1"


def test_parse_repo_url_accepts_only_public_github_urls():
    assert parse_repo_url("https://github.com/pallets/flask") == ("pallets", "flask")
    assert parse_repo_url("https://github.com/pallets/flask.git/") == ("pallets", "flask")
    for bad in ["git@github.com:a/b.git", "https://gitlab.com/a/b", "file:///etc",
                "https://github.com/a/b/../../c", "https://github.com/-a/b"]:
        with pytest.raises(RepoError):
            parse_repo_url(bad)


def test_health(client):
    body = client.get("/api/health").json()
    assert body["ok"] and body["llm"] == "off"


def test_add_repository_rejects_bad_url(client):
    assert client.post("/api/repositories", json={"url": "ftp://x"}).status_code == 422


def test_unexpected_clone_error_marks_the_repo_failed(client):
    def no_cache_dir():
        raise PermissionError("[Errno 13] Permission denied: '.tracelore'")

    api.app.state.github_factory = no_cache_dir
    rid = client.post("/api/repositories", json={"url": "https://github.com/a/b"}).json()["id"]
    repo = client.get(f"/api/repositories/{rid}").json()
    assert repo["status"] == "failed" and "Permission" not in repo["error"]


def test_tree_and_file(client, make_repo):
    r = make_repo()
    sha = r.commit({"src/a.py": "x = 1\n", "b.txt": "hi\n"}, "init")
    rid = _add_repo(r.root)
    tree = client.get(f"/api/repositories/{rid}/tree").json()
    assert tree["rev"] == sha and sorted(tree["files"]) == ["b.txt", "src/a.py"]
    f = client.get(f"/api/repositories/{rid}/file", params={"path": "src/a.py"}).json()
    assert f["content"] == "x = 1\n" and f["url"].endswith(f"/blob/{sha}/src/a.py")
    assert client.get(f"/api/repositories/{rid}/file",
                      params={"path": "../etc/passwd"}).status_code == 422
    assert client.get(f"/api/repositories/{rid}/file",
                      params={"path": "nope.py"}).status_code == 404
    assert client.get("/api/repositories/missing").status_code == 404


def test_investigation_runs_and_streams_steps(client, make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)

    def handler(params):
        if schema_of(params) == SYNTHESIS_SCHEMA:
            return json_response({
                "summary": "Retries were added because S3 timed out under load.",
                "rationale_documented": True, "limitations": [],
                "claims": [{"text": "S3 timed out under load.", "source_ids": ["pr:7"],
                            "support": "direct"}]})
        if schema_of(params) == VERIFIER_SCHEMA:
            return json_response({"verdicts": [{"claim": 0, "verdict": "supported",
                                                "reason": ""}], "summary_supported": True})
        raise AssertionError("no agent expected")

    api.app.state.llm_factory = lambda: ScriptedLLM(handler=handler)
    api.app.state.github_factory = lambda: gh
    rid = _add_repo(r.root)

    bad = client.post("/api/investigations", json={
        "repo_id": rid, "path": "client.py", "start_line": 2, "end_line": 99})
    assert bad.status_code == 422

    started = client.post("/api/investigations", json={
        "repo_id": rid, "sha": "main", "path": "client.py", "start_line": 2, "end_line": 2})
    assert started.status_code == 200 and started.json()["sha"] == sha
    inv_id = started.json()["id"]

    inv = client.get(f"/api/investigations/{inv_id}").json()
    assert inv["status"] == "done", inv["error"]
    assert not inv["answer"]["abstained"]
    assert inv["answer"]["claims"][0]["source_ids"] == ["pr:7"]
    assert "pr:7" in {e["id"] for e in inv["evidence"]}
    assert inv["steps"] and inv["steps"][-1]["phase"] == "done"
    m = inv["metrics"]                     # saved on the investigation and logged
    assert m["schema_version"] == 1 and m["source"] == "api"
    assert m["repo"] == "https://github.com/a/b" and m["claims_drafted"] == 1
    logged = [json.loads(x) for x in metrics_path().read_text().splitlines()]
    assert logged == [m]

    with client.stream("GET", f"/api/investigations/{inv_id}/events") as resp:
        text = "".join(resp.iter_text())
    events = [blk for blk in text.split("\n\n") if blk.strip()]
    assert events[-1].startswith("event: done")
    steps = [json.loads(b.split("data: ", 1)[1]) for b in events if "event: step" in b]
    assert [s["seq"] for s in steps] == [s["seq"] for s in inv["steps"]]

    # Reconnecting with Last-Event-ID only replays what the client has not seen.
    last = steps[-2]["seq"]
    with client.stream("GET", f"/api/investigations/{inv_id}/events",
                       headers={"Last-Event-ID": str(last)}) as resp:
        again = "".join(resp.iter_text())
    assert again.count("event: step") == 1


def test_investigation_failure_is_reported(client, make_repo):
    r = make_repo()
    r.commit({"a.py": "x = 1\n"}, "init")
    rid = _add_repo(r.root)

    def boom():
        raise RuntimeError("kaput")

    api.app.state.github_factory = boom
    inv_id = client.post("/api/investigations", json={
        "repo_id": rid, "path": "a.py", "start_line": 1, "end_line": 1}).json()["id"]
    inv = client.get(f"/api/investigations/{inv_id}").json()
    assert inv["status"] == "failed" and "kaput" in inv["error"]
    with client.stream("GET", f"/api/investigations/{inv_id}/events") as resp:
        assert "event: failed" in "".join(resp.iter_text())


def test_health_reports_provider_and_free_tier_warning(client, monkeypatch):
    from tracelore.llm import FREE_TIER_WARNING, FakeLLM

    monkeypatch.setenv("TRACELORE_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("TRACELORE_GEMINI_TIER", "free")
    gemini_like = FakeLLM()
    gemini_like.provider = "gemini"
    api.app.state.llm_factory = lambda: gemini_like
    body = client.get("/api/health").json()
    assert body["llm"] == "gemini" and body["free_tier"] is True
    assert body["warning"] == FREE_TIER_WARNING
    assert body["models"] == {"answer": "gemini-3.8-flash", "verifier": "gemini-3.5-flash-lite"}


def test_health_explains_evidence_only_mode_when_no_key_is_set(client, monkeypatch):
    from tracelore.llm import NO_PROVIDER_NOTICE, default_llm

    monkeypatch.delenv("TRACELORE_LLM_PROVIDER")
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    api.app.state.llm_factory = default_llm
    body = client.get("/api/health").json()
    assert body["llm"] == "off" and body["warning"] == NO_PROVIDER_NOTICE


def test_repos_in_preload_list_are_cloned_at_startup(client, monkeypatch):
    cloned = []
    monkeypatch.setattr(api, "clone_or_update",
                        lambda owner, name, dest: cloned.append((owner, name)) or ("main", "abc"))
    monkeypatch.setenv("TRACELORE_PRELOAD_REPOS", "https://github.com/pallets/flask, ftp://x")
    with TestClient(api.app) as c:                   # runs the startup hook
        repos = c.get("/api/repositories").json()
    assert cloned == [("pallets", "flask")]          # the bad URL is refused, not fatal
    assert [(r["owner"], r["name"], r["status"]) for r in repos] == [("pallets", "flask",
                                                                       "ready")]
