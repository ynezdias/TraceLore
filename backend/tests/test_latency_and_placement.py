"""Thinking levels, enforced time budgets, block-change PR references, and placement headlines.

No network: fake Gemini client, scripted LLMs and a fake GitHub.
"""

from __future__ import annotations

import httpx
import pytest
from google.genai import errors, types

from tests.conftest import RepoBuilder
from tests.test_agent import _documented_repo, json_response, schema_of
from tests.test_gemini import api_error, gemini, reply
from tests.test_github import FakeGitHub
from tracelore.agent.loop import Budget, Gap, run_agent
from tracelore.agent.schema import SYNTHESIS_SCHEMA, VERIFIER_SCHEMA
from tracelore.agent.synthesis import compute_confidence, finalize
from tracelore.agent.tools import ToolBox
from tracelore.gemini import to_config
from tracelore.git_engine.origin import find_origin
from tracelore.investigation import Options, investigate
from tracelore.llm import LLMError, LLMTimeout, model_config
from tracelore.metrics import metrics_record
from tracelore.pipeline.evidence import gather_evidence

# -- thinking levels ---------------------------------------------------------------------------


def test_thinking_levels_per_role_default_and_override(monkeypatch):
    monkeypatch.setenv("TRACELORE_LLM_PROVIDER", "gemini")
    c = model_config()
    assert c.thinking == {"agent": "low", "synthesis": "low", "verifier": "minimal",
                          "judge": "medium"}
    assert c.as_versions()["thinking"] == c.thinking      # recorded with results and fixtures

    monkeypatch.setenv("TRACELORE_THINKING_AGENT", "Medium")
    opts = Options()
    assert (opts.agent_effort, opts.synthesis_effort, opts.verifier_effort) == (
        "medium", "low", "minimal")

    monkeypatch.setenv("TRACELORE_THINKING_VERIFIER", "max")   # a Claude-only level
    with pytest.raises(LLMError, match="TRACELORE_THINKING_VERIFIER"):
        model_config()


def test_minimal_thinking_maps_to_gemini_and_thinking_tokens_are_counted():
    cfg = to_config(types, {"model": "gemini-3.8-flash", "messages": [],
                            "output_config": {"effort": "minimal"}})
    assert cfg.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL

    llm, _ = gemini(reply(types.Part(text="ok"), out=50, thoughts=30))
    usage = llm.create(model="gemini-3.8-flash", max_tokens=10,
                       messages=[{"role": "user", "content": "hi"}]).usage
    assert (usage.output_tokens, usage.thinking_tokens) == (80, 30)   # thinking billed as output


# -- enforced time budgets ---------------------------------------------------------------------


def test_gemini_request_stops_at_its_deadline():
    llm, fake = gemini(httpx.ReadTimeout("slow"), reply(types.Part(text="never")))
    with pytest.raises(LLMTimeout):
        llm.create(model="gemini-3.8-flash", max_tokens=10, timeout_s=5,
                   messages=[{"role": "user", "content": "hi"}])
    assert len(fake.calls) == 1                                  # a timeout is not retried
    assert fake.calls[0]["config"].http_options.timeout <= 5000   # the HTTP request was capped

    # Google enforces the timeout server-side and answers 504 DEADLINE_EXCEEDED: not retried.
    deadline = errors.ServerError(504, {"error": {"code": 504, "status": "DEADLINE_EXCEEDED",
                                                  "message": "Deadline expired"}})
    llm, fake = gemini(deadline, reply(types.Part(text="never")))
    with pytest.raises(LLMTimeout, match="DEADLINE_EXCEEDED"):
        llm.create(model="gemini-3.8-flash", max_tokens=10,
                   messages=[{"role": "user", "content": "hi"}])
    assert len(fake.calls) == 1

    sleeps: list[float] = []
    retry_in_7s = {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "7s"}
    llm, fake = gemini(api_error(429, "RESOURCE_EXHAUSTED", [retry_in_7s]), sleeps=sleeps)
    with pytest.raises(LLMTimeout, match="would pass"):
        llm.create(model="gemini-3.8-flash", max_tokens=10, timeout_s=5,
                   messages=[{"role": "user", "content": "hi"}])
    assert sleeps == []                                  # didn't wait past the deadline


class _SlowAgentLLM:
    """The agent's call runs into its deadline; synthesis and verification answer at once."""

    provider = "scripted"

    def __init__(self) -> None:
        self.agent_deadlines: list[float] = []

    def create(self, **params):
        if params.get("tools"):
            self.agent_deadlines.append(params["timeout_s"])
            raise LLMTimeout("cut off at the deadline")
        if schema_of(params) == SYNTHESIS_SCHEMA:
            return json_response({
                "summary": "The retry was added because S3 timed out under load.",
                "rationale_documented": True, "limitations": [],
                "claims": [{"text": "Retries were added because S3 timed out under load.",
                            "source_ids": ["pr:7"], "support": "direct"}]})
        assert schema_of(params) == VERIFIER_SCHEMA
        return json_response({"verdicts": [{"claim": 0, "verdict": "supported", "reason": ""}],
                              "summary_supported": True})


