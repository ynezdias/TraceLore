"""TraceLore command-line interface."""

from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from tracelore import __version__
from tracelore.env import load_env
from tracelore.evaluation.origin_check import load_cases, run_cases
from tracelore.git_engine import GitError, blame
from tracelore.git_engine.origin import find_origin
from tracelore.github import GitHubClient, GitHubError
from tracelore.pipeline.evidence import TIER_NAMES, gather_evidence

load_env()   # keys and settings from .env (never printed)

app = typer.Typer(help="TraceLore: understand the code, uncover the why.", no_args_is_help=True)
console = Console()


def _parse_range(value: str) -> tuple[int, int]:
    """Parse "40,45", "40-45" or "40" into (start, end)."""
    sep = "," if "," in value else "-"
    start_s, _, end_s = value.partition(sep)
    try:
        start = int(start_s)
        end = int(end_s) if end_s else start
    except ValueError as exc:
        raise typer.BadParameter("use START,END (for example 40,45) or a single line") from exc
    return start, end


@app.command()
def trace(
    target: str = typer.Argument(..., help="FILE:LINE or FILE:START-END"),
    repo: Path = typer.Option(Path("."), exists=True, file_okay=False, help="Local git repo"),
    rev: str = typer.Option("HEAD", "--rev", help="Revision to trace from"),
) -> None:
    """Trace lines to the commit that gave them their meaning, skipping cosmetic commits."""
    path, sep, range_s = target.rpartition(":")
    if not sep or not path:
        raise typer.BadParameter("TARGET must look like FILE:LINE or FILE:START-END")
    start, end = _parse_range(range_s)
    try:
        origin = find_origin(repo, path, start, end, rev=rev)
    except (GitError, ValueError) as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc

    c = origin.commit
    body = (
        f"[bold]{c.sha[:10]}[/bold]  {c.date}  {c.author}\n"
        f"{c.subject}\n\n"
        f"[dim]Why this commit: {origin.verdict.reason}[/dim]"
    )
    if origin.path_at_origin != path:
        body += f"\n[dim]File was called {origin.path_at_origin} at the time[/dim]"
    console.print(Panel(body, title=f"Origin of {path}:{start}-{end}", border_style="green"))

    if origin.skipped:
        table = Table(title="Skipped cosmetic commits", title_justify="left")
        for col in ("Commit", "Date", "Subject", "Reason"):
            table.add_column(col, overflow="fold")
        for s in origin.skipped:
            hints = f" ({', '.join(s.verdict.hints)})" if s.verdict.hints else ""
            reason = s.verdict.reason + hints
            table.add_row(s.commit.sha[:10], s.commit.date, s.commit.subject, reason)
        console.print(table)

    for s in origin.structural:
        console.print(f"[magenta]Block change:[/magenta] {s.commit.sha[:10]} {s.commit.date} "
                      f"{s.commit.subject} ({s.verdict.reason})")

    for note in origin.notes:
        console.print(f"[yellow]Note:[/yellow] {note}")

    if len(origin.history) > 1:
        table = Table(title="All commits that touched these lines (newest first)",
                      title_justify="left")
        for col in ("Commit", "Date", "Author", "Subject", ""):
            table.add_column(col, overflow="fold")
        skipped = {s.commit.sha for s in origin.skipped}
        moved = {s.commit.sha for s in origin.structural}
        for h in origin.history:
            tag = ("origin" if h.sha == c.sha else "skipped" if h.sha in skipped
                   else "block change" if h.sha in moved else "")
            table.add_row(h.sha[:10], h.date, h.author, h.subject, tag)
        console.print(table)


@app.command()
def evidence(
    target: str = typer.Argument(..., help="FILE:LINE or FILE:START-END"),
    repo: Path = typer.Option(Path("."), exists=True, file_okay=False, help="Local git repo"),
    rev: str = typer.Option("HEAD", "--rev", help="Revision to trace from"),
    no_github: bool = typer.Option(False, "--no-github", help="Use git evidence only"),
) -> None:
    """Trace lines, then gather and rank the evidence behind them (week 2 exit check)."""
    path, sep, range_s = target.rpartition(":")
    if not sep or not path:
        raise typer.BadParameter("TARGET must look like FILE:LINE or FILE:START-END")
    start, end = _parse_range(range_s)
    client = None if no_github else GitHubClient.from_env()
    if client and not client.authenticated:
        console.print("[yellow]GITHUB_TOKEN not set: limited to 60 GitHub requests/hour[/yellow]")
    try:
        origin = find_origin(repo, path, start, end, rev=rev)
        report = gather_evidence(repo, origin, client)
    except (GitError, GitHubError, ValueError) as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc

    c = origin.commit
    pr = report.pull_request
    pr_line = f"PR #{pr.number} ({pr.link_method})" if pr else "no PR"
    console.print(Panel(f"[bold]{c.sha[:10]}[/bold]  {c.date}  {c.author}\n{c.subject}\n{pr_line}",
                        title=f"Origin of {path}:{start}-{end}", border_style="green"))
    table = Table(title="Evidence (strongest first)", title_justify="left")
    for col in ("Tier", "ID", "Relation", "Title", "Link"):
        table.add_column(col, overflow="fold")
    for e in report.evidence:
        table.add_row(f"{e.tier} {TIER_NAMES[e.tier]}", e.id, e.relation, e.title[:80], e.url)
    console.print(table)
    for note in origin.notes + report.notes:
        console.print(f"[yellow]Note:[/yellow] {note}")
    if client:
        console.print(f"[dim]GitHub requests: {client.requests} "
                      f"(cache hits: {client.cache_hits})[/dim]")


@app.command(name="blame")
def blame_cmd(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, help="Path to a local git repo"),
    path: str = typer.Argument(..., help="File path inside the repo"),
    lines: str = typer.Option(..., "-L", "--lines", help="Line range, e.g. 40,45"),
    rev: str = typer.Option("HEAD", "--rev", help="Revision to blame at"),
) -> None:
    """Show which commit last changed each line (whitespace changes and moves ignored)."""
    start, end = _parse_range(lines)
    try:
        result = blame(repo, path, start, end, rev=rev)
    except (GitError, ValueError) as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc

    table = Table()
    for col in ("Line", "Commit", "Date", "Author", "Summary", "Code"):
        table.add_column(col, overflow="fold")
    for b in result:
        date = datetime.fromtimestamp(b.author_time, UTC).strftime("%Y-%m-%d")
        table.add_row(str(b.final_line), b.sha[:10], date, b.author, b.summary, b.content.strip())
    console.print(table)


