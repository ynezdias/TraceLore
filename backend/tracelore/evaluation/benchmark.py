"""Benchmark runner (plan section 9): systems, metrics and the results table.

Systems
  b0                  git blame (no flags) on the lines, then one LLM call summarizes that commit
  b1                  Origin Finder + commit + PR evidence, one LLM call, no agent, no verifier
  full                phase 1 + phase 2 agent + verifier
  no_classifier       full, without the cosmetic-commit classifier
  no_review_comments  full, without line-anchored review comments
  no_verifier         full, without the verifier pass

Metrics (a metric with no data is reported as empty, never as zero)
  origin accuracy       predicted origin SHA matches the gold SHA
  evidence recall@5     share of gold artifacts among the top 5 evidence items
  citation precision    share of claims a judge model finds supported by their cited excerpts
                        (every judgment is saved, so a sample can be checked by hand)
  abstention accuracy   abstained exactly when gold says answerable=false
  abstention F1         F1 of "abstain" against gold answerable=false
  claims removed        per answer, by the citation check plus the fact-checking verifier
  latency, cost         wall time and LLM cost per question; p50 of each pipeline stage
  GitHub                calls per question and cache hit rate
  no agent loop         share of questions answered without the gap-filling agent
  time saved            median of (manual_minutes - TraceLore's time), only for questions
                        whose manual_minutes was recorded
"""

from __future__ import annotations

import json
import math
import statistics
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from tracelore import __version__
from tracelore.agent.prompts import PROMPT_VERSION
from tracelore.agent.schema import Answer, ModelFallback
from tracelore.agent.synthesis import check_citations, finalize, judge, synthesize
from tracelore.evaluation.origin_check import plain_blame_sha
from tracelore.git_engine.classifier import Verdict
from tracelore.git_engine.git import GitError, run_git
from tracelore.git_engine.origin import Origin, commit_info
from tracelore.github.client import GitHubClient, GitHubError
from tracelore.github.linking import parse_github_remote, repo_slug
from tracelore.investigation import (
    DEFAULT_QUESTION,
    InvestigationError,
    Options,
    investigate,
    read_selection,
)
from tracelore.llm import LLM, LLMError, ModelConfig, Usage, model_config
from tracelore.pipeline.evidence import Evidence, EvidenceReport, _clip

SYSTEMS = ["b0", "b1", "full", "no_classifier", "no_review_comments", "no_verifier"]


class BenchmarkStopped(RuntimeError):
    """The run stopped early (e.g. a used-up daily quota); rerun with --resume to continue."""


@dataclass
class Question:
    id: str
    category: str
    repo: str                  # GitHub URL
    rev: str                   # labeled_at_sha
    path: str
    start: int
    end: int
    question: str
    gold_origin: str
    answerable: bool
    artifacts: list[str]
    manual_minutes: float = 0.0
    ci: bool = False           # part of the small subset that runs in CI

    @property
    def slug(self) -> str | None:
        return parse_github_remote(self.repo)


@dataclass
class Prediction:
    question_id: str
    system: str
    origin_sha: str = ""
    evidence_ids: list[str] = field(default_factory=list)
    answer: dict[str, Any] | None = None
    latency_s: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    judgments: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)   # Result.metrics, measured live
    # The model that wrote the answer, and every 503/timeout fallback, the judge's included.
    answered_by: str = ""
    fallbacks: list[dict[str, Any]] = field(default_factory=list)


def load_questions(directory: Path | str) -> tuple[list[Question], list[str]]:
    """Labeled questions, and the IDs of files skipped because their gold label is missing."""
    questions, unlabeled = [], []
    for f in sorted(Path(directory).glob("*.yaml")):
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        gold = data.get("gold") or {}
        qid = str(data.get("id") or f.stem)
        if not gold.get("origin_sha") or not data.get("path") or not data.get("lines"):
            unlabeled.append(qid)
            continue
        lines = data["lines"]
        questions.append(Question(
            id=qid, category=data.get("category", ""), repo=data.get("repo", ""),
            rev=str(data.get("labeled_at_sha") or "HEAD"), path=data["path"],
            start=int(lines[0]), end=int(lines[-1]),
            question=data.get("question") or DEFAULT_QUESTION,
            gold_origin=str(gold["origin_sha"]).lower(), answerable=bool(gold.get("answerable")),
            artifacts=[str(a) for a in gold.get("supporting_artifacts") or []],
            manual_minutes=float(data.get("manual_minutes") or 0), ci=bool(data.get("ci"))))
    return questions, unlabeled


