from __future__ import annotations

import json

from typer.testing import CliRunner

from tests.test_agent import _documented_repo, json_response, schema_of
from tracelore.agent.schema import SYNTHESIS_SCHEMA, VERIFIER_SCHEMA
from tracelore.cli import app as cli_app
from tracelore.evaluation.benchmark import (
    Prediction,
    Question,
    load_questions,
    results_table,
    run_benchmark,
    score,
)
from tracelore.llm import ScriptedLLM, text_response

LABELED = """id: q001
category: documented
repo: https://github.com/a/b
labeled_at_sha: {sha}
path: client.py
lines: [2, 2]
question: Why three retries?
gold:
  origin_sha: {sha}
  answerable: true
  supporting_artifacts: [pr:7, issue:5]
manual_minutes: 6
ci: true
"""


def _q(qid, answerable=True, artifacts=("pr:7",), gold="abc123", minutes=0.0):
    return Question(id=qid, category="documented", repo="https://github.com/a/b", rev="HEAD",
                    path="f.py", start=1, end=1, question="why?", gold_origin=gold,
                    answerable=answerable, artifacts=list(artifacts), manual_minutes=minutes)


def test_load_questions_skips_unlabeled(tmp_path):
    (tmp_path / "q001.yaml").write_text(LABELED.format(sha="abc123"), encoding="utf-8")
    (tmp_path / "q002.yaml").write_text("id: q002\npath: x.py\nlines: [1, 1]\ngold:\n"
                                        "  origin_sha: \"\"\n", encoding="utf-8")
    qs, unlabeled = load_questions(tmp_path)
    assert [q.id for q in qs] == ["q001"] and unlabeled == ["q002"]
    q = qs[0]
    assert (q.start, q.end, q.ci, q.slug) == (2, 2, True, "a/b")
    assert q.artifacts == ["pr:7", "issue:5"] and q.manual_minutes == 6


def test_score_metrics():
    qs = [_q("q1", minutes=5), _q("q2", answerable=False, artifacts=())]
    preds = [
        Prediction("q1", "full", origin_sha="abc123def", latency_s=10,
                   evidence_ids=["commit:abc1", "pr:7", "issue:9"],
                   answer={"abstained": False}, usage={"cost_usd": 0.2},
                   judgments=[{"verdict": "supported", "support": "direct"},
                              {"verdict": "partial", "support": "inferred"},
                              {"verdict": "partial", "support": "direct"},
                              {"verdict": "unsupported", "support": "direct"}]),
        Prediction("q2", "full", origin_sha="ffff", latency_s=20, answer={"abstained": True},
                   usage={"cost_usd": 0.4}),
        Prediction("q2", "full", error="boom"),
    ]
    s = score(qs, preds)
    assert s["questions"] == 3 and s["errors"] == 1
    assert s["origin_accuracy"] == 0.5
    assert s["evidence_recall_at_5"] == 1.0
    assert s["citation_precision"] == 0.5 and s["claims_judged"] == 4
    assert s["abstention_f1"] == 1.0
    assert s["latency_p50_s"] in (10, 20) and s["latency_p95_s"] == 20
    assert abs(s["cost_per_question_usd"] - 0.3) < 1e-9
    assert s["manual_time_median_s"] == 300 and s["abstention_accuracy"] == 1.0
    table = results_table({"full": s})
    assert "| full | 50% | 100% | 50% | 100% | 1.00 |" in table and "1/3" in table


def test_run_benchmark_end_to_end(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    qdir = tmp_path / "questions"
    qdir.mkdir()
    (qdir / "q001.yaml").write_text(LABELED.format(sha=sha), encoding="utf-8")
    qs, _ = load_questions(qdir)

    def handler(params):
        if schema_of(params) == SYNTHESIS_SCHEMA:
            ids = "pr:7" if "pr:7" in json.dumps(params["messages"]) else f"commit:{sha[:12]}"
            return json_response({
                "summary": "S3 timed out under load.", "rationale_documented": True,
                "limitations": [], "claims": [{"text": "S3 timed out under load.",
                                               "source_ids": [ids], "support": "direct"}]})
        if schema_of(params) == VERIFIER_SCHEMA:
            return json_response({"verdicts": [{"claim": 0, "verdict": "supported",
                                                "reason": ""}], "summary_supported": True})
        if "tools" in params:                       # the custom question opens a gap
            return text_response("CLOSED: question - the PR body answers it")
        raise AssertionError("unexpected call")

    llm = ScriptedLLM(handler=handler)
    scores, path = run_benchmark(qs, ["b0", "full"], repo_map={"a/b": str(r.root)},
                                 clone_dir=tmp_path / "clones", llm=llm, github=gh, judge=llm,
                                 out_dir=tmp_path / "results")
    assert scores["b0"]["errors"] == 0 and scores["full"]["errors"] == 0
    assert scores["b0"]["origin_accuracy"] == 1.0 and scores["full"]["origin_accuracy"] == 1.0
    assert scores["b0"]["evidence_recall_at_5"] == 0.0         # B0 sees only the commit
    assert scores["full"]["evidence_recall_at_5"] == 1.0
    assert scores["full"]["citation_precision"] == 1.0
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert set(saved["predictions"]) == {"b0", "full"}
    assert path.with_suffix(".md").exists()


def test_bench_new_scaffolds_an_unlabeled_question(make_repo, tmp_path):
    r = make_repo()
    r._git("remote", "add", "origin", "https://github.com/a/b.git")
    sha = r.commit({"f.py": "a = 1\nb = 2\n"}, "init")
    qdir = tmp_path / "qs"
    qdir.mkdir()
    (qdir / "q004.yaml").write_text("id: q004\n", encoding="utf-8")
    res = CliRunner().invoke(cli_app, ["bench", "new", "f.py:1-2", "--repo", str(r.root),
                                       "--questions", str(qdir)])
    assert res.exit_code == 0, res.output
    text = (qdir / "q005.yaml").read_text(encoding="utf-8")
    assert f"labeled_at_sha: {sha[:12]}" in text and "repo: https://github.com/a/b" in text
    assert "lines: [1, 2]" in text
    _, unlabeled = load_questions(qdir)
    assert "q005" in unlabeled                                   # gold left for a human