@app.command(name="eval-origin")
def eval_origin(
    cases: Path = typer.Argument(..., exists=True, dir_okay=False, help="CSV of labeled lines"),
    finder_rev: str = typer.Option(
        "", help="Score the Origin Finder as of this git revision (v2: e94eec2)"),
) -> None:
    """Score the Origin Finder vs. plain git blame on hand-labeled lines (week 1 exit check)."""
    from contextlib import nullcontext

    from tracelore.evaluation.synthetic import finder_from_rev

    try:
        with finder_from_rev(finder_rev) if finder_rev else nullcontext(""):
            results = run_cases(load_cases(cases))
    except (ValueError, GitError) as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc
    if not results:
        console.print("[yellow]No cases found in the CSV.[/yellow]")
        raise typer.Exit(1)

    title = "Origin accuracy: git blame baselines vs. TraceLore"
    if finder_rev:
        title += f" (Origin Finder as of {finder_rev})"
    table = Table(title=title, title_justify="left")
    for col in ("Case", "Expected", "git blame", "-w -M -C -C", "+ ignore-revs", "TraceLore",
                "Skipped", "TraceLore s"):
        table.add_column(col, overflow="fold")
    mark = {True: "[green]✓[/green]", False: "[red]✗[/red]"}
    for r in results:
        if r.error:
            table.add_row(r.case_id, r.expected[:10], "[red]error[/red]", "", "", r.error, "", "")
            continue
        table.add_row(r.case_id, r.expected[:10],
                      f"{mark[r.baseline_ok]} {r.baseline_sha[:10]}",
                      f"{mark[r.strong_ok]} {r.strong_sha[:10]}",
                      f"{mark[r.strong_irf_ok]} {r.strong_irf_sha[:10]}",
                      f"{mark[r.tracelore_ok]} {r.tracelore_sha[:10]}", str(r.skipped),
                      f"{math.ceil(r.tracelore_s * 100) / 100:.2f}")
    console.print(table)

    n = len(results)
    counts = {"git blame": sum(r.baseline_ok for r in results),
              "-w -M -C -C": sum(r.strong_ok for r in results),
              "+ ignore-revs": sum(r.strong_irf_ok for r in results),
              "TraceLore": sum(r.tracelore_ok for r in results)}
    console.print("    ".join(f"{k}: [bold]{v}/{n}[/bold] ({v * 100 // n}%)"
                               for k, v in counts.items()))
    ours = counts["TraceLore"]
    if ours < n:
        raise typer.Exit(2)


@app.command(name="eval-synthetic")
def eval_synthetic(
    out: Path = typer.Option(Path("../eval/synthetic"), help="Where to write results.md/.json"),
    only: str = typer.Option("", help="Comma-separated case IDs (default: all)"),
    split: str = typer.Option("", help="Only this split: dev, v2_heldout or v3_heldout"),
    finder_rev: str = typer.Option(
        "", help="Score the Origin Finder (origin.py and classifier.py) as of this git revision "
                 "(v1: 26b922d, v2: e94eec2). Results go to OUT/finder-REV unless --out is given."),
) -> None:
    """Synthetic origin benchmark: scripted histories with known origins, plus logic-change
    controls, scored for plain git blame, git blame -w -M -C -C and TraceLore. No LLM."""
    from contextlib import nullcontext

    from tracelore.evaluation.synthetic import (
        CASES,
        SPLITS,
        finder_from_rev,
        results_markdown,
        run_all,
        summarize,
        to_json,
    )

    if split and split not in SPLITS:
        raise typer.BadParameter(f"--split must be one of: {', '.join(SPLITS)}")
    wanted = {c.strip() for c in only.split(",") if c.strip()}
    cases = [c for c in CASES if (not wanted or c.id in wanted) and (not split or c.split == split)]
    if unknown := wanted - {c.id for c in cases}:
        raise typer.BadParameter(f"unknown cases (or not in --split): {', '.join(sorted(unknown))}")
    if finder_rev and out == Path("../eval/synthetic"):
        out = out / f"finder-{finder_rev}"
    console.print(f"Building {len(cases)} scripted histories...")
    ctx = finder_from_rev(finder_rev) if finder_rev else nullcontext("")
    with ctx as sha:
        results = run_all(cases)
    label = (f"Origin Finder as of {finder_rev} ({sha[:7]})" if finder_rev
             else "this checkout")
    summary = summarize(results)
    md = results_markdown(results, summary, classifier=label)
    if not wanted and not split:   # only a full run replaces the published table
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.md").write_text(md, encoding="utf-8")
        (out / "results.json").write_text(
            json.dumps(to_json(results, summary, classifier=label), indent=2), encoding="utf-8")
    console.print(md, markup=False)
    if summary["errors"]:
        console.print(f"[red]Errors in: {', '.join(summary['errors'])}[/red]")
        raise typer.Exit(1)


def _split_target(target: str) -> tuple[str, int, int]:
    path, sep, range_s = target.rpartition(":")
    if not sep or not path:
        raise typer.BadParameter("TARGET must look like FILE:LINE or FILE:START-END")
    start, end = _parse_range(range_s)
    return path, start, end


