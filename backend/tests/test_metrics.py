"""Per-investigation metrics, the benchmark report built from them, and `tracelore label new`."""

from __future__ import annotations

import json

import yaml
from typer.testing import CliRunner

from tests.test_agent import CODE, _documented_repo, json_response, schema_of
from tests.test_benchmark import LABELED, _q
from tracelore import cli
from tracelore.agent.schema import SYNTHESIS_SCHEMA, VERIFIER_SCHEMA
from tracelore.evaluation.benchmark import (
    Prediction,
    load_questions,
    results_table,
    run_benchmark,
    score,
)
from tracelore.investigation import investigate
from tracelore.llm import ScriptedLLM, Usage, text_response
from tracelore.metrics import SCHEMA_VERSION, append_metrics, metrics_path, metrics_record

DRAFT = {
    "summary": "The retry was added because S3 timed out under load.",
    "rationale_documented": True, "limitations": [],
    "claims": [
        {"text": "Retries were added because S3 timed out.", "source_ids": ["pr:7"],
         "support": "direct"},
        {"text": "Cites nothing real.", "source_ids": ["pr:999"], "support": "direct"},
        {"text": "Three is the company-wide limit.", "source_ids": ["pr:7"], "support": "direct"},
    ],
}


def _handler(params):
    if schema_of(params) == SYNTHESIS_SCHEMA:
        return json_response(DRAFT)
    if schema_of(params) == VERIFIER_SCHEMA:
        return json_response({"verdicts": [
            {"claim": 0, "verdict": "supported", "reason": ""},
            {"claim": 1, "verdict": "unsupported", "reason": "not stated"}],
            "summary_supported": True})
    raise AssertionError("no agent expected")


