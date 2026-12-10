"""Live-run quality tools: saved claims, the citation-precision judge, run comparison."""

from __future__ import annotations

import pytest

from tests.test_agent import _documented_repo, json_response, schema_of
from tracelore.agent.schema import SYNTHESIS_SCHEMA, VERIFIER_SCHEMA
from tracelore.evaluation.benchmark import _fmt
from tracelore.evaluation.live import (
    compare_markdown,
    floor_pct,
    judge_live,
    judge_summary,
    read_judge_csv,
    run_live,
    summarize,
    write_judge_csv,
)
from tracelore.llm import LLMUnavailable, ScriptedLLM


def _answering_llm(params):
    assert not params.get("tools"), "no agent in these runs"
    if schema_of(params) == SYNTHESIS_SCHEMA:
        return json_response({"summary": "Retries were added for S3 timeouts.",
                              "rationale_documented": True, "limitations": [],
                              "claims": [{"text": "Retries were added for S3 timeouts.",
                                          "source_ids": ["pr:7"], "support": "direct"}]})
    assert schema_of(params) == VERIFIER_SCHEMA
    return json_response({"verdicts": [{"claim": 0, "verdict": "supported", "reason": ""}],
                          "summary_supported": True})


def _record(path="a.py", answered_by="answer-model", claims=1, mode="full", **kw):
    return {"path": path, "lines": [3, 3], "mode": mode, "cited": mode == "full",
            "abstained": False, "summary": "s", "answered_by": answered_by,
            "claims": [{"text": f"claim {n}", "source_ids": ["pr:7"], "support": "direct"}
                       for n in range(claims)],
            "cited_evidence": [{"id": "pr:7", "kind": "pull_request", "tier": 2,
                                "relation": "introduced_in", "title": "Add retry",
                                "excerpt": "S3 times out", "url": "u"}],
            "claims_removed": {"citation_check": 1, "fact_check": 0}, **kw}


def test_live_records_keep_claims_and_cited_excerpts_and_can_skip_the_agent(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    recs = run_live(r.root, "HEAD", [("client.py", 2, 2)], llm=ScriptedLLM(handler=_answering_llm),
                    github=gh, use_agent=False)
    rec = recs[0]
    assert rec["use_agent"] is False and not rec["used_agent_loop"]
    assert rec["claims"] == [{"text": "Retries were added for S3 timeouts.",
                              "source_ids": ["pr:7"], "support": "direct"}]
    assert [e["id"] for e in rec["cited_evidence"]] == ["pr:7"]
    assert "S3 times out" in rec["cited_evidence"][0]["excerpt"]
    s = summarize(recs)
    assert s["claims_final"] == 1 and s["full_answers"] == 1 and s["agent_runs"] == 0


def test_judge_rows_keep_human_labels_and_retry_failures(tmp_path):
    records = [_record("a.py", claims=2), _record("b.py", mode="evidence_only", claims=0),
               _record("c.py", claims=1, abstained=True)]

    def verdicts(params):
        n = params["messages"][0]["content"].count("<claim n=")
        return json_response({"verdicts": [{"claim": i, "verdict": "supported" if i == 0
                                            else "partial", "reason": "r"} for i in range(n)],
                              "summary_supported": True})

    rows = judge_live("run1", records, judge_llm=ScriptedLLM(handler=verdicts),
                      judge_model="judge-model")
    assert [(r["path"], r["claim_n"], r["judge_verdict"]) for r in rows] == [
        ("a.py", 0, "supported"), ("a.py", 1, "partial"), ("c.py", 0, "supported")]
    assert rows[0]["cited_excerpt"] == "[pr:7] Add retry: S3 times out"
    assert all(r["human"] == "" and r["judge_model"] == "judge-model" for r in rows)

    s = judge_summary(rows, records)
    assert s["citation_precision"] == 2 / 3 and s["claims_judged"] == 3
    assert s["claims_removed_per_answer"] == 1 and s["abstention_rate"] == 1 / 2
    assert s["judge_is_answer_model"] == 0

    # Round trip through the CSV; a human label survives a rerun, a failed judgment is redone.
    path = tmp_path / "judge_check.csv"
    rows[0]["human"] = "agree"
    rows[2]["judge_verdict"] = "error"
    write_judge_csv(path, rows)
    calls = ScriptedLLM(handler=verdicts)
    again = judge_live("run1", records, judge_llm=calls, judge_model="judge-model",
                       previous=read_judge_csv(path))
    assert again[0]["human"] == "agree" and again[2]["judge_verdict"] == "supported"
    assert len(calls.requests) == 1                   # only c.py was judged again


def test_judge_must_not_be_an_answer_model_and_failures_are_counted():
    with pytest.raises(ValueError, match="also wrote answers"):
        judge_live("r", [_record(answered_by="m1")], judge_llm=ScriptedLLM([]), judge_model="m1")

    def down(params):
        raise LLMUnavailable("503")

    rows = judge_live("r", [_record()], judge_llm=ScriptedLLM(handler=down), judge_model="j")
    s = judge_summary(rows, [_record()])
    assert rows[0]["judge_verdict"] == "error" and s["claims_not_judged"] == 1
    assert s["citation_precision"] is None


def _run(use_agent, total_ms, cost, headline="h"):
    rec = {**_record(), "total_ms": total_ms, "headline": headline, "claims_final": 1,
           "used_agent_loop": use_agent, "agent_tool_calls": 2 if use_agent else 0,
           "stage_ms": {"agent": 30_000} if use_agent else {}, "cost_usd": cost,
           "tokens": {"input": 10, "output": 5, "thinking": 0}, "model_calls": 3, "fallbacks": []}
    return {"use_agent": use_agent, "records": [rec], "summary": summarize([rec])}


def test_compare_rounds_shares_down_and_times_and_costs_up():
    md = compare_markdown([("full", _run(True, 40_010, 0.00121)),
                           ("no agent", _run(False, 9_000, 0.0005, headline="other"))],
                          {"full": {"supported": 2, "claims_judged": 3,
                                    "citation_precision": 2 / 3}})
    assert "| Citation precision (judge) | 2/3 (66%) | not judged |" in md
    assert "| Latency mean | 40.1 s | 9.0 s |" in md
    assert "$0.0013" in md and "agent 2 calls" in md and "| no |" in md
    with pytest.raises(ValueError, match="same lines"):
        other = _run(False, 1, 0.0)
        other["records"][0]["path"] = "z.py"
        compare_markdown([("a", _run(True, 1, 0.0)), ("b", other)])


def test_formatting_never_flatters():
    assert floor_pct(2 / 3) == "66%" and floor_pct(0.29) == "29%" and floor_pct(1.0) == "100%"
    assert _fmt(2 / 3, "pct") == "66%" and _fmt(27.21, "s") == "27.3s"
    assert _fmt(0.00121, "usd") == "$0.0013" and _fmt(None, "pct") == "–"