@app.command()
def ask(
    target: str = typer.Argument(..., help="FILE:LINE or FILE:START-END"),
    repo: Path = typer.Option(Path("."), exists=True, file_okay=False, help="Local git repo"),
    rev: str = typer.Option("HEAD", "--rev", help="Revision to investigate at"),
    question: str = typer.Option("", "--question", "-q", help="Your question (optional)"),
    no_agent: bool = typer.Option(False, "--no-agent", help="Skip the gap-filling agent"),
    no_verifier: bool = typer.Option(False, "--no-verifier", help="Skip the claim verifier"),
    no_llm: bool = typer.Option(False, "--no-llm", help="Evidence only, no model calls"),
    no_github: bool = typer.Option(False, "--no-github", help="Use git evidence only"),
    json_out: Path | None = typer.Option(None, "--json", help="Also write the full result here"),
) -> None:
    """Explain why lines exist: an end-to-end answer with cited evidence (week 3 exit check)."""
    from tracelore.investigation import (
        DEFAULT_QUESTION,
        InvestigationError,
        Options,
        investigate,
    )
    from tracelore.llm import default_llm

    path, start, end = _split_target(target)
    opts = Options(question=question or DEFAULT_QUESTION, use_agent=not no_agent,
                   use_verifier=not no_verifier)
    github = None if no_github else GitHubClient.from_env()
    llm = None if no_llm else default_llm()
    if not no_llm:
        from tracelore.llm import llm_disabled, model_config

        config = model_config()
        if config.warning and not llm_disabled():
            label = "Warning" if config.enabled else "Note"
            console.print(f"[yellow]{label}:[/yellow] {config.warning}")
        if llm is not None:
            chain = (f"; fallbacks {', '.join(config.fallbacks)}" if config.fallbacks
                     else "; no fallbacks")
            console.print(f"[dim]Model: {config.provider} {config.model} "
                          f"(verifier {config.verifier_model}{chain})[/dim]")
    try:
        result = investigate(repo, path, start, end, rev=rev, options=opts, llm=llm,
                             github=github,
                             on_step=lambda s: console.print(f"[dim]{s.at:>5.1f}s[/dim]  "
                                                             f"{s.summary}"))
    except (GitError, GitHubError, InvestigationError) as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc

    a = result.answer
    by_id = {e.id: e for e in result.evidence}
    if a.mode == "evidence_only":
        border, title = "blue", a.headline or "Evidence only"
    else:
        border = "yellow" if a.abstained else "green"
        title = a.headline or ("No documented rationale" if a.abstained else "Answer")
    console.print(Panel(a.summary, title=f"{title}: {path}:{start}-{end}", border_style=border))
    if a.claims:
        table = Table(title="Claims", title_justify="left")
        for col in ("Claim", "Support", "Sources"):
            table.add_column(col, overflow="fold")
        for c in a.claims:
            table.add_row(c.text, "[green]direct[/green]" if c.support == "direct"
                          else "[yellow]inferred[/yellow]",
                          "\n".join(f"{i} {by_id[i].url}" for i in c.source_ids))
        console.print(table)
    _print_timeline(a.timeline)
    for item in a.limitations:
        console.print(f"[yellow]Limitation:[/yellow] {item}")
    for r in a.removed_claims:
        console.print(f"[dim]Removed claim: {r.text} ({r.reason})[/dim]")
    conf = a.confidence
    console.print(f"Confidence: rationale documented [bold]{conf.rationale_documented}[/bold], "
                  f"evidence completeness [bold]{conf.evidence_completeness}[/bold], "
                  f"historical consistency [bold]{conf.historical_consistency}[/bold]")
    for f in a.fallbacks:     # never silent
        why = "timed out" if f.reason == "timeout" else "was unavailable (503)"
        console.print(f"[yellow]Fallback:[/yellow] {f.role}: {f.requested} {why}, "
                      f"answered by [bold]{f.used}[/bold]")
    if a.answered_by:
        console.print(f"Answered by: [bold]{a.answered_by}[/bold]"
                      + (" [yellow](fallback model)[/yellow]"
                         if any(f.role == "synthesis" for f in a.fallbacks) else ""))
    u = result.usage
    console.print(f"[dim]{result.duration_s:.1f}s, {u.calls} model calls, "
                  f"{u.input_tokens + u.cache_read_input_tokens + u.cache_creation_input_tokens}"
                  f" input / {u.output_tokens} output tokens ({u.thinking_tokens} thinking), "
                  f"~${u.cost_usd:.3f}[/dim]")
    from tracelore.github.linking import repo_slug
    from tracelore.metrics import log_metrics, metrics_record

    slug = repo_slug(repo)
    record = metrics_record(result, source="cli",
                            repo=f"https://github.com/{slug}" if slug else str(repo))
    logged = log_metrics(record)
    if logged:
        console.print(f"[dim]Metrics appended to {logged}[/dim]")
    if json_out:
        data = {**result.to_dict(), "metrics": record}
        json_out.write_text(json.dumps(data, indent=2), encoding="utf-8")
        console.print(f"[dim]Saved {json_out}[/dim]")


TIMELINE_STYLE = {"origin": "bold green", "earlier": "cyan", "restructured": "magenta",
                  "modified": "yellow", "reverted": "red", "skipped": "dim"}


def _print_timeline(timeline: list) -> None:
    """Oldest first, as the web UI shows it: where the text was first written, the origin,
    block changes and later edits, with the evidence ID behind each event."""
    if not timeline:
        return
    table = Table(title="Timeline", title_justify="left")
    for col in ("Date", "Kind", "Event", "Source"):
        table.add_column(col, overflow="fold")
    for t in timeline:
        style = TIMELINE_STYLE.get(t.kind, "")
        kind = f"[{style}]{t.kind}[/{style}]" if style else t.kind
        event = f"[dim]{t.event}[/dim]" if t.kind == "skipped" else t.event
        table.add_row(t.date, kind, event, ", ".join(t.source_ids))
    console.print(table)


@app.command(name="record-demo")
def record_demo(
    target: str = typer.Argument(..., help="FILE:LINE or FILE:START-END"),
    url: str = typer.Option(..., "--url", help="The repo's GitHub URL, as the web app opens it"),
    repo: Path = typer.Option(Path("."), exists=True, file_okay=False, help="Local clone"),
    rev: str = typer.Option("HEAD", "--rev", help="Revision, as the demo button gives it"),
    out: Path = typer.Option(Path("tracelore/api/demos"), help="Folder the API serves from"),
) -> None:
    """Record a real answer for a demo line; the web app then serves it at once, with no quota."""
    from tracelore.api.demo import make_recording, recording_name
    from tracelore.api.repos import RepoError, parse_repo_url
    from tracelore.investigation import (
        DEFAULT_QUESTION,
        InvestigationError,
        Options,
        investigate,
    )
    from tracelore.llm import default_llm
    from tracelore.metrics import metrics_record

    path, start, end = _split_target(target)
    try:
        owner, name = parse_repo_url(url)
    except RepoError as exc:
        raise typer.BadParameter(str(exc)) from exc
    llm = default_llm()
    if llm is None:
        console.print("[red]Not recorded:[/red] a demo answer needs a model (set GEMINI_API_KEY)")
        raise typer.Exit(1)
    try:
        result = investigate(repo, path, start, end, rev=rev,
                             options=Options(question=DEFAULT_QUESTION), llm=llm,
                             github=GitHubClient.from_env(),
                             on_step=lambda s: console.print(f"[dim]{s.at:>5.1f}s[/dim]  "
                                                             f"{s.summary}"))
    except (GitError, GitHubError, InvestigationError) as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc
    a = result.answer
    if a.mode == "evidence_only":
        console.print("[red]Not recorded:[/red] the model could not be used: "
                      + " ".join(a.limitations))
        raise typer.Exit(1)
    repo_url = f"https://github.com/{owner}/{name}"
    data = {**result.to_dict(), "metrics": metrics_record(result, source="record-demo",
                                                          repo=repo_url)}
    rec = make_recording(data, repo_url)
    out.mkdir(parents=True, exist_ok=True)
    saved = out / recording_name(rec)
    saved.write_text(json.dumps(rec, indent=1) + "\n", encoding="utf-8")
    kind = "abstained" if a.abstained else f"{len(a.claims)} cited claims"
    console.print(f"{a.headline or a.summary} ({kind}, {result.duration_s:.1f}s)")
    console.print(f"Saved {saved}")