def test_agent_over_budget_is_stopped_and_synthesis_still_runs(make_repo, tmp_path, monkeypatch):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    monkeypatch.setattr("tracelore.investigation.assess_gaps",
                        lambda *a: [Gap("reference", "pr:7 mentions #6, not looked at")])
    llm = _SlowAgentLLM()
    opts = Options(question="Why three retries and not five?", budget=Budget(max_seconds=20))
    result = investigate(r.root, "client.py", 2, 2, llm=llm, github=gh, options=opts)

    assert llm.agent_deadlines and 0 < llm.agent_deadlines[0] <= 20   # the call got the budget
    assert result.agent["stop"] == "time_budget"
    assert result.answer.mode == "full" and result.answer.claims          # synthesis went on
    assert any("20s time budget" in x for x in result.answer.limitations)
    rec = metrics_record(result, source="cli")
    assert rec["agent_stop"] == "time_budget" and "thinking" in rec["tokens"]
    assert rec["versions"]["thinking"] == {"agent": "medium", "synthesis": "high",
                                           "verifier": "medium"}       # Claude defaults


def test_agent_does_not_start_a_call_without_time_left(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    llm = _SlowAgentLLM()
    origin = find_origin(r.root, "client.py", 2, 2)
    run = run_agent(llm=llm, model="m", toolbox=ToolBox(r.root, "a/b", gh, []), context="",
                    gaps=[Gap("question", "q")], budget=Budget(max_seconds=1),
                    emit=lambda *a: None)
    assert run.stop == "time_budget" and llm.agent_deadlines == [] and origin


# -- block-change PRs: their references, confidence and the headline ----------------------------


def _block_change_repo(tmp_path, pr_body):
    (tmp_path / "repo").mkdir(parents=True)
    r = RepoBuilder(tmp_path / "repo")
    r._git("remote", "add", "origin", "https://github.com/a/b.git")
    origin = r.commit({"app.py": "def f(x):\n    if x:\n        a()\n    b()\n"}, "Add f")
    fix = r.commit({"app.py": "def f(x):\n    if x:\n        a()\n        b()\n"},
                   "Only call b when x is set (#9)")
    pr = {"number": 9, "title": "Only call b when x is set", "body": pr_body,
          "merged_at": "2024-01-02T00:00:00Z", "html_url": "u9", "user": {"login": "ada"}}
    fake = FakeGitHub({
        f"/repos/a/b/commits/{origin}/pulls": [],
        f"/repos/a/b/commits/{fix}/pulls": [],
        "/repos/a/b/pulls/9": pr,
        "/repos/a/b/issues/8": {"title": "b() crashes when x is unset", "html_url": "u8",
                                "body": "Traceback ...", "closed_at": "2024-01-02T00:01:00Z"},
        "/repos/a/b/issues/4": {"title": "Old idea", "html_url": "u4",
                                "closed_at": "2019-05-01T00:00:00Z"},
    })
    origin_obj = find_origin(r.root, "app.py", 4, 4)
    return r, origin_obj, gather_evidence(r.root, origin_obj, fake.client(tmp_path))


def test_references_in_block_change_pr_bodies_are_followed(tmp_path):
    body = ("b() crashed when x was unset, so it now only runs inside the x branch. "
            "Fixes #8, see also #4.")
    _, _, report = _block_change_repo(tmp_path, body)
    found = {e.id: (e.tier, e.relation) for e in report.evidence}
    assert found["issue:8"] == (2, "mentioned_in_restructure_pr")   # closes, and closed then
    assert found["issue:4"] == (3, "mentioned_in_restructure_pr")   # only mentioned


def test_placement_pr_raises_confidence_and_headline_names_both(tmp_path):
    body = "b() crashed when x was unset, so it now only runs inside the x branch. Fixes #8."
    _, origin, report = _block_change_repo(tmp_path, body)
    assert compute_confidence(origin, report, report.evidence).rationale_documented == "medium"
    answer = finalize(origin=origin, report=report, evidence=report.evidence, draft=None,
                      claims=[], removed=[])
    year = origin.commit.date[:4]
    assert answer.headline == (f"Origin undocumented ({year}); current placement explained "
                               f"by PR #9")
    assert answer.abstained               # the origin's own reason is still unrecorded

    # A block-change PR with an empty description explains nothing.
    _, origin, report = _block_change_repo(tmp_path / "empty", "")
    assert compute_confidence(origin, report, report.evidence).rationale_documented == "low"
    answer = finalize(origin=origin, report=report, evidence=report.evidence, draft=None,
                      claims=[], removed=[])
    assert answer.headline == "No documented rationale"

