"""Live reliability run: the full pipeline on real lines with the configured model, no gold labels.

It measures what a user would have seen, not whether the answers are right (that needs the
hand-labeled benchmark): how often a cited answer came back, how often the model failed or a
fallback model answered, latency, time per stage, tokens (thinking separately) and cost.
Failures are counted, never dropped.

Lines file: one `path:start[-end]` per line; `#` starts a comment.
"""

from __future__ import annotations

import statistics
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tracelore.evaluation.benchmark import STAGES, _fmt, _pct
from tracelore.git_engine.git import GitError
from tracelore.github.client import GitHubClient, GitHubError
from tracelore.investigation import InvestigationError, investigate
from tracelore.llm import LLM, LLMError
from tracelore.metrics import metrics_record


def load_targets(path: Path | str) -> list[tuple[str, int, int]]:
    targets = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        file, _, span = line.rpartition(":")
        start, _, end = span.partition("-")
        targets.append((file, int(start), int(end or start)))
    return targets


def run_live(repo: Path | str, rev: str, targets: list[tuple[str, int, int]], *, llm: LLM,
             github: GitHubClient | None, repo_url: str = "",
             on_record: Callable[[dict[str, Any]], None] | None = None) -> list[dict[str, Any]]:
    """One metrics record per target (see tracelore.metrics), plus what the answer said."""
    records = []
    for path, start, end in targets:
        t0 = time.monotonic()
        try:
            result = investigate(repo, path, start, end, rev=rev, llm=llm, github=github)
            a = result.answer
            rec = metrics_record(result, source="live", repo=repo_url or None)
            rec.update(headline=a.headline, summary=a.summary, cited=a.mode == "full"
                       and bool(a.claims), limitations=a.limitations, error="")
        except (GitError, GitHubError, LLMError, InvestigationError) as exc:
            rec = {"path": path, "lines": [start, end], "mode": "error", "cited": False,
                   "total_ms": round((time.monotonic() - t0) * 1000, 1),
                   "error": f"{type(exc).__name__}: {exc}", "fallbacks": [], "answered_by": ""}
        records.append(rec)
        if on_record:
            on_record(rec)
    return records


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(records)
    done = [r for r in records if r["mode"] != "error"]
    cited = [r for r in done if r["cited"]]
    latency = [r["total_ms"] / 1000 for r in done]
    tokens = Counter()
    for r in done:
        tokens.update(r.get("tokens") or {})
    costs = [r["cost_usd"] for r in done if r.get("cost_usd") is not None]

    def share(k: int) -> float | None:
        return k / n if n else None

    return {
        "lines": n,
        "cited_answers": len(cited),
        "abstained": sum(r["mode"] == "full" and r.get("abstained") for r in done),
        # The model failed (after any fallback), so only the evidence came back.
        "evidence_only": sum(r["mode"] == "evidence_only" for r in done),
        "errors": n - len(done),
        "cited_rate": share(len(cited)),
        "model_failure_rate": share(sum(r["mode"] == "evidence_only" for r in done)
                                    + n - len(done)),
        "fallback_rate": share(sum(bool(r.get("fallbacks")) for r in records)),
        "fallbacks": [{"path": r.get("path"), "lines": r.get("lines"), **f}
                      for r in records for f in r.get("fallbacks") or []],
        "answered_by": dict(Counter(r["answered_by"] for r in done if r.get("answered_by"))),
        "under_45s": sum(r["total_ms"] < 45_000 for r in cited),
        "under_60s": sum(r["total_ms"] < 60_000 for r in cited),
        "latency_p50_s": _pct(latency, 0.5), "latency_p95_s": _pct(latency, 0.95),
        "stage_p50_ms": {st: _pct([r["stage_ms"][st] for r in done
                                   if st in (r.get("stage_ms") or {})], 0.5) for st in STAGES},
        "agent_stops": dict(Counter(r.get("agent_stop") or "no agent" for r in done)),
        "tokens": dict(tokens),
        "model_calls": sum(r.get("model_calls", 0) for r in done),
        "cost_usd_total": round(sum(costs), 6) if costs else None,
        "cost_per_line_usd": statistics.fmean(costs) if costs else None,
        "github_requests": sum(r.get("github_requests", 0) for r in done),
    }


