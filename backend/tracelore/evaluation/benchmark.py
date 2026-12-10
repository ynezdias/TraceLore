"""Benchmark runner (plan section 9): systems, metrics and the results table.

Systems
  b0                  git blame (no flags) on the lines, then one LLM call summarizes that commit
  b1                  Origin Finder + commit + PR evidence, one LLM call, no agent, no verifier
  full                phase 1 + phase 2 agent + verifier
  no_classifier       full, without the cosmetic-commit classifier
  no_review_comments  full, without line-anchored review comments
  no_verifier         full, without the verifier pass

Metrics
  origin accuracy     predicted origin SHA matches the gold SHA
  evidence recall@5   share of gold artifacts among the top 5 evidence items
  citation precision  share of claims a judge model finds supported by their cited excerpts
                      (every judgment is saved, so a sample can be checked by hand)
  abstention F1       F1 of "abstain" against gold answerable=false
  latency, cost       wall time and LLM cost per question
"""

from __future__ import annotations

import json
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from tracelore import __version__
from tracelore.agent.prompts import PROMPT_VERSION
from tracelore.agent.schema import Answer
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
from tracelore.llm import DEFAULT_MODEL, LLM, LLMError, Usage
from tracelore.pipeline.evidence import Evidence, EvidenceReport, _clip

SYSTEMS = ["b0", "b1", "full", "no_classifier", "no_review_comments", "no_verifier"]
JUDGE_MODEL = DEFAULT_MODEL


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


def run_b0(repo: Path, q: Question, llm: LLM) -> tuple[str, list[Evidence], Answer, Usage]:
    """git blame on the line, then an LLM summarizes that commit. No verifier."""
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
    draft, usage = synthesize(llm, model=DEFAULT_MODEL, question=q.question, context=context,
                              evidence=[ev])
    claims, removed = check_citations(draft, [ev])
    answer = finalize(origin=origin, report=report, evidence=[ev], draft=draft, claims=claims,
                      removed=removed)
    return sha, [ev], answer, usage


def system_options(system: str, question: str) -> Options:
    opts = Options(question=question)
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
            judge: LLM | None) -> Prediction:
    pred = Prediction(question_id=q.id, system=system)
    t0 = time.monotonic()
    try:
        if system == "b0":
            sha, evidence, answer, usage = run_b0(repo, q, llm)
        else:
            result = investigate(repo, q.path, q.start, q.end, rev=q.rev, llm=llm, github=github,
                                 options=system_options(system, q.question))
            sha, evidence, answer, usage = (result.origin.commit.sha, result.evidence,
                                            result.answer, result.usage)
        pred.latency_s = time.monotonic() - t0
        pred.origin_sha, pred.evidence_ids = sha, [e.id for e in evidence]
        pred.answer = answer.model_dump()
        if judge is not None and answer.claims:
            pred.judgments = judge_claims(judge, answer, evidence)
        pred.usage = usage.to_dict()
    except (GitError, GitHubError, LLMError, InvestigationError, FileNotFoundError) as exc:
        pred.latency_s = time.monotonic() - t0
        pred.error = f"{type(exc).__name__}: {exc}"
    return pred


def judge_claims(judge_llm: LLM, answer: Answer, evidence: list[Evidence],
                 ) -> list[dict[str, Any]]:
    """Ask a judge model whether each claim's cited excerpts support it."""
    verdicts, _, _ = judge(judge_llm, model=JUDGE_MODEL, summary=answer.summary,
                           claims=answer.claims, evidence=evidence, effort="high")
    return [{"claim": c.text, "support": c.support, "source_ids": c.source_ids,
             "verdict": v["verdict"], "reason": v.get("reason", "")}
            for c, v in zip(answer.claims, verdicts, strict=True)]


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


def score(questions: list[Question], preds: list[Prediction]) -> dict[str, Any]:
    by_q = {q.id: q for q in questions}
    ok = [p for p in preds if not p.error]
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
    cost = [p.usage.get("cost_usd", 0.0) for p in ok]
    manual = [by_q[p.question_id].manual_minutes * 60 for p in ok
              if by_q[p.question_id].manual_minutes]
    mean = statistics.fmean
    return {
        "questions": len(preds), "errors": len(preds) - len(ok),
        "origin_accuracy": mean(origin) if origin else None,
        "evidence_recall_at_5": mean(recalls) if recalls else None,
        "citation_precision": mean(supported) if supported else None,
        "claims_judged": len(judged),
        "abstention_f1": _f1(abstain),
        "latency_p50_s": _pct(latency, 0.5), "latency_p95_s": _pct(latency, 0.95),
        "cost_per_question_usd": mean(cost) if cost else None,
        "manual_time_mean_s": mean(manual) if manual else None,
    }


def results_table(scores: dict[str, dict[str, Any]]) -> str:
    def fmt(v: Any, kind: str) -> str:
        if v is None:
            return "–"
        return {"pct": f"{v:.0%}", "f": f"{v:.2f}", "s": f"{v:.1f}s", "usd": f"${v:.3f}"}[kind]

    cols = [("Origin accuracy", "origin_accuracy", "pct"),
            ("Evidence recall@5", "evidence_recall_at_5", "pct"),
            ("Citation precision", "citation_precision", "pct"),
            ("Abstention F1", "abstention_f1", "f"),
            ("Latency p50", "latency_p50_s", "s"), ("Latency p95", "latency_p95_s", "s"),
            ("Cost / question", "cost_per_question_usd", "usd")]
    lines = ["| System | " + " | ".join(c[0] for c in cols) + " | Errors |",
             "|---|" + "---|" * (len(cols) + 1)]
    for system, s in scores.items():
        lines.append(f"| {system} | " + " | ".join(fmt(s[k], kind) for _, k, kind in cols)
                     + f" | {s['errors']}/{s['questions']} |")
    return "\n".join(lines)


def run_benchmark(questions: list[Question], systems: list[str], *, repo_map: dict[str, str],
                  clone_dir: Path, llm: LLM, github: GitHubClient | None, judge: LLM | None,
                  out_dir: Path, progress: Any = None) -> tuple[dict[str, Any], Path]:
    preds: dict[str, list[Prediction]] = {s: [] for s in systems}
    for q in questions:
        try:
            repo = resolve_repo(q, repo_map, clone_dir)
        except FileNotFoundError as exc:
            for s in systems:
                preds[s].append(Prediction(q.id, s, error=str(exc)))
            continue
        for s in systems:
            p = run_one(s, q, repo, llm, github, judge)
            preds[s].append(p)
            if progress:
                progress(q, p)
    scores = {s: score(questions, preds[s]) for s in systems}
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"run-{stamp}.json"
    path.write_text(json.dumps({
        "created_at": stamp, "systems": systems, "scores": scores,
        "versions": {"tracelore": __version__, "prompt": PROMPT_VERSION, "model": DEFAULT_MODEL,
                     "judge_model": JUDGE_MODEL if judge else "none"},
        "questions": [asdict(q) for q in questions],
        "predictions": {s: [asdict(p) for p in v] for s, v in preds.items()},
    }, indent=2), encoding="utf-8")
    (out_dir / f"run-{stamp}.md").write_text(results_table(scores) + "\n", encoding="utf-8")
    return scores, path
