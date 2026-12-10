"""One investigation, end to end: validate -> phase 1 (deterministic) -> phase 2 (bounded agent,
only when there are gaps) -> synthesis -> verification -> rule-based confidence.

Every step is reported through `on_step` as it happens; the CLI prints them and the API streams
them to the browser over SSE.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from tracelore import __version__
from tracelore.agent.loop import AgentRun, Budget, Gap, assess_gaps, needs_agent, run_agent
from tracelore.agent.prompts import PROMPT_VERSION, render_code
from tracelore.agent.schema import Answer, ModelFallback
from tracelore.agent.synthesis import (
    check_citations,
    evidence_only_answer,
    finalize,
    synthesize,
    verify,
)
from tracelore.agent.tools import ToolBox
from tracelore.git_engine.git import GitError, run_git
from tracelore.git_engine.origin import Origin, find_origin
from tracelore.github.client import GitHubClient, GitHubError
from tracelore.llm import LLM, LLMError, Usage, model_config
from tracelore.pipeline.evidence import TIER_NAMES, Evidence, gather_evidence

DEFAULT_QUESTION = "Why does this code exist?"
MAX_SELECTION_LINES = 200
DEFAULT_AGENT_BUDGET_S = 30.0


@dataclass
class Options:
    question: str = DEFAULT_QUESTION
    # From TRACELORE_LLM_PROVIDER / TRACELORE_MODEL / TRACELORE_VERIFIER_MODEL (see llm.py).
    model: str = field(default_factory=lambda: model_config().model)
    verifier_model: str = field(default_factory=lambda: model_config().verifier_model)
    # Thinking level per role, from TRACELORE_THINKING_<ROLE> or the provider's defaults.
    synthesis_effort: str = field(default_factory=lambda: _thinking("synthesis"))
    agent_effort: str = field(default_factory=lambda: _thinking("agent"))
    verifier_effort: str = field(default_factory=lambda: _thinking("verifier"))
    use_classifier: bool = True        # ablation switches (plan section 9)
    use_review_comments: bool = True
    use_agent: bool = True
    use_verifier: bool = True
    budget: Budget = field(default_factory=lambda: Budget(max_seconds=_agent_budget_s()))


def _thinking(role: str) -> str:
    return model_config().thinking.get(role, "medium")


def _agent_budget_s() -> float:
    """TRACELORE_AGENT_BUDGET_S: wall-clock budget for the gap-filling agent (default 30 s)."""
    try:
        return float(os.environ.get("TRACELORE_AGENT_BUDGET_S") or DEFAULT_AGENT_BUDGET_S)
    except ValueError:
        return DEFAULT_AGENT_BUDGET_S


@dataclass
class Step:
    seq: int
    phase: str          # validate | phase1 | phase2 | agent | synthesis | verify | done
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)
    at: float = 0.0     # seconds since the investigation started


@dataclass
class Result:
    repo: str
    rev: str            # full SHA the investigation ran at
    path: str
    start: int
    end: int
    question: str
    answer: Answer
    evidence: list[Evidence]
    origin: Origin
    steps: list[Step]
    usage: Usage
    duration_s: float
    versions: dict[str, Any]
    gaps: list[str] = field(default_factory=list)
    open_gaps: list[str] = field(default_factory=list)
    agent: dict[str, Any] = field(default_factory=dict)
    # Measured while running, not derived afterwards: stage timings, GitHub traffic, the
    # agent and claim counts. tracelore.metrics turns this into one metrics.jsonl line.
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        c = self.origin.commit
        return {
            "rev": self.rev, "path": self.path, "start": self.start, "end": self.end,
            "question": self.question,
            "answer": self.answer.model_dump(),
            "evidence": [asdict(e) for e in self.evidence],
            "origin": {"sha": c.sha, "author": c.author, "date": c.date, "subject": c.subject,
                       "path_at_origin": self.origin.path_at_origin,
                       "reason": self.origin.verdict.reason},
            "steps": [asdict(s) for s in self.steps],
            "usage": self.usage.to_dict(), "duration_s": round(self.duration_s, 2),
            "versions": self.versions, "gaps": self.gaps, "open_gaps": self.open_gaps,
            "agent": self.agent, "metrics": self.metrics,
        }


class InvestigationError(ValueError):
    """Bad input (unknown revision, path or line range)."""


def read_selection(repo: Path | str, rev: str, path: str, start: int, end: int,
                   ) -> tuple[str, list[str]]:
    """Resolve `rev` to a full SHA and return the selected lines, validating everything."""
    if start < 1 or end < start:
        raise InvestigationError(f"invalid line range {start}-{end}")
    if end - start + 1 > MAX_SELECTION_LINES:
        raise InvestigationError(f"select at most {MAX_SELECTION_LINES} lines")
    if not path or path.startswith(("-", "/")) or ".." in Path(path).parts:
        raise InvestigationError("path must be relative to the repository root")
    try:
        sha = run_git(repo, ["rev-parse", "--verify", f"{rev}^{{commit}}"]).strip()
        text = run_git(repo, ["show", f"{sha}:{path}"])
    except GitError as exc:
        raise InvestigationError(str(exc)) from exc
    lines = text.splitlines()
    if end > len(lines):
        raise InvestigationError(f"{path} has only {len(lines)} lines at {sha[:12]}")
    return sha, lines[start - 1:end]


def investigate(
    repo: Path | str,
    path: str,
    start: int,
    end: int,
    rev: str = "HEAD",
    options: Options | None = None,
    llm: LLM | None = None,
    github: GitHubClient | None = None,
    on_step: Callable[[Step], None] | None = None,
) -> Result:
    opts = options or Options()
    started = time.monotonic()
    steps: list[Step] = []
    usage = Usage()
    stage_ms: dict[str, float] = {}
    gh_before = (github.lookups, github.requests, github.cache_hits) if github else (0, 0, 0)
    claims_drafted = 0
    claims_removed = {"citation_check": 0, "fact_check": 0}
    fallbacks: list[ModelFallback] = []

    @contextmanager
    def stage(name: str) -> Iterator[None]:
        t0 = time.monotonic()
        try:
            yield
        finally:
            stage_ms[name] = round(stage_ms.get(name, 0.0) + (time.monotonic() - t0) * 1000, 1)

    def emit(phase: str, summary: str, **detail: Any) -> None:
        step = Step(len(steps) + 1, phase, summary, detail, round(time.monotonic() - started, 2))
        steps.append(step)
        if on_step:
            on_step(step)

    def note_fallbacks(role: str, phase: str, u: Usage) -> None:
        """Never fall back silently: tag each fallback with its role and show it as a step."""
        for f in u.fallbacks:
            f["role"] = role
            fb = ModelFallback(**{k: f.get(k, "") for k in ModelFallback.model_fields})
            fallbacks.append(fb)
            why = "timed out" if fb.reason == "timeout" else "was unavailable (503)"
            emit(phase, f"Fallback: {fb.requested} {why}; {role} answered by {fb.used}",
                 kind="fallback", **fb.model_dump())

    sha, code = read_selection(repo, rev, path, start, end)
    emit("validate", f"Investigating {path}:{start}-{end} at {sha[:10]}")

    # -- phase 1: deterministic gathering ----------------------------------------------------
    with stage("origin"):
        origin = find_origin(repo, path, start, end, rev=sha, classify=opts.use_classifier)
    for s in origin.skipped:
        emit("phase1", f"Skipped {s.commit.sha[:10]} \"{s.commit.subject}\": {s.verdict.reason}",
             sha=s.commit.sha, kind="skipped")
    for s in origin.structural:
        emit("phase1", f"Block change {s.commit.sha[:10]} \"{s.commit.subject}\": "
                       f"{s.verdict.reason}", sha=s.commit.sha, kind="structural")
    c = origin.commit
    emit("phase1", f"Origin: {c.sha[:10]} \"{c.subject}\" ({c.author}, {c.date})",
         sha=c.sha, kind="origin")

    with stage("github"):           # evidence gathering: GitHub lookups plus git messages
        try:
            report = gather_evidence(repo, origin, github,
                                     include_review_comments=opts.use_review_comments)
        except GitHubError as exc:
            report = gather_evidence(repo, origin, None)
            report.notes.append(f"GitHub lookups failed ({exc}); only git evidence was used")
    evidence = report.evidence
    pr = report.pull_request
    emit("phase1", f"Found PR #{pr.number} ({pr.link_method})" if pr else "No pull request found",
         kind="pr")
    reviews = sum(e.relation == "reviewed_in" for e in evidence)
    if reviews:
        emit("phase1", f"Found {reviews} review comment{'s' * (reviews > 1)} on these lines",
             kind="review")
    issues = [e.id for e in evidence if e.kind == "issue"]
    if issues:
        emit("phase1", f"Linked {', '.join(issues)}", kind="issues")
    tiers = {t: sum(e.tier == t for e in evidence) for t in TIER_NAMES}
    emit("phase1", "Ranked {} evidence items ({})".format(
        len(evidence), ", ".join(f"tier {t}: {n}" for t, n in tiers.items() if n)), kind="rank")

    selection = render_code(path, start, code)
    context = (f"Repository at {sha}. Selected lines {start}-{end} of {path}:\n{selection}\n\n"
               f"Origin commit: commit:{c.sha[:12]} by {c.author} on {c.date}: {c.subject}\n"
               f"(file was called {origin.path_at_origin} then)\n"
               + "".join(f"Skipped as cosmetic: commit:{s.commit.sha[:12]} ({s.verdict.reason})\n"
                         for s in origin.skipped)
               + "".join(f"Block change: commit:{s.commit.sha[:12]} ({s.verdict.reason})\n"
                         for s in origin.structural))

    versions = {"tracelore": __version__, "prompt": PROMPT_VERSION,
                "provider": getattr(llm, "provider", "unknown") if llm else "none",
                "model": opts.model if llm else "none",
                "verifier_model": opts.verifier_model if (llm and opts.use_verifier) else "none"}
    if llm:
        versions["thinking"] = {"agent": opts.agent_effort, "synthesis": opts.synthesis_effort,
                                "verifier": opts.verifier_effort}

    def done(answer: Answer, gaps: list[Gap], run: AgentRun | None) -> Result:
        answer.fallbacks = list(fallbacks)
        emit("done", "Answer ready" if answer.mode == "full" else "Evidence ready (no model used)")
        metrics = {
            "stage_ms": stage_ms,
            "github_lookups": (github.lookups - gh_before[0]) if github else 0,
            "github_requests": (github.requests - gh_before[1]) if github else 0,
            "cache_hits": (github.cache_hits - gh_before[2]) if github else 0,
            "used_agent_loop": run is not None,
            "gap_kinds": sorted({g.kind for g in gaps}),
            "agent_tool_calls": run.tool_calls if run else 0,
            "agent_stop": run.stop if run else "",
            "claims_drafted": claims_drafted,
            "claims_removed": dict(claims_removed),
            "answered_by": answer.answered_by,
            "fallbacks": [f.model_dump() for f in fallbacks],
        }
        return Result(
            repo=str(repo), rev=sha, path=path, start=start, end=end, question=opts.question,
            answer=answer, evidence=evidence, origin=origin, steps=steps, usage=usage,
            duration_s=time.monotonic() - started, versions=versions,
            gaps=[g.text for g in gaps], open_gaps=run.open_gaps if run else [],
            agent={"tool_calls": run.tool_calls, "turns": run.turns, "stop": run.stop,
                   "notes": run.notes} if run else {},
            metrics=metrics,
        )

    if llm is None:
        return done(evidence_only_answer(origin, report, evidence,
                                         "No language model is configured, so the evidence is "
                                         "shown without an explanation."), [], None)

    # -- phase 2: bounded gap-filling --------------------------------------------------------
    question = opts.question if opts.question.strip() != DEFAULT_QUESTION else None
    gaps = assess_gaps(repo, origin, report, question) if opts.use_agent else []
    run: AgentRun | None = None
    if gaps and not needs_agent(gaps):
        kinds = ", ".join(sorted({g.kind.replace("_", " ") for g in gaps}))
        emit("phase2", f"No concrete gap ({kinds} only): the agent is not run",
             gaps=[g.text for g in gaps])
    elif gaps:
        emit("phase2", f"{len(gaps)} gap{'s' * (len(gaps) > 1)} to fill",
             gaps=[g.text for g in gaps])
        toolbox = ToolBox(repo, report.slug, github, evidence)
        with stage("agent"):
            run = run_agent(llm=llm, model=opts.model, toolbox=toolbox, context=context,
                            gaps=gaps, budget=opts.budget, effort=opts.agent_effort,
                            emit=lambda phase, d: emit(phase, d.pop("summary"), **d))
        usage.add(run.usage)
        note_fallbacks("agent", "phase2", run.usage)
        stop_text = {"done": "Gap-filling finished",
                     "tool_budget": f"Stopped at the {opts.budget.max_tool_calls}-call budget",
                     "time_budget": f"Stopped at the {opts.budget.max_seconds:.0f}s budget",
                     "token_budget": "Stopped at the token budget"}.get(run.stop, run.stop)
        emit("phase2", f"{stop_text} ({run.tool_calls} tool calls)", stop=run.stop)
        evidence.sort(key=lambda e: e.tier)
    elif opts.use_agent:
        emit("phase2", "No gaps: the gathered evidence covers the question")

    # -- synthesis and verification ----------------------------------------------------------
    emit("synthesis", "Writing the answer")
    try:
        with stage("synthesize"):
            draft, u = synthesize(llm, model=opts.model, question=opts.question,
                                  context=context, evidence=evidence,
                                  agent_notes=run.notes if run else "",
                                  open_gaps=run.open_gaps if run else [],
                                  effort=opts.synthesis_effort)
        usage.add(u)
        note_fallbacks("synthesis", "synthesis", u)
    except LLMError as exc:
        emit("synthesis", f"Model unavailable: {exc}", status="error")
        return done(evidence_only_answer(origin, report, evidence,
                                         f"The model could not be used ({exc}), so the evidence "
                                         f"is shown without an explanation."), gaps, run)

    synth_fallbacks = [f for f in fallbacks if f.role == "synthesis"]
    answered_by = synth_fallbacks[-1].used if synth_fallbacks else opts.model
    claims_drafted = len(draft.get("claims") or [])
    claims, removed = check_citations(draft, evidence)
    claims_removed["citation_check"] = len(removed)
    summary_ok = True
    extra: list[str] = []
    if opts.use_verifier and claims:
        emit("verify", f"Checking {len(claims)} claim{'s' * (len(claims) > 1)} against "
                       f"their evidence")
        try:
            with stage("verify"):
                claims, dropped, summary_ok, u = verify(
                    llm, model=opts.verifier_model, summary=draft.get("summary", ""),
                    claims=claims, evidence=evidence, effort=opts.verifier_effort)
            usage.add(u)
            note_fallbacks("verifier", "verify", u)
            removed += dropped
            claims_removed["fact_check"] = len(dropped)
            if dropped:
                emit("verify", f"Removed {len(dropped)} unsupported claim"
                               f"{'s' * (len(dropped) > 1)}")
        except LLMError as exc:
            extra.append(f"Claims were not independently verified ({exc}).")
            emit("verify", f"Verifier unavailable: {exc}", status="error")
    if run and run.stop.startswith("error"):
        extra.append(f"Gap-filling stopped early: {run.stop}")
    elif run and run.stop == "time_budget":
        extra.append(f"Gap-filling was stopped at its {opts.budget.max_seconds:.0f}s time budget "
                     f"({run.tool_calls} tool call{'s' * (run.tool_calls != 1)}), so some gaps "
                     f"were not looked into.")

    answer = finalize(origin=origin, report=report, evidence=evidence, draft=draft,
                      claims=claims, removed=removed, summary_supported=summary_ok,
                      extra_limitations=extra)
    answer.answered_by = answered_by
    return done(answer, gaps, run)