def resolve_repo(q: Question, repo_map: dict[str, str], clone_dir: Path) -> Path:
    slug = q.slug or ""
    candidates = [repo_map.get(slug), clone_dir / slug, Path.home() / slug.split("/")[-1]]
    for c in candidates:
        if c and (Path(c).expanduser() / ".git").exists():
            return Path(c).expanduser()
    raise FileNotFoundError(f"no local clone of {slug}; clone it or pass --repo-map "
                            f"{slug}=PATH")


# -- systems -----------------------------------------------------------------------------------


def run_b0(repo: Path, q: Question, llm: LLM, model: str, effort: str = "high",
           ) -> tuple[str, list[Evidence], Answer, Usage, dict[str, Any]]:
    """git blame on the line, then an LLM summarizes that commit. No verifier."""
    t0 = time.monotonic()
    sha_rev, code = read_selection(repo, q.rev, q.path, q.start, q.end)
    sha = plain_blame_sha(str(repo), sha_rev, q.path, q.start, q.end)
    info = commit_info(repo, sha)
    message = run_git(repo, ["show", "-s", "--format=%B", sha]).strip()
    diff = run_git(repo, ["show", "--format=", "--no-color", "-U3", sha, "--", q.path])
    slug = repo_slug(repo)
    ev = Evidence(id=f"commit:{sha[:12]}", kind="commit", tier=1, relation="introduced_by",
                  title=info.subject, excerpt=_clip(message + "\n\n" + diff),
                  url=f"https://github.com/{slug}/commit/{sha}" if slug else "",
                  author=info.author, date=info.date, provenance="git")
    origin = Origin(commit=info, verdict=Verdict("meaningful", "plain git blame"),
                    path_at_origin=q.path, lines=[])
    report = EvidenceReport(slug=slug, pull_request=None, evidence=[ev], origin_message=message)
    context = (f"Selected lines {q.start}-{q.end} of {q.path}:\n" + "\n".join(code)
               + f"\n\nLast commit to touch them (git blame): commit:{sha[:12]}")
    t1 = time.monotonic()
    draft, usage = synthesize(llm, model=model, question=q.question, context=context,
                              evidence=[ev], effort=effort)
    t2 = time.monotonic()
    claims, removed = check_citations(draft, [ev])
    answer = finalize(origin=origin, report=report, evidence=[ev], draft=draft, claims=claims,
                      removed=removed)
    for f in usage.fallbacks:
        f["role"] = "synthesis"
    answer.fallbacks = [ModelFallback(**{k: f.get(k, "") for k in ModelFallback.model_fields})
                        for f in usage.fallbacks]
    answer.answered_by = usage.fallbacks[-1]["used"] if usage.fallbacks else model
    metrics = {"stage_ms": {"origin": round((t1 - t0) * 1000, 1),
                            "synthesize": round((t2 - t1) * 1000, 1)},
               "github_lookups": 0, "github_requests": 0, "cache_hits": 0,
               "used_agent_loop": False, "agent_tool_calls": 0,
               "claims_drafted": len(draft.get("claims") or []),
               "claims_removed": {"citation_check": len(removed), "fact_check": 0}}
    return sha, [ev], answer, usage, metrics


def system_options(system: str, question: str, models: ModelConfig | None = None) -> Options:
    models = models or model_config()
    think = models.thinking
    opts = Options(question=question, model=models.model, verifier_model=models.verifier_model,
                   agent_effort=think.get("agent", "medium"),
                   synthesis_effort=think.get("synthesis", "high"),
                   verifier_effort=think.get("verifier", "medium"))
    if system == "b1":
        opts.use_agent = opts.use_verifier = False
    elif system == "no_classifier":
        opts.use_classifier = False
    elif system == "no_review_comments":
        opts.use_review_comments = False
    elif system == "no_verifier":
        opts.use_verifier = False
    elif system != "full":
        raise ValueError(f"unknown system {system!r}; choose from {', '.join(SYSTEMS)}")
    return opts


