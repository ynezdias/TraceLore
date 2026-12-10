"""The answer TraceLore returns (plan section 7), and the JSON schemas the model must fill.

The model writes only `summary`, `claims`, `limitations` and whether a rationale is documented.
Code fills in everything else: the origin, the timeline (built from evidence dates), confidence
(from rules) and abstention (from the verified claims).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Level = Literal["high", "medium", "low"]


class Claim(BaseModel):
    text: str
    source_ids: list[str]
    support: Literal["direct", "inferred"]


class RemovedClaim(BaseModel):
    text: str
    source_ids: list[str] = Field(default_factory=list)
    reason: str


class TimelineEvent(BaseModel):
    date: str
    event: str
    source_ids: list[str] = Field(default_factory=list)
    # origin | skipped | restructured | modified | reverted | earlier | pr | issue | review
    kind: str


class OriginInfo(BaseModel):
    commit: str                                          # evidence ID, e.g. "commit:abc123def456"
    skipped: list[str] = Field(default_factory=list)     # "commit:… (formatting-only change …)"
    structural: list[str] = Field(default_factory=list)  # block changes, same format


class Confidence(BaseModel):
    rationale_documented: Level
    evidence_completeness: Level
    historical_consistency: Level


class ModelFallback(BaseModel):
    """A request the configured model could not answer (503 or timeout), answered by the next
    model in TRACELORE_MODEL_FALLBACKS instead."""
    role: str           # agent | synthesis | verifier
    requested: str
    used: str
    reason: str         # unavailable | timeout
    detail: str = ""


class Answer(BaseModel):
    summary: str
    abstained: bool                     # True when no documented rationale survived verification
    # Rule-based one-liner, e.g. "Origin undocumented (2011); current placement explained by
    # PR #5917". Empty in answers stored before it existed.
    headline: str = ""
    origin: OriginInfo
    timeline: list[TimelineEvent] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    confidence: Confidence
    removed_claims: list[RemovedClaim] = Field(default_factory=list)
    mode: Literal["full", "evidence_only"] = "full"
    # The model that actually wrote the answer (differs from the configured one after a
    # fallback), and every fallback in this investigation. Empty in older stored answers.
    answered_by: str = ""
    fallbacks: list[ModelFallback] = Field(default_factory=list)


SYNTHESIS_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "rationale_documented": {"type": "boolean"},
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "source_ids": {"type": "array", "items": {"type": "string"}},
                    "support": {"type": "string", "enum": ["direct", "inferred"]},
                },
                "required": ["text", "source_ids", "support"],
                "additionalProperties": False,
            },
        },
        "limitations": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "rationale_documented", "claims", "limitations"],
    "additionalProperties": False,
}

VERIFIER_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "integer"},
                    "verdict": {"type": "string",
                                "enum": ["supported", "partial", "unsupported"]},
                    "reason": {"type": "string"},
                },
                "required": ["claim", "verdict", "reason"],
                "additionalProperties": False,
            },
        },
        "summary_supported": {"type": "boolean"},
    },
    "required": ["verdicts", "summary_supported"],
    "additionalProperties": False,
}
