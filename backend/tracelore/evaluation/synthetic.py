"""Synthetic origin benchmark: scripted git histories where the right answer is known by design.

Each case builds a small repository, commits the code that gives a target line its meaning (the
gold commit), then applies the edits that make `git blame` point somewhere else: whitespace,
quote style, formatter line splits, comments, renames, moves within and across files,
`.git-blame-ignore-revs`, bot commits, and stacks of these. Controls make a real logic change
instead (sometimes under a "format" commit message, or mixed into a formatting commit), so the
gold commit is that change and skipping it is an error.

Three systems answer every case:
  plain      `git blame` (no flags)
  strong     `git blame -w -M -C -C`, the strongest plain-git baseline
  strong_irf the same plus `--ignore-revs-file .git-blame-ignore-revs` when the repo has one
  tracelore  the Origin Finder (classifier + ignore-revs + move following), no LLM

No model and no network: the histories are generated, so the results are exact and repeatable
(commit dates are fixed, so the SHAs are too).

Splits: "dev" cases (the first 28) were written before the v2 classifier fix and motivated it;
"heldout" cases were written after that fix and are never used to tune the classifier. Results are
reported per split. `classifier_from_rev` runs the Origin Finder with the classifier as it was at
an older commit (v1 is 26b922d), so v1 and v2 can be compared on the same cases.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tracelore.evaluation.origin_check import plain_blame_sha
from tracelore.git_engine import origin as origin_module
from tracelore.git_engine.git import GitError, parse_line_porcelain, run_git
from tracelore.git_engine.origin import find_origin

SYSTEMS = ["plain", "strong", "strong_irf", "tracelore"]
SYSTEM_NAMES = {
    "plain": "git blame",
    "strong": "git blame -w -M -C -C",
    "strong_irf": "git blame -w -M -C -C + ignore-revs file",
    "tracelore": "TraceLore Origin Finder",
}
CATEGORIES = {
    "cosmetic": "Cosmetic edits after the origin (gold: the origin)",
    "move": "Renames and moves (gold: the origin)",
    "block_change": "Re-indented into a new block (gold: the origin of the text)",
    "control": "Controls: a real logic change (gold: that change)",
}
SPLITS = {
    "dev": "Dev cases (written before the v2 fix; the fix was made on these)",
    "heldout": "Held-out cases (written after the v2 fix; never used for tuning)",
}


class SynthRepo:
    """A throwaway repository with deterministic commit dates (so SHAs repeat across runs)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._n = 0
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Dev One")
        self.git("config", "user.email", "dev@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args: str, env: dict[str, str] | None = None) -> str:
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True, env=env).stdout.strip()

    def commit(self, files: dict[str, str | None], message: str,
               author: str = "Dev One <dev@example.com>") -> str:
        """Write (or, for None, delete) files and commit them; returns the SHA."""
        for rel, content in files.items():
            p = self.root / rel
            if content is None:
                self.git("rm", "-q", rel)
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content.encode())
            self.git("add", rel)
        return self._commit(message, author)

    def mv(self, src: str, dst: str, message: str, edits: dict[str, str] | None = None) -> str:
        (self.root / dst).parent.mkdir(parents=True, exist_ok=True)
        self.git("mv", src, dst)
        for rel, content in (edits or {}).items():
            (self.root / rel).write_bytes(content.encode())
            self.git("add", rel)
        return self._commit(message, "Dev One <dev@example.com>")

    def _commit(self, message: str, author: str) -> str:
        self._n += 1
        when = f"2020-01-{self._n:02d}T12:00:00+00:00"
        name, _, email = author.partition(" <")
        env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when,
               "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email.rstrip(">")}
        self.git("commit", "-q", "-m", message, env=env)
        return self.git("rev-parse", "HEAD")


@dataclass
class Case:
    id: str
    category: str
    description: str
    build: Callable[[SynthRepo], tuple[str, str, str]]   # -> (path, needle, gold sha)
    split: str = "dev"