def run_one(system: str, q: Question, repo: Path, llm: LLM, github: GitHubClient | None,
            judge: LLM | None, models: ModelConfig | None = None) -> Prediction:
    models = models or model_config()
    pred = Prediction(question_id=q.id, system=system)
    t0 = time.monotonic()
    try:
        if system == "b0":
            sha, evidence, answer, usage, pred.metrics = run_b0(
                repo, q, llm, models.model, models.thinking.get("synthesis", "high"))
        else:
            result = investigate(repo, q.path, q.start, q.end, rev=q.rev, llm=llm, github=github,
                                 options=system_options(system, q.question, models))
            sha, evidence, answer, usage = (result.origin.commit.sha, result.evidence,
                                            result.answer, result.usage)
            pred.metrics = result.metrics
        pred.latency_s = time.monotonic() - t0
        pred.origin_sha, pred.evidence_ids = sha, [e.id for e in evidence]
        pred.answer = answer.model_dump()
        pred.usage = usage.to_dict()
        pred.answered_by = answer.answered_by
        pred.fallbacks = [f.model_dump() for f in answer.fallbacks]
        if answer.mode == "evidence_only":
            # The model failed mid-investigation (rate limit, quota, outage): not a real answer,
            # so it counts as an error and --resume runs it again.
            pred.error = "ModelUnavailable: " + "; ".join(answer.limitations)
            return pred
        if judge is not None and answer.claims:
            pred.judgments, judge_fallbacks = judge_claims(
                judge, answer, evidence, models.judge_model, models.thinking.get("judge", "high"))
            pred.fallbacks += judge_fallbacks
    except (GitError, GitHubError, LLMError, InvestigationError, FileNotFoundError) as exc:
        pred.latency_s = time.monotonic() - t0
        pred.error = f"{type(exc).__name__}: {exc}"
    return pred


def _thinking_text(levels: dict[str, str]) -> str:
    return ", ".join(f"{role} {level}" for role, level in levels.items())


