"""Synthetic origin benchmark (task B) and the live-run summary: no model, no network."""

from __future__ import annotations

from typer.testing import CliRunner

from tracelore import cli
from tracelore.evaluation.live import live_markdown, summarize
from tracelore.evaluation.synthetic import CASES, SPLITS, finder_from_rev, run_all
from tracelore.evaluation.synthetic import summarize as synth_summary
from tracelore.git_engine import origin as origin_module

PICK = ["quote_style", "ignore_revs_file", "move_to_other_file", "constant_changed_format_msg",
        "change_then_reformat"]


def test_cases_are_hard_for_blame_and_controls_keep_the_real_change(tmp_path):
    results = {r.id: r for r in run_all([c for c in CASES if c.id in PICK], tmp_path / "a")}
    assert not any(r.error for r in results.values())
    c = {k: r.correct for k, r in results.items()}
    # Cosmetic edit after the origin: blame (even -w -M -C -C) stops at the edit.
    assert c["quote_style"] == {"plain": False, "strong": False, "strong_irf": False,
                                "tracelore": True}
    # The repo's ignore-revs file helps blame only when it is passed.
    assert not c["ignore_revs_file"]["strong"] and c["ignore_revs_file"]["strong_irf"]
    assert c["ignore_revs_file"]["tracelore"] and c["move_to_other_file"]["tracelore"]
    # Controls: a "Reformat" message on a real change must not make TraceLore skip it.
    assert all(c["constant_changed_format_msg"].values())
    assert c["change_then_reformat"]["tracelore"] and not c["change_then_reformat"]["strong"]
    assert results["quote_style"].tracelore_skipped == 1

    # Fixed commit dates: the same histories, the same SHAs.
    again = {r.id: r.gold for r in run_all([x for x in CASES if x.id in PICK[:2]], tmp_path / "b")}
    assert again == {k: results[k].gold for k in PICK[:2]}

    s = synth_summary(list(results.values()))
    assert s["by_category"]["all"]["cases"] == len(PICK) and s["errors"] == []
    assert s["tracelore_false_skips"] == []


def test_case_ids_are_unique_and_every_category_is_covered():
    ids = [c.id for c in CASES]
    assert len(ids) == len(set(ids))
    assert {c.category for c in CASES} == {"cosmetic", "move", "block_change", "control"}
    assert sum(c.category == "control" for c in CASES) >= 10
    assert {c.split for c in CASES} <= set(SPLITS)
    # Earlier splits are frozen: 28 dev cases (v1, v2) and the 34 v2 held-out cases (v3's dev).
    assert sum(c.split == "dev" for c in CASES) == 28
    assert sum(c.split == "v2_heldout" for c in CASES) == 34
    # v3's held-out set, committed (38 cases) before v3 was run on it.
    assert sum(c.split == "v3_heldout" for c in CASES) == 38


def test_strong_baseline_blames_the_whole_file_so_moves_count(tmp_path):
    # With -L on one line, git's -C needs 40 alphanumeric characters and misses this move.
    case = [c for c in CASES if c.id == "move_to_other_file"]
    assert run_all(case, tmp_path)[0].correct["strong"]


def test_finder_from_rev_swaps_the_origin_finder_and_restores_it(tmp_path):
    original = origin_module.find_origin
    case = [c for c in CASES if c.id == "quote_style"]
    with finder_from_rev("HEAD") as sha:      # CI clones are shallow: HEAD always exists
        assert len(sha) == 40 and origin_module.find_origin is not original
        swapped = run_all(case, tmp_path / "a")
    assert origin_module.find_origin is original
    assert swapped[0].correct["tracelore"] and swapped[0].split == "dev"
    assert swapped[0].tracelore_s > 0


def test_eval_synthetic_cli_runs_a_subset_without_publishing(tmp_path):
    res = CliRunner().invoke(cli.app, ["eval-synthetic", "--only", "quote_style",
                                       "--out", str(tmp_path / "out")])
    assert res.exit_code == 0, res.output
    assert "Synthetic origin benchmark" in res.output and not (tmp_path / "out").exists()
    bad = CliRunner().invoke(cli.app, ["eval-synthetic", "--only", "nope"])
    assert bad.exit_code != 0


def test_live_summary_counts_failures_and_fallbacks():
    ok = {"path": "a.py", "lines": [1, 1], "mode": "full", "cited": True, "abstained": False,
          "total_ms": 40_000, "stage_ms": {"agent": 30_000, "synthesize": 2_000},
          "tokens": {"input": 100, "output": 20, "thinking": 5}, "cost_usd": 0.01,
          "model_calls": 2, "agent_stop": "time_budget", "github_requests": 3,
          "answered_by": "m2", "fallbacks": [{"role": "synthesis", "requested": "m1",
                                              "used": "m2", "reason": "unavailable"}]}
    failed = {**ok, "path": "b.py", "mode": "evidence_only", "cited": False, "fallbacks": [],
              "answered_by": "", "total_ms": 70_000}
    error = {"path": "c.py", "lines": [2, 2], "mode": "error", "cited": False, "total_ms": 5,
             "error": "GitError: bad", "fallbacks": [], "answered_by": ""}
    s = summarize([ok, failed, error])
    assert s["cited_answers"] == 1 and s["evidence_only"] == 1 and s["errors"] == 1
    assert s["model_failure_rate"] == 2 / 3 and s["fallback_rate"] == 1 / 3
    assert s["answered_by"] == {"m2": 1} and s["under_45s"] == 1
    assert s["tokens"] == {"input": 200, "output": 40, "thinking": 10}
    md = live_markdown(s, [ok, failed, error], versions={"provider": "gemini"}, repo="r",
                       rev="abcdef1234", created_at="now", max_rpm=10)
    assert "synthesis: m1→m2 (unavailable)" in md and "evidence only (model failed)" in md
    assert "error: GitError: bad" in md