def live_markdown(s: dict[str, Any], records: list[dict[str, Any]], *, versions: dict[str, Any],
                  repo: str, rev: str, created_at: str, max_rpm: float) -> str:
    t = s["tokens"]
    rows = []
    for r in records:
        where = f"{r.get('path')}:{r['lines'][0]}" + (f"-{r['lines'][1]}"
                                                      if r["lines"][1] != r["lines"][0] else "")
        if r["mode"] == "error":
            outcome = f"error: {r['error'][:80]}"
        elif r["mode"] == "evidence_only":
            outcome = "evidence only (model failed)"
        else:
            outcome = ("cited answer" if r["cited"] else "no claims") + (
                ", abstained" if r.get("abstained") else "")
        fb = "; ".join(f"{f['role']}: {f['requested']}→{f['used']} ({f['reason']})"
                       for f in r.get("fallbacks") or []) or "–"
        tok = r.get("tokens") or {}
        rows.append(f"| `{where}` | {outcome} | {r['total_ms'] / 1000:.1f}s | "
                    f"{r.get('answered_by') or '–'} | {fb} | "
                    f"{tok.get('input', 0)}/{tok.get('output', 0)}/{tok.get('thinking', 0)} |")
    stages = ", ".join(f"{st} {_fmt(v, 'ms')}" for st, v in s["stage_p50_ms"].items())
    return "\n".join([
        "# Live run (no gold labels)",
        "",
        f"{created_at} UTC; {repo} at `{rev[:10]}`; provider {versions.get('provider')}, "
        f"answers `{versions.get('model')}`, verifier `{versions.get('verifier_model')}`, "
        f"fallback chain {', '.join(versions.get('fallbacks') or []) or 'none'}; thinking "
        + ", ".join(f"{k} {v}" for k, v in (versions.get("thinking") or {}).items())
        + f"; --max-rpm {max_rpm:g}"
        + (" (free tier; costs are paid-tier estimates)" if versions.get("free_tier") else "")
        + ".",
        "",
        "This measures reliability and speed, not correctness: the answers are not scored.",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Lines | {s['lines']} |",
        f"| Cited answers | {s['cited_answers']} ({_fmt(s['cited_rate'], 'pct')}) |",
        f"| Abstained (no documented rationale) | {s['abstained']} |",
        f"| Model failed: evidence only / errors | {s['evidence_only']} / {s['errors']} "
        f"({_fmt(s['model_failure_rate'], 'pct')}) |",
        f"| Fallback used | {_fmt(s['fallback_rate'], 'pct')} of lines; answered by "
        + (", ".join(f"{m} {k}" for m, k in s["answered_by"].items()) or "–") + " |",
        f"| Cited answers under 45 s / 60 s | {s['under_45s']} / {s['under_60s']} |",
        f"| Latency p50 / p95 | {_fmt(s['latency_p50_s'], 's')} / "
        f"{_fmt(s['latency_p95_s'], 's')} |",
        f"| Time per stage (median) | {stages} |",
        "| Agent stops | " + ", ".join(f"{k} {v}" for k, v in s["agent_stops"].items()) + " |",
        f"| Model calls | {s['model_calls']} |",
        f"| Tokens in / out / thinking | {t.get('input', 0)} / {t.get('output', 0)} / "
        f"{t.get('thinking', 0)} |",
        f"| Cost (paid-tier estimate) | total {_fmt(s['cost_usd_total'], 'usd')}, per line "
        f"{_fmt(s['cost_per_line_usd'], 'usd')} |",
        f"| GitHub requests | {s['github_requests']} |",
        "",
        "| Line | Outcome | Time | Answered by | Fallbacks | Tokens in/out/thinking |",
        "|---|---|---|---|---|---|",
        *rows,
        "",
    ])
