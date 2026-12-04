"""TraceLore command-line interface."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from tracelore import __version__
from tracelore.git_engine import GitError, blame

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
    repo: Path = typer.Option(Path("."), help="Path to a local git repository"),
) -> None:
    """Trace a line to its meaningful origin (Origin Finder, in progress)."""
    console.print(f"[yellow][week 1][/yellow] Origin Finder not implemented yet: {repo} {target}")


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


@app.command()
def version() -> None:
    """Print the TraceLore version."""
    console.print(f"tracelore {__version__}")


if __name__ == "__main__":
    app()
