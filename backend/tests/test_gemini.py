"""Gemini provider, provider selection, prices, recordings, rate limits and resumable runs.

No network: a fake google-genai client returns SDK response objects.
"""

from __future__ import annotations

import json
import os
from datetime import date

import pytest
from google.genai import errors, types
from typer.testing import CliRunner

from tests.test_agent import _documented_repo, json_response, schema_of
from tests.test_benchmark import LABELED
from tracelore import cli
from tracelore.agent.loop import Budget, Gap, run_agent
from tracelore.agent.schema import SYNTHESIS_SCHEMA, VERIFIER_SCHEMA
from tracelore.agent.synthesis import synthesize
from tracelore.agent.tools import ToolBox
from tracelore.evaluation.benchmark import BenchmarkStopped, load_questions, run_benchmark
from tracelore.gemini import SIGNATURE, GeminiLLM, QuotaExhausted
from tracelore.git_engine.origin import find_origin
from tracelore.investigation import investigate
from tracelore.llm import (
    FREE_TIER_WARNING,
    FakeLLM,
    LLMError,
    LLMRefusal,
    ModelConfig,
    RateLimitedLLM,
    RecordReplayLLM,
    ScriptedLLM,
    Usage,
    default_llm,
    estimate_cost,
    model_config,
    recorded_config,
    text_response,
)
from tracelore.metrics import metrics_record
from tracelore.pipeline.evidence import gather_evidence