def _next_qid(questions: Path) -> str:
    questions.mkdir(parents=True, exist_ok=True)
    taken = {int(p.stem[1:]) for p in questions.glob("q[0-9]*.yaml") if p.stem[1:].isdigit()}
    return f"q{(max(taken) + 1) if taken else 1:03d}"


bench = typer.Typer(help="Benchmark: label questions and score systems against them.",
                    no_args_is_help=True)
app.add_typer(bench, name="bench")


def _repo_map(items: list[str]) -> dict[str, str]:
    out = {}
    for item in items:
        slug, sep, path = item.partition("=")
        if not sep:
            raise typer.BadParameter("use --repo-map owner/name=PATH")
        out[slug] = os.path.expanduser(path)
    return out


@bench.command("run")
def bench_run(
    questions: Path = typer.Argument(Path("../eval/benchmark/questions"), exists=True,
                                     file_okay=False, help="Folder of question YAML files"),
    systems: str = typer.Option("b0,full", help="Comma-separated: b0,b1,full,no_classifier,"
                                                "no_review_comments,no_verifier"),
    repo_map: list[str] = typer.Option([], "--repo-map", help="owner/name=PATH (repeatable)"),
    out: Path = typer.Option(Path("../eval/results"), help="Where to write timestamped runs"),
    results_dir: Path = typer.Option(Path("../eval"), "--results-dir",
                                     help="Where a full run writes results.md and results.json"),
    fixtures: Path = typer.Option(Path("../eval/fixtures"), help="Recorded GitHub/LLM responses"),
    replay: bool = typer.Option(False, "--replay", help="Use recorded responses only (no "
                                                         "network, no cost); fail on a miss"),
    no_judge: bool = typer.Option(False, "--no-judge", help="Skip the citation-precision judge"),
    ci_only: bool = typer.Option(False, "--ci", help="Only questions marked ci: true"),
    limit: int = typer.Option(0, help="Run at most this many questions (0 = all)"),
    max_rpm: float = typer.Option(0, "--max-rpm", help="At most this many live model calls "
                                                      "per minute (free tiers); 0 = no limit"),
    resume: bool = typer.Option(False, "--resume", help="Continue a stopped run: reuse the "
                                                        "finished predictions in its checkpoint"),
) -> None:
    """Score systems on the labeled benchmark and write a results table (plan section 9)."""
    from tracelore.evaluation.benchmark import (
        SYSTEMS,
        BenchmarkStopped,
        load_questions,
        run_benchmark,
    )
    from tracelore.llm import (
        LLMError,
        RateLimitedLLM,
        RecordReplayLLM,
        make_llm,
        model_config,
        recorded_config,
    )

    chosen = [s.strip() for s in systems.split(",") if s.strip()]
    if bad := [s for s in chosen if s not in SYSTEMS]:
        raise typer.BadParameter(f"unknown systems: {', '.join(bad)}")
    qs, unlabeled = load_questions(questions)
    if ci_only:
        qs = [q for q in qs if q.ci]
    if limit:
        qs = qs[:limit]
    if unlabeled:
        console.print(f"[yellow]Skipping {len(unlabeled)} unlabeled question(s): "
                      f"{', '.join(unlabeled)}[/yellow]")
    if not qs:
        console.print("[red]No labeled questions to run.[/red] Fill in gold.origin_sha first.")
        raise typer.Exit(1)

    try:
        # A replay uses the provider and models the recordings were made with, so CI needs no
        # keys; a live run uses the configured ones.
        models = recorded_config(fixtures / "llm") if replay else model_config()
    except LLMError as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc
    if models.provider in ("fake", "none") and not replay:
        console.print("[red]error:[/red] no model is configured: put GEMINI_API_KEY or "
                      "ANTHROPIC_API_KEY in .env (the fake model's placeholders and "
                      "evidence-only answers can't be scored).")
        raise typer.Exit(1)
    if models.warning and not replay:
        console.print(f"[yellow]Warning:[/yellow] {models.warning}")
    live = None
    if not replay:
        live = make_llm(models)
        if max_rpm > 0:
            live = RateLimitedLLM(live, max_rpm)
    llm = RecordReplayLLM(fixtures / "llm", live, provider=models.provider, models=models)
    console.print(f"Models ({models.provider}): answers {models.model}, verifier "
                  f"{models.verifier_model}, judge {'none' if no_judge else models.judge_model}")
    github = GitHubClient(token=os.environ.get("GITHUB_TOKEN") or None,
                          cache_dir=fixtures / "github", offline=replay)
    clone_dir = Path(os.environ.get("TRACELORE_CLONE_DIR", ".tracelore/clones"))
    console.print(f"Running {len(qs)} question(s) x {len(chosen)} system(s)"
                  + (" from recorded fixtures" if replay else ""))

    def progress(q, p) -> None:
        status = f"[red]{p.error}[/red]" if p.error else f"{p.origin_sha[:10]} {p.latency_s:.1f}s"
        console.print(f"  {q.id:<8} {p.system:<20} {status}")

    # Only a run over every labeled question replaces the published results.
    full_run = not ci_only and not limit
    try:
        scores, path = run_benchmark(qs, chosen, repo_map=_repo_map(repo_map),
                                     clone_dir=clone_dir, llm=llm, github=github,
                                     judge=None if no_judge else llm, out_dir=out,
                                     progress=progress, models=models, resume=resume,
                                     publish_dir=results_dir if full_run else None)
    except BenchmarkStopped as exc:
        console.print(f"[yellow]Stopped:[/yellow] {exc}")
        raise typer.Exit(3) from exc
    from tracelore.evaluation.benchmark import results_table

    console.print(results_table(scores))
    console.print(f"[dim]Saved {path} (+ .md); recorded {llm.recorded} new model responses, "
                  f"replayed {llm.replayed}[/dim]")
    if full_run:
        console.print(f"[dim]Published {results_dir / 'results.md'} and results.json[/dim]")
    else:
        console.print("[dim]Partial run (--ci or --limit): results.md was not updated[/dim]")
    if ci_only and any(s["errors"] for s in scores.values()):
        console.print("[red]Some questions failed; see the errors above.[/red]")
        raise typer.Exit(1)


