"""Live reliability run: the full pipeline on real lines with the configured model, no gold labels.

It measures what a user would have seen, not whether the answers are right (that needs the
hand-labeled benchmark): how often a cited answer came back, how often the model failed or a
fallback model answered, latency, time per stage, tokens (thinking separately) and cost.
Failures are counted, never dropped.

Lines file: one `path:start[-end]` per line; `#` starts a comment.

Each record keeps the answer's claims and the excerpts they cite, so a judge model can score
citation precision afterwards (judge_live), and two runs over the same lines (e.g. with and
without the agent) can be compared line by line (compare_markdown).
"""

from __future__ import annotations

import csv
import io
import math
import statistics
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from tracelore.agent.schema import Claim
from tracelore.agent.synthesis import judge
from tracelore.evaluation.benchmark import STAGES, _fmt, _pct
from tracelore.git_engine.git import GitError
from tracelore.github.client import GitHubClient, GitHubError
from tracelore.investigation import InvestigationError, Options, investigate
from tracelore.llm import LLM, LLMError
from tracelore.metrics import metrics_record
from tracelore.pipeline.evidence import Evidence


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
             github: GitHubClient | None, repo_url: str = "", use_agent: bool = True,
             on_record: Callable[[dict[str, Any]], None] | None = None) -> list[dict[str, Any]]:
    """One metrics record per target (see tracelore.metrics), plus what the answer said: its
    claims, the claims the checks removed, and the excerpts the claims cite."""
    records = []
    for path, start, end in targets:
        t0 = time.monotonic()
        try:
            result = investigate(repo, path, start, end, rev=rev, llm=llm, github=github,
                                 options=Options(use_agent=use_agent))
            a = result.answer
            rec = metrics_record(result, source="live", repo=repo_url or None)
            cited_ids = {i for c in a.claims for i in c.source_ids}
            rec.update(headline=a.headline, summary=a.summary, cited=a.mode == "full"
                       and bool(a.claims), limitations=a.limitations, error="",
                       use_agent=use_agent,
                       claims=[c.model_dump() for c in a.claims],
                       removed_claims=[c.model_dump() for c in a.removed_claims],
                       cited_evidence=[asdict(e) for e in result.evidence
                                       if e.id in cited_ids])
        except (GitError, GitHubError, LLMError, InvestigationError) as exc:
            rec = {"path": path, "lines": [start, end], "mode": "error", "cited": False,
                   "total_ms": round((time.monotonic() - t0) * 1000, 1),
                   "error": f"{type(exc).__name__}: {exc}", "fallbacks": [], "answered_by": ""}
        records.append(rec)
        if on_record:
            on_record(rec)
    return records


def hit_daily_quota(rec: dict[str, Any]) -> bool:
    """The run stopped at the model's daily quota somewhere (agent, answer or verifier)."""
    text = " ".join([rec.get("error") or "", rec.get("agent_stop") or "",
                     *(rec.get("limitations") or [])])
    return "daily quota" in text.lower()


def run_pairs(repo: Path | str, rev: str, targets: list[tuple[str, int, int]],
              state: dict[str, Any], *, llm: LLM, github: GitHubClient | None,
              repo_url: str = "", save: Callable[[dict[str, Any]], None] | None = None,
              on_record: Callable[[dict[str, Any]], None] | None = None,
              today: Callable[[], str] | None = None) -> bool:
    """Paired ablation: each line without the agent, then with it, back to back, so both runs
    of a line see the same model conditions. A pair is kept only if neither run hit the daily
    quota; at a quota stop the half-done pair is dropped and this returns False, to be called
    again with the same `state` once the quota resets. Returns True when every line has a pair.
    `state["pairs"]` holds the finished pairs; `save` is called after each one."""
    import datetime as _dt

    today = today or (lambda: _dt.datetime.now(_dt.UTC).date().isoformat())
    pairs = state.setdefault("pairs", [])
    done = {tuple(p["target"]) for p in pairs}
    for target in targets:
        if tuple(target) in done:
            continue
        pair: dict[str, Any] = {"target": list(target), "date": today()}
        for key, agent in (("no_agent", False), ("full", True)):
            [rec] = run_live(repo, rev, [target], llm=llm, github=github, repo_url=repo_url,
                             use_agent=agent, on_record=on_record)
            if hit_daily_quota(rec):
                state.setdefault("quota_stops", []).append(
                    {"date": today(), "target": list(target), "run": key})
                if save:
                    save(state)
                return False
            pair[key] = rec
        pairs.append(pair)
        if save:
            save(state)
    return True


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
        "agent_runs": sum(bool(r.get("used_agent_loop")) for r in done),
        "agent_tool_calls": sum(r.get("agent_tool_calls", 0) for r in done),
        # Quality without gold labels: claims per written answer, claims the checks removed.
        "claims_final": sum(r.get("claims_final", 0) for r in done if r["mode"] == "full"),
        "claims_removed": sum(sum((r.get("claims_removed") or {}).values())
                              for r in done if r["mode"] == "full"),
        "full_answers": sum(r["mode"] == "full" for r in done),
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


