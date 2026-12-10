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
