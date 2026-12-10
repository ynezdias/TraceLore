"""TraceLore command-line interface."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from tracelore import __version__
from tracelore.evaluation.origin_check import load_cases, run_cases
from tracelore.git_engine import GitError, blame
from tracelore.git_engine.origin import find_origin
from tracelore.github import GitHubClient, GitHubError
from tracelore.pipeline.evidence import TIER_NAMES, gather_evidence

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
) -> None:
    """Score the Origin Finder vs. plain git blame on hand-labeled lines (week 1 exit check)."""
    try:
        results = run_cases(load_cases(cases))
    except ValueError as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc
    if not results:
        console.print("[yellow]No cases found in the CSV.[/yellow]")
        raise typer.Exit(1)

    table = Table(title="Origin accuracy: plain git blame (B0) vs. TraceLore", title_justify="left")
    for col in ("Case", "Expected", "git blame", "TraceLore", "Skipped"):
        table.add_column(col, overflow="fold")
    mark = {True: "[green]✓[/green]", False: "[red]✗[/red]"}
    for r in results:
        if r.error:
            table.add_row(r.case_id, r.expected[:10], "[red]error[/red]", r.error, "")
            continue
        table.add_row(r.case_id, r.expected[:10],
                      f"{mark[r.baseline_ok]} {r.baseline_sha[:10]}",
                      f"{mark[r.tracelore_ok]} {r.tracelore_sha[:10]}", str(r.skipped))
    console.print(table)

    n = len(results)
    base = sum(r.baseline_ok for r in results)
    ours = sum(r.tracelore_ok for r in results)
    console.print(f"git blame: [bold]{base}/{n}[/bold] ({base / n:.0%})    "
                  f"TraceLore: [bold]{ours}/{n}[/bold] ({ours / n:.0%})")
    if ours < n:
        raise typer.Exit(2)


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
        border, title = "blue", "Evidence only"
    else:
        border = "yellow" if a.abstained else "green"
        title = "No documented rationale" if a.abstained else "Answer"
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
    for item in a.limitations:
        console.print(f"[yellow]Limitation:[/yellow] {item}")
    for r in a.removed_claims:
        console.print(f"[dim]Removed claim: {r.text} ({r.reason})[/dim]")
    conf = a.confidence
    console.print(f"Confidence: rationale documented [bold]{conf.rationale_documented}[/bold], "
                  f"evidence completeness [bold]{conf.evidence_completeness}[/bold], "
                  f"historical consistency [bold]{conf.historical_consistency}[/bold]")
    u = result.usage
    console.print(f"[dim]{result.duration_s:.1f}s, {u.calls} model calls, "
                  f"{u.input_tokens + u.cache_read_input_tokens + u.cache_creation_input_tokens}"
                  f" input / {u.output_tokens} output tokens, ~${u.cost_usd:.3f}[/dim]")
    if json_out:
        json_out.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
        console.print(f"[dim]Saved {json_out}[/dim]")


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
    out: Path = typer.Option(Path("../eval/results"), help="Where to write results"),
    fixtures: Path = typer.Option(Path("../eval/fixtures"), help="Recorded GitHub/LLM responses"),
    replay: bool = typer.Option(False, "--replay", help="Use recorded responses only (no "
                                                         "network, no cost); fail on a miss"),
    no_judge: bool = typer.Option(False, "--no-judge", help="Skip the citation-precision judge"),
    ci_only: bool = typer.Option(False, "--ci", help="Only questions marked ci: true"),
    limit: int = typer.Option(0, help="Run at most this many questions (0 = all)"),
) -> None:
    """Score systems on the labeled benchmark and write a results table (plan section 9)."""
    from tracelore.evaluation.benchmark import SYSTEMS, load_questions, run_benchmark
    from tracelore.llm import AnthropicLLM, RecordReplayLLM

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

    llm = RecordReplayLLM(fixtures / "llm", None if replay else AnthropicLLM())
    github = GitHubClient(token=os.environ.get("GITHUB_TOKEN") or None,
                          cache_dir=fixtures / "github", offline=replay)
    clone_dir = Path(os.environ.get("TRACELORE_CLONE_DIR", ".tracelore/clones"))
    console.print(f"Running {len(qs)} question(s) x {len(chosen)} system(s)"
                  + (" from recorded fixtures" if replay else ""))

    def progress(q, p) -> None:
        status = f"[red]{p.error}[/red]" if p.error else f"{p.origin_sha[:10]} {p.latency_s:.1f}s"
        console.print(f"  {q.id:<8} {p.system:<20} {status}")

    scores, path = run_benchmark(qs, chosen, repo_map=_repo_map(repo_map), clone_dir=clone_dir,
                                 llm=llm, github=github, judge=None if no_judge else llm,
                                 out_dir=out, progress=progress)
    from tracelore.evaluation.benchmark import results_table

    console.print(results_table(scores))
    console.print(f"[dim]Saved {path} (+ .md); recorded {llm.recorded} new model responses, "
                  f"replayed {llm.replayed}[/dim]")
    if ci_only and any(s["errors"] for s in scores.values()):
        console.print("[red]Some questions failed; see the errors above.[/red]")
        raise typer.Exit(1)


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
    questions.mkdir(parents=True, exist_ok=True)
    taken = {int(p.stem[1:]) for p in questions.glob("q[0-9]*.yaml") if p.stem[1:].isdigit()}
    qid = f"q{(max(taken) + 1) if taken else 1:03d}"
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