@dataclass
class CaseResult:
    id: str
    category: str
    description: str
    split: str
    path: str
    line: int
    gold: str
    predicted: dict[str, str]
    correct: dict[str, bool]
    tracelore_skipped: int = 0
    tracelore_structural: int = 0
    error: str = ""


# -- the code the cases edit -------------------------------------------------------------------

PY = '''import time

DEFAULT_TIMEOUT = 30


def fetch(url, retries=3):
    # retry at most three times, backing off
    for attempt in range(retries):
        try:
            return get(url, timeout=DEFAULT_TIMEOUT)
        except TimeoutError:
            time.sleep(2 ** attempt)
    raise RuntimeError("gave up on " + url)


def get(url, timeout):
    return url
'''

OTHER_PY = '''def parse(text):
    return text.strip().split(",")


def render(rows):
    return "\\n".join(",".join(r) for r in rows)
'''

JS = '''export function retry(fn, n) {
  for (let i = 0; i < n; i++) {
    try {
      return fn();
    } catch (err) {
      if (i > 3) throw err;
    }
  }
}
'''


def _base(r: SynthRepo, extra: dict[str, str] | None = None) -> str:
    """Initial commit (so the gold is never the root commit), then the origin commit."""
    r.commit({"README.md": "# demo\n"}, "Initial commit")
    return r.commit({"net.py": PY, "util.py": OTHER_PY, **(extra or {})},
                    "Add fetch with retries and a timeout")


