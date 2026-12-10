"""Synthetic origin benchmark: scripted git histories where the right answer is known by design.

Each case builds a small repository, commits the code that gives a target line its meaning (the
gold commit), then applies the edits that make `git blame` point somewhere else: whitespace,
quote style, formatter line splits, comments, renames, moves within and across files,
`.git-blame-ignore-revs`, bot commits, and stacks of these. Controls make a real logic change
instead (sometimes under a "format" commit message, or mixed into a formatting commit), so the
gold commit is that change and skipping it is an error.

Three systems answer every case:
  plain      `git blame` (no flags)
  strong     `git blame -w -M -C -C` on the whole file, the strongest plain-git baseline
  strong_irf the same plus `--ignore-revs-file .git-blame-ignore-revs` when the repo has one
  tracelore  the Origin Finder (classifier + ignore-revs + move following), no LLM

No model and no network: the histories are generated, so the results are exact and repeatable
(commit dates are fixed, so the SHAs are too).

Splits: "dev" cases (the first 28) were written before the v2 classifier fix and motivated it.
"v2_heldout" cases (34) were written after v2 and never used to tune it; v3 was then built on
them, so for v3 they are dev cases too. "v3_heldout" cases were written and committed after v3,
before v3 was run on them, and are never used for tuning. Results are reported per split.
`finder_from_rev` runs the Origin Finder (origin.py and classifier.py) as it was at an older
commit (v1 is 26b922d, v2 is e94eec2), so versions can be compared on the same cases.
"""

from __future__ import annotations

import importlib.util
import math
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tracelore.evaluation.origin_check import plain_blame_sha
from tracelore.git_engine import origin as origin_module
from tracelore.git_engine.git import GitError, parse_line_porcelain, run_git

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
    "dev": "Dev cases (written before v2; v1 and v2 were tuned on these)",
    "v2_heldout": "v2 held-out cases (written after v2, never used to tune it; v3 was tuned on "
                  "these)",
    "v3_heldout": "v3 held-out cases (written after v3; never used for tuning)",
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
    tracelore_s: float = 0.0          # Origin Finder wall time for this case (repo already built)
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


# -- held-out cases (written after the v2 classifier fix in ebac955; never used for tuning) ----

PY2 = '''import os
import sys

MAX_SIZE = 0x100000
ALLOWED = ["json", "yaml", "toml"]
VERSION = "1.2.0"


class Loader:
    def __init__(self, root, strict=False):
        self.root = root
        self.strict = strict

    def load(self, name):
        path = os.path.join(self.root, name)
        if os.path.getsize(path) > MAX_SIZE and not self.strict:
            raise ValueError("file too large: " + name)
        with open(path, encoding="utf-8") as f:
            return f.read()

    def names(self):
        return sorted(os.listdir(self.root))
'''

UTIL2 = '''def slugify(title):
    words = title.lower().split()
    return "-".join(w for w in words if w.isalnum())


def truncate(text, width):
    if len(text) <= width:
        return text
    return text[: width - 3] + "..."
'''

JS2 = """import { readFile } from 'fs/promises'

const LIMIT = 1000000

export async function loadJson(path) {
  const text = await readFile(path, 'utf8')
  if (text.length > LIMIT) throw new Error('too big: ' + path)
  return JSON.parse(text)
}
"""

JS2_PRETTIER = """import { readFile } from "fs/promises";

const LIMIT = 1000000;

export async function loadJson(path) {
  const text = await readFile(path, "utf8");
  if (text.length > LIMIT) throw new Error("too big: " + path);
  return JSON.parse(text);
}
"""

TS2 = """export function clamp(value: number, low: number, high: number): number {
  if (value < low) {
    return low
  }
  return Math.min(value, high)
}

export const DEFAULTS = {
  retries: 3,
  timeoutMs: 5000
}
"""

GO2 = """package cache

import "time"

const ttl = 5 * time.Minute

type Entry struct {
\tKey   string
\tValue []byte
\tSaved time.Time
}

func Expired(e Entry, now time.Time) bool {
\treturn now.Sub(e.Saved) > ttl
}
"""

LONG_LIST = ('ALLOWED = ["json", "yaml", "toml", "ini", "xml", "csv", "properties", "env", '
             '"conf"]')
LONG_LIST_SPLIT = ("ALLOWED = [\n" + "".join(
    f'    "{x}",\n' for x in ["json", "yaml", "toml", "ini", "xml", "csv", "properties", "env",
                             "conf", "cfg"]) + "]")


def _base2(r: SynthRepo, files: dict[str, str] | None = None,
           message: str = "Add the file loader") -> str:
    r.commit({"README.md": "# loader\n"}, "Initial commit")
    return r.commit(files or {"loader.py": PY2, "util.py": UTIL2}, message)


def h_ts_semicolons_bot(r: SynthRepo):
    gold = _base2(r, {"clamp.ts": TS2}, "Add clamp")
    semis = (TS2.replace("return low\n", "return low;\n")
             .replace("Math.min(value, high)\n", "Math.min(value, high);\n")
             .replace("5000\n}\n", "5000\n};\n"))
    r.commit({"clamp.ts": semis}, "chore: autofix",
             author="github-actions[bot] <bot@example.com>")
    return "clamp.ts", "return Math.min(value, high);", gold


def h_tsx_trailing_comma(r: SynthRepo):
    gold = _base2(r, {"limits.tsx": TS2}, "Add limits")
    r.commit({"limits.tsx": _sub(TS2, "timeoutMs: 5000\n", "timeoutMs: 5000,\n")},
             "Run prettier --write")
    return "limits.tsx", "timeoutMs: 5000,", gold


def h_black_explode_list(r: SynthRepo):
    long = _sub(PY2, 'ALLOWED = ["json", "yaml", "toml"]', LONG_LIST[:-1] + ', "cfg"]')
    gold = _base2(r, {"loader.py": long})
    r.commit({"loader.py": _sub(long, LONG_LIST[:-1] + ', "cfg"]', LONG_LIST_SPLIT)},
             "Format with black")
    return "loader.py", '    "toml",', gold


def h_isort(r: SynthRepo):
    gold = _base2(r, {"loader.py": _sub(PY2, "import os\nimport sys\n", "import sys\nimport os\n")})
    r.commit({"loader.py": PY2}, "Sort imports with isort")
    return "loader.py", "import sys", gold


def h_gofmt_align(r: SynthRepo):
    unaligned = _sub(GO2, "\tKey   string\n", "\tKey string\n")
    gold = _base2(r, {"cache.go": unaligned}, "Add cache entries")
    r.commit({"cache.go": GO2}, "gofmt")
    return "cache.go", "Key   string", gold


