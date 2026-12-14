"""Demo mode: recorded answers for preset lines, a daily limit per visitor, the quota guard."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tests.test_agent import _documented_repo, json_response, schema_of
from tests.test_api import InlineExecutor, _add_repo
from tracelore import cli
from tracelore.agent.schema import SYNTHESIS_SCHEMA, VERIFIER_SCHEMA
from tracelore.api import app as api
from tracelore.api.db import make_sessionmaker
from tracelore.api.demo import (
    LIMIT_NOTICE,
    QUOTA_NOTICE,
    LiveLimit,
    QuotaGuard,
    Recordings,
    client_ip,
    next_pacific_midnight,
)
from tracelore.gemini import QuotaExhausted
from tracelore.github import GitHubClient
from tracelore.llm import LLMUnavailable, ScriptedLLM

LINE = {"path": "client.py", "start_line": 2, "end_line": 2}


def answering(params):
    if schema_of(params) == SYNTHESIS_SCHEMA:
        return json_response({
            "summary": "Retries were added because S3 timed out under load.",
            "rationale_documented": True, "limitations": [],
            "claims": [{"text": "S3 timed out under load.", "source_ids": ["pr:7"],
                        "support": "direct"}]})
    if schema_of(params) == VERIFIER_SCHEMA:
        return json_response({"verdicts": [{"claim": 0, "verdict": "supported", "reason": ""}],
                              "summary_supported": True})
    raise AssertionError("no agent expected")


def must_not_run():
    raise AssertionError("a recorded answer needs no model or GitHub")


@pytest.fixture
def client(tmp_path):
    state = api.app.state
    names = ("sessions", "llm_factory", "github_factory", "executor", "demos", "live_limit",
             "quota", "proxy_hops")
    saved = {n: getattr(state, n) for n in names}
    state.sessions = make_sessionmaker(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    state.executor = InlineExecutor()
    state.llm_factory = lambda: None
    state.github_factory = lambda: None
    state.demos = Recordings([])
    state.live_limit = LiveLimit(0)
    state.quota = QuotaGuard()
    state.proxy_hops = 0
    yield TestClient(api.app)
    for n, v in saved.items():
        setattr(state, n, v)


def _record(monkeypatch, repo, gh, out, llm):
    monkeypatch.setattr("tracelore.llm.default_llm", lambda: llm)
    monkeypatch.setattr(GitHubClient, "from_env", staticmethod(lambda: gh))
    return CliRunner().invoke(cli.app, [
        "record-demo", "client.py:2", "--url", "https://github.com/a/b", "--repo", str(repo),
        "--rev", "main", "--out", str(out)], terminal_width=200)


def test_recorded_demo_line_is_served_at_once_without_model_or_github(
        client, make_repo, tmp_path, monkeypatch):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    out = tmp_path / "demos"
    res = _record(monkeypatch, r.root, gh, out, ScriptedLLM(handler=answering))
    assert res.exit_code == 0, res.output
    [saved] = out.glob("*.json")
    assert saved.name == f"b-client-2-{sha[:10]}.json"
    rec = json.loads(saved.read_text(encoding="utf-8"))
    assert rec["sha"] == sha and rec["result"]["answer"]["claims"]

    api.app.state.demos = Recordings.load(out)
    api.app.state.llm_factory = must_not_run
    api.app.state.github_factory = must_not_run
    rid = _add_repo(r.root)
    started = client.post("/api/investigations", json={"repo_id": rid, "sha": "main", **LINE})
    assert started.json()["status"] == "done" and started.json()["recorded"]
    inv = client.get(f"/api/investigations/{started.json()['id']}").json()
    assert inv["status"] == "done" and inv["recorded"]["at"] == rec["recorded_at"]
    assert inv["answer"] == rec["result"]["answer"]
    assert [e["id"] for e in inv["evidence"]] == [e["id"] for e in rec["result"]["evidence"]]
    assert [s["summary"] for s in inv["steps"]] == [s["summary"] for s in rec["result"]["steps"]]
    with client.stream("GET", f"/api/investigations/{inv['id']}/events") as resp:
        text = "".join(resp.iter_text())
    assert text.count("event: step") == len(inv["steps"]) and "event: done" in text

    # Another question, or other lines, are investigated live.
    api.app.state.llm_factory = lambda: None
    api.app.state.github_factory = lambda: gh
    for body in ({**LINE, "question": "Why three?"}, {**LINE, "start_line": 1, "end_line": 1}):
        other = client.post("/api/investigations", json={"repo_id": rid, **body}).json()
        assert "recorded" not in other
        assert client.get(f"/api/investigations/{other['id']}").json()["recorded"] is None


def test_record_demo_refuses_an_answer_the_model_did_not_write(make_repo, tmp_path, monkeypatch):
    r, _, gh = _documented_repo(make_repo, tmp_path)

    def overloaded(params):
        raise LLMUnavailable("503 UNAVAILABLE")

    out = tmp_path / "demos"
    res = _record(monkeypatch, r.root, gh, out, ScriptedLLM(handler=overloaded))
    assert res.exit_code == 1 and "Not recorded" in res.output
    assert not list(out.glob("*.json"))


def test_live_answers_are_limited_per_visitor_then_evidence_only(client, make_repo, tmp_path):
    r, _, gh = _documented_repo(make_repo, tmp_path)
    llm = ScriptedLLM(handler=answering)
    api.app.state.llm_factory = lambda: llm
    api.app.state.github_factory = lambda: gh
    api.app.state.live_limit = LiveLimit(1)
    api.app.state.proxy_hops = 1
    rid = _add_repo(r.root)

    def ask(ip):
        started = client.post("/api/investigations", json={"repo_id": rid, **LINE},
                              headers={"X-Forwarded-For": f"6.6.6.6, {ip}"}).json()
        return started, client.get(f"/api/investigations/{started['id']}").json()

    started, inv = ask("1.1.1.1")
    assert started["notice"] is None and inv["notice"] is None
    assert inv["answer"]["mode"] != "evidence_only" and inv["answer"]["claims"]
    calls = len(llm.requests)

    started, inv = ask("1.1.1.1")              # same visitor, a forged first entry: limited
    assert started["notice"] == inv["notice"] == LIMIT_NOTICE.format(n=1)
    assert inv["answer"]["mode"] == "evidence_only" and inv["evidence"]
    assert len(llm.requests) == calls          # no model calls

    started, inv = ask("2.2.2.2")              # another visitor still gets a live answer
    assert inv["notice"] is None and inv["answer"]["claims"]


def test_daily_limit_resets_at_midnight_pacific():
    now = [datetime(2026, 12, 15, 7, 30, tzinfo=UTC)]          # 23:30 PST
    limit = LiveLimit(2, clock=lambda: now[0])
    assert limit.take("a") and limit.take("a") and not limit.take("a")
    assert limit.take("b")
    now[0] += timedelta(minutes=31)                              # 00:01 PST, a new day
    assert limit.take("a")
    assert all(LiveLimit(0).take("a") for _ in range(50))        # 0: no limit


def test_client_ip_ignores_entries_the_visitor_can_forge():
    assert client_ip("10.0.0.1", "9.9.9.9", hops=0) == "10.0.0.1"
    assert client_ip("10.0.0.1", "9.9.9.9, 1.2.3.4", hops=1) == "1.2.3.4"
    assert client_ip("10.0.0.1", "9.9.9.9, 1.2.3.4, 10.0.0.2", hops=2) == "1.2.3.4"
    assert client_ip("10.0.0.1", "1.2.3.4", hops=2) == "10.0.0.1"
    assert client_ip(None, None, hops=1) == "unknown"


def test_used_up_gemini_quota_gives_evidence_only_answers_until_it_resets(
        client, make_repo, tmp_path):
    r, _, gh = _documented_repo(make_repo, tmp_path)

    def quota(params):
        raise QuotaExhausted("Gemini daily quota used up")

    llm = ScriptedLLM(handler=quota)
    now = [datetime(2026, 12, 15, 20, 0, tzinfo=UTC)]          # 12:00 PST
    api.app.state.quota = QuotaGuard(clock=lambda: now[0])
    api.app.state.llm_factory = lambda: llm
    api.app.state.github_factory = lambda: gh
    rid = _add_repo(r.root)

    first = client.post("/api/investigations", json={"repo_id": rid, **LINE}).json()
    inv = client.get(f"/api/investigations/{first['id']}").json()
    assert inv["answer"]["mode"] == "evidence_only" and inv["notice"] == QUOTA_NOTICE
    assert client.get("/api/health").json()["demo"]["quota_used_up"]
    calls = len(llm.requests)

    second = client.post("/api/investigations", json={"repo_id": rid, **LINE}).json()
    assert second["notice"] == QUOTA_NOTICE and len(llm.requests) == calls

    now[0] = datetime(2026, 12, 16, 8, 1, tzinfo=UTC)          # 00:01 PST
    assert not api.app.state.quota.exhausted()


def test_next_pacific_midnight():
    assert (next_pacific_midnight(datetime(2026, 12, 14, 20, 0, tzinfo=UTC))
            == datetime(2026, 12, 15, 8, 0, tzinfo=UTC))


def test_health_shows_demo_settings(client):
    api.app.state.live_limit = LiveLimit(5)
    demo = client.get("/api/health").json()["demo"]
    assert demo == {"recordings": 0, "live_answers_per_day": 5, "quota_used_up": False,
                    "client_ip": "testclient"}


def test_shipped_recordings_load():
    for rec in Recordings.load()._by_key.values():
        assert rec["result"]["answer"]["mode"] != "evidence_only"
        assert len(rec["sha"]) == 40 and rec["repo"].startswith("https://github.com/")
