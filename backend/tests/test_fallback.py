"""Model fallback chain: on 503 UNAVAILABLE or a timeout, retry once on the next model, and say so
everywhere (steps, answer, CLI, metrics.jsonl, results.json). Uses the fake model."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from tests.test_agent import _documented_repo
from tests.test_benchmark import LABELED
from tests.test_gemini import api_error, gemini
from tracelore import cli
from tracelore import llm as llm_module
from tracelore.evaluation.benchmark import load_questions, run_benchmark
from tracelore.investigation import Options, investigate
from tracelore.llm import (
    FakeLLM,
    FallbackLLM,
    LLMError,
    LLMResponse,
    LLMTimeout,
    LLMUnavailable,
    model_config,
)
from tracelore.metrics import metrics_path, metrics_record


class FlakyFake(FakeLLM):
    """The fake model, except that the models in `failing` answer 503 (or time out)."""

    failing: set[str] = {"fake-model"}
    timeout = False

    def __init__(self) -> None:
        self.calls: list[str] = []

    def create(self, **params) -> LLMResponse:
        self.calls.append(params["model"])
        if params["model"] in self.failing:
            if self.timeout:
                raise LLMTimeout(f"{params['model']} timed out")
            raise LLMUnavailable(f"{params['model']} unavailable (503 UNAVAILABLE)")
        return super().create(**params)


def _ask(llm, **kw) -> LLMResponse:
    return llm.create(model=kw.pop("model", "fake-model"), max_tokens=10,
                      messages=[{"role": "user", "content": "hi"}], **kw)


def test_next_model_in_the_chain_answers_once_and_it_is_recorded():
    inner = FlakyFake()
    llm = FallbackLLM(inner, ["fake-mid", "fake-lite"])
    resp = _ask(llm)                       # not in the chain: falls back to the chain's first
    assert inner.calls == ["fake-model", "fake-mid"]
    assert resp.usage.fallbacks == [{"requested": "fake-model", "used": "fake-mid",
                                     "reason": "unavailable",
                                     "detail": "fake-model unavailable (503 UNAVAILABLE)"}]
    assert llm.next_model("fake-mid") == "fake-lite" and llm.next_model("fake-lite") is None
    assert _ask(llm, model="fake-lite").usage.fallbacks == []     # no failure, no record

    # Only once: if the next model fails too, the error names both, keeping the second's type.
    inner.failing, inner.timeout = {"fake-model", "fake-mid"}, True
    with pytest.raises(LLMTimeout, match="fallback to fake-mid also failed"):
        _ask(llm)
    # The last model in the chain has nothing to fall back to.
    inner.failing = {"fake-lite"}
    with pytest.raises(LLMTimeout):
        _ask(llm, model="fake-lite")


def test_fallback_respects_the_callers_budget():
    now = [0.0]

    class Slow(FlakyFake):
        def create(self, **params):
            now[0] += 9.0                   # each attempt uses 9 s of the budget
            return super().create(**params)

    inner = Slow()
    inner.timeout = True
    llm = FallbackLLM(inner, ["fake-lite"], clock=lambda: now[0])
    with pytest.raises(LLMTimeout):
        _ask(llm, timeout_s=10.0)          # 1 s left: no time for a second model
    assert inner.calls == ["fake-model"]
    resp = _ask(llm, timeout_s=20.0)       # 11 s left: the fallback gets exactly that
    assert inner.calls[-1] == "fake-lite" and resp.usage.fallbacks[0]["reason"] == "timeout"


def test_other_errors_do_not_fall_back():
    class Broken(FlakyFake):
        def create(self, **params):
            self.calls.append(params["model"])
            raise LLMError("400 INVALID_ARGUMENT")

    inner = Broken()
    with pytest.raises(LLMError, match="400"):
        _ask(FallbackLLM(inner, ["fake-lite"]))
    assert inner.calls == ["fake-model"]


def test_gemini_503_is_not_retried_on_the_same_model():
    llm, fake = gemini(api_error(503, "UNAVAILABLE"))
    with pytest.raises(LLMUnavailable, match="503"):
        llm.create(model="gemini-3.8-flash", max_tokens=10,
                   messages=[{"role": "user", "content": "hi"}])
    assert len(fake.calls) == 1


def test_chain_comes_from_env_and_is_part_of_the_recorded_config(monkeypatch):
    monkeypatch.setenv("TRACELORE_LLM_PROVIDER", "gemini")
    assert model_config().fallbacks == ("gemini-3.6-flash", "gemini-3.5-flash-lite")
    monkeypatch.setenv("TRACELORE_MODEL_FALLBACKS", "gemini-3.5-flash-lite")
    assert model_config().as_versions()["fallbacks"] == ["gemini-3.5-flash-lite"]
    monkeypatch.setenv("TRACELORE_MODEL_FALLBACKS", "")          # empty: fallbacks off
    assert model_config().fallbacks == ()
    monkeypatch.setenv("TRACELORE_LLM_PROVIDER", "fake")
    monkeypatch.setenv("TRACELORE_MODEL_FALLBACKS", "fake-lite")
    assert isinstance(llm_module.make_llm(), FallbackLLM)
    monkeypatch.setenv("TRACELORE_MODEL_FALLBACKS", "")
    assert isinstance(llm_module.make_llm(), FakeLLM)


def test_investigation_shows_the_fallback_in_steps_answer_and_metrics(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    llm = FallbackLLM(FlakyFake(), ["fake-lite"])
    result = investigate(r.root, "client.py", 2, 2, llm=llm, github=gh,
                         options=Options(model="fake-model", verifier_model="fake-model",
                                         use_agent=False))
    a = result.answer
    assert a.mode == "full" and a.answered_by == "fake-lite"
    assert [(f.role, f.requested, f.used, f.reason) for f in a.fallbacks] == [
        ("synthesis", "fake-model", "fake-lite", "unavailable"),
        ("verifier", "fake-model", "fake-lite", "unavailable")]
    shown = [s.summary for s in result.steps if s.detail.get("kind") == "fallback"]
    assert shown == ["Fallback: fake-model was unavailable (503); synthesis answered by fake-lite",
                     "Fallback: fake-model was unavailable (503); verifier answered by fake-lite"]
    rec = metrics_record(result, source="cli")
    assert rec["answered_by"] == "fake-lite" and len(rec["fallbacks"]) == 2
    assert rec["fallbacks"][0]["role"] == "synthesis"
    assert result.to_dict()["answer"]["fallbacks"][1]["role"] == "verifier"

    # No failure: the configured model answers and nothing is recorded.
    result = investigate(r.root, "client.py", 2, 2, llm=FallbackLLM(FakeLLM(), ["fake-lite"]),
                         github=gh, options=Options(model="fake-model", use_agent=False))
    assert result.answer.answered_by == "fake-model" and result.answer.fallbacks == []


def test_cli_never_falls_back_silently(make_repo, tmp_path, monkeypatch):
    r, _, _ = _documented_repo(make_repo, tmp_path)
    monkeypatch.setenv("TRACELORE_LLM_PROVIDER", "fake")
    monkeypatch.setenv("TRACELORE_MODEL_FALLBACKS", "fake-lite")
    monkeypatch.setattr(llm_module, "FakeLLM", FlakyFake)
    res = CliRunner().invoke(cli.app, ["ask", "client.py:2", "--repo", str(r.root),
                                       "--no-github", "--no-agent"])
    assert res.exit_code == 0, res.output
    out = " ".join(res.output.split())
    assert "fallbacks fake-lite" in out
    assert "Fallback: synthesis: fake-model was unavailable (503), answered by fake-lite" in out
    assert "Answered by: fake-lite (fallback model)" in out
    rec = json.loads(metrics_path().read_text().splitlines()[-1])
    assert rec["answered_by"] == "fake-lite" and rec["fallbacks"][0]["used"] == "fake-lite"


def test_results_json_records_who_answered_and_judged(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    qdir = tmp_path / "questions"
    qdir.mkdir()
    (qdir / "q001.yaml").write_text(LABELED.format(sha=sha), encoding="utf-8")
    qs, _ = load_questions(qdir)
    models = model_config()                       # conftest pins anthropic names
    flaky = FlakyFake()
    flaky.failing = {models.model}                # answer model and judge model both 503
    llm = FallbackLLM(flaky, ["fake-lite"])
    pub = tmp_path / "eval"
    scores, path = run_benchmark(qs, ["b0", "b1"], repo_map={"a/b": str(r.root)},
                                 clone_dir=tmp_path / "c", llm=llm, github=gh, judge=llm,
                                 out_dir=pub / "results", publish_dir=pub, models=models)
    run = json.loads(path.read_text(encoding="utf-8"))
    data = json.loads((pub / "results.json").read_text(encoding="utf-8"))
    for system in ("b0", "b1"):
        pred = run["predictions"][system][0]
        assert pred["answered_by"] == "fake-lite" and pred["answer"]["answered_by"] == "fake-lite"
        assert {f["role"] for f in pred["fallbacks"]} == {"synthesis", "judge"}
        assert all(j["judge_model"] == "fake-lite" for j in pred["judgments"])
        assert data["answered_by"][system] == {"q001": "fake-lite"}
        assert data["scores"][system]["fallback_rate"] == 1.0
        assert data["scores"][system]["answered_by"] == {"fake-lite": 1}
        assert data["scores"][system]["error_rate"] == 0.0
    assert {(f["system"], f["role"], f["requested"], f["used"]) for f in data["fallbacks"]} == {
        (s, role, models.model, "fake-lite") for s in ("b0", "b1") for role in ("synthesis",
                                                                                  "judge")}
    assert "Fallback rate" in (pub / "results.md").read_text(encoding="utf-8")


def test_retries_never_stretch_a_call_past_one_request_timeout(monkeypatch):
    """Live run: a 503 fell back to flash-lite, whose 429 retries then took 9 minutes. Without
    a caller budget, the whole call (retries included) now fits in TRACELORE_LLM_TIMEOUT_S."""
    monkeypatch.setenv("TRACELORE_LLM_TIMEOUT_S", "60")
    sleeps = []
    retry_info = {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "75s"}
    llm, fake = gemini(api_error(429, "RESOURCE_EXHAUSTED", [retry_info]), sleeps=sleeps)
    with pytest.raises(LLMTimeout, match="would pass 60s"):
        llm.create(model="gemini-3.5-flash-lite", max_tokens=10,
                   messages=[{"role": "user", "content": "hi"}])
    assert sleeps == [] and len(fake.calls) == 1


def test_gemini_call_with_under_ten_seconds_left_stops_without_a_request():
    """Live run: the agent passed its last 4 s as the deadline and Google answered 400
    INVALID_ARGUMENT ("Minimum allowed deadline is 10s"). That is a time-budget stop now."""
    llm, fake = gemini()
    with pytest.raises(LLMTimeout, match="10s minimum deadline"):
        llm.create(model="gemini-3.6-flash", max_tokens=10, timeout_s=4.0,
                   messages=[{"role": "user", "content": "hi"}])
    assert fake.calls == []