def h_redundant_parens(r: SynthRepo):
    gold = _base2(r, {"loader.py": _sub(PY2, "return f.read()", "return (f.read())")})
    r.commit({"loader.py": PY2}, "ruff format")
    return "loader.py", "return f.read()", gold


def h_implicit_concat(r: SynthRepo):
    gold = _base2(r, {"loader.py": _sub(PY2, '"file too large: "', '"file too " "large: "')})
    r.commit({"loader.py": PY2}, "Merge split string literal")
    return "loader.py", "file too large", gold


def h_hex_case(r: SynthRepo):
    gold = _base2(r, {"loader.py": _sub(PY2, "0x100000", "0X100000")})
    r.commit({"loader.py": PY2}, "ruff format")
    return "loader.py", "MAX_SIZE = 0x100000", gold


def h_crlf(r: SynthRepo):
    gold = _base2(r, {"loader.py": PY2.replace("\n", "\r\n")})
    r.commit({"loader.py": PY2}, "Normalize line endings")
    return "loader.py", "path = os.path.join(self.root, name)", gold


def h_tabs_to_spaces(r: SynthRepo):
    tabs = "\n".join("\t" * ((len(ln) - len(ln.lstrip(" "))) // 4) + ln.lstrip(" ")
                     for ln in PY2.split("\n"))
    gold = _base2(r, {"loader.py": tabs})
    r.commit({"loader.py": PY2}, "Convert tabs to spaces")
    return "loader.py", "self.strict = strict", gold


def h_prettier_quotes_semis(r: SynthRepo):
    gold = _base2(r, {"load.js": JS2}, "Add loadJson")
    r.commit({"load.js": JS2_PRETTIER}, "Apply prettier")
    return "load.js", 'const text = await readFile(path, "utf8");', gold


def h_black_split_condition(r: SynthRepo):
    one = "        if os.path.getsize(path) > MAX_SIZE and not self.strict:\n"
    long = _sub(PY2, one, '        if os.path.getsize(path) > MAX_SIZE and not self.strict and '
                          'not name.startswith("_"):\n')
    gold = _base2(r, {"loader.py": long})
    split = ("        if (\n            os.path.getsize(path) > MAX_SIZE\n"
             "            and not self.strict\n            and not name.startswith(\"_\")\n"
             "        ):\n")
    r.commit({"loader.py": _sub(PY2, one, split)}, "Format with black")
    return "loader.py", "and not self.strict", gold


def h_stacked_three(r: SynthRepo):
    gold = _base2(r)
    quoted = _sub(PY2, '"file too large: "', "'file too large: '")
    r.commit({"loader.py": quoted}, "Use single quotes")
    r.mv("loader.py", "config/loader.py", "Move loader into the config package")
    r.commit({"config/loader.py": _sub(quoted, "+ name)\n", "+ name)  \n")}, "Tidy")
    return "config/loader.py", "file too large", gold


def h_ignore_revs_two(r: SynthRepo):
    gold = _base2(r)
    quoted = _sub(PY2, '"file too large: "', "'file too large: '")
    a = r.commit({"loader.py": quoted}, "Bulk cleanup")
    split = _sub(quoted, "            raise ValueError('file too large: ' + name)\n",
                 "            raise ValueError(\n                'file too large: ' + name\n"
                 "            )\n")
    b = r.commit({"loader.py": split}, "Bulk cleanup, part 2")
    r.commit({".git-blame-ignore-revs": f"# bulk cleanup\n{a}\n{b}\n"},
             "Ignore bulk cleanup commits")
    return "loader.py", "file too large", gold


def h_move_to_package(r: SynthRepo):
    gold = _base2(r)
    slug, _, rest = UTIL2.partition("\n\n\n")
    r.commit({"util.py": rest, "text/__init__.py": "", "text/slug.py": slug + "\n"},
             "Move slugify into the text package")
    return "text/slug.py", 'return "-".join(w for w in words if w.isalnum())', gold


def h_rename_dir(r: SynthRepo):
    gold = _base2(r, {"src/app/loader.py": PY2, "src/app/util.py": UTIL2})
    r.git("mv", "src", "lib")
    r._commit("Rename src to lib", "Dev One <dev@example.com>")
    return "lib/app/loader.py", 'with open(path, encoding="utf-8") as f:', gold


def h_copy_then_delete(r: SynthRepo):
    gold = _base2(r)
    r.commit({"pkg/__init__.py": "", "pkg/loader.py": PY2}, "Copy loader into pkg")
    r.commit({"loader.py": None}, "Remove the old loader")
    return "pkg/loader.py", "path = os.path.join(self.root, name)", gold


def h_split_constants(r: SynthRepo):
    gold = _base2(r)
    consts = 'MAX_SIZE = 0x100000\nALLOWED = ["json", "yaml", "toml"]\nVERSION = "1.2.0"\n'
    r.commit({"constants.py": consts,
              "loader.py": _sub(PY2, consts, "from constants import ALLOWED, MAX_SIZE, VERSION\n")},
             "Split constants out of loader")
    return "constants.py", 'ALLOWED = ["json", "yaml", "toml"]', gold


JS_HELPER = """export function formatBytes(n) {
  const units = ['B', 'KB', 'MB', 'GB']
  let i = 0
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024
    i++
  }
  const rounded = Math.round(n * 10) / 10
  return rounded + ' ' + units[i]
}
"""


def h_move_within_file_js(r: SynthRepo):
    gold = _base2(r, {"load.js": JS2}, "Add loadJson")
    r.commit({"load.js": JS2 + "\n" + JS_HELPER}, "Add formatBytes")
    head, _, fn = JS2.partition("export async function")
    r.commit({"load.js": head + JS_HELPER + "\nexport async function" + fn}, "Put helpers first")
    return "load.js", "return JSON.parse(text)", gold


EXTRA_METHODS = '''

    def exists(self, name):
        return os.path.exists(os.path.join(self.root, name))

    def size(self, name):
        return os.path.getsize(os.path.join(self.root, name))

    def load_all(self):
        return {name: self.load(name) for name in self.names()}

    def clear_cache(self):
        self._cache = {}

    def cached(self, name):
        if name not in self._cache:
            self._cache[name] = self.load(name)
        return self._cache[name]
'''


def h_rename_heavy_edit(r: SynthRepo):
    gold = _base2(r)
    edited = ('"""Load configuration files from a directory, with a small cache."""\n\n'
              + _sub(PY2, "        self.strict = strict\n",
                     "        self.strict = strict\n        self._cache = {}\n")
              + EXTRA_METHODS)
    r.mv("loader.py", "file_loader.py", "Rename loader and add caching",
         edits={"file_loader.py": edited})
    return "file_loader.py", 'with open(path, encoding="utf-8") as f:', gold


def h_wrap_in_try(r: SynthRepo):
    gold = _base2(r)
    r.commit({"loader.py": _sub(PY2, "            return f.read()\n",
                                "            try:\n                return f.read()\n"
                                "            except UnicodeDecodeError:\n"
                                "                return None\n")},
             "Return None for binary files")
    return "loader.py", "return f.read()", gold


def h_wrap_in_with(r: SynthRepo):
    gold = _base2(r)
    r.commit({"loader.py": _sub(PY2, "        return sorted(os.listdir(self.root))\n",
                                "        with self.lock:\n"
                                "            return sorted(os.listdir(self.root))\n")},
             "Lock directory listing")
    return "loader.py", "return sorted(os.listdir(self.root))", gold


def h_into_class(r: SynthRepo):
    fn = '\n\ndef is_allowed(name):\n    return name.rsplit(".", 1)[-1] in ALLOWED\n'
    gold = _base2(r, {"loader.py": PY2 + fn})
    method = ('\n    @staticmethod\n    def is_allowed(name):\n'
              '        return name.rsplit(".", 1)[-1] in ALLOWED\n')
    r.commit({"loader.py": PY2 + method}, "Make is_allowed a static method")
    return "loader.py", 'return name.rsplit(".", 1)[-1] in ALLOWED', gold


def h_js_wrap_in_if(r: SynthRepo):
    gold = _base2(r, {"load.js": JS2}, "Add loadJson")
    r.commit({"load.js": _sub(JS2, "  return JSON.parse(text)\n",
                              "  if (text) {\n    return JSON.parse(text)\n  }\n  return null\n")},
             "Handle empty files")
    return "load.js", "return JSON.parse(text)", gold


def hk_js_operator_in_prettier(r: SynthRepo):
    _base2(r, {"load.js": JS2}, "Add loadJson")
    gold = r.commit({"load.js": _sub(JS2_PRETTIER, "text.length > LIMIT", "text.length >= LIMIT")},
                    "Run prettier")
    return "load.js", "text.length >= LIMIT", gold


def hk_return_tuple(r: SynthRepo):
    _base2(r)
    gold = r.commit({"loader.py": _sub(PY2, "sorted(os.listdir(self.root))\n",
                                       "sorted(os.listdir(self.root)),\n")}, "Format code")
    return "loader.py", "sorted(os.listdir(self.root)),", gold


def hk_black_default_arg(r: SynthRepo):
    _base2(r)
    gold = r.commit({"loader.py": _sub(PY2, "    def __init__(self, root, strict=False):\n",
                                       "    def __init__(\n        self,\n        root,\n"
                                       "        strict=True,\n    ):\n")},
                    "Format with black")
    return "loader.py", "strict=True,", gold


def hk_ts_value_style(r: SynthRepo):
    _base2(r, {"clamp.ts": TS2}, "Add clamp")
    gold = r.commit({"clamp.ts": _sub(TS2, "timeoutMs: 5000", "timeoutMs: 10000")},
                    "style: tidy defaults")
    return "clamp.ts", "timeoutMs: 10000", gold


def hk_go_constant(r: SynthRepo):
    _base2(r, {"cache.go": GO2}, "Add cache entries")
    gold = r.commit({"cache.go": _sub(GO2, "5 * time.Minute", "10 * time.Minute")}, "gofmt")
    return "cache.go", "const ttl = 10", gold


def hk_bot_version_bump(r: SynthRepo):
    _base2(r)
    gold = r.commit({"loader.py": _sub(PY2, 'VERSION = "1.2.0"', 'VERSION = "1.3.0"')},
                    "Bump version to 1.3.0", author="dependabot[bot] <bot@example.com>")
    return "loader.py", 'VERSION = "1.3.0"', gold


def hk_comment_out(r: SynthRepo):
    _base2(r)
    gold = r.commit({"loader.py": _sub(
        PY2,
        '        if os.path.getsize(path) > MAX_SIZE and not self.strict:\n'
        '            raise ValueError("file too large: " + name)\n',
        '        # if os.path.getsize(path) > MAX_SIZE and not self.strict:\n'
        '        #     raise ValueError("file too large: " + name)\n')}, "Clean up")
    return "loader.py", "file too large", gold


STATS = '''def total(items):
    count = 0
    for item in items:
        if item.ok:
            log(item)
            count += 1
    return count


def log(item):
    print(item)
'''


def hk_dedent_format_msg(r: SynthRepo):
    _base2(r, {"stats.py": STATS}, "Add total")
    gold = r.commit({"stats.py": _sub(STATS, "            count += 1\n", "        count += 1\n")},
                    "Reformat")
    return "stats.py", "count += 1", gold


def hk_negation(r: SynthRepo):
    _base2(r)
    gold = r.commit({"loader.py": _sub(PY2, "and not self.strict", "and self.strict")},
                    "Fix strict check")
    return "loader.py", "and self.strict", gold


def hk_change_then_black(r: SynthRepo):
    start = _sub(PY2, 'ALLOWED = ["json", "yaml", "toml"]', LONG_LIST)
    _base2(r, {"loader.py": start})
    added = _sub(start, LONG_LIST, LONG_LIST[:-1] + ', "cfg"]')
    gold = r.commit({"loader.py": added}, "Allow .cfg files")
    r.commit({"loader.py": _sub(added, LONG_LIST[:-1] + ', "cfg"]', LONG_LIST_SPLIT)},
             "Format with black")
    return "loader.py", '    "cfg",', gold


def _h(id_: str, category: str, description: str, build) -> Case:
    return Case(id_, category, description, build, split="v2_heldout")


CASES += [
    _h("ts_semicolons_bot", "cosmetic", "github-actions[bot] adds semicolons to TypeScript",
       h_ts_semicolons_bot),
    _h("tsx_trailing_comma", "cosmetic",
       "prettier adds a trailing comma to an object literal in a .tsx file", h_tsx_trailing_comma),
    _h("black_explode_list", "cosmetic",
       "black explodes a long list into one item per line", h_black_explode_list),
    _h("isort", "cosmetic", "isort swaps two imports", h_isort),
    _h("gofmt_align", "cosmetic", "gofmt aligns struct fields (Go)", h_gofmt_align),
    _h("redundant_parens", "cosmetic", "ruff format removes redundant parentheses",
       h_redundant_parens),
    _h("implicit_concat", "cosmetic", "Two adjacent string literals merged into one",
       h_implicit_concat),
    _h("hex_case", "cosmetic", "ruff format lowercases a hex literal (0X -> 0x)", h_hex_case),
    _h("crlf_to_lf", "cosmetic", "CRLF line endings normalized to LF", h_crlf),
    _h("tabs_to_spaces", "cosmetic", "Python tabs converted to spaces", h_tabs_to_spaces),
    _h("prettier_quotes_semis", "cosmetic",
       "prettier changes quotes and adds semicolons in one commit", h_prettier_quotes_semis),
    _h("black_split_condition", "cosmetic",
       "black wraps a long if-condition in parentheses over lines", h_black_split_condition),
    _h("stacked_three", "cosmetic", "Quotes, then a move into a package, then trailing spaces",
       h_stacked_three),
    _h("ignore_revs_two", "cosmetic",
       "Two cleanup commits (quotes, then a split), both in .git-blame-ignore-revs",
       h_ignore_revs_two),
    _h("move_to_package", "move", "Function moved into a new package module",
       h_move_to_package),
    _h("rename_dir", "move", "Directory renamed (src -> lib)", h_rename_dir),
    _h("copy_then_delete", "move", "File copied in one commit, original deleted in the next",
       h_copy_then_delete),
    _h("split_constants", "move", "Constants split out into their own module",
       h_split_constants),
    _h("move_within_file_js", "move", "JavaScript function moved below a longer helper",
       h_move_within_file_js),
    _h("rename_heavy_edit", "move",
       "File renamed and heavily edited (too different for git's rename detection)",
       h_rename_heavy_edit),
    _h("wrap_in_try", "block_change", "Line re-indented into a new try block", h_wrap_in_try),
    _h("wrap_in_with", "block_change", "Line re-indented into a new with block",
       h_wrap_in_with),
    _h("into_class", "block_change",
       "Module function moved into a class as a static method (re-indented)", h_into_class),
    _h("js_wrap_in_if", "block_change", "JavaScript line wrapped in a new if block",
       h_js_wrap_in_if),
    _h("js_operator_in_prettier", "control",
       "prettier commit also changes > to >= on the line", hk_js_operator_in_prettier),
    _h("return_tuple", "control",
       "Trailing comma makes a return value a tuple, commit titled 'Format code'",
       hk_return_tuple),
    _h("black_default_arg", "control",
       "black-style split of a signature that also flips a default (False -> True)",
       hk_black_default_arg),
    _h("ts_value_style", "control", "TypeScript default 5000 -> 10000, commit titled 'style:'",
       hk_ts_value_style),
    _h("go_constant", "control", "Go constant 5 -> 10 minutes, commit titled 'gofmt'",
       hk_go_constant),
    _h("bot_version_bump", "control", "dependabot[bot] bumps a version string",
       hk_bot_version_bump),
    _h("comment_out", "control", "A check commented out, commit titled 'Clean up'",
       hk_comment_out),
    _h("dedent_format_msg", "control",
       "A line dedented out of an if block (counts every item), commit titled 'Reformat'",
       hk_dedent_format_msg),
    _h("negation", "control", "'and not self.strict' -> 'and self.strict'", hk_negation),
    _h("change_then_black", "control",
       "An item added to a long list, later exploded by black: the addition is the answer",
       hk_change_then_black),
]


# -- v3 held-out cases (written and committed after Origin Finder v3 in 8a0d921, before v3 was
# run on them; never used for tuning) -----------------------------------------------------------

PY3 = '''import json
import logging
import re

from decimal import Decimal

TAX_RATE = Decimal("0.0825")
SKU_PATTERN = re.compile(r"^[A-Z]{3}-\\d{4}$")
DISCOUNTS = {"WELCOME10": 10, "VIP": 20}
log = logging.getLogger(__name__)


def subtotal(lines):
    \'\'\'Sum the price of every non-gift line.\'\'\'
    total = Decimal(0)
    for line in lines:
        if line.get("gift"):
            continue
        total += Decimal(line["price"]) * line["qty"]
    return total


def tax(amount, exempt=False):
    if exempt:
        return Decimal(0)
    return (amount * TAX_RATE).quantize(Decimal("0.01"))


def valid_sku(sku):
    return bool(SKU_PATTERN.match(sku))


def apply_discounts(lines, codes):
    applied = []
    for code in codes:
        if code in DISCOUNTS:
            applied.append(code)
            log.info("discount %s applied", code)
    return applied


def dump(order):
    return json.dumps(order, sort_keys=True, default=str)
'''

DESCRIBE_LONG = ('\n\ndef describe(order):\n    return "order " + str(order["id"]) + " for " + '
                 'order["customer"] + " totals " + str(subtotal(order["lines"]))\n')
DESCRIBE_BLACK = ('\n\ndef describe(order):\n    return (\n        "order "\n'
                  '        + str(order["id"])\n        + " for "\n        + order["customer"]\n'
                  '        + " totals "\n        + str(subtotal(order["lines"]))\n    )\n')
PAIR_LONG = ('\n\ndef load_pair(a, b):\n    with open(a, encoding="utf-8") as fa, open(b, '
             'encoding="utf-8") as fb, open(a + ".lock", "w") as lock:\n'
             '        lock.write("1")\n        return fa.read(), fb.read()\n')
PAIR_BLACK = ('\n\ndef load_pair(a, b):\n    with (\n        open(a, encoding="utf-8") as fa,\n'
              '        open(b, encoding="utf-8") as fb,\n        open(a + ".lock", "w") as lock,\n'
              '    ):\n        lock.write("1")\n        return fa.read(), fb.read()\n')
REPORT_ONE = ('\n\ndef report(order, total):\n    log.info("order %s: %d lines, total %s", '
              'order["id"], len(order["lines"]), total)\n')
REPORT_SPLIT = ('\n\ndef report(order, total):\n    log.info(\n'
                '        "order %s: %d lines, total %s",\n        order["id"],\n'
                '        len(order["lines"]),\n        total,\n    )\n')
CART = '''

class Cart:
    def __init__(self):
        self.lines = []

    def add(self, sku, price, qty=1):
        if not valid_sku(sku):
            raise ValueError(f"bad sku: {sku}")
        self.lines.append({"sku": sku, "price": price, "qty": qty})
'''
RECEIPT = '''

def receipt(order):
    rows = []
    for line in order["lines"]:
        name = line.get("name", line["sku"])
        price = Decimal(line["price"])
        rows.append(f"{name:<30}{line['qty']:>4} x {price:>8}")
    total = subtotal(order["lines"])
    rows.append("-" * 46)
    rows.append(f"{'Subtotal':<38}{total:>8}")
    rows.append(f"{'Tax':<38}{tax(total):>8}")
    rows.append(f"{'Total':<38}{total + tax(total):>8}")
    if order.get("note"):
        rows.append("")
        rows.append(order["note"])
    return "\\n".join(rows)
'''
FINALIZE = '''

def finalize(order):
    order["total"] = subtotal(order["lines"])
    order["lines"] = [x for x in order["lines"] if not x.get("gift")]
    return order
'''
CHECKOUT_SCRIPT = '''import sys

from orders import subtotal

lines = [{"price": "9.99", "qty": int(a)} for a in sys.argv[1:]]
print(subtotal(lines))
'''
CHECKOUT_MAIN = '''import sys

from orders import subtotal


def main():
    lines = [{"price": "9.99", "qty": int(a)} for a in sys.argv[1:]]
    print(subtotal(lines))


if __name__ == "__main__":
    main()
'''

JS3 = """const RATE = 0.0825

export const DEFAULTS = { currency: 'USD', locale: 'en-US', rounding: 2 }

export const withTax = amount => Math.round(amount * (1 + RATE) * 100) / 100

export function countPaid(lines) {
  return lines
    .filter(l => !l.gift)
    .length
}

export function total(lines) {
  return lines.filter(l => !l.gift).reduce((sum, l) => sum + l.price * l.qty, 0)
}
"""

TS3 = """export function parseAmount(text: string): number {
  const cleaned = text.replace(/[$,]/g, '')
  const value = Number.parseFloat(cleaned)
  if (Number.isNaN(value)) throw new Error(`not an amount: ${text}`)
  return Math.round(value * 100)
}

export function formatAmount(cents: number): string {
  const dollars = (cents / 100).toFixed(2)
  return `$${dollars.replace(/\\B(?=(\\d{3})+(?!\\d))/g, ',')}`
}
"""

GO3 = """package billing

import (
\t"strings"
\t"fmt"
)

func Label(name string, cents int) string {
\treturn fmt.Sprintf("%s: %d", strings.ToUpper(name), cents)
}

func Cents(dollars float64) int {
\trounded := int(dollars*100 + 0.5)
\tif rounded < 0 {
\t\treturn 0
\t}
\treturn rounded
}
"""

RS3 = """pub fn add(a:i32,b:i32)->i32{a+b}

pub fn clamp(v:i32,lo:i32,hi:i32)->i32{if v<lo{lo}else if v>hi{hi}else{v}}
"""
RS3_FMT = """pub fn add(a: i32, b: i32) -> i32 {
    a + b
}

pub fn clamp(v: i32, lo: i32, hi: i32) -> i32 {
    if v < lo {
        lo
    } else if v > hi {
        hi
    } else {
        v
    }
}
"""

YAML3 = """name: ci
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: make test
"""


def _y4(text: str) -> str:
    """The same YAML with 4-space instead of 2-space indentation."""
    return "\n".join(" " * (2 * (len(ln) - len(ln.lstrip(" ")))) + ln.lstrip(" ")
                     for ln in text.split("\n"))


def _base3(r: SynthRepo, files: dict[str, str] | None = None,
           message: str = "Add order totals") -> str:
    r.commit({"README.md": "# shop\n"}, "Initial commit")
    return r.commit(files or {"orders.py": PY3}, message)


def _imports(first: str) -> str:
    return _sub(PY3, "import json\nimport logging\nimport re\n", first)


# cosmetic


def v_isort_reorder(r: SynthRepo):
    gold = _base3(r, {"orders.py": _imports("import re\nimport json\nimport logging\n")})
    r.commit({"orders.py": PY3}, "Run isort")
    return "orders.py", "import logging", gold


def v_isort_merge(r: SynthRepo):
    two = "from decimal import Decimal\nfrom decimal import ROUND_HALF_UP\n"
    gold = _base3(r, {"orders.py": _sub(PY3, "from decimal import Decimal\n", two)})
    r.commit({"orders.py": _sub(PY3, "from decimal import Decimal\n",
                                "from decimal import ROUND_HALF_UP, Decimal\n")}, "isort")
    return "orders.py", "from decimal import ROUND_HALF_UP, Decimal", gold


def v_isort_section(r: SynthRepo):
    mixed = _imports("import json\nimport requests\nimport logging\nimport re\n")
    gold = _base3(r, {"orders.py": mixed})
    r.commit({"orders.py": _sub(PY3, "from decimal import Decimal\n",
                                "from decimal import Decimal\n\nimport requests\n")},
             "Sort imports into sections")
    return "orders.py", "import requests", gold


def v_isort_split_combined(r: SynthRepo):
    gold = _base3(r, {"orders.py": _imports("import json, logging, re\n")})
    r.commit({"orders.py": PY3}, "isort: one import per line")
    return "orders.py", "import re", gold


def v_black_parens_return(r: SynthRepo):
    gold = _base3(r, {"orders.py": PY3 + DESCRIBE_LONG})
    r.commit({"orders.py": PY3 + DESCRIBE_BLACK}, "Format with black")
    return "orders.py", '+ order["customer"]', gold


def v_black_parens_with(r: SynthRepo):
    gold = _base3(r, {"orders.py": PY3 + PAIR_LONG})
    r.commit({"orders.py": PY3 + PAIR_BLACK}, "black --target-version py310")
    return "orders.py", 'open(b, encoding="utf-8") as fb,', gold


def v_magic_trailing_comma(r: SynthRepo):
    gold = _base3(r, {"orders.py": PY3 + REPORT_ONE})
    r.commit({"orders.py": PY3 + REPORT_SPLIT}, "ruff format")
    return "orders.py", 'len(order["lines"]),', gold


def v_docstring_quotes(r: SynthRepo):
    gold = _base3(r)
    r.commit({"orders.py": _sub(PY3, "\'\'\'Sum the price of every non-gift line.\'\'\'",
                                '"""Sum the price of every non-gift line."""')},
             "Use double-quoted docstrings")
    return "orders.py", "Sum the price of every non-gift line.", gold


def v_prettier_arrow_parens(r: SynthRepo):
    gold = _base3(r, {"cart.js": JS3}, "Add cart helpers")
    r.commit({"cart.js": JS3.replace("amount =>", "(amount) =>").replace("l =>", "(l) =>")},
             "Upgrade prettier to 2.x")
    return "cart.js", "export const withTax = (amount) =>", gold


def v_prettier_object_wrap(r: SynthRepo):
    gold = _base3(r, {"cart.js": JS3}, "Add cart helpers")
    r.commit({"cart.js": _sub(JS3, "{ currency: 'USD', locale: 'en-US', rounding: 2 }",
                              "{\n  currency: 'USD',\n  locale: 'en-US',\n  rounding: 2,\n}")},
             "Run prettier")
    return "cart.js", "locale: 'en-US',", gold


def v_prettier_join(r: SynthRepo):
    gold = _base3(r, {"cart.js": JS3}, "Add cart helpers")
    r.commit({"cart.js": _sub(JS3, "  return lines\n    .filter(l => !l.gift)\n    .length\n",
                              "  return lines.filter(l => !l.gift).length\n")}, "prettier")
    return "cart.js", "return lines.filter(l => !l.gift).length", gold


def v_gofmt_imports(r: SynthRepo):
    gold = _base3(r, {"billing.go": GO3}, "Add billing labels")
    r.commit({"billing.go": _sub(GO3, '\t"strings"\n\t"fmt"\n', '\t"fmt"\n\t"strings"\n')},
             "gofmt")
    return "billing.go", '\t"strings"', gold


def v_rustfmt(r: SynthRepo):
    gold = _base3(r, {"math.rs": RS3}, "Add add and clamp")
    r.commit({"math.rs": RS3_FMT}, "cargo fmt")
    return "math.rs", "} else if v > hi {", gold


def v_yaml_reindent(r: SynthRepo):
    gold = _base3(r, {"ci.yml": YAML3}, "Add CI")
    r.commit({"ci.yml": _y4(YAML3)}, "Format YAML with prettier")
    return "ci.yml", "- run: make test", gold


def v_rename_then_bot_ws(r: SynthRepo):
    gold = _base3(r, {"orders.py": _sub(PY3, 'TAX_RATE = Decimal("0.0825")\n',
                                        'TAX_RATE = Decimal("0.0825")   \n')})
    r.mv("orders.py", "shop/orders.py", "Move orders into the shop package")
    r.commit({"shop/orders.py": PY3}, "Strip trailing whitespace",
             author="pre-commit-ci[bot] <bot@example.com>")
    return "shop/orders.py", "TAX_RATE = Decimal(", gold


# moves


def v_function_to_new_module(r: SynthRepo):
    gold = _base3(r)
    fn = "\n\ndef valid_sku(sku):\n    return bool(SKU_PATTERN.match(sku))\n"
    r.commit({"orders.py": _sub(PY3, fn, "").replace("import re\n", "import re\n\nfrom skus "
                                                     "import valid_sku\n", 1),
              "skus.py": "import re\n\nSKU_PATTERN = re.compile(r\"^[A-Z]{3}-\\d{4}$\")\n" + fn},
             "Move SKU validation into its own module")
    return "skus.py", "return bool(SKU_PATTERN.match(sku))", gold


def v_class_within_file(r: SynthRepo):
    gold = _base3(r, {"orders.py": PY3 + CART})
    r.commit({"orders.py": PY3 + CART + RECEIPT}, "Add receipts")
    r.commit({"orders.py": PY3 + RECEIPT + CART}, "Put Cart at the end of the module")
    return "orders.py", 'raise ValueError(f"bad sku: {sku}")', gold


def v_ts_function_across_files(r: SynthRepo):
    gold = _base3(r, {"money.ts": TS3}, "Add amount parsing")
    parse, _, fmt = TS3.partition("\nexport function formatAmount")
    r.commit({"money.ts": parse, "format.ts": "export function formatAmount" + fmt},
             "Split formatting out of money.ts")
    return "format.ts", "const dollars = (cents / 100).toFixed(2)", gold


def v_rename_then_move_within(r: SynthRepo):
    gold = _base3(r, {"money.ts": TS3}, "Add amount parsing")
    r.mv("money.ts", "amount.ts", "Rename money.ts to amount.ts")
    parse, _, fmt = TS3.partition("\nexport function formatAmount")
    r.commit({"amount.ts": "export function formatAmount" + fmt + "\n" + parse},
             "Order functions alphabetically")
    return "amount.ts", "const cleaned = text.replace(", gold


def v_copy_then_delete_js(r: SynthRepo):
    gold = _base3(r, {"cart.js": JS3}, "Add cart helpers")
    r.commit({"src/cart.js": JS3}, "Copy cart helpers into src")
    r.commit({"cart.js": None}, "Remove the old cart helpers")
    return "src/cart.js", "reduce((sum, l) => sum + l.price * l.qty, 0)", gold


def v_small_function_moved(r: SynthRepo):
    fn = "\n\ndef cents(x):\n    return int(x * 100)\n"
    gold = _base3(r, {"orders.py": PY3 + fn})
    r.commit({"orders.py": PY3, "units.py": fn.lstrip("\n")}, "Move cents() to units")
    return "units.py", "return int(x * 100)", gold


def v_copy_then_delete_function(r: SynthRepo):
    gold = _base3(r)
    fn = "\n\ndef valid_sku(sku):\n    return bool(SKU_PATTERN.match(sku))\n"
    r.commit({"skus.py": "import re\n\nSKU_PATTERN = re.compile(r\"^[A-Z]{3}-\\d{4}$\")\n" + fn},
             "Add skus module")
    r.commit({"orders.py": _sub(PY3, fn, "")}, "Drop the old valid_sku")
    return "skus.py", "return bool(SKU_PATTERN.match(sku))", gold


def v_go_func_across_files(r: SynthRepo):
    gold = _base3(r, {"billing.go": GO3}, "Add billing labels")
    head, _, fn = GO3.partition("\nfunc Cents")
    r.commit({"billing.go": head, "units.go": "package billing\n\nfunc Cents" + fn},
             "Move Cents to units.go")
    return "units.go", "rounded := int(dollars*100 + 0.5)", gold


# block changes


def v_wrap_if_else(r: SynthRepo):
    gold = _base3(r)
    r.commit({"orders.py": _sub(PY3, "    return bool(SKU_PATTERN.match(sku))\n",
                                "    if isinstance(sku, str):\n"
                                "        return bool(SKU_PATTERN.match(sku))\n"
                                "    else:\n        raise TypeError(sku)\n")},
             "Reject non-string SKUs")
    return "orders.py", "return bool(SKU_PATTERN.match(sku))", gold


def v_wrap_in_localcontext(r: SynthRepo):
    gold = _base3(r)
    r.commit({"orders.py": _sub(_sub(PY3, "from decimal import Decimal\n",
                                     "from decimal import Decimal, localcontext\n"),
                                '        total += Decimal(line["price"]) * line["qty"]\n',
                                "        with localcontext() as ctx:\n"
                                "            ctx.prec = 12\n"
                                '            total += Decimal(line["price"]) * line["qty"]\n')},
             "Use 12 digits of precision for line totals")
    return "orders.py", 'total += Decimal(line["price"])', gold


def v_ts_wrap_in_try(r: SynthRepo):
    gold = _base3(r, {"money.ts": TS3}, "Add amount parsing")
    r.commit({"money.ts": _sub(TS3, "  return Math.round(value * 100)\n",
                               "  try {\n    return Math.round(value * 100)\n"
                               "  } catch (err) {\n    return 0\n  }\n")},
             "Never throw from parseAmount rounding")
    return "money.ts", "return Math.round(value * 100)", gold


def v_wrap_in_main(r: SynthRepo):
    gold = _base3(r, {"orders.py": PY3, "checkout.py": CHECKOUT_SCRIPT})
    r.commit({"checkout.py": CHECKOUT_MAIN}, "Add a main() to checkout")
    return "checkout.py", "print(subtotal(lines))", gold


# controls


def vk_dedent_reformat(r: SynthRepo):
    _base3(r)
    gold = r.commit({"orders.py": _sub(PY3, '            log.info("discount %s applied", code)\n',
                                       '        log.info("discount %s applied", code)\n')},
                    "Reformat")
    return "orders.py", 'log.info("discount %s applied", code)', gold


def vk_indent_into_loop_reformat(r: SynthRepo):
    _base3(r)
    gold = r.commit({"orders.py": _sub(PY3, "            log.info(\"discount %s applied\", code)\n"
                                       "    return applied\n",
                                       "            log.info(\"discount %s applied\", code)\n"
                                       "        return applied\n")},
                    "Reformat discounts")
    return "orders.py", "return applied", gold


def vk_isort_swaps_module(r: SynthRepo):
    _base3(r)
    swapped = _imports("import logging\nimport re\nimport simplejson as json\n")
    gold = r.commit({"orders.py": swapped}, "Sort imports")
    return "orders.py", "import simplejson as json", gold


def vk_black_parens_operator(r: SynthRepo):
    long = ('\n\ndef eligible(order):\n    return order["total"] > 50 and order["country"] '
            'in ("US", "CA") and not order.get("po_box")\n')
    split = ('\n\ndef eligible(order):\n    return (\n        order["total"] >= 50\n'
             '        and order["country"] in ("US", "CA")\n'
             '        and not order.get("po_box")\n    )\n')
    _base3(r, {"orders.py": PY3 + long})
    gold = r.commit({"orders.py": PY3 + split}, "Format with black")
    return "orders.py", 'order["total"] >= 50', gold


def vk_prettier_string_change(r: SynthRepo):
    _base3(r, {"cart.js": JS3}, "Add cart helpers")
    gold = r.commit({"cart.js": _sub(JS3, "{ currency: 'USD', locale: 'en-US', rounding: 2 }",
                                     '{ currency: "EUR", locale: "en-US", rounding: 2 };')},
                    "Run prettier")
    return "cart.js", 'currency: "EUR"', gold


def vk_move_and_change(r: SynthRepo):
    _base3(r, {"money.ts": TS3}, "Add amount parsing")
    parse, _, fmt = TS3.partition("\nexport function formatAmount")
    gold = r.commit({"money.ts": parse,
                     "format.ts": "export function formatAmount" + _sub(fmt, "toFixed(2)",
                                                                        "toFixed(0)")},
                    "Move formatAmount to format.ts")
    return "format.ts", "toFixed(0)", gold


def vk_cargo_fmt_value(r: SynthRepo):
    _base3(r, {"math.rs": RS3}, "Add add and clamp")
    gold = r.commit({"math.rs": _sub(RS3_FMT, "    a + b\n", "    a.saturating_add(b)\n")},
                    "cargo fmt")
    return "math.rs", "a.saturating_add(b)", gold


def vk_swap_statements(r: SynthRepo):
    _base3(r, {"orders.py": PY3 + FINALIZE})
    total = '    order["total"] = subtotal(order["lines"])\n'
    paid = '    order["lines"] = [x for x in order["lines"] if not x.get("gift")]\n'
    swapped = _sub(FINALIZE, total + paid, paid + total)
    gold = r.commit({"orders.py": PY3 + swapped}, "Tidy finalize")
    return "orders.py", 'order["total"] = subtotal(order["lines"])', gold


def vk_yaml_value_in_format(r: SynthRepo):
    _base3(r, {"ci.yml": YAML3}, "Add CI")
    gold = r.commit({"ci.yml": _y4(_sub(YAML3, "make test\n", "make test-all\n"))},
                    "Format YAML with prettier")
    return "ci.yml", "- run: make test-all", gold


def vk_renovate_pin(r: SynthRepo):
    _base3(r, {"orders.py": PY3, "requirements.txt": "requests==2.31.0\nsimplejson==3.19.2\n"})
    gold = r.commit({"requirements.txt": "requests==2.32.3\nsimplejson==3.19.2\n"},
                    "chore(deps): update dependency requests to v2.32.3",
                    author="renovate[bot] <bot@example.com>")
    return "requirements.txt", "requests==", gold


def vk_decimal_places(r: SynthRepo):
    _base3(r)
    gold = r.commit({"orders.py": _sub(PY3, 'quantize(Decimal("0.01"))',
                                       'quantize(Decimal("0.1"))')}, "style: tidy tax rounding")
    return "orders.py", "quantize(", gold


def _v3(id_: str, category: str, description: str, build) -> Case:
    return Case(id_, category, description, build, split="v3_heldout")


CASES += [
    _v3("isort_reorder", "cosmetic", "isort reorders three plain imports", v_isort_reorder),
    _v3("isort_merge", "cosmetic", "isort merges two from-imports of one module into one line",
        v_isort_merge),
    _v3("isort_section", "cosmetic",
        "isort moves a third-party import into its own section", v_isort_section),
    _v3("isort_split_combined", "cosmetic",
        "isort splits `import json, logging, re` into one import per line",
        v_isort_split_combined),
    _v3("black_parens_return", "cosmetic",
        "black wraps a long return expression in parentheses over lines", v_black_parens_return),
    _v3("black_parens_with", "cosmetic",
        "black wraps a long with statement's context managers in parentheses",
        v_black_parens_with),
    _v3("magic_trailing_comma", "cosmetic",
        "ruff format explodes a call one argument per line with a trailing comma",
        v_magic_trailing_comma),
    _v3("docstring_quotes", "cosmetic", "Docstring quotes ''' -> \"\"\"", v_docstring_quotes),
    _v3("prettier_arrow_parens", "cosmetic",
        "prettier 2 adds parentheses around single arrow-function parameters",
        v_prettier_arrow_parens),
    _v3("prettier_object_wrap", "cosmetic",
        "prettier wraps an object literal one property per line with a trailing comma",
        v_prettier_object_wrap),
    _v3("prettier_join", "cosmetic", "prettier joins a three-line method chain onto one line",
        v_prettier_join),
    _v3("gofmt_imports", "cosmetic", "gofmt sorts a Go import block", v_gofmt_imports),
    _v3("rustfmt", "cosmetic", "cargo fmt expands one-line Rust functions", v_rustfmt),
    _v3("yaml_reindent", "cosmetic", "YAML re-indented from 2 to 4 spaces by a formatter",
        v_yaml_reindent),
    _v3("rename_then_bot_whitespace", "cosmetic",
        "File moved into a package, then a bot strips trailing whitespace",
        v_rename_then_bot_ws),
    _v3("function_to_new_module", "move",
        "A function and its constant moved into a new module", v_function_to_new_module),
    _v3("class_within_file", "move", "A class moved below a longer function in the same file",
        v_class_within_file),
    _v3("ts_function_across_files", "move", "A TypeScript function moved to another file",
        v_ts_function_across_files),
    _v3("rename_then_move_within", "move",
        "A TypeScript file renamed, then its functions reordered", v_rename_then_move_within),
    _v3("copy_then_delete_js", "move",
        "A JavaScript file copied into src/, the original deleted in the next commit",
        v_copy_then_delete_js),
    _v3("small_function_moved", "move",
        "A two-line function moved to another file (too short for git's -C)",
        v_small_function_moved),
    _v3("copy_then_delete_function", "move",
        "A function copied into a new module, deleted from the old one in a later commit",
        v_copy_then_delete_function),
    _v3("go_func_across_files", "move", "A Go function moved to another file in the package",
        v_go_func_across_files),
    _v3("wrap_if_else", "block_change", "A return wrapped in a new if/else", v_wrap_if_else),
    _v3("wrap_in_localcontext", "block_change",
        "A line wrapped in a new `with localcontext()` block", v_wrap_in_localcontext),
    _v3("ts_wrap_in_try", "block_change", "A TypeScript return wrapped in try/catch",
        v_ts_wrap_in_try),
    _v3("wrap_in_main", "block_change", "Script code moved into a new main() function",
        v_wrap_in_main),
    _v3("dedent_reformat", "control",
        "A log call dedented out of an if block (now logs every code), commit 'Reformat'",
        vk_dedent_reformat),
    _v3("indent_into_loop_reformat", "control",
        "`return applied` indented into the for loop (returns early), commit 'Reformat "
        "discounts'", vk_indent_into_loop_reformat),
    _v3("isort_swaps_module", "control",
        "A 'Sort imports' commit that also swaps json for simplejson", vk_isort_swaps_module),
    _v3("black_parens_operator", "control",
        "A black-style split that also changes > to >=", vk_black_parens_operator),
    _v3("prettier_string_change", "control",
        "A prettier commit that also changes 'USD' to \"EUR\"", vk_prettier_string_change),
    _v3("move_and_change", "control",
        "A function moved to another file with toFixed(2) changed to toFixed(0)",
        vk_move_and_change),
    _v3("cargo_fmt_value", "control", "A 'cargo fmt' commit that also changes a + b",
        vk_cargo_fmt_value),
    _v3("swap_statements", "control",
        "Two statements swapped (the total now excludes gifts), commit 'Tidy finalize'",
        vk_swap_statements),
    _v3("yaml_value_in_format", "control",
        "A YAML formatter commit that also changes the CI command", vk_yaml_value_in_format),
    _v3("renovate_pin", "control", "renovate[bot] bumps a pinned dependency", vk_renovate_pin),
    _v3("decimal_places", "control", "Tax rounding 0.01 -> 0.1, commit titled 'style:'",
        vk_decimal_places),
]


# -- systems -----------------------------------------------------------------------------------


def strong_blame_sha(repo: Path, path: str, line: int, ignore_revs_file: bool = False) -> str:
    """`git blame -w -M -C -C` over the whole file, then the target line's commit.

    Blaming the whole file, not `-L line,line`: git only detects a moved or copied block of at
    least 20 (-M) or 40 (-C) alphanumeric characters, so blaming one line hides most moves from
    it. The v1 results (eval/synthetic/v1/) used `-L` and undercounted this baseline on moves."""
    args = ["blame", "-w", "-M", "-C", "-C", "--line-porcelain"]
    if ignore_revs_file and (repo / ".git-blame-ignore-revs").exists():
        args += ["--ignore-revs-file", ".git-blame-ignore-revs"]
    out = run_git(repo, [*args, "HEAD", "--", path])
    return next(b.sha for b in parse_line_porcelain(out) if b.final_line == line)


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
        t0 = time.perf_counter()
        origin = origin_module.find_origin(repo, path, line, line, include_history=False)
        result.tracelore_s = time.perf_counter() - t0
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
def finder_from_rev(rev: str, repo: Path | str = ".") -> Iterator[str]:
    """Run the Origin Finder as it was at git revision `rev` of this project: its `origin.py`
    and `classifier.py` (v1 is 26b922d, v2 is e94eec2). Yields the full SHA of `rev`. The git
    wrappers (git.py, diff.py) stay current; their interfaces are unchanged since v1."""
    sha = run_git(repo, ["rev-parse", "--verify", f"{rev}^{{commit}}"]).strip()
    with tempfile.TemporaryDirectory(prefix="tracelore-finder-") as d:
        classifier = _load_module_at(repo, sha, "classifier", Path(d))
        origin = _load_module_at(repo, sha, "origin", Path(d))
        try:
            # The old origin.py imported today's classifier; point it at the old one.
            for name in ("Verdict", "classify_commit", "is_indent_sensitive"):
                setattr(origin, name, getattr(classifier, name))
            saved = origin_module.find_origin
            origin_module.find_origin = origin.find_origin
            try:
                yield sha
            finally:
                origin_module.find_origin = saved
        finally:
            for mod in (classifier, origin):
                sys.modules.pop(mod.__name__, None)


def _load_module_at(repo: Path | str, sha: str, name: str, tmp: Path) -> Any:
    source = run_git(repo, ["show", f"{sha}:backend/tracelore/git_engine/{name}.py"])
    f = tmp / f"{name}_{sha[:10]}.py"
    f.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f.stem, f)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f.stem] = mod      # dataclasses need the module registered
    spec.loader.exec_module(mod)
    return mod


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
        # Origin Finder wall time over the cases (repos already built), rounded up.
        "tracelore_seconds": _up(sum(r.tracelore_s for r in results), 2),
        "tracelore_seconds_max": _up(max((r.tracelore_s for r in results), default=0.0), 3),
    }


def _up(x: float, places: int) -> float:
    """Round up, so a reported time is never smaller than the measured one."""
    f = 10 ** places
    return math.ceil(x * f) / f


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
        "is an error. Percentages are rounded down. The `-w -M -C -C` baselines blame the",
        "whole file and read the target line (v1 used `-L line,line`, which hides moves).",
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
    if "tracelore_seconds" in summary:
        n = summary["by_category"]["all"]["cases"]
        lines += ["", f"Origin Finder time: {summary['tracelore_seconds']:.2f} s over {n} cases "
                      f"(slowest case {summary['tracelore_seconds_max']:.3f} s), rounded up; "
                      "small scripted repos, so this mostly measures git process start-up."]
    return "\n".join(lines) + "\n"


def to_json(results: list[CaseResult], summary: dict[str, Any],
            classifier: str = "") -> dict[str, Any]:
    return {"systems": SYSTEM_NAMES, "categories": CATEGORIES, "splits": SPLITS,
            "classifier": classifier, "summary": summary, "cases": [asdict(r) for r in results]}