def judge_claims(judge_llm: LLM, answer: Answer, evidence: list[Evidence], model: str,
                 effort: str = "high") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Ask a judge model whether each claim's cited excerpts support it.

    Returns the judgments and any fallbacks (a judge that fell back to another model is
    recorded, since the judge is meant to differ from the answer model)."""
    verdicts, _, usage = judge(judge_llm, model=model, summary=answer.summary,
                               claims=answer.claims, evidence=evidence, effort=effort)
    judgments = [{"claim": c.text, "support": c.support, "source_ids": c.source_ids,
                  "verdict": v["verdict"], "reason": v.get("reason", ""),
                  "judge_model": usage.fallbacks[-1]["used"] if usage.fallbacks else model}
                 for c, v in zip(answer.claims, verdicts, strict=True)]
    return judgments, [{**f, "role": "judge"} for f in usage.fallbacks]


# -- metrics -----------------------------------------------------------------------------------


def _id_match(gold: str, predicted: str) -> bool:
    gk, _, gv = gold.partition(":")
    pk, _, pv = predicted.partition(":")
    if gk != pk:
        return False
    if gk == "commit":
        return bool(gv) and (pv.startswith(gv) or gv.startswith(pv))
    return gv == pv


def _f1(pairs: list[tuple[bool, bool]]) -> float | None:
    """F1 for the positive class 'abstain'; pairs are (should_abstain, did_abstain)."""
    tp = sum(g and p for g, p in pairs)
    fp = sum(p and not g for g, p in pairs)
    fn = sum(g and not p for g, p in pairs)
    if tp + fp + fn == 0:
        return None
    return 2 * tp / (2 * tp + fp + fn)


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, round(q * (len(values) - 1)))]


STAGES = ["origin", "github", "agent", "synthesize", "verify"]


def score(questions: list[Question], preds: list[Prediction]) -> dict[str, Any]:
    by_q = {q.id: q for q in questions}
    ok = [p for p in preds if not p.error]
    mean = statistics.fmean

    def avg(values: list[float]) -> float | None:
        return mean(values) if values else None

    origin = [p.origin_sha.startswith(by_q[p.question_id].gold_origin) for p in ok]
    recalls = []
    for p in ok:
        gold = by_q[p.question_id].artifacts
        if gold:
            top = p.evidence_ids[:5]
            recalls.append(sum(any(_id_match(g, t) for t in top) for g in gold) / len(gold))
    judged = [j for p in ok for j in p.judgments]
    supported = [j["verdict"] == "supported"
                 or (j["verdict"] == "partial" and j["support"] == "inferred") for j in judged]
    abstain = [(not by_q[p.question_id].answerable, bool(p.answer and p.answer["abstained"]))
               for p in ok]
    latency = [p.latency_s for p in ok]
    cost = [p.usage.get("cost_usd", 0.0) for p in ok if not p.usage.get("unpriced_calls")]

    # Time saved: only questions where the labeler recorded how long the manual answer took.
    timed = [(by_q[p.question_id].manual_minutes * 60, p.latency_s) for p in ok
             if by_q[p.question_id].manual_minutes > 0]

    measured = [p for p in ok if p.metrics]
    stage_p50 = {st: _pct([p.metrics["stage_ms"][st] for p in measured
                           if st in p.metrics.get("stage_ms", {})], 0.5) for st in STAGES}
    lookups = sum(p.metrics.get("github_lookups", 0) for p in measured)
    hits = sum(p.metrics.get("cache_hits", 0) for p in measured)
    # Claims removed per answer: only answers the model actually wrote.
    written = [p for p in measured if p.answer and p.answer.get("mode", "full") == "full"]
    removed_cite = [p.metrics.get("claims_removed", {}).get("citation_check", 0) for p in written]
    removed_fact = [p.metrics.get("claims_removed", {}).get("fact_check", 0) for p in written]

    with_fallback = [p for p in preds if p.fallbacks]
    return {
        "questions": len(preds), "errors": len(preds) - len(ok),
        # Share of questions that failed (model unavailable, timeout, quota, git or GitHub
        # errors), and of questions where some request needed a fallback model.
        "error_rate": (len(preds) - len(ok)) / len(preds) if preds else None,
        "fallback_rate": len(with_fallback) / len(preds) if preds else None,
        "fallbacks": sum(len(p.fallbacks) for p in preds),
        "answered_by": dict(Counter(p.answered_by for p in ok if p.answered_by)),
        "origin_accuracy": avg(origin),
        "evidence_recall_at_5": avg(recalls),
        "citation_precision": avg(supported),
        "claims_judged": len(judged),
        "abstention_accuracy": avg([g == d for g, d in abstain]),
        "abstention_f1": _f1(abstain),
        "claims_drafted_per_answer": avg([p.metrics.get("claims_drafted", 0) for p in written]),
        "claims_removed_per_answer": avg([a + b for a, b in zip(removed_cite, removed_fact,
                                                                 strict=True)]),
        "claims_removed_by_citation_check": avg(removed_cite),
        "claims_removed_by_fact_check": avg(removed_fact),
        "latency_p50_s": _pct(latency, 0.5), "latency_p95_s": _pct(latency, 0.95),
        "stage_p50_ms": stage_p50,
        "cost_per_question_usd": avg(cost),
        "github_requests_per_question": avg([p.metrics.get("github_requests", 0)
                                             for p in measured]),
        "github_cache_hit_rate": hits / lookups if lookups else None,
        "no_agent_loop_share": avg([not p.metrics.get("used_agent_loop") for p in measured]),
        "questions_timed": len(timed),
        "manual_time_median_s": statistics.median([m for m, _ in timed]) if timed else None,
        "time_saved_median_s": statistics.median([m - t for m, t in timed]) if timed else None,
    }


def _up(v: float, digits: int) -> float:
    f = 10 ** digits
    return math.ceil(v * f - 1e-9) / f


def _fmt(v: Any, kind: str) -> str:
    """Never flatter a result: shares round down; times and costs round up."""
    if v is None:
        return "–"
    if kind == "pct":
        return f"{math.floor(v * 100 + 1e-9)}%"
    if kind == "f":
        return f"{v:.2f}"
    if kind == "s":
        return f"{_up(v, 1):.1f}s"
    if kind == "ms":
        return f"{_up(v, 0):.0f} ms"
    if kind == "usd":
        return f"${_up(v, 4):.4f}"
    if kind == "min":
        return f"{v / 60:.1f} min"
    return str(v)


def _table(scores: dict[str, dict[str, Any]], cols: list[tuple[str, Any, str]],
           errors: bool = False) -> str:
    lines = ["| System | " + " | ".join(c[0] for c in cols) + (" | Errors |" if errors else " |"),
             "|---|" + "---|" * (len(cols) + errors)]
    for system, s in scores.items():
        cells = [_fmt(key(s) if callable(key) else s.get(key), kind) for _, key, kind in cols]
        lines.append(f"| {system} | " + " | ".join(cells)
                     + (f" | {s['errors']}/{s['questions']} |" if errors else " |"))
    return "\n".join(lines)


def results_table(scores: dict[str, dict[str, Any]]) -> str:
    """Quality, efficiency and per-stage tables (Markdown); '–' means no data."""
    quality = [("Origin accuracy", "origin_accuracy", "pct"),
               ("Evidence recall@5", "evidence_recall_at_5", "pct"),
               ("Citation precision", "citation_precision", "pct"),
               ("Abstention accuracy", "abstention_accuracy", "pct"),
               ("Abstention F1", "abstention_f1", "f"),
               ("Claims removed / answer", "claims_removed_per_answer", "f")]
    efficiency = [("Latency p50", "latency_p50_s", "s"), ("Latency p95", "latency_p95_s", "s"),
                  ("Cost / question", "cost_per_question_usd", "usd"),
                  ("GitHub calls / question", "github_requests_per_question", "f"),
                  ("Cache hit rate", "github_cache_hit_rate", "pct"),
                  ("No agent loop", "no_agent_loop_share", "pct"),
                  ("Error rate", "error_rate", "pct"),
                  ("Fallback rate", "fallback_rate", "pct"),
                  ("Median time saved", "time_saved_median_s", "min")]
    stages = [(st, (lambda s, st=st: (s.get("stage_p50_ms") or {}).get(st)), "ms")
              for st in STAGES]
    return "\n\n".join([
        "**Quality**\n\n" + _table(scores, quality, errors=True),
        "**Efficiency**\n\n" + _table(scores, efficiency),
        "**Time per stage (median)**\n\n" + _table(scores, stages),
    ])


def results_markdown(scores: dict[str, dict[str, Any]], *, questions: list[Question],
                     created_at: str, versions: dict[str, str], run_file: str) -> str:
    cats: dict[str, int] = {}
    for q in questions:
        cats[q.category or "uncategorized"] = cats.get(q.category or "uncategorized", 0) + 1
    timed = sum(q.manual_minutes > 0 for q in questions)
    return "\n".join([
        "# Benchmark results",
        "",
        f"Latest full run: {created_at} UTC, {len(questions)} hand-labeled questions "
        f"({', '.join(f'{n} {c}' for c, n in sorted(cats.items()))}); "
        f"{timed} with a recorded manual time.",
        f"TraceLore {versions.get('tracelore')}, prompt {versions.get('prompt')}; "
        f"provider {versions.get('provider')}: answers `{versions.get('model')}`, verifier "
        f"`{versions.get('verifier_model')}`, citation judge `{versions.get('judge_model')}`"
        + (" (free tier; costs are paid-tier estimates)" if versions.get("free_tier") else "")
        + (f"; thinking {_thinking_text(versions['thinking'])}" if versions.get("thinking")
           else "")
        + (f"; fallback chain {', '.join(versions['fallbacks'])}" if versions.get("fallbacks")
           else "")
        + f". Every prediction and judgment: `{run_file}`.",
        "",
        "Systems: **b0** git blame + one LLM call; **b1** Origin Finder + PR evidence + one LLM "
        "call; **full** adds the gap-filling agent and the fact-checking verifier. "
        "Metric definitions are in [README.md](README.md#metrics). '–' means no data.",
        "",
        results_table(scores),
        "",
    ])


def run_benchmark(questions: list[Question], systems: list[str], *, repo_map: dict[str, str],
                  clone_dir: Path, llm: LLM, github: GitHubClient | None, judge: LLM | None,
                  out_dir: Path, progress: Any = None, publish_dir: Path | None = None,
                  models: ModelConfig | None = None, resume: bool = False,
                  ) -> tuple[dict[str, Any], Path]:
    """Run, score, and save run-<time>.json/.md in out_dir. With publish_dir (only for a run
    over every labeled question), also overwrite publish_dir/results.md and results.json.

    Each finished prediction is appended to out_dir/checkpoint.jsonl. With resume=True, the
    successful ones recorded there for the same models are reused instead of run again, so a
    run stopped by a quota or Ctrl+C continues where it left off.
    """
    models = models or model_config()
    versions = {"tracelore": __version__, "prompt": PROMPT_VERSION, **models.as_versions(),
                "judge_model": models.judge_model if judge else "none"}
    fingerprint = json.dumps(versions, sort_keys=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = out_dir / "checkpoint.jsonl"
    done: dict[tuple[str, str], Prediction] = {}
    if resume and checkpoint.exists():
        for line in checkpoint.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("fingerprint") == fingerprint and not row["prediction"]["error"]:
                p = Prediction(**row["prediction"])
                done[(p.system, p.question_id)] = p
    elif checkpoint.exists():
        checkpoint.unlink()

    preds: dict[str, list[Prediction]] = {s: [] for s in systems}
    stopped = ""
    with checkpoint.open("a", encoding="utf-8") as ckpt:
        for q in questions:
            if stopped:
                break
            try:
                repo = resolve_repo(q, repo_map, clone_dir)
            except FileNotFoundError as exc:
                for s in systems:
                    preds[s].append(Prediction(q.id, s, error=str(exc)))
                continue
            for s in systems:
                if (s, q.id) in done:
                    p = done[(s, q.id)]
                else:
                    p = run_one(s, q, repo, llm, github, judge, models)
                    ckpt.write(json.dumps({"fingerprint": fingerprint,
                                           "prediction": asdict(p)}) + "\n")
                    ckpt.flush()
                preds[s].append(p)
                if progress:
                    progress(q, p)
                if "daily quota" in p.error:
                    stopped = p.error
                    break
    if stopped:
        raise BenchmarkStopped(f"{stopped}. Finished predictions are saved in {checkpoint}; "
                               f"rerun with --resume to continue.")

    scores = {s: score(questions, preds[s]) for s in systems}
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path = out_dir / f"run-{stamp}.json"
    path.write_text(json.dumps({
        "created_at": stamp, "systems": systems, "scores": scores, "versions": versions,
        "resumed_predictions": sum(1 for v in preds.values() for p in v
                                   if (p.system, p.question_id) in done),
        "questions": [asdict(q) for q in questions],
        "predictions": {s: [asdict(p) for p in v] for s, v in preds.items()},
    }, indent=2), encoding="utf-8")
    (out_dir / f"run-{stamp}.md").write_text(results_table(scores) + "\n", encoding="utf-8")
    checkpoint.unlink(missing_ok=True)
    if publish_dir is not None:
        publish_dir.mkdir(parents=True, exist_ok=True)
        try:
            run_file = path.resolve().relative_to(publish_dir.resolve()).as_posix()
        except ValueError:
            run_file = path.name
        (publish_dir / "results.md").write_text(
            results_markdown(scores, questions=questions, created_at=stamp, versions=versions,
                             run_file=run_file), encoding="utf-8")
        (publish_dir / "results.json").write_text(json.dumps({
            "created_at": stamp, "run_file": run_file, "questions": len(questions),
            "categories": {c: sum(q.category == c for q in questions)
                           for c in sorted({q.category for q in questions})},
            "systems": systems, "versions": versions, "scores": scores,
            # Which model wrote each answer, and every fallback: never hidden in a summary.
            "answered_by": {s: {p.question_id: p.answered_by for p in v}
                            for s, v in preds.items()},
            "fallbacks": [{"system": p.system, "question": p.question_id, **f}
                          for v in preds.values() for p in v for f in p.fallbacks]},
            indent=2), encoding="utf-8")
    return scores, path
