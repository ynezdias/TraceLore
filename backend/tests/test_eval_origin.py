from __future__ import annotations

from typer.testing import CliRunner

from tracelore.cli import app

V1 = 'def fetch(url):\n    mode = "fast"\n    return mode\n'


def test_eval_origin_beats_plain_blame_on_formatter_commit(make_repo, tmp_path):
    r = make_repo()
    origin = r.commit({"client.py": V1}, "Add client")
    r.commit({"client.py": V1.replace('"fast"', "'fast'")}, "Format with black")
    cases = tmp_path / "cases.csv"
    cases.write_text(
        "repo,rev,path,start,end,expected_sha,note\n"
        f"{r.root},HEAD,client.py,2,2,{origin[:8]},quote style change on top\n"
    )
    result = CliRunner().invoke(app, ["eval-origin", str(cases)])
    assert result.exit_code == 0, result.output
    assert "git blame: 0/1" in result.output
    assert "TraceLore: 1/1" in result.output


def test_trace_command_prints_origin_and_skipped(make_repo):
    r = make_repo()
    origin = r.commit({"client.py": V1}, "Add client")
    r.commit({"client.py": V1.replace('"fast"', "'fast'")}, "Format with black")
    result = CliRunner().invoke(app, ["trace", "client.py:2", "--repo", str(r.root)])
    assert result.exit_code == 0, result.output
    assert origin[:10] in result.output
    assert "Skipped cosmetic commits" in result.output