@bench.command("live")
def bench_live(
    lines: Path = typer.Argument(..., exists=True, dir_okay=False,
                                 help="File of path:start[-end] targets, one per line"),
    repo: Path = typer.Option(Path("."), "--repo", help="Local clone"),
    rev: str = typer.Option("HEAD", "--rev", help="Revision to investigate at (pin it)"),
    out: Path = typer.Option(Path("../eval/live"), help="Where to write the run JSON and table"),
    max_rpm: float = typer.Option(0, "--max-rpm", help="At most this many live model calls "
                                                      "per minute (free tiers); 0 = no limit"),
    no_agent: bool = typer.Option(False, "--no-agent", help="Ablation: never run the agent"),
) -> None:
    """Live reliability run on real lines (no gold labels): cited-answer rate, failures,
    fallbacks, latency, tokens. Nothing is scored for correctness here; `bench judge-live`
    scores citation precision afterwards, `bench compare` compares two runs."""
    from tracelore.evaluation.live import live_markdown, load_targets, run_live, summarize
    from tracelore.git_engine.git import run_git
    from tracelore.github.linking import repo_slug
    from tracelore.llm import RateLimitedLLM, make_llm, model_config
    from tracelore.metrics import log_metrics

    models = model_config()
    if models.provider in ("fake", "none"):
        console.print("[red]error:[/red] a live run needs GEMINI_API_KEY or ANTHROPIC_API_KEY.")
        raise typer.Exit(1)
    if models.warning:
        console.print(f"[yellow]Warning:[/yellow] {models.warning}")
    llm = make_llm(models)
    if max_rpm > 0:
        llm = RateLimitedLLM(llm, max_rpm)
    repo = repo.expanduser()
    rev_sha = run_git(repo, ["rev-parse", "--verify", f"{rev}^{{commit}}"]).strip()
    slug = repo_slug(repo)
    url = f"https://github.com/{slug}" if slug else str(repo)
    targets = load_targets(lines)
    console.print(f"Live run: {len(targets)} lines of {url} at {rev_sha[:10]}; answers "
                  f"{models.model}, verifier {models.verifier_model}, fallbacks "
                  f"{', '.join(models.fallbacks) or 'none'}"
                  + ("; agent OFF (ablation)" if no_agent else ""))

    def show(rec) -> None:
        log_metrics(rec)
        where = f"{rec.get('path')}:{rec['lines'][0]}"
        if rec["mode"] == "error":
            status = f"[red]{rec['error']}[/red]"
        else:
            status = ("cited" if rec["cited"] else rec["mode"]) + f" {rec['total_ms'] / 1000:.1f}s"
            if rec.get("fallbacks"):
                status += " [yellow]fallback: " + ", ".join(
                    f"{f['role']} {f['requested']}->{f['used']}" for f in rec["fallbacks"]) \
                    + "[/yellow]"
        console.print(f"  {where:<40} {status}")

    records = run_live(repo, rev_sha, targets, llm=llm, github=GitHubClient.from_env(),
                       repo_url=url, use_agent=not no_agent, on_record=show)
    summary = summarize(records)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    versions = models.as_versions()
    (out / f"live-{stamp}.json").write_text(json.dumps(
        {"created_at": stamp, "repo": url, "rev": rev_sha, "max_rpm": max_rpm,
         "use_agent": not no_agent, "lines_file": str(lines), "versions": versions,
         "summary": summary, "records": records}, indent=2),
        encoding="utf-8")
    md = live_markdown(summary, records, versions=versions, repo=url, rev=rev_sha,
                       created_at=stamp, max_rpm=max_rpm)
    (out / f"live-{stamp}.md").write_text(md, encoding="utf-8")
    console.print(md, markup=False)
    console.print(f"[dim]Saved {out / f'live-{stamp}.json'}[/dim]")


@bench.command("live-pairs")
def bench_live_pairs(
    lines: Path = typer.Argument(..., exists=True, dir_okay=False,
                                 help="File of path:start[-end] targets, one per line"),
    state: Path = typer.Option(..., "--state", help="Progress file; run again with the same "
                                                    "file to continue after a quota stop"),
    repo: Path = typer.Option(Path("."), "--repo", help="Local clone"),
    rev: str = typer.Option("HEAD", "--rev", help="Revision to investigate at (pin it)"),
    out: Path = typer.Option(Path("../eval/live"), help="Where to write the two runs"),
    max_rpm: float = typer.Option(0, "--max-rpm", help="At most this many live model calls "
                                                      "per minute (free tiers); 0 = no limit"),
    finish: bool = typer.Option(False, "--finish", help="Write the two runs from the pairs "
                                                        "done so far, without running more"),
) -> None:
    """Paired ablation: each line runs without the agent, then with it, back to back, so a quota
    cutoff never leaves a line in one run only. Exits with code 3 at a quota stop; rerun with
    the same --state after the quota resets. When every line has a pair (or with --finish),
    writes live-<time>-noagent.json and live-<time>-full.json with the complete pairs only;
    compare them with `bench compare`."""
    from tracelore.evaluation.live import live_markdown, load_targets, run_pairs, summarize
    from tracelore.git_engine.git import run_git
    from tracelore.github.linking import repo_slug
    from tracelore.llm import RateLimitedLLM, make_llm, model_config
    from tracelore.metrics import log_metrics

    models = model_config()
    versions = models.as_versions()
    repo = repo.expanduser()
    rev_sha = run_git(repo, ["rev-parse", "--verify", f"{rev}^{{commit}}"]).strip()
    slug = repo_slug(repo)
    url = f"https://github.com/{slug}" if slug else str(repo)
    targets = load_targets(lines)
    data = (json.loads(state.read_text(encoding="utf-8")) if state.exists() else
            {"repo": url, "rev": rev_sha, "versions": versions, "max_rpm": max_rpm,
             "lines_file": str(lines), "targets": [list(t) for t in targets], "pairs": []})
    for key, now_value in (("rev", rev_sha), ("versions", versions),
                           ("targets", [list(t) for t in targets])):
        if data[key] != now_value:
            console.print(f"[red]error:[/red] {state} was started with a different {key}; "
                          f"pairs must share lines, revision and models")
            raise typer.Exit(1)

    def save(d: dict[str, Any]) -> None:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps(d, indent=2), encoding="utf-8")

    complete = len(data["pairs"]) == len(targets)
    if not finish and not complete:
        if models.provider in ("fake", "none"):
            console.print("[red]error:[/red] a live run needs GEMINI_API_KEY or "
                          "ANTHROPIC_API_KEY.")
            raise typer.Exit(1)
        llm = make_llm(models)
        if max_rpm > 0:
            llm = RateLimitedLLM(llm, max_rpm)
        console.print(f"Paired run: {len(data['pairs'])} of {len(targets)} pairs done; answers "
                      f"{models.model}, verifier {models.verifier_model}, fallbacks "
                      f"{', '.join(models.fallbacks) or 'none'}")

        def show(rec: dict[str, Any]) -> None:
            log_metrics(rec)
            what = "cited" if rec.get("cited") else rec["mode"]
            console.print(f"  {'full' if rec.get('use_agent') else 'no agent':<9}"
                          f"{rec.get('path')}:{rec['lines'][0]:<6} {what} "
                          f"{rec['total_ms'] / 1000:.1f}s {rec.get('error') or ''}")

        complete = run_pairs(repo, rev_sha, targets, data, llm=llm,
                             github=GitHubClient.from_env(), repo_url=url, save=save,
                             on_record=show)
        save(data)
    pairs = data["pairs"]
    console.print(f"{len(pairs)} of {len(targets)} pairs complete")
    if not complete and not finish:
        console.print("Stopped at the daily quota; the unfinished pair was dropped. Run again "
                      "with the same --state after the quota resets.")
        raise typer.Exit(3)
    if not pairs:
        raise typer.Exit(1)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    dates = sorted({p["date"] for p in pairs})
    out.mkdir(parents=True, exist_ok=True)
    for key, agent in (("no_agent", False), ("full", True)):
        records = [p[key] for p in pairs]
        name = f"live-{stamp}-{'full' if agent else 'noagent'}"
        summary = summarize(records)
        (out / f"{name}.json").write_text(json.dumps(
            {"created_at": stamp, "repo": url, "rev": rev_sha, "max_rpm": data["max_rpm"],
             "use_agent": agent, "lines_file": data["lines_file"], "versions": versions,
             "paired": {"state": state.name, "pairs": len(pairs), "of": len(targets),
                        "dates": dates},
             "summary": summary, "records": records}, indent=2), encoding="utf-8")
        md = live_markdown(summary, records, versions=versions, repo=url, rev=rev_sha,
                           created_at=stamp, max_rpm=data["max_rpm"])
        md = md.replace("\n\n", f"\n\nPaired run: {len(pairs)} of {len(targets)} lines, each "
                                f"run without and with the agent back to back, on "
                                f"{', '.join(dates)}.\n\n", 1)
        (out / f"{name}.md").write_text(md, encoding="utf-8")
        console.print(f"[dim]Saved {out / name}.json[/dim]")