def _sub(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old
    return text.replace(old, new)


# -- cosmetic edits ----------------------------------------------------------------------------


def c_trailing_ws(r: SynthRepo):
    gold = _base(r)
    r.commit({"net.py": _sub(PY, "timeout=DEFAULT_TIMEOUT)", "timeout=DEFAULT_TIMEOUT)   ")},
             "Tidy")
    return "net.py", "timeout=DEFAULT_TIMEOUT)", gold


def c_quotes(r: SynthRepo):
    gold = _base(r)
    r.commit({"net.py": _sub(PY, '"gave up on "', "'gave up on '")}, "Use single quotes")
    return "net.py", "gave up on", gold


def c_line_split(r: SynthRepo):
    gold = _base(r)
    split = ("            return get(\n"
             "                url,\n"
             "                timeout=DEFAULT_TIMEOUT,\n"
             "            )")
    r.commit({"net.py": _sub(PY, "            return get(url, timeout=DEFAULT_TIMEOUT)", split)},
             "Reformat with black")
    return "net.py", "timeout=DEFAULT_TIMEOUT,", gold


def c_line_join(r: SynthRepo):
    """Origin written split over lines; a formatter joins it (no trailing comma involved)."""
    r.commit({"README.md": "# demo\n"}, "Initial commit")
    split = _sub(PY, '    raise RuntimeError("gave up on " + url)',
                 '    raise RuntimeError(\n        "gave up on " + url\n    )')
    gold = r.commit({"net.py": split, "util.py": OTHER_PY}, "Add fetch with retries")
    r.commit({"net.py": PY}, "Run formatter")
    return "net.py", "gave up on", gold


def c_comment(r: SynthRepo):
    gold = _base(r)
    r.commit({"net.py": _sub(PY, "timeout=DEFAULT_TIMEOUT)",
                             "timeout=DEFAULT_TIMEOUT)  # seconds, see DEFAULT_TIMEOUT")},
             "Document the timeout unit")
    return "net.py", "timeout=DEFAULT_TIMEOUT)", gold


def c_js_reindent(r: SynthRepo):
    gold = _base(r, {"retry.js": JS})
    four = "\n".join(" " * (2 * (len(ln) - len(ln.lstrip(" ")))) + ln.lstrip(" ")
                     for ln in JS.split("\n"))
    r.commit({"retry.js": four}, "Indent with four spaces")
    return "retry.js", "if (i > 3) throw err;", gold


def c_js_semicolons(r: SynthRepo):
    """Prettier-style change that adds semicolons: same behavior in JS, different tokens."""
    no_semi = JS.replace("return fn();", "return fn()").replace("throw err;", "throw err")
    gold = _base(r, {"retry.js": no_semi})
    r.commit({"retry.js": JS}, "Run prettier")
    return "retry.js", "if (i > 3) throw err;", gold


def c_bot_format(r: SynthRepo):
    """A bot adds a trailing comma inside a split call. Only the bot author marks it as a
    formatter run: the commit message has no formatting words."""
    r.commit({"README.md": "# demo\n"}, "Initial commit")
    split = ("            return get(\n"
             "                url,\n"
             "                timeout=DEFAULT_TIMEOUT\n"
             "            )")
    origin = _sub(PY, "            return get(url, timeout=DEFAULT_TIMEOUT)", split)
    gold = r.commit({"net.py": origin, "util.py": OTHER_PY}, "Add fetch with retries")
    r.commit({"net.py": _sub(origin, "timeout=DEFAULT_TIMEOUT\n", "timeout=DEFAULT_TIMEOUT,\n")},
             "[pre-commit.ci] auto fixes from pre-commit hooks",
             author="pre-commit-ci[bot] <bot@example.com>")
    return "net.py", "timeout=DEFAULT_TIMEOUT,", gold


def c_py_reindent_formatter(r: SynthRepo):
    """Python written with 2-space indents, re-indented to 4 by a formatter."""
    r.commit({"README.md": "# demo\n"}, "Initial commit")
    two = "\n".join(" " * ((len(ln) - len(ln.lstrip(" "))) // 2) + ln.lstrip(" ")
                    for ln in PY.split("\n"))
    gold = r.commit({"net.py": two, "util.py": OTHER_PY}, "Add fetch with retries")
    r.commit({"net.py": PY}, "Reformat with black")
    return "net.py", "timeout=DEFAULT_TIMEOUT)", gold


def c_ignore_revs(r: SynthRepo):
    gold = _base(r)
    split = ("            return get(\n"
             "                url, timeout=DEFAULT_TIMEOUT\n"
             "            )")
    fmt = r.commit({"net.py": _sub(PY, "            return get(url, timeout=DEFAULT_TIMEOUT)",
                                   split)}, "Apply house style")
    r.commit({".git-blame-ignore-revs": f"# house style\n{fmt}\n"}, "Ignore the style commit")
    return "net.py", "url, timeout=DEFAULT_TIMEOUT", gold


def c_stacked(r: SynthRepo):
    gold = _base(r)
    step1 = _sub(PY, '"gave up on "', "'gave up on '")
    r.commit({"net.py": step1}, "Use single quotes")
    step2 = _sub(step1, "    raise RuntimeError('gave up on ' + url)",
                 "    raise RuntimeError('gave up on ' + url)  # caller retries later")
    r.commit({"net.py": step2}, "Comment the failure path")
    r.mv("net.py", "client/net.py", "Move net into the client package")
    return "client/net.py", "gave up on", gold


# -- renames and moves -------------------------------------------------------------------------


def m_rename(r: SynthRepo):
    gold = _base(r)
    r.mv("net.py", "http_client.py", "Rename net to http_client")
    return "http_client.py", "timeout=DEFAULT_TIMEOUT)", gold


def m_rename_and_edit(r: SynthRepo):
    gold = _base(r)
    r.mv("net.py", "http_client.py", "Rename net and add a helper",
         edits={"http_client.py": PY + "\n\ndef ping():\n    return True\n"})
    return "http_client.py", "timeout=DEFAULT_TIMEOUT)", gold


LONG_HELPER = """

def describe(response):
    status = response.status
    if status >= 500:
        kind = "server error"
    elif status >= 400:
        kind = "client error"
    elif status >= 300:
        kind = "redirect"
    else:
        kind = "ok"
    size = len(response.body)
    return f"{status} {kind} ({size} bytes)"
"""


def m_move_within_file(r: SynthRepo):
    """fetch moves below a longer function, so the diff has to move fetch itself."""
    gold = _base(r)
    with_helper = PY + LONG_HELPER
    r.commit({"net.py": with_helper}, "Add describe()")
    head, _, rest = with_helper.partition("def fetch")
    fetch_fn, _, tail = ("def fetch" + rest).partition("\n\n\ndef get")
    r.commit({"net.py": head + "def get" + tail.rstrip("\n") + "\n\n\n" + fetch_fn + "\n"},
             "Put helpers first")
    return "net.py", "timeout=DEFAULT_TIMEOUT)", gold


def m_move_to_other_file(r: SynthRepo):
    gold = _base(r)
    head, _, rest = PY.partition("def fetch")
    fetch_fn, _, get_fn = ("def fetch" + rest).partition("\n\n\ndef get")
    r.commit({"net.py": head + "def get" + get_fn,
              "retrying.py": "import time\n\nfrom net import DEFAULT_TIMEOUT, get\n\n\n"
                             + fetch_fn + "\n"},
             "Split retrying out of net")
    return "retrying.py", "timeout=DEFAULT_TIMEOUT)", gold


def m_move_then_reformat(r: SynthRepo):
    gold = _base(r)
    r.mv("net.py", "http_client.py", "Rename net to http_client")
    r.commit({"http_client.py": _sub(PY, '"gave up on "', "'gave up on '")},
             "Use single quotes")
    return "http_client.py", "gave up on", gold


# -- block changes -----------------------------------------------------------------------------


def b_wrap_in_block(r: SynthRepo):
    gold = _base(r)
    wrapped = _sub(PY, "    raise RuntimeError(\"gave up on \" + url)\n",
                   "    if retries:\n        raise RuntimeError(\"gave up on \" + url)\n"
                   "    return None\n")
    r.commit({"net.py": wrapped}, "Return None when retries is zero")
    return "net.py", "gave up on", gold


# -- controls: a real change is the answer ------------------------------------------------------


def k_constant(r: SynthRepo):
    _base(r)
    gold = r.commit({"net.py": _sub(PY, "DEFAULT_TIMEOUT = 30", "DEFAULT_TIMEOUT = 60")},
                    "Raise the default timeout")
    return "net.py", "DEFAULT_TIMEOUT = 60", gold


def k_constant_format_message(r: SynthRepo):
    _base(r)
    gold = r.commit({"net.py": _sub(PY, "DEFAULT_TIMEOUT = 30", "DEFAULT_TIMEOUT = 60")},
                    "Reformat with black")
    return "net.py", "DEFAULT_TIMEOUT = 60", gold


def k_mixed_commit(r: SynthRepo):
    _base(r)
    split = ("            return get(\n"
             "                url,\n"
             "                timeout=DEFAULT_TIMEOUT * 2,\n"
             "            )")
    gold = r.commit({"net.py": _sub(PY, "            return get(url, timeout=DEFAULT_TIMEOUT)",
                                    split)}, "black; double the per-call timeout")
    return "net.py", "timeout=DEFAULT_TIMEOUT * 2,", gold


def k_tuple_comma(r: SynthRepo):
    _base(r)
    gold = r.commit({"net.py": _sub(PY, "DEFAULT_TIMEOUT = 30\n", "DEFAULT_TIMEOUT = 30,\n")},
                    "Allow several timeouts")
    return "net.py", "DEFAULT_TIMEOUT = 30,", gold


def k_tuple_comma_format_message(r: SynthRepo):
    """A trailing comma that makes a tuple, in a commit that says it is formatting."""
    _base(r)
    gold = r.commit({"net.py": _sub(PY, "DEFAULT_TIMEOUT = 30\n", "DEFAULT_TIMEOUT = 30,\n")},
                    "ruff format")
    return "net.py", "DEFAULT_TIMEOUT = 30,", gold


def k_string_content(r: SynthRepo):
    _base(r)
    gold = r.commit({"net.py": _sub(PY, '"gave up on "', '"giving up on "')},
                    "style: wording")
    return "net.py", "giving up on", gold


def k_operator(r: SynthRepo):
    _base(r)
    gold = r.commit({"net.py": _sub(PY, "range(retries)", "range(retries + 1)")},
                    "Try once more than the retry count")
    return "net.py", "range(retries + 1)", gold


def k_comment_text(r: SynthRepo):
    _base(r)
    gold = r.commit({"net.py": _sub(PY, "# retry at most three times, backing off",
                                    "# retry at most five times, backing off")},
                    "Update comment")
    return "net.py", "retry at most five times", gold


def k_js_operator(r: SynthRepo):
    _base(r, {"retry.js": JS})
    gold = r.commit({"retry.js": _sub(JS, "if (i > 3)", "if (i >= 3)")}, "Fix off-by-one")
    return "retry.js", "if (i >= 3) throw err;", gold


def k_change_then_reformat(r: SynthRepo):
    """A logic change, later hidden under a formatting commit: the change is the answer."""
    _base(r)
    changed = _sub(PY, '"gave up on "', '"giving up on "')
    gold = r.commit({"net.py": changed}, "Reword the failure")
    r.commit({"net.py": _sub(changed, '"giving up on "', "'giving up on '")},
             "Use single quotes")
    return "net.py", "giving up on", gold


def k_change_then_move(r: SynthRepo):
    _base(r)
    changed = _sub(PY, "range(retries)", "range(retries + 1)")
    gold = r.commit({"net.py": changed}, "Try once more")
    r.mv("net.py", "http_client.py", "Rename net to http_client")
    return "http_client.py", "range(retries + 1)", gold


CASES: list[Case] = [
    Case("trailing_whitespace", "cosmetic", "Trailing spaces added to the line", c_trailing_ws),
    Case("quote_style", "cosmetic", "Double quotes changed to single quotes", c_quotes),
    Case("formatter_line_split", "cosmetic",
         "black splits the call over lines and adds a trailing comma", c_line_split),
    Case("formatter_line_join", "cosmetic", "A formatter joins a split call into one line",
         c_line_join),
    Case("comment_added", "cosmetic", "A trailing comment added to the line", c_comment),
    Case("js_reindent", "cosmetic", "JavaScript re-indented from 2 to 4 spaces", c_js_reindent),
    Case("js_semicolons", "cosmetic", "prettier adds semicolons (same behavior in JS)",
         c_js_semicolons),
    Case("bot_format", "cosmetic",
         "pre-commit-ci[bot] adds a trailing comma inside a call (message says nothing)",
         c_bot_format),
    Case("py_reindent_formatter", "cosmetic", "Python re-indented from 2 to 4 spaces by black",
         c_py_reindent_formatter),
    Case("ignore_revs_file", "cosmetic",
         "Line split by a commit listed in .git-blame-ignore-revs", c_ignore_revs),
    Case("stacked_cosmetic", "cosmetic", "Quotes, then a comment, then a file move",
         c_stacked),
    Case("file_rename", "move", "File renamed (git mv)", m_rename),
    Case("rename_and_edit", "move", "File renamed and edited in the same commit",
         m_rename_and_edit),
    Case("move_within_file", "move", "Function moved below another one", m_move_within_file),
    Case("move_to_other_file", "move", "Function moved into a new module", m_move_to_other_file),
    Case("rename_then_reformat", "move", "File renamed, then quotes changed",
         m_move_then_reformat),
    Case("wrap_in_block", "block_change", "Line re-indented into a new if-block",
         b_wrap_in_block),
    Case("constant_changed", "control", "Constant 30 -> 60", k_constant),
    Case("constant_changed_format_msg", "control",
         "Constant 30 -> 60 in a commit titled 'Reformat with black'",
         k_constant_format_message),
    Case("mixed_format_and_logic", "control",
         "One commit splits the call (formatting) and doubles the timeout", k_mixed_commit),
    Case("tuple_comma", "control", "Trailing comma turns 30 into a tuple", k_tuple_comma),
    Case("tuple_comma_format_msg", "control",
         "Trailing comma turns 30 into a tuple, in a commit titled 'ruff format'",
         k_tuple_comma_format_message),
    Case("string_content", "control", "String text changed, commit titled 'style: wording'",
         k_string_content),
    Case("operator_changed", "control", "range(retries) -> range(retries + 1)", k_operator),
    Case("comment_text_changed", "control", "A comment's wording changed (three -> five)",
         k_comment_text),
    Case("js_operator", "control", "JavaScript > changed to >=", k_js_operator),
    Case("change_then_reformat", "control",
         "Wording changed, then quotes changed: the wording change is the answer",
         k_change_then_reformat),
    Case("change_then_move", "control",
         "Logic changed, then the file renamed: the logic change is the answer",
         k_change_then_move),
]


# -- systems -----------------------------------------------------------------------------------


def strong_blame_sha(repo: Path, path: str, line: int, ignore_revs_file: bool = False) -> str:
    args = ["blame", "-w", "-M", "-C", "-C", "--line-porcelain", "-L", f"{line},{line}"]
    if ignore_revs_file and (repo / ".git-blame-ignore-revs").exists():
        args += ["--ignore-revs-file", ".git-blame-ignore-revs"]
    out = run_git(repo, [*args, "HEAD", "--", path])
    return Counter(b.sha for b in parse_line_porcelain(out)).most_common(1)[0][0]


def _find_line(repo: Path, path: str, needle: str) -> int:
    lines = (repo / path).read_text(encoding="utf-8").splitlines()
    hits = [i + 1 for i, text in enumerate(lines) if needle in text]
    if len(hits) != 1:
        raise ValueError(f"needle {needle!r} found {len(hits)} times in {path}")
    return hits[0]


def run_case(case: Case, workdir: Path) -> CaseResult:
    repo = workdir / case.id
    repo.mkdir(parents=True)
    r = SynthRepo(repo)
    path, needle, gold = case.build(r)
    line = _find_line(repo, path, needle)
    result = CaseResult(case.id, case.category, case.description, case.split, path, line, gold,
                        {}, {})
    try:
        origin = find_origin(repo, path, line, line, include_history=False)
        result.predicted = {
            "plain": plain_blame_sha(str(repo), "HEAD", path, line, line),
            "strong": strong_blame_sha(repo, path, line),
            "strong_irf": strong_blame_sha(repo, path, line, ignore_revs_file=True),
            "tracelore": origin.commit.sha,
        }
        result.tracelore_skipped = len(origin.skipped)
        result.tracelore_structural = len(origin.structural)
    except (GitError, ValueError) as exc:
        result.error = str(exc)
    result.correct = {s: result.predicted.get(s) == gold for s in SYSTEMS}
    return result


def run_all(cases: list[Case] | None = None, workdir: Path | None = None) -> list[CaseResult]:
    cases = cases if cases is not None else CASES
    if workdir is not None:
        return [run_case(c, workdir) for c in cases]
    with tempfile.TemporaryDirectory(prefix="tracelore-synth-", ignore_cleanup_errors=True) as d:
        return [run_case(c, Path(d)) for c in cases]


@contextmanager
def classifier_from_rev(rev: str, repo: Path | str = ".") -> Iterator[str]:
    """Run the Origin Finder with `classify_commit` as it was at git revision `rev` of this
    project (e.g. the v1 classifier). Yields the full SHA of `rev`."""
    sha = run_git(repo, ["rev-parse", "--verify", f"{rev}^{{commit}}"]).strip()
    source = run_git(repo, ["show", f"{sha}:backend/tracelore/git_engine/classifier.py"])
    with tempfile.TemporaryDirectory(prefix="tracelore-classifier-") as d:
        f = Path(d) / f"classifier_{sha[:10]}.py"
        f.write_text(source, encoding="utf-8")
        spec = importlib.util.spec_from_file_location(f.stem, f)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f.stem] = mod      # dataclasses need the module registered
        try:
            spec.loader.exec_module(mod)
            saved = origin_module.classify_commit
            origin_module.classify_commit = mod.classify_commit
            try:
                yield sha
            finally:
                origin_module.classify_commit = saved
        finally:
            sys.modules.pop(f.stem, None)


def _by_category(results: list[CaseResult]) -> dict[str, dict[str, Any]]:
    by_cat: dict[str, dict[str, Any]] = {}
    for cat in [*CATEGORIES, "all"]:
        rows = [r for r in results if cat == "all" or r.category == cat]
        if rows:
            by_cat[cat] = {"cases": len(rows),
                           **{s: sum(r.correct[s] for r in rows) for s in SYSTEMS}}
    return by_cat


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    ctl = [r for r in results if r.category == "control"]
    return {
        "by_category": _by_category(results),
        "by_split": {sp: _by_category([r for r in results if r.split == sp])
                     for sp in SPLITS if any(r.split == sp for r in results)},
        # Controls where TraceLore walked past the real change to an older commit.
        "tracelore_false_skips": [r.id for r in ctl if not r.correct["tracelore"]],
        "tracelore_missed": [r.id for r in results
                             if r.category != "control" and not r.correct["tracelore"]],
        "errors": [r.id for r in results if r.error],
    }


def _pct(n: int, total: int) -> str:
    """Percent rounded down, so a table never rounds a result up."""
    return f"{n * 100 // total}%"


def category_table(by_cat: dict[str, dict[str, Any]]) -> list[str]:
    def cell(n: int, total: int) -> str:
        return f"{n}/{total} ({_pct(n, total)})"

    lines = ["| Category | Cases | " + " | ".join(SYSTEM_NAMES[s] for s in SYSTEMS) + " |",
             "|---|---|" + "---|" * len(SYSTEMS)]
    for cat, row in by_cat.items():
        label = "**All**" if cat == "all" else CATEGORIES[cat]
        lines.append(f"| {label} | {row['cases']} | "
                     + " | ".join(cell(row[s], row["cases"]) for s in SYSTEMS) + " |")
    return lines


def results_markdown(results: list[CaseResult], summary: dict[str, Any],
                     classifier: str = "") -> str:
    lines = [
        "# Synthetic origin benchmark",
        "",
        "Scripted git histories where the gold origin is known by construction (see",
        "`backend/tracelore/evaluation/synthetic.py`). No model, no network; rerun with",
        "`tracelore eval-synthetic`. Controls make a real logic change, so skipping past it",
        "is an error. Percentages are rounded down.",
    ]
    if classifier:
        lines += ["", f"TraceLore classifier: {classifier}."]
    splits = summary.get("by_split", {})
    for sp, by_cat in splits.items():
        lines += ["", f"## {SPLITS[sp]}", "", *category_table(by_cat)]
    if len(splits) != 1:
        lines += ["", "## All cases", "", *category_table(summary["by_category"])]
    mark = {True: "✓", False: "✗"}
    lines += ["", "## Per case", "",
              "| Case | Split | Category | What happened | " + " | ".join(SYSTEMS) + " |",
              "|---|---|---|---|" + "---|" * len(SYSTEMS)]
    for r in results:
        cells = " | ".join(mark[r.correct[s]] for s in SYSTEMS)
        lines.append(f"| `{r.id}` | {r.split} | {r.category} | {r.description} | {cells} |")
    if summary["tracelore_false_skips"]:
        lines += ["", "TraceLore skipped a real change in: "
                  + ", ".join(f"`{c}`" for c in summary["tracelore_false_skips"]) + "."]
    if summary["tracelore_missed"]:
        lines += ["", "TraceLore missed the origin in: "
                  + ", ".join(f"`{c}`" for c in summary["tracelore_missed"]) + "."]
    return "\n".join(lines) + "\n"


def to_json(results: list[CaseResult], summary: dict[str, Any],
            classifier: str = "") -> dict[str, Any]:
    return {"systems": SYSTEM_NAMES, "categories": CATEGORIES, "splits": SPLITS,
            "classifier": classifier, "summary": summary, "cases": [asdict(r) for r in results]}
