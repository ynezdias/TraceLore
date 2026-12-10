"""One JSON line per investigation in .tracelore/metrics.jsonl (gitignored).

Both `tracelore ask` and the API append here. Every value is measured while the investigation
runs (see Result.metrics); nothing is estimated afterwards. Bump SCHEMA_VERSION whenever a field
changes meaning or is removed, so old lines can still be read correctly.

TRACELORE_METRICS_FILE overrides the location; TRACELORE_METRICS=off turns logging off.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tracelore.investigation import Result
from tracelore.llm import model_config

SCHEMA_VERSION = 1
_lock = threading.Lock()


def metrics_path() -> Path | None:
    if os.environ.get("TRACELORE_METRICS", "").lower() in ("off", "none", "0"):
        return None
    explicit = os.environ.get("TRACELORE_METRICS_FILE")
    if explicit:
        return Path(explicit)
    return Path(os.environ.get("TRACELORE_DATA_DIR", ".tracelore")) / "metrics.jsonl"


def metrics_record(result: Result, *, source: str, repo: str | None = None) -> dict[str, Any]:
    """The metrics.jsonl line for one finished investigation."""
    m, u, a = result.metrics, result.usage, result.answer
    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": source,                                    # cli | api
        "repo": repo or result.repo,
        "rev": result.rev,
        "path": result.path,
        "lines": [result.start, result.end],
        "question": result.question,
        "mode": a.mode,                                      # full | evidence_only
        "abstained": a.abstained,
        "origin_sha": result.origin.commit.sha,
        "total_ms": round(result.duration_s * 1000, 1),
        "stage_ms": m.get("stage_ms", {}),
        "github_lookups": m.get("github_lookups", 0),
        "github_requests": m.get("github_requests", 0),
        "cache_hits": m.get("cache_hits", 0),
        "used_agent_loop": m.get("used_agent_loop", False),
        # Gap kinds phase 1 found; the agent runs only for no_pr, reference or revert.
        "gap_kinds": m.get("gap_kinds", []),
        "agent_tool_calls": m.get("agent_tool_calls", 0),
        "agent_stop": m.get("agent_stop", ""),
        # The model that wrote the answer, and every 503/timeout fallback (role, requested,
        # used, reason). Empty answered_by: no model wrote an answer (evidence-only).
        "answered_by": a.answered_by,
        "fallbacks": [f.model_dump() for f in a.fallbacks],
        "claims_drafted": m.get("claims_drafted", 0),
        "claims_removed": m.get("claims_removed", {"citation_check": 0, "fact_check": 0}),
        "claims_final": len(a.claims),
        "evidence_items": len(result.evidence),
        "model_calls": u.calls,
        # output includes thinking; thinking is the part the provider reports separately.
        "tokens": {"input": u.input_tokens, "output": u.output_tokens,
                   "thinking": u.thinking_tokens,
                   "cache_read": u.cache_read_input_tokens,
                   "cache_write": u.cache_creation_input_tokens},
        # Paid-tier price estimate even on a free tier (empty when a model has no price entry);
        # free_tier says whether anything was actually billed.
        "cost_usd": None if u.unpriced_calls else round(u.cost_usd, 6),
        "provider": result.versions.get("provider", "none"),
        "free_tier": result.versions.get("provider") == "gemini" and model_config(
            "gemini").free_tier,
        "confidence": a.confidence.model_dump(),
        "versions": result.versions,
    }


def append_metrics(record: dict[str, Any], path: Path | None = None) -> Path | None:
    """Append one line; returns where it went, or None when logging is off."""
    path = path or metrics_path()
    if path is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _lock, path.open("a", encoding="utf-8") as f:
        f.write(line)
    return path


def log_metrics(record: dict[str, Any]) -> Path | None:
    """Best effort: a full disk or read-only folder must never fail the investigation."""
    try:
        return append_metrics(record)
    except OSError:
        return None