@bench.command("origin-time")
def bench_origin_time(
    lines: Path = typer.Argument(..., exists=True, dir_okay=False,
                                 help="File of path:start[-end] targets, one per line"),
    repo: Path = typer.Option(Path("."), "--repo", help="Local clone"),
    rev: str = typer.Option("HEAD", "--rev", help="Revision to investigate at (pin it)"),
    baseline_rev: str = typer.Option("e94eec2", help="Origin Finder version to compare with"),
    runs: int = typer.Option(3, min=1, help="Timed runs per line and version (median kept)"),
    out: Path = typer.Option(Path("../eval/results/origin_time.md"), help="Markdown table"),
) -> None:
    """Origin Finder runtime on real lines: this checkout vs. an older version (default v2,
    which blamed only the selected lines; v3 blames whole files). No model, no network."""
    import statistics

    from tracelore.evaluation.live import load_targets
    from tracelore.evaluation.synthetic import finder_from_rev
    from tracelore.git_engine import origin as origin_module

    targets = load_targets(lines)
    repo_s = str(Path(os.path.expanduser(str(repo))))

    def measure() -> list[tuple[float, str]]:
        rows = []
        for path, start, end in targets:
            times, sha = [], ""
            for _ in range(runs):
                t0 = time.perf_counter()
                sha = origin_module.find_origin(repo_s, path, start, end, rev=rev,
                                                include_history=False).commit.sha
                times.append(time.perf_counter() - t0)
            rows.append((statistics.median(times), sha))
        return rows

    console.print(f"Timing {len(targets)} lines x {runs} runs, this checkout...")
    new = measure()
    console.print(f"... and the Origin Finder as of {baseline_rev}")
    with finder_from_rev(baseline_rev) as base_sha:
        old = measure()

    def up(x: float) -> str:
        return f"{math.ceil(x * 100) / 100:.2f}"

    sizes = [len(_file_lines(repo_s, rev, path)) for path, _, _ in targets]
    md = [f"# Origin Finder runtime: {baseline_rev} vs. this checkout", "",
          f"`tracelore bench origin-time` on {len(targets)} lines of `{repo.name}` at `{rev}`: "
          f"median of {runs} runs per line, no line history, seconds rounded up. "
          f"Old: Origin Finder as of {base_sha[:7]} (blames only the selected lines). "
          "New: this checkout (blames the whole file at each hop).", "",
          "| Line | File lines | Old s | New s | Same origin |", "|---|---|---|---|---|"]
    for (path, start, end), n, (t_old, s_old), (t_new, s_new) in zip(
            targets, sizes, old, new, strict=True):
        where = f"{path}:{start}" + (f"-{end}" if end != start else "")
        md.append(f"| `{where}` | {n} | {up(t_old)} | {up(t_new)} | "
                  f"{'yes' if s_old == s_new else f'no ({s_old[:7]} -> {s_new[:7]})'} |")
    t_old_all, t_new_all = [t for t, _ in old], [t for t, _ in new]
    md += ["", f"Total: old {up(sum(t_old_all))} s, new {up(sum(t_new_all))} s. "
               f"Median per line: old {up(statistics.median(t_old_all))} s, "
               f"new {up(statistics.median(t_new_all))} s. "
               f"Slowest line: old {up(max(t_old_all))} s, new {up(max(t_new_all))} s.", ""]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(md), encoding="utf-8")
    console.print("\n".join(md), markup=False)


def _file_lines(repo: str, rev: str, path: str) -> list[str]:
    from tracelore.git_engine.git import run_git

    return run_git(repo, ["show", f"{rev}:{path}"]).splitlines()


@bench.command("judge-live")
def bench_judge_live(
    runs: list[Path] = typer.Argument(..., exists=True, dir_okay=False,
                                      help="live-*.json files from `bench live`"),
    judge_model: str = typer.Option("", "--judge-model",
                                    help="Judge model; must differ from every answer model "
                                         "(default TRACELORE_JUDGE_MODEL)"),
    out: Path = typer.Option(Path("../eval/results/judge_check.csv"),
                             help="CSV of claim, cited excerpt, verdict and an empty human "
                                  "column; rerunning keeps verdicts and human labels"),
    max_rpm: float = typer.Option(0, "--max-rpm", help="Judge calls per minute; 0 = no limit"),
) -> None:
    """Citation precision on live runs: a judge model (not the one that answered, and with no
    fallback, so it can't become one) checks each final claim against its cited excerpts."""
    from dataclasses import replace

    from tracelore.evaluation.live import (
        floor_pct,
        judge_live,
        judge_summary,
        read_judge_csv,
        write_judge_csv,
    )
    from tracelore.llm import RateLimitedLLM, make_llm, model_config

    models = model_config()
    if models.provider in ("fake", "none"):
        console.print("[red]error:[/red] judging needs GEMINI_API_KEY or ANTHROPIC_API_KEY.")
        raise typer.Exit(1)
    judge_name = judge_model or models.judge_model
    llm = make_llm(replace(models, fallbacks=()))
    if max_rpm > 0:
        llm = RateLimitedLLM(llm, max_rpm)
    previous = read_judge_csv(out)
    ids = {r.stem for r in runs}
    rows = [r for r in previous if r["run"] not in ids]     # other runs' rows stay as they are
    summaries: dict[str, Any] = {}
    for run_path in runs:
        run = json.loads(run_path.read_text(encoding="utf-8"))
        try:
            got = judge_live(run_path.stem, run["records"], judge_llm=llm,
                             judge_model=judge_name, effort=models.thinking.get("judge", "medium"),
                             previous=[r for r in previous if r["run"] == run_path.stem])
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        rows += got
        summaries[run_path.stem] = {"judge_model": judge_name,
                                    **judge_summary(got, run["records"])}
        s = summaries[run_path.stem]
        console.print(f"{run_path.stem}: {s['supported']}/{s['claims_judged']} claims supported "
                      f"({floor_pct(s['citation_precision'])}), {s['partial']} partial, "
                      f"{s['unsupported']} unsupported, {s['claims_not_judged']} not judged; "
                      f"claims removed {s['claims_removed']} over {s['written_answers']} answers; "
                      f"abstained {s['abstained']}/{s['written_answers']}", markup=False)
    write_judge_csv(out, rows)
    summary_path = out.with_name("judge_summary.json")
    old = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
    summary_path.write_text(json.dumps({**old, **summaries}, indent=2), encoding="utf-8")
    console.print(f"[dim]Saved {out} and {summary_path}[/dim]")