class FakeGenai:
    """Stands in for genai.Client: returns queued responses or raises queued errors."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.models = self

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def reply(*parts, finish="STOP", prompt=1000, cached=200, out=50, thoughts=30):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)),
                                    finish_reason=finish)],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt, cached_content_token_count=cached,
            candidates_token_count=out, thoughts_token_count=thoughts),
        model_version="gemini-3.8-flash")


def gemini(*outcomes, sleeps=None):
    fake = FakeGenai(*outcomes)
    llm = GeminiLLM(client=fake, sleep=(sleeps.append if sleeps is not None else lambda s: None))
    return llm, fake


def api_error(code, status, details=()):
    return errors.ClientError(code, {"error": {"code": code, "status": status,
                                               "message": status, "details": list(details)}})


# -- provider selection ------------------------------------------------------------------------


def test_provider_is_picked_from_keys_and_models_from_env(monkeypatch):
    for var in ("TRACELORE_LLM_PROVIDER", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    none = model_config()                                 # no key: evidence-only, with a notice
    assert none.provider == "none" and not none.enabled and "evidence-only" in none.warning
    assert default_llm() is None
    monkeypatch.setenv("TRACELORE_LLM_PROVIDER", "fake")   # the fake model only when named
    assert model_config().provider == "fake" and isinstance(default_llm(), FakeLLM)
    monkeypatch.delenv("TRACELORE_LLM_PROVIDER")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert model_config().provider == "anthropic" and not model_config().warning

    monkeypatch.setenv("GEMINI_API_KEY", "x")              # Gemini wins when both are set
    g = model_config()
    assert (g.provider, g.model, g.verifier_model, g.judge_model) == (
        "gemini", "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.6-flash")
    assert g.judge_model != g.model                        # the judge is a different model
    assert g.free_tier and g.warning == FREE_TIER_WARNING

    monkeypatch.setenv("TRACELORE_MODEL", "gemini-3.6-flash")
    monkeypatch.setenv("TRACELORE_JUDGE_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("TRACELORE_GEMINI_TIER", "paid")
    g = model_config()
    assert (g.model, g.judge_model, g.free_tier, g.warning) == (
        "gemini-3.6-flash", "gemini-3.8-flash", False, "")

    monkeypatch.setenv("TRACELORE_LLM_PROVIDER", "openai")
    with pytest.raises(LLMError):
        model_config()


def test_prices_per_provider_and_date():
    u = Usage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_input_tokens=1_000_000)
    assert estimate_cost("gemini-3.8-flash", u, on=date(2026, 12, 10)) == pytest.approx(4.575)
    assert estimate_cost("gemini-3.8-flash", u, on=date(2027, 1, 1)) == pytest.approx(9.15)
    assert estimate_cost("claude-opus-5-5", u) == pytest.approx(24.40)
    assert estimate_cost("gemini-9-unknown", u) is None    # unknown: no estimate, not $0


# -- request and response translation ----------------------------------------------------------


def test_structured_output_request_and_usage():
    draft = {"summary": "s", "rationale_documented": True, "claims": [], "limitations": []}
    llm, fake = gemini(reply(types.Part(text=json.dumps(draft))))
    got, usage = synthesize(llm, model="gemini-3.8-flash", question="Why?", context="ctx",
                            evidence=[], effort="high")
    assert got == draft
    cfg = fake.calls[0]["config"]
    assert cfg.response_mime_type == "application/json"
    assert cfg.response_json_schema == SYNTHESIS_SCHEMA
    assert cfg.thinking_config.thinking_level == types.ThinkingLevel.HIGH
    assert cfg.automatic_function_calling.disable and cfg.system_instruction
    assert fake.calls[0]["contents"][0].role == "user"
    # 1000 prompt tokens of which 200 cached; thinking tokens are billed as output.
    assert usage.input_tokens == 800 and usage.cache_read_input_tokens == 200
    assert usage.output_tokens == 80
    assert usage.cost_usd > 0 and usage.unpriced_calls == 0


def test_agent_loop_round_trips_function_calls_and_thought_signatures(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    origin = find_origin(r.root, "client.py", 2, 2)
    report = gather_evidence(r.root, origin, gh)
    call = types.Part(function_call=types.FunctionCall(id="call-1", name="get_issue",
                                                       args={"number": 5}),
                      thought_signature=b"sig-bytes")
    llm, fake = gemini(reply(call), reply(types.Part(text="CLOSED: issue - #5 explains it")))
    run = run_agent(llm=llm, model="gemini-3.8-flash",
                    toolbox=ToolBox(r.root, "a/b", gh, report.evidence), context="ctx",
                    gaps=[Gap("issue", "Read issue #5")], budget=Budget(), emit=lambda *a: None)
    assert run.stop == "done" and run.tool_calls == 1 and run.notes.startswith("CLOSED")

    first_cfg = fake.calls[0]["config"]
    names = {f.name for f in first_cfg.tools[0].function_declarations}
    assert "get_issue" in names
    mode = first_cfg.tool_config.function_calling_config.mode
    assert mode == types.FunctionCallingConfigMode.ANY        # the first turn must call a tool
    later = fake.calls[1]["config"].tool_config.function_calling_config.mode
    assert later == types.FunctionCallingConfigMode.AUTO

    history = fake.calls[1]["contents"]
    model_turn, tool_turn = history[1], history[2]
    assert model_turn.role == "model"
    sent = model_turn.parts[0]
    assert sent.function_call.id == "call-1" and sent.thought_signature == b"sig-bytes"
    response = tool_turn.parts[0].function_response
    assert (response.id, response.name) == ("call-1", "get_issue")
    assert "result" in response.response


def test_tools_off_turn_and_signature_kept_in_blocks():
    llm, fake = gemini(reply(types.Part(text="done", thought_signature=b"s2")))
    resp = llm.create(model="gemini-3.8-flash", max_tokens=100, system="sys",
                      tools=[{"name": "get_issue", "description": "d", "strict": True,
                              "input_schema": {"type": "object", "properties": {}}}],
                      tool_choice={"type": "none"},
                      messages=[{"role": "user", "content": "hi"}],
                      cache_control={"type": "ephemeral"})
    mode = fake.calls[0]["config"].tool_config.function_calling_config.mode
    assert mode == types.FunctionCallingConfigMode.NONE
    assert resp.content[0][SIGNATURE] and resp.stop_reason == "end_turn"
    # The block (signature included) survives a JSON round trip, as recordings need.
    again = json.loads(json.dumps(resp.to_dict()))
    llm2, fake2 = gemini(reply(types.Part(text="ok")))
    llm2.create(model="gemini-3.8-flash", max_tokens=10, messages=[
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": again["content"]},
        {"role": "user", "content": "more"}])
    assert fake2.calls[0]["contents"][1].parts[0].thought_signature == b"s2"


# -- errors and free-tier limits ---------------------------------------------------------------


def test_rate_limits_are_retried_with_the_suggested_delay():
    sleeps = []
    retry_info = {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "7s"}
    llm, fake = gemini(api_error(429, "RESOURCE_EXHAUSTED", [retry_info]),
                       errors.ServerError(500, {"error": {"code": 500, "status": "INTERNAL"}}),
                       reply(types.Part(text="ok")), sleeps=sleeps)
    resp = llm.create(model="gemini-3.8-flash", max_tokens=10,
                      messages=[{"role": "user", "content": "hi"}])
    assert resp.text == "ok" and llm.retries == 2 and sleeps[0] == 7.0 and len(fake.calls) == 3


def test_daily_quota_stops_at_once_and_other_errors_map_to_llm_errors():
    daily = {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}
    llm, fake = gemini(api_error(429, "RESOURCE_EXHAUSTED", [daily]))
    with pytest.raises(QuotaExhausted, match="daily quota"):
        llm.create(model="gemini-3.8-flash", max_tokens=10, messages=[{"role": "user",
                                                                       "content": "hi"}])
    assert len(fake.calls) == 1

    llm, fake = gemini(api_error(400, "INVALID_ARGUMENT"))
    with pytest.raises(LLMError, match="400"):
        llm.create(model="gemini-3.8-flash", max_tokens=10, messages=[{"role": "user",
                                                                       "content": "hi"}])
    assert len(fake.calls) == 1                                 # not retried

    llm, _ = gemini(reply(types.Part(text=""), finish="SAFETY"))
    with pytest.raises(LLMRefusal):
        llm.create(model="gemini-3.8-flash", max_tokens=10, messages=[{"role": "user",
                                                                       "content": "hi"}])


def test_missing_key_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(LLMError, match="GEMINI_API_KEY"):
        GeminiLLM().create(model="gemini-3.8-flash", max_tokens=5,
                           messages=[{"role": "user", "content": "hi"}])


def test_rate_limiter_spaces_live_calls():
    now = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s

    inner = ScriptedLLM(handler=lambda p: text_response("x"))
    limited = RateLimitedLLM(inner, rpm=10, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        limited.create(model="m", messages=[])
    assert sleeps == [6.0, 6.0] and len(inner.requests) == 3


# -- recordings, fake model, metrics -----------------------------------------------------------


def test_recordings_store_provider_and_models_for_keyless_replay(tmp_path, monkeypatch):
    models = ModelConfig("gemini", "gemini-3.8-flash", "gemini-3.5-flash-lite",
                         "gemini-3.6-flash", free_tier=True)
    params = {"model": "gemini-3.8-flash", "max_tokens": 5,
              "messages": [{"role": "user", "content": "hi"}]}
    rec = RecordReplayLLM(tmp_path, ScriptedLLM([text_response("hello", "gemini-3.8-flash")]),
                          provider="gemini", models=models)
    rec.create(**params)
    saved = json.loads(next((tmp_path / "gemini").glob("[0-9a-f]*.json")).read_text())
    assert saved["provider"] == "gemini" and saved["model"] == "gemini-3.8-flash"

    monkeypatch.delenv("TRACELORE_LLM_PROVIDER", raising=False)   # like CI: nothing set
    assert recorded_config(tmp_path) == models
    assert RecordReplayLLM(tmp_path, provider="gemini").create(**params).text == "hello"
    with pytest.raises(LLMError):                       # the same request, another provider
        RecordReplayLLM(tmp_path, provider="anthropic").create(**params)


def test_fake_model_runs_the_pipeline_with_labeled_placeholders(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    result = investigate(r.root, "client.py", 2, 2, llm=FakeLLM(), github=gh)
    a = result.answer
    assert a.summary.startswith("[Fake model]") and a.mode == "full"
    assert all(c.text.startswith("[Fake model]") for c in a.claims)
    assert any("fake model" in x for x in a.limitations)
    assert result.versions["provider"] == "fake"


def test_metrics_mark_the_free_tier_and_unpriced_models(make_repo, tmp_path, monkeypatch):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    monkeypatch.setenv("TRACELORE_GEMINI_TIER", "free")
    draft = {"summary": "s", "rationale_documented": True, "limitations": [],
             "claims": [{"text": "c", "source_ids": ["pr:7"], "support": "direct"}]}
    verdicts = {"verdicts": [{"claim": 0, "verdict": "supported", "reason": ""}],
                "summary_supported": True}
    llm, _ = gemini(reply(types.Part(text=json.dumps(draft))),
                    reply(types.Part(text=json.dumps(verdicts))))
    from tracelore.investigation import Options
    opts = Options(model="gemini-3.8-flash", verifier_model="gemini-9-unpriced")
    result = investigate(r.root, "client.py", 2, 2, llm=llm, github=gh, options=opts)
    rec = metrics_record(result, source="cli")
    assert rec["provider"] == "gemini" and rec["free_tier"] is True
    assert rec["tokens"]["input"] > 0
    assert rec["cost_usd"] is None              # one model had no price: unknown, not zero


@pytest.mark.parametrize("provider", ["fake", ""])
def test_bench_refuses_to_score_the_fake_model_or_no_model(tmp_path, monkeypatch, provider):
    monkeypatch.setenv("TRACELORE_LLM_PROVIDER", provider)
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "q001.yaml").write_text(LABELED.format(sha="abc123"), encoding="utf-8")
    res = CliRunner().invoke(cli.app, ["bench", "run", str(tmp_path), "--fixtures",
                                       str(tmp_path / "fx"), "--out", str(tmp_path / "out")])
    assert res.exit_code == 1 and "can't be scored" in res.output


def test_stopped_run_resumes_where_it_left_off(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    qdir = tmp_path / "q"
    qdir.mkdir()
    for qid in ("q001", "q002"):
        (qdir / f"{qid}.yaml").write_text(LABELED.format(sha=sha).replace("q001", qid),
                                          encoding="utf-8")
    qs, _ = load_questions(qdir)
    state = {"quota_left": 1}

    def handler(params):
        if schema_of(params) == SYNTHESIS_SCHEMA:
            if state["quota_left"] == 0:
                raise QuotaExhausted("Gemini daily quota used up")
            state["quota_left"] -= 1
            return json_response({"summary": "s", "rationale_documented": True,
                                  "limitations": [], "claims": [
                                      {"text": "c", "source_ids": [f"commit:{sha[:12]}"],
                                       "support": "direct"}]})
        raise AssertionError("only b0 runs here")

    llm = ScriptedLLM(handler=handler)
    common = dict(repo_map={"a/b": str(r.root)}, clone_dir=tmp_path / "c", github=gh,
                  judge=None, out_dir=tmp_path / "out")
    with pytest.raises(BenchmarkStopped, match="--resume"):
        run_benchmark(qs, ["b0"], llm=llm, **common)
    assert len((tmp_path / "out" / "checkpoint.jsonl").read_text().splitlines()) == 2

    state["quota_left"] = 5                       # the next day
    before = len(llm.requests)
    scores, path = run_benchmark(qs, ["b0"], llm=llm, resume=True, **common)
    assert len(llm.requests) - before == 1        # only q002 ran again
    assert scores["b0"]["errors"] == 0 and scores["b0"]["questions"] == 2
    assert json.loads(path.read_text())["resumed_predictions"] == 1
    assert not (tmp_path / "out" / "checkpoint.jsonl").exists()


def test_model_failure_counts_as_an_error_in_the_benchmark(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    qdir = tmp_path / "q"
    qdir.mkdir()
    (qdir / "q001.yaml").write_text(LABELED.format(sha=sha), encoding="utf-8")
    qs, _ = load_questions(qdir)

    def down(params):
        if "tools" in params:
            return text_response("CLOSED: question - fine")
        if schema_of(params) == VERIFIER_SCHEMA:
            raise AssertionError("no verifier without a draft")
        raise LLMError("Gemini rate limit reached after retries")

    scores, _ = run_benchmark(qs, ["full"], repo_map={"a/b": str(r.root)},
                              clone_dir=tmp_path / "c", llm=ScriptedLLM(handler=down), github=gh,
                              judge=None, out_dir=tmp_path / "out")
    assert scores["full"]["errors"] == 1 and scores["full"]["origin_accuracy"] is None


# -- .env loading ------------------------------------------------------------------------------


def test_env_file_is_loaded_without_overriding_the_environment(tmp_path, monkeypatch):
    from tracelore import env

    (tmp_path / ".env").write_text("TRACELORE_TEST_A=from-file\nTRACELORE_TEST_B=from-file\n",
                                   encoding="utf-8")
    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path / "sub")                   # found in a parent directory
    monkeypatch.setattr(env, "REPO_ROOT_ENV", tmp_path / "missing.env")
    monkeypatch.setenv("TRACELORE_TEST_B", "from-shell")
    monkeypatch.delenv("TRACELORE_TEST_A", raising=False)

    assert env.load_env() == []                           # the test suite turns it off
    assert "TRACELORE_TEST_A" not in os.environ
    monkeypatch.setenv("TRACELORE_DOTENV", "on")
    assert env.load_env() == [(tmp_path / ".env").resolve()]
    assert os.environ["TRACELORE_TEST_A"] == "from-file"
    assert os.environ["TRACELORE_TEST_B"] == "from-shell"   # the shell wins
    monkeypatch.delenv("TRACELORE_TEST_A")


def test_ask_without_a_key_is_evidence_only_with_a_notice(make_repo, tmp_path, monkeypatch):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    monkeypatch.delenv("TRACELORE_LLM_PROVIDER")
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    res = CliRunner().invoke(cli.app, ["ask", "client.py:2", "--repo", str(r.root),
                                       "--no-github"])
    assert res.exit_code == 0, res.output
    assert "evidence-only mode" in res.output and "Fake model" not in res.output
