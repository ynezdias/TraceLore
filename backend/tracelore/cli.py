"""TraceLore command-line interface."""

from __future__ import annotations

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


@app.command()
def version() -> None:
    """Print the TraceLore version."""
    console.print(f"tracelore {__version__}")


if __name__ == "__main__":
    app()