@bench.command("compare")
def bench_compare(
    runs: list[Path] = typer.Argument(..., exists=True, dir_okay=False,
                                      help="Two or more live-*.json runs over the same lines"),
    labels: str = typer.Option("", help="Comma-separated labels (default: full / no agent "
                                        "from each run's use_agent)"),
    judged: Path = typer.Option(Path("../eval/results/judge_summary.json"),
                                help="judge-live summary, for citation precision"),
    out: Path = typer.Option(None, help="Markdown file (default ../eval/live/ablation-A-vs-B.md)"),
) -> None:
    """Compare live runs over the same lines (e.g. full vs --no-agent): answers, claims,
    citation precision, latency and cost, then line by line."""
    from tracelore.evaluation.live import compare_markdown

    data = [json.loads(r.read_text(encoding="utf-8")) for r in runs]
    names = [x.strip() for x in labels.split(",")] if labels else [
        ("full" if d.get("use_agent", True) else "no agent") + f" ({r.stem})"
        for r, d in zip(runs, data, strict=True)]
    if len(names) != len(runs):
        raise typer.BadParameter("give one label per run")
    summaries = json.loads(judged.read_text(encoding="utf-8")) if judged.exists() else {}
    precision = {n: summaries[r.stem] for n, r in zip(names, runs, strict=True)
                 if r.stem in summaries}
    try:
        md = compare_markdown(list(zip(names, data, strict=True)), precision)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    head = (f"# Ablation: {' vs '.join(names)}\n\n"
            f"Same lines, same revision ({data[0]['repo']} at `{data[0]['rev'][:10]}`), run one "
            f"after the other. Model answers vary between runs, and fallbacks and quota "
            f"failures differ per run, so small differences are noise. Percentages round down; "
            f"times and costs round up.\n\n")
    out = out or Path("../eval/live") / f"ablation-{runs[0].stem}-vs-{runs[1].stem}.md"
    out.write_text(head + md, encoding="utf-8")
    console.print(head + md, markup=False)
    console.print(f"[dim]Saved {out}[/dim]")


@bench.command("new")
def bench_new(
    target: str = typer.Argument(..., help="FILE:LINE or FILE:START-END"),
    repo: Path = typer.Option(Path("."), exists=True, file_okay=False, help="Local git repo"),
    rev: str = typer.Option("HEAD", "--rev", help="Revision you are labeling at"),
    category: str = typer.Option("documented", help="documented | cosmetic_crossing | "
                                                    "multi_change | unanswerable"),
    question: str = typer.Option("", "--question", "-q"),
    questions: Path = typer.Option(Path("../eval/benchmark/questions"), file_okay=False),
) -> None:
    """Start a new benchmark question file. You fill in the gold answer by hand."""
    from tracelore.github.linking import repo_slug
    from tracelore.investigation import DEFAULT_QUESTION, InvestigationError, read_selection

    path, start, end = _split_target(target)
    try:
        sha, _ = read_selection(repo, rev, path, start, end)
    except InvestigationError as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc
    qid = _next_qid(questions)
    slug = repo_slug(repo) or "OWNER/NAME"
    lines = f"[{start}, {end}]"
    body = f"""id: {qid}
category: {category}     # documented | cosmetic_crossing | multi_change | unanswerable
repo: https://github.com/{slug}
labeled_at_sha: {sha[:12]}
path: {path}
lines: {lines}
question: {question or DEFAULT_QUESTION}
gold:                     # fill in by hand from the history, not from TraceLore's output
  origin_sha: ""          # the commit that gave these lines their meaning
  answerable: true        # false if no PR, issue or commit text explains it
  supporting_artifacts: [] # e.g. [pr:1234, issue:1200, review_comment:987654321]
  rationale: ""           # one line, your own words
manual_minutes: 0         # how long answering it by hand took you
ci: false                 # true to include it in the CI subset
"""
    out = questions / f"{qid}.yaml"
    out.write_text(body, encoding="utf-8")
    console.print(f"Created {out}. Label it by hand: open the blame view on GitHub, follow the "
                  f"history, then fill in gold.")


label = typer.Typer(help="Label benchmark questions by hand, timing how long it takes.",
                    no_args_is_help=True)
app.add_typer(label, name="label")

CATEGORIES = ["documented", "cosmetic_crossing", "multi_change", "unanswerable"]
_ARTIFACT = re.compile(r"^(?:commit:[0-9a-f]{7,40}|(?:pr|issue|review_comment|pr_comment):\d+)$")


def _clock() -> float:
    return time.monotonic()        # a function so tests can replace it


def _ask_until(prompt: str, check, default: str | None = None) -> Any:
    """Prompt until check(answer) returns a value instead of raising ValueError."""
    while True:
        answer = typer.prompt(prompt, default=default) if default is not None \
            else typer.prompt(prompt)
        try:
            return check(answer.strip())
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")