# -- citation precision on a live run (judge model != answer model) ----------------------------

JUDGE_COLUMNS = ["run", "path", "lines", "answered_by", "claim_n", "claim", "support",
                 "source_ids", "cited_excerpt", "judge_model", "judge_verdict", "judge_reason",
                 "human"]
VERDICTS = ("supported", "partial", "unsupported")


def _row_key(r: dict[str, Any]) -> tuple[str, str, str, str]:
    return (str(r["run"]), str(r["path"]), str(r["lines"]), str(r["claim_n"]))


def judge_live(run_id: str, records: list[dict[str, Any]], *, judge_llm: LLM, judge_model: str,
               effort: str = "medium", previous: list[dict[str, Any]] | None = None,
               ) -> list[dict[str, Any]]:
    """One row per final claim of every written answer: the claim, the excerpts it cites, and a
    judge model's verdict. Rows already judged in `previous` are kept (and their human column
    is never overwritten); rows that failed before are judged again."""
    if judge_model in {r.get("answered_by") for r in records}:
        raise ValueError(f"judge model {judge_model} also wrote answers in this run")
    old = {_row_key(r): r for r in previous or []}
    rows: list[dict[str, Any]] = []
    for rec in records:
        if rec.get("mode") != "full" or not rec.get("claims"):
            continue
        lines = f"{rec['lines'][0]}-{rec['lines'][1]}"
        claims = [Claim(**c) for c in rec["claims"]]
        evidence = [Evidence(**e) for e in rec.get("cited_evidence") or []]
        by_id = {e.id: e for e in evidence}
        base = [{"run": run_id, "path": rec["path"], "lines": lines,
                 "answered_by": rec.get("answered_by", ""), "claim_n": n, "claim": c.text,
                 "support": c.support, "source_ids": " ".join(c.source_ids),
                 "cited_excerpt": "\n\n".join(
                     f"[{i}] {by_id[i].title}: {by_id[i].excerpt}" if i in by_id
                     else f"[{i}] (not saved)" for i in c.source_ids)}
                for n, c in enumerate(claims)]
        kept = [old.get(_row_key(b)) for b in base]
        if all(k and k.get("judge_verdict") in VERDICTS for k in kept):
            rows += [{**b, **{f: k[f] for f in ("judge_model", "judge_verdict", "judge_reason",
                                                 "human")}} for b, k in zip(base, kept,
                                                                            strict=True)]
            continue
        try:
            verdicts, _, usage = judge(judge_llm, model=judge_model, summary=rec["summary"],
                                       claims=claims, evidence=evidence, effort=effort)
            used = usage.fallbacks[-1]["used"] if usage.fallbacks else judge_model
            results = [(used, v["verdict"], v.get("reason", "")) for v in verdicts]
        except (LLMError, KeyError) as exc:
            results = [("", "error", f"{type(exc).__name__}: {exc}")] * len(base)
        for b, k, (used, verdict, reason) in zip(base, kept, results, strict=True):
            rows.append({**b, "judge_model": used, "judge_verdict": verdict,
                         "judge_reason": reason, "human": (k or {}).get("human", "")})
    return rows


def judge_summary(rows: list[dict[str, Any]], records: list[dict[str, Any]]) -> dict[str, Any]:
    """Citation precision (supported / judged claims), claims removed per written answer and
    the abstention rate. Claims the judge could not score are counted, not dropped silently."""
    judged = [r for r in rows if r["judge_verdict"] in VERDICTS]
    full = [r for r in records if r.get("mode") == "full"]
    removed = [sum((r.get("claims_removed") or {}).values()) for r in full]
    same_model = [r for r in judged if r["judge_model"] == r["answered_by"]]
    return {
        "answers_judged": len({(r["path"], r["lines"]) for r in rows}),
        "claims": len(rows),
        "claims_judged": len(judged),
        "claims_not_judged": len(rows) - len(judged),
        "supported": sum(r["judge_verdict"] == "supported" for r in judged),
        "partial": sum(r["judge_verdict"] == "partial" for r in judged),
        "unsupported": sum(r["judge_verdict"] == "unsupported" for r in judged),
        "citation_precision": (sum(r["judge_verdict"] == "supported" for r in judged)
                               / len(judged)) if judged else None,
        "judge_models": dict(Counter(r["judge_model"] for r in judged)),
        "judge_is_answer_model": len(same_model),
        "written_answers": len(full),
        "claims_removed": sum(removed),
        "claims_removed_per_answer": statistics.fmean(removed) if removed else None,
        "abstained": sum(bool(r.get("abstained")) for r in full),
        "abstention_rate": (sum(bool(r.get("abstained")) for r in full) / len(full))
        if full else None,
    }