def test_investigation_records_stage_times_github_traffic_and_claim_counts(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    result = investigate(r.root, "client.py", 2, 2, llm=ScriptedLLM(handler=_handler), github=gh)
    m = result.metrics
    assert set(m["stage_ms"]) == {"origin", "github", "synthesize", "verify"}
    assert all(v >= 0 for v in m["stage_ms"].values())
    assert m["claims_drafted"] == 3
    assert m["claims_removed"] == {"citation_check": 1, "fact_check": 1}
    assert not m["used_agent_loop"] and m["agent_tool_calls"] == 0
    assert m["github_requests"] == m["github_lookups"] > 0 and m["cache_hits"] == 0
    assert result.to_dict()["metrics"] == m

    # Same client again: every lookup is now a 304 served from the cache.
    again = investigate(r.root, "client.py", 2, 2, llm=ScriptedLLM(handler=_handler), github=gh)
    assert again.metrics["cache_hits"] == again.metrics["github_lookups"] > 0


def test_agent_loop_is_recorded(make_repo, tmp_path):
    r = make_repo()
    r._git("remote", "add", "origin", "https://github.com/a/b.git")
    r.commit({"client.py": CODE}, "Add retry")

    def handler(params):
        if schema_of(params) == SYNTHESIS_SCHEMA:
            return json_response({"summary": "Not recorded.", "rationale_documented": False,
                                  "claims": [], "limitations": []})
        return text_response("OPEN: no PR - nothing found")

    result = investigate(r.root, "client.py", 2, 2, llm=ScriptedLLM(handler=handler), github=None)
    assert result.metrics["used_agent_loop"] and "agent" in result.metrics["stage_ms"]
    assert result.metrics["github_lookups"] == 0


def test_metrics_record_and_log(make_repo, tmp_path, monkeypatch):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    result = investigate(r.root, "client.py", 2, 2, llm=ScriptedLLM(handler=_handler), github=gh)
    rec = metrics_record(result, source="cli", repo="https://github.com/a/b")
    assert rec["schema_version"] == SCHEMA_VERSION
    assert rec["lines"] == [2, 2] and rec["origin_sha"] == sha and rec["mode"] == "full"
    assert rec["claims_final"] == 1 and rec["claims_removed"]["fact_check"] == 1
    assert rec["tokens"]["input"] > 0 and rec["model_calls"] == 2
    assert set(rec["confidence"]) == {"rationale_documented", "evidence_completeness",
                                      "historical_consistency"}
    assert rec["total_ms"] >= sum(rec["stage_ms"].values()) * 0.99

    path = append_metrics(rec)
    append_metrics(rec)
    assert path == metrics_path()
    assert [json.loads(x)["source"] for x in path.read_text().splitlines()] == ["cli", "cli"]

    monkeypatch.setenv("TRACELORE_METRICS", "off")
    assert metrics_path() is None and append_metrics(rec) is None


def test_ask_appends_a_metrics_line(make_repo, tmp_path):
    r, sha, _ = _documented_repo(make_repo, tmp_path)
    res = CliRunner().invoke(cli.app, ["ask", "client.py:2", "--repo", str(r.root),
                                       "--no-llm", "--no-github"])
    assert res.exit_code == 0, res.output
    lines = metrics_path().read_text().splitlines()
    rec = json.loads(lines[0])
    assert len(lines) == 1 and rec["source"] == "cli" and rec["mode"] == "evidence_only"
    assert rec["repo"] == "https://github.com/a/b" and rec["cost_usd"] == 0


def _pred(qid, latency, *, used_agent=False, stage=None, removed=(0, 0), lookups=0, hits=0,
          requests=0, mode="full", abstained=False):
    return Prediction(qid, "full", origin_sha="abc123", latency_s=latency,
                      answer={"abstained": abstained, "mode": mode}, usage=Usage().to_dict(),
                      metrics={"stage_ms": stage or {"origin": 100, "github": 300},
                               "github_lookups": lookups, "github_requests": requests,
                               "cache_hits": hits, "used_agent_loop": used_agent,
                               "claims_drafted": 3,
                               "claims_removed": {"citation_check": removed[0],
                                                  "fact_check": removed[1]}})


def test_score_reports_new_metrics():
    qs = [_q("q1", minutes=10), _q("q2", minutes=0), _q("q3", answerable=False, minutes=4)]
    preds = [
        _pred("q1", 30, stage={"origin": 100, "github": 200, "agent": 900}, used_agent=True,
              removed=(1, 1), lookups=10, hits=5, requests=10),
        _pred("q2", 10, removed=(0, 2), lookups=10, hits=5, requests=10),
        _pred("q3", 20, removed=(0, 0), abstained=True),
    ]
    s = score(qs, preds)
    assert s["abstention_accuracy"] == 1.0 and s["abstention_f1"] == 1.0
    assert s["questions_timed"] == 2                              # q2 has no manual time
    assert s["manual_time_median_s"] == 420                      # median of 600 s and 240 s
    assert s["time_saved_median_s"] == ((600 - 30) + (240 - 20)) / 2
    assert s["stage_p50_ms"]["origin"] == 100 and s["stage_p50_ms"]["agent"] == 900
    assert s["stage_p50_ms"]["verify"] is None                   # empty, not zero
    assert abs(s["no_agent_loop_share"] - 2 / 3) < 1e-9
    assert s["github_requests_per_question"] == 20 / 3
    assert s["github_cache_hit_rate"] == 0.5
    assert s["claims_removed_per_answer"] == 4 / 3
    assert s["claims_removed_by_fact_check"] == 1.0

    table = results_table({"full": s})
    assert "| full | 100% |" in table and "**Time per stage (median)**" in table
    assert "| 900 ms | – |" in table


def test_score_leaves_metrics_empty_without_data():
    s = score([_q("q1")], [Prediction("q1", "full", origin_sha="abc123", latency_s=5,
                                      answer={"abstained": False}, usage={"cost_usd": 0.1})])
    for key in ("time_saved_median_s", "manual_time_median_s", "github_cache_hit_rate",
                "no_agent_loop_share", "claims_removed_per_answer",
                "github_requests_per_question"):
        assert s[key] is None, key
    assert s["questions_timed"] == 0
    assert all(v is None for v in s["stage_p50_ms"].values())
    assert "–" in results_table({"full": s})


def test_benchmark_publishes_stable_results_only_when_asked(make_repo, tmp_path):
    r, sha, gh = _documented_repo(make_repo, tmp_path)
    qdir = tmp_path / "questions"
    qdir.mkdir()
    (qdir / "q001.yaml").write_text(LABELED.format(sha=sha), encoding="utf-8")
    qs, _ = load_questions(qdir)

    def handler(params):
        if schema_of(params) == SYNTHESIS_SCHEMA:
            claim = {"text": "S3 timed out.", "source_ids": [f"commit:{sha[:12]}"],
                     "support": "direct"}
            return json_response({"summary": "S3 timed out.", "rationale_documented": True,
                                  "limitations": [], "claims": [claim]})
        if schema_of(params) == VERIFIER_SCHEMA:
            return json_response({"verdicts": [{"claim": 0, "verdict": "supported",
                                                "reason": ""}], "summary_supported": True})
        return text_response("CLOSED: question - the PR body answers it")

    pub = tmp_path / "eval"
    common = dict(repo_map={"a/b": str(r.root)}, clone_dir=tmp_path / "c",
                  llm=ScriptedLLM(handler=handler), github=gh, judge=None)
    run_benchmark(qs, ["b0"], out_dir=pub / "results-ci", **common)
    assert not (pub / "results.md").exists()

    scores, path = run_benchmark(qs, ["b0", "full"], out_dir=pub / "results",
                                 publish_dir=pub, **common)
    md = (pub / "results.md").read_text(encoding="utf-8")
    data = json.loads((pub / "results.json").read_text(encoding="utf-8"))
    assert "1 hand-labeled questions (1 documented); 1 with a recorded manual time" in md
    assert f"`results/{path.name}`" in md and "**Quality**" in md
    assert data["run_file"] == f"results/{path.name}" and data["categories"] == {"documented": 1}
    assert data["scores"]["full"]["questions_timed"] == 1
    # Thinking level is a recorded setting (Gemini 3 always thinks): in results.json and .md.
    assert data["versions"]["thinking"]["judge"] == "high" and "thinking agent medium" in md
    assert scores["b0"]["stage_p50_ms"]["synthesize"] is not None
    assert scores["b0"]["github_requests_per_question"] == 0


def _label_repo(make_repo):
    r = make_repo()
    r._git("remote", "add", "origin", "https://github.com/a/b.git")
    first = r.commit({"f.py": "a = 1\nb = 2\n"}, "init")
    r.commit({"f.py": "a = 1\nb = 3\n"}, "bump b")
    return r, first


def test_label_new_times_the_manual_answer_and_writes_gold(make_repo, tmp_path, monkeypatch):
    r, first = _label_repo(make_repo)
    ticks = iter([1000.0, 1000.0 + 7.5 * 60])
    monkeypatch.setattr(cli, "_clock", lambda: next(ticks))
    qdir = tmp_path / "qs"
    answers = "\n".join([
        str(r.root),        # clone
        "HEAD",             # revision
        "f.py",             # file
        "abc",              # bad lines -> asked again
        "1-2",
        "Why is a 1?",
        "nonsense",         # bad category -> asked again
        "documented",
        "",                 # Enter: done answering by hand
        "zzz",              # bad SHA -> asked again
        first[:9],
        "pr:12, bogus",     # bad artifact -> asked again
        "pr:12, issue:3",
        "y",                # answerable
        "Initial value from the first commit.",
        "n",                # not in CI
    ]) + "\n"
    res = CliRunner().invoke(cli.app, ["label", "new", "--questions", str(qdir)], input=answers)
    assert res.exit_code == 0, res.output
    assert "not an evidence ID: bogus" in res.output and "category must be one of" in res.output

    data = yaml.safe_load((qdir / "q001.yaml").read_text(encoding="utf-8"))
    assert data["manual_minutes"] == 7.5
    assert data["gold"] == {"origin_sha": first[:12], "answerable": True,
                            "supporting_artifacts": ["pr:12", "issue:3"],
                            "rationale": "Initial value from the first commit."}
    assert data["repo"] == "https://github.com/a/b" and data["lines"] == [1, 2]
    qs, unlabeled = load_questions(qdir)
    assert [q.id for q in qs] == ["q001"] and not unlabeled
    assert "TraceLore's evidence" not in res.output              # nothing shown before saving


def test_label_new_compare_runs_after_saving(make_repo, tmp_path, monkeypatch):
    r, first = _label_repo(make_repo)
    monkeypatch.setenv("TRACELORE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("TRACELORE_GITHUB_OFFLINE", "1")     # no network in tests
    qdir = tmp_path / "qs"
    head = r._git("rev-parse", "HEAD")
    res = CliRunner().invoke(cli.app, [
        "label", "new", "--repo", str(r.root), "--path", "f.py", "--lines", "2",
        "--question", "Why 3?", "--category", "documented", "--questions", str(qdir),
        "--compare"], input=f"\n\n{head[:10]}\n\ny\n\nn\n")   # rev, Enter, SHA, ...
    assert res.exit_code == 0, res.output
    saved_at = res.output.index("Saved")
    assert res.output.index("TraceLore's evidence") > saved_at
    assert "matches your label" in res.output