@label.command("new")
def label_new(
    repo: Path | None = typer.Option(None, file_okay=False, help="Local clone (asked if omitted)"),
    rev: str | None = typer.Option(None, "--rev", help="Revision to label at"),
    path: str | None = typer.Option(None, "--path", help="File, relative to the repo root"),
    lines: str | None = typer.Option(None, "--lines", help="LINE or START-END"),
    question: str | None = typer.Option(None, "--question", "-q"),
    category: str | None = typer.Option(None, help=" | ".join(CATEGORIES)),
    questions: Path = typer.Option(Path("../eval/benchmark/questions"), file_okay=False),
    compare: bool = typer.Option(False, "--compare",
                                 help="After saving, show what TraceLore finds (no model calls)"),
) -> None:
    """Label one question by hand: pick lines, answer them yourself while a timer runs, then
    record the gold answer. TraceLore is not run until the label is saved."""
    from tracelore.git_engine.git import run_git
    from tracelore.github.linking import repo_slug
    from tracelore.investigation import DEFAULT_QUESTION, InvestigationError, read_selection

    # 1. What is being labeled.
    def check_repo(value: str) -> Path:
        r = Path(value).expanduser()
        if not (r / ".git").exists():
            raise ValueError(f"{r} is not a git clone")
        return r

    repo = check_repo(str(repo)) if repo else _ask_until("Local clone", check_repo, ".")
    rev = rev or typer.prompt("Revision", default="HEAD")
    path = path or typer.prompt("File (relative to the repo root)")
    start, end = (_parse_range(lines) if lines
                  else _ask_until("Lines (LINE or START-END)", _parse_range_value))
    question = question or typer.prompt("Question", default=DEFAULT_QUESTION)
    if category is None:
        category = _ask_until(f"Category ({' | '.join(CATEGORIES)})", _check_category,
                              "documented")
    else:
        category = _check_category(category)
    try:
        sha, code = read_selection(repo, rev, path, start, end)
    except InvestigationError as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc
    slug = repo_slug(repo)

    # 2. The timed part: answered by hand, without TraceLore.
    console.print(Panel("\n".join(f"{start + i:>5}  {line}" for i, line in enumerate(code)),
                        title=f"{path}:{start}-{end} at {sha[:12]}"))
    if slug:
        console.print(f"Blame on GitHub: https://github.com/{slug}/blame/{sha}/{path}"
                      f"#L{start}-L{end}")
    console.print("[bold]Answer it by hand now[/bold] (git blame, git log and the GitHub UI). "
                  "Don't run TraceLore on these lines yet. The timer is running.")
    t0 = _clock()
    typer.prompt("Press Enter when you have the answer", default="", show_default=False)
    minutes = max(0.1, round((_clock() - t0) / 60, 1))
    console.print(f"[dim]Took {minutes} min[/dim]")

    # 3. The gold answer.
    def check_sha(value: str) -> str:
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", value):
            raise ValueError("enter a commit SHA (at least 7 hex characters)")
        try:
            return run_git(repo, ["rev-parse", "--verify", f"{value}^{{commit}}"]).strip()[:12]
        except GitError as exc:
            raise ValueError(f"no such commit in {repo}") from exc

    def check_artifacts(value: str) -> list[str]:
        items = [a.strip() for a in value.replace(" ", ",").split(",") if a.strip()]
        if bad := [a for a in items if not _ARTIFACT.match(a)]:
            raise ValueError(f"not an evidence ID: {', '.join(bad)} (use pr:12, issue:34, "
                             f"review_comment:56, pr_comment:78 or commit:abc1234)")
        return items

    origin_sha = _ask_until("Origin commit SHA", check_sha)
    artifacts = _ask_until("Supporting artifacts, comma-separated (empty if none)",
                           check_artifacts, "")
    answerable = typer.confirm("Is the reason documented anywhere (answerable)?",
                               default=category != "unanswerable")
    rationale = typer.prompt("Rationale in one line, your own words", default="",
                             show_default=False)
    ci = typer.confirm("Include in the CI subset?", default=False)

    qid = _next_qid(questions)
    data = {
        "id": qid, "category": category,
        "repo": f"https://github.com/{slug}" if slug else "",
        "labeled_at_sha": sha[:12], "path": path, "lines": [start, end], "question": question,
        "gold": {"origin_sha": origin_sha, "answerable": answerable,
                 "supporting_artifacts": artifacts, "rationale": rationale},
        "manual_minutes": minutes, "ci": ci,
        "labeled_on": datetime.now(UTC).date().isoformat(),
    }
    out = questions / f"{qid}.yaml"
    header = ("# Labeled by hand with `tracelore label new`. manual_minutes was timed while the\n"
              "# answer was found without TraceLore.\n")
    out.write_text(header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True,
                                           default_flow_style=None), encoding="utf-8")
    console.print(f"[green]Saved {out}[/green]")
    if not slug:
        console.print("[yellow]The clone has no GitHub 'origin' remote, so repo is empty; "
                      "fill it in by hand.[/yellow]")

    # 4. Only now, optionally, what TraceLore finds.
    if compare:
        _compare_label(repo, path, start, end, sha, origin_sha, artifacts)


def _parse_range_value(value: str) -> tuple[int, int]:
    try:
        return _parse_range(value)
    except typer.BadParameter as exc:
        raise ValueError(str(exc)) from exc


def _check_category(value: str) -> str:
    if value not in CATEGORIES:
        raise ValueError(f"category must be one of: {', '.join(CATEGORIES)}")
    return value


def _compare_label(repo: Path, path: str, start: int, end: int, sha: str, gold_origin: str,
                   artifacts: list[str]) -> None:
    from tracelore.evaluation.benchmark import _id_match
    from tracelore.investigation import investigate

    console.print("\n[bold]TraceLore's evidence, for comparison[/bold] (no model calls)")
    try:
        result = investigate(repo, path, start, end, rev=sha, llm=None,
                             github=GitHubClient.from_env())
    except (GitError, GitHubError) as exc:
        console.print(f"[red]error:[/red] {exc}")
        return
    origin = result.origin.commit.sha
    same = origin.startswith(gold_origin)
    console.print(f"Origin: {origin[:12]} "
                  + ("[green](matches your label)[/green]" if same
                     else f"[yellow](you labeled {gold_origin})[/yellow]"))
    top = [e.id for e in result.evidence[:5]]
    for e in result.evidence[:5]:
        hit = any(_id_match(g, e.id) for g in artifacts)
        console.print(f"  {'[green]match[/green]' if hit else '     '} {e.id}  {e.title[:70]}")
    missed = [g for g in artifacts if not any(_id_match(g, t) for t in top)]
    if missed:
        console.print(f"[yellow]Not in TraceLore's top 5: {', '.join(missed)}[/yellow]")



@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Interface to bind"),
    port: int = typer.Option(8000, help="Port"),
    reload: bool = typer.Option(False, help="Auto-reload on code changes (development)"),
) -> None:
    """Run the TraceLore API server (needs the 'server' extra)."""
    import uvicorn

    uvicorn.run("tracelore.api.app:app", host=host, port=port, reload=reload)


@app.command()
def version() -> None:
    """Print the TraceLore version."""
    console.print(f"tracelore {__version__}")


if __name__ == "__main__":
    app()