def write_judge_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=JUDGE_COLUMNS, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(buf.getvalue(), encoding="utf-8")


def read_judge_csv(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# -- ablation: two runs over the same lines ---------------------------------------------------


def floor_pct(v: float | None) -> str:
    """A share as a whole percent, rounded down (never up)."""
    return "–" if v is None else f"{math.floor(v * 100 + 1e-9)}%"


def compare_markdown(runs: list[tuple[str, dict[str, Any]]],
                     precision: dict[str, dict[str, Any]] | None = None) -> str:
    """Side-by-side summary and per-line table for runs over the same lines (label, run JSON).
    Percentages round down; times and costs round up."""
    precision = precision or {}
    keys = [tuple(map(tuple, ((r["path"], *r["lines"]) for r in run["records"])))
            for _, run in runs]
    if any(k != keys[0] for k in keys[1:]):
        raise ValueError("the runs are not over the same lines")
    sums = [(label, run["summary"]) for label, run in runs]

    def up(v: float | None, digits: int) -> str:
        if v is None:
            return "–"
        f = 10 ** digits
        return f"{math.ceil(v * f - 1e-9) / f:.{digits}f}"

    def row(name: str, fn: Callable[[str, dict[str, Any]], str]) -> str:
        return f"| {name} | " + " | ".join(fn(lab, s) for lab, s in sums) + " |"

    def mean_latency(run: dict[str, Any]) -> float | None:
        done = [r["total_ms"] / 1000 for r in run["records"] if r["mode"] != "error"]
        return statistics.fmean(done) if done else None

    by_label = dict(runs)
    lines = [
        "| Metric | " + " | ".join(lab for lab, _ in sums) + " |",
        "|---|" + "---|" * len(sums),
        row("Lines", lambda lab, s: str(s["lines"])),
        row("Agent ran on", lambda lab, s: f"{s.get('agent_runs', 0)} lines, "
                                         f"{s.get('agent_tool_calls', 0)} tool calls"),
        row("Cited answers", lambda lab, s: f"{s['cited_answers']}/{s['lines']} "
                                          f"({floor_pct(s['cited_rate'])})"),
        row("Abstained", lambda lab, s: str(s["abstained"])),
        row("Model failed (evidence only / errors)",
            lambda lab, s: f"{s['evidence_only']} / {s['errors']}"),
        row("Final claims (total)", lambda lab, s: str(s.get("claims_final", "–"))),
        row("Claims removed by the checks", lambda lab, s: str(s.get("claims_removed", "–"))),
        row("Citation precision (judge)", lambda lab, s: (
            f"{precision[lab]['supported']}/{precision[lab]['claims_judged']} "
            f"({floor_pct(precision[lab]['citation_precision'])})") if lab in precision
            else "not judged"),
        row("Fallback used", lambda lab, s: floor_pct(s["fallback_rate"])),
        row("Latency mean", lambda lab, s: f"{up(mean_latency(by_label[lab]), 1)} s"),
        row("Latency p50 / p95", lambda lab, s: f"{up(s['latency_p50_s'], 1)} s / "
                                              f"{up(s['latency_p95_s'], 1)} s"),
        row("Agent stage (median)", lambda lab, s: (
            f"{up((s['stage_p50_ms'].get('agent') or 0) / 1000, 1)} s"
            if s["stage_p50_ms"].get("agent") is not None else "–")),
        row("Model calls", lambda lab, s: str(s["model_calls"])),
        row("Tokens in / out / thinking", lambda lab, s: (
            f"{s['tokens'].get('input', 0)} / {s['tokens'].get('output', 0)} / "
            f"{s['tokens'].get('thinking', 0)}")),
        row("Cost, paid-tier estimate (total)",
            lambda lab, s: f"${up(s['cost_usd_total'], 4)}"),
        "",
        "| Line | " + " | ".join(f"{lab}: outcome, claims, time" for lab, _ in sums)
        + " | Same headline |",
        "|---|" + "---|" * (len(sums) + 1),
    ]
    for i, rec0 in enumerate(runs[0][1]["records"]):
        cells, heads = [], set()
        for _, run in runs:
            r = run["records"][i]
            if r["mode"] == "error":
                out = "error"
            elif r["mode"] == "evidence_only":
                out = "evidence only"
            else:
                out = ("cited" if r["cited"] else "no claims") + (", abstained"
                                                                  if r.get("abstained") else "")
            tools = f", agent {r.get('agent_tool_calls', 0)} calls" if r.get("used_agent_loop") \
                else ""
            cells.append(f"{out}, {r.get('claims_final', 0)}, "
                         f"{up(r['total_ms'] / 1000, 1)} s{tools}")
            heads.add(r.get("headline", ""))
        lines.append(f"| `{rec0['path']}:{rec0['lines'][0]}` | " + " | ".join(cells)
                     + f" | {'yes' if len(heads) == 1 else 'no'} |")
    return "\n".join(lines) + "\n"
