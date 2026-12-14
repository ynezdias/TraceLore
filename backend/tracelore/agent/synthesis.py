"""Write the answer, verify it, and attach rule-based confidence (plan sections 5 and 7).

1. synthesize(): one model call that writes summary, claims and limitations, citing evidence IDs.
2. check_citations(): drops cited IDs that don't exist; a claim left with none is removed.
3. verify(): a second, cheaper model checks each claim against the excerpts it cites. Unsupported
   claims are removed; partly supported ones are relabeled "inferred".
4. finalize(): code, not the model, decides confidence, the headline and whether the answer
   abstains.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from tracelore.agent.prompts import SYNTHESIS_SYSTEM, VERIFIER_SYSTEM, render_evidence
from tracelore.agent.schema import (
    SYNTHESIS_SCHEMA,
    VERIFIER_SCHEMA,
    Answer,
    Claim,
    Confidence,
    OriginInfo,
    RemovedClaim,
    TimelineEvent,
)
from tracelore.git_engine.classifier import _BOT_AUTHOR, _FORMAT_MSG
from tracelore.git_engine.origin import Origin
from tracelore.llm import LLM, LLMError, Usage
from tracelore.pipeline.evidence import Evidence, EvidenceReport

ABSTAIN_LIMITATION = "No documented rationale for this change was found in git or GitHub."
_TRAILER = re.compile(r"^[\w-]+(-by)?:\s", re.I)   # Signed-off-by:, Co-authored-by:, Change-Id:
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
SUBSTANTIVE_CHARS = 60


def _json(resp_text: str) -> dict[str, Any]:
    try:
        return json.loads(resp_text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"model returned invalid JSON: {exc}") from exc


# -- 1. synthesis ----------------------------------------------------------------------------


def synthesize(llm: LLM, *, model: str, question: str, context: str,
               evidence: list[Evidence], agent_notes: str = "",
               open_gaps: Sequence[str] = (), effort: str = "high",
               ) -> tuple[dict[str, Any], Usage]:
    parts = [context, "<evidence_list>\n" + render_evidence(evidence) + "\n</evidence_list>"]
    if agent_notes:
        parts.append("Notes from the gap-filling step (not evidence, don't cite):\n" + agent_notes)
    if open_gaps:
        parts.append("Open gaps (list them under limitations):\n"
                     + "\n".join(f"- {g}" for g in open_gaps))
    parts.append(f"Question: {question}")
    resp = llm.create(
        model=model, max_tokens=16000, system=SYNTHESIS_SYSTEM,
        messages=[{"role": "user", "content": "\n\n".join(parts)}],
        output_config={"effort": effort,
                       "format": {"type": "json_schema", "schema": SYNTHESIS_SCHEMA}},
    )
    return _json(resp.text), resp.usage


# -- 2. citation check (always on) -----------------------------------------------------------


def check_citations(draft: dict[str, Any], evidence: list[Evidence],
                    ) -> tuple[list[Claim], list[RemovedClaim]]:
    by_id = {e.id: e for e in evidence}
    kept: list[Claim] = []
    removed: list[RemovedClaim] = []
    for raw in draft.get("claims") or []:
        ids = [i for i in raw.get("source_ids") or [] if i in by_id]
        unknown = [i for i in raw.get("source_ids") or [] if i not in by_id]
        if not ids:
            removed.append(RemovedClaim(text=raw.get("text", ""), source_ids=unknown,
                                        reason="cites no known evidence"))
            continue
        support = raw.get("support") if raw.get("support") in ("direct", "inferred") else "inferred"
        if all(by_id[i].tier == 4 for i in ids):
            support = "inferred"       # tier 4 never supports a direct claim on its own
        kept.append(Claim(text=raw.get("text", ""), source_ids=ids, support=support))
    return kept, removed


# -- 3. verification -------------------------------------------------------------------------


def judge(llm: LLM, *, model: str, summary: str, claims: list[Claim],
          evidence: list[Evidence], effort: str = "medium",
          ) -> tuple[list[dict[str, Any]], bool, Usage]:
    """One verdict per claim (in order): supported | partial | unsupported, with a reason."""
    if not claims:
        return [], True, Usage()
    by_id = {e.id: e for e in evidence}
    blocks = []
    for n, c in enumerate(claims):
        cited = render_evidence([by_id[i] for i in c.source_ids])
        blocks.append(f"<claim n=\"{n}\">\n{c.text}\n</claim>\n<cited_for_claim n=\"{n}\">\n"
                      f"{cited}\n</cited_for_claim>")
    content = f"Summary:\n{summary}\n\n" + "\n\n".join(blocks)
    resp = llm.create(
        model=model, max_tokens=8000, system=VERIFIER_SYSTEM,
        messages=[{"role": "user", "content": content}],
        output_config={"effort": effort,
                       "format": {"type": "json_schema", "schema": VERIFIER_SCHEMA}},
    )
    result = _json(resp.text)
    by_n = {v["claim"]: v for v in result.get("verdicts") or []}
    verdicts = [by_n.get(n, {"claim": n, "verdict": "partial", "reason": "not checked"})
                for n in range(len(claims))]
    return verdicts, bool(result.get("summary_supported", True)), resp.usage


def verify(llm: LLM, *, model: str, summary: str, claims: list[Claim],
           evidence: list[Evidence], effort: str = "medium",
           ) -> tuple[list[Claim], list[RemovedClaim], bool, Usage]:
    """Remove unsupported claims and relabel partly supported ones as inferred."""
    verdicts, summary_ok, usage = judge(llm, model=model, summary=summary, claims=claims,
                                        evidence=evidence, effort=effort)
    kept: list[Claim] = []
    removed: list[RemovedClaim] = []
    for c, v in zip(claims, verdicts, strict=True):
        if v["verdict"] == "unsupported":
            removed.append(RemovedClaim(text=c.text, source_ids=c.source_ids,
                                        reason=f"verifier: {v.get('reason', '')}".strip()))
        elif v["verdict"] == "partial":
            kept.append(c.model_copy(update={"support": "inferred"}))
        else:
            kept.append(c)
    return kept, removed, summary_ok, usage


# -- 4. rules: timeline, confidence, abstention ------------------------------------------------


def looks_cosmetic(subject: str, author: str = "") -> bool:
    return bool(_FORMAT_MSG.search(subject) or _BOT_AUTHOR.search(author))


def _substantive(text: str) -> bool:
    return len(_HTML_COMMENT.sub("", text or "").strip()) >= SUBSTANTIVE_CHARS


def message_has_body(message: str) -> bool:
    body = message.partition("\n")[2]
    return any(line.strip() and not _TRAILER.match(line.strip()) for line in body.splitlines())


def origin_rationale(report: EvidenceReport, evidence: list[Evidence]) -> str:
    """How well the origin change itself is explained: high, medium or low."""
    def rel(r: str) -> list[Evidence]:
        return [e for e in evidence if e.relation == r]

    closing = [e for e in rel("closes") if e.tier == 2]
    if rel("reviewed_in") or any(_substantive(e.excerpt) for e in rel("introduced_in")) or any(
            _substantive(e.excerpt) for e in closing):
        return "high"
    if message_has_body(report.origin_message):
        return "medium"
    return "low"


def placement_explainer(evidence: list[Evidence]) -> Evidence | None:
    """A block-change PR whose description says something (why the line sits where it does)."""
    return next((e for e in evidence
                 if e.relation == "restructured_in" and _substantive(e.excerpt)), None)


def compute_confidence(origin: Origin, report: EvidenceReport,
                       evidence: list[Evidence]) -> Confidence:
    def rel(r: str) -> list[Evidence]:
        return [e for e in evidence if e.relation == r]

    has_pr = bool(rel("introduced_in"))
    review = bool(rel("reviewed_in"))
    linked_issue = [e for e in evidence if e.relation in ("closes", "mentions") and e.tier == 2]

    documented = origin_rationale(report, evidence)
    if documented == "low" and placement_explainer(evidence):
        # The origin says nothing, but the change that put the line in its current block does.
        documented = "medium"

    if has_pr and (review or linked_issue):
        completeness = "high"
    elif has_pr:
        completeness = "medium"
    else:
        completeness = "low"

    later = [e for e in rel("modified_by") if not looks_cosmetic(e.title, e.author)]
    if rel("reverted_by") or origin.commit.subject.lower().startswith("revert"):
        consistency = "low"
    elif later or origin.structural:
        consistency = "medium"
    else:
        consistency = "high"
    return Confidence(rationale_documented=documented, evidence_completeness=completeness,
                      historical_consistency=consistency)


def build_timeline(origin: Origin, evidence: list[Evidence]) -> list[TimelineEvent]:
    kinds = {"introduced_by": "origin", "restructured_by": "restructured",
             "modified_by": "modified", "reverted_by": "reverted", "earlier_version": "earlier",
             "introduced_in": "pr", "restructured_in": "pr", "reviewed_in": "review",
             "closes": "issue", "mentions": "issue", "claims_to_close": "issue",
             "mentioned_in_restructure_pr": "issue"}
    events = [TimelineEvent(date=e.date, event=e.title, source_ids=[e.id], kind=kinds[e.relation])
              for e in evidence if e.relation in kinds and e.date]
    for s in origin.skipped:
        events.append(TimelineEvent(date=s.commit.date, kind="skipped",
                                    event=f"{s.commit.subject} (skipped: {s.verdict.reason})"))
    # Dates are days: on the same day, an earlier version of the text comes before the origin.
    events.sort(key=lambda t: (t.date, t.kind != "earlier"))
    return events


def origin_info(origin: Origin) -> OriginInfo:
    return OriginInfo(
        commit=f"commit:{origin.commit.sha[:12]}",
        skipped=[f"commit:{s.commit.sha[:12]} ({s.verdict.reason})" for s in origin.skipped],
        structural=[f"commit:{s.commit.sha[:12]} ({s.verdict.reason})" for s in origin.structural],
    )


def _where(origin: Origin) -> str:
    c = origin.commit
    return f"commit {c.sha[:10]} (\"{c.subject}\", {c.author}, {c.date})"


def headline(origin: Origin, report: EvidenceReport, evidence: list[Evidence],
             abstained: bool, mode: str) -> str:
    """One line on what the history explains, decided by rules (shown above the summary)."""
    if mode == "evidence_only":
        return "Evidence only"
    explainer = placement_explainer(evidence)
    if explainer and origin_rationale(report, evidence) == "low":
        year = (origin.commit.date or "")[:4]
        number = explainer.id.partition(":")[2]
        return (f"Origin undocumented{f' ({year})' if year else ''}; current placement "
                f"explained by PR #{number}")
    return "No documented rationale" if abstained else "Documented rationale"


def _fallback_summary(origin: Origin, abstained: bool) -> str:
    if abstained:
        return (f"These lines were introduced in {_where(origin)}. The history does not record "
                f"why: no pull request, issue or review discussion explains the change.")
    return f"These lines were introduced in {_where(origin)}. See the claims below for the reasons."


def finalize(*, origin: Origin, report: EvidenceReport, evidence: list[Evidence],
             draft: dict[str, Any] | None, claims: list[Claim], removed: list[RemovedClaim],
             summary_supported: bool = True, extra_limitations: Sequence[str] = (),
             mode: str = "full") -> Answer:
    by_id = {e.id: e for e in evidence}
    documented_claim = any(
        c.support == "direct" and any(by_id[i].tier <= 2 for i in c.source_ids) for c in claims)
    abstained = not (draft and draft.get("rationale_documented") and documented_claim)

    summary = (draft or {}).get("summary", "").strip()
    if not summary or not summary_supported:
        summary = _fallback_summary(origin, abstained)

    limitations = list((draft or {}).get("limitations") or [])
    for extra in [*report.notes, *extra_limitations]:
        if extra not in limitations:
            limitations.append(extra)
    if abstained and mode == "full" and ABSTAIN_LIMITATION not in limitations:
        limitations.insert(0, ABSTAIN_LIMITATION)

    return Answer(
        summary=summary, abstained=abstained, origin=origin_info(origin),
        headline=headline(origin, report, evidence, abstained, mode),
        timeline=build_timeline(origin, evidence), claims=claims, limitations=limitations,
        confidence=compute_confidence(origin, report, evidence), removed_claims=removed,
        mode=mode,
    )


def evidence_only_answer(origin: Origin, report: EvidenceReport, evidence: list[Evidence],
                         reason: str) -> Answer:
    """No model available: report what git and GitHub say, and nothing more."""
    origin_ev = next((e for e in evidence if e.relation == "introduced_by"), None)
    claims = []
    if origin_ev is not None:
        claims.append(Claim(text=f"The lines were introduced in \"{origin_ev.title}\".",
                            source_ids=[origin_ev.id], support="direct"))
    answer = finalize(origin=origin, report=report, evidence=evidence, draft=None, claims=claims,
                      removed=[], extra_limitations=[reason], mode="evidence_only")
    answer.summary = (f"These lines were introduced in {_where(origin)}. No model was used, so "
                      f"the evidence below has not been interpreted; read it directly.")
    return answer
