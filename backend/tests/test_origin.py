from __future__ import annotations

import pytest

from tracelore.git_engine.classifier import code_tokens
from tracelore.git_engine.origin import find_origin

V1 = (
    "def fetch(url):\n"
    "    retries = 3  # S3 times out under load\n"
    '    mode = "fast"\n'
    "    return retries\n"
)


def test_plain_origin_with_no_noise(make_repo):
    r = make_repo()
    origin = r.commit({"client.py": V1}, "Add client with retry for S3 timeouts")
    result = find_origin(r.root, "client.py", 2, 2)
    assert result.commit.sha == origin
    assert result.skipped == []


def test_skips_quote_style_change(make_repo):
    r = make_repo()
    origin = r.commit({"client.py": V1}, "Add client")
    fmt = r.commit({"client.py": V1.replace('"fast"', "'fast'")}, "Format with black")
    result = find_origin(r.root, "client.py", 3, 3)
    assert result.commit.sha == origin
    assert [s.commit.sha for s in result.skipped] == [fmt]
    assert "formatting" in result.skipped[0].verdict.reason


def test_skips_comment_only_change_on_code_line(make_repo):
    r = make_repo()
    origin = r.commit({"client.py": V1}, "Add client")
    r.commit({"client.py": V1.replace("# S3 times out under load", "# noqa: E501")}, "Lint")
    assert find_origin(r.root, "client.py", 2, 2).commit.sha == origin


def test_walks_past_several_cosmetic_commits_and_a_rename(make_repo):
    r = make_repo()
    origin = r.commit({"client.py": V1}, "Add client")
    v2 = V1.replace('"fast"', "'fast'")
    r.commit({"client.py": v2}, "Format")
    r.mv("client.py", "pkg/http_client.py", "Move into package")
    r.commit({"pkg/http_client.py": v2.replace("'fast'", '"fast"  # keep')}, "Lint again")
    result = find_origin(r.root, "pkg/http_client.py", 3, 3)
    assert result.commit.sha == origin
    assert len(result.skipped) == 2
    assert result.path_at_origin == "client.py"


def test_stops_at_meaningful_change(make_repo):
    r = make_repo()
    r.commit({"client.py": V1}, "Add client")
    change = r.commit({"client.py": V1.replace("retries = 3", "retries = 5")}, "Raise retries")
    r.commit({"client.py": V1.replace("retries = 3", "retries  =  5")}, "Whitespace")
    result = find_origin(r.root, "client.py", 2, 2)
    assert result.commit.sha == change
    assert result.verdict.reason == "code changed"


def test_honors_repo_ignore_revs_file(make_repo):
    r = make_repo()
    origin = r.commit({"client.py": V1}, "Add client")
    noisy = r.commit({"client.py": V1.replace("retries = 3", "retries = 3 + 0")}, "Big refactor")
    r.commit({".git-blame-ignore-revs": f"# bulk refactor\n{noisy}\n"}, "Add ignore-revs")
    assert find_origin(r.root, "client.py", 2, 2).commit.sha == origin


def test_history_lists_every_change_newest_first(make_repo):
    r = make_repo()
    first = r.commit({"client.py": V1}, "Add client")
    second = r.commit({"client.py": V1.replace("retries = 3", "retries = 5")}, "Raise retries")
    shas = [c.sha for c in find_origin(r.root, "client.py", 2, 2).history]
    assert shas == [second, first]


def test_code_tokens_ignore_quotes_comments_and_spacing():
    a = code_tokens("x = 'a'  # note\n", "f.py")
    b = code_tokens('x="a"\n', "f.py")
    assert a == b
    assert code_tokens("x = 1\n", "f.py") != code_tokens("x = 2\n", "f.py")


def test_follows_rename_that_git_misses_because_file_was_also_edited(make_repo):
    r = make_repo()
    origin = r.commit({"client.py": V1}, "Add client")
    # Rename and reformat in one commit: too different for git's rename detection.
    edited = V1.replace("retries = 3  # S3 times out under load", "retries = 3  # noqa")
    edited = edited.replace('"fast"', "'fast'").replace("def fetch(url)", "def fetch(url: str)")
    r.commit({"http.py": edited, "client.py": None}, "Move to http.py and tidy")
    result = find_origin(r.root, "http.py", 2, 3)
    assert result.commit.sha == origin
    assert result.path_at_origin == "client.py"
    assert "moved from client.py" in result.skipped[0].verdict.reason


def test_new_code_in_a_new_file_is_its_own_origin(make_repo):
    r = make_repo()
    r.commit({"client.py": V1}, "Add client")
    new = r.commit({"util.py": "def helper():\n    return 42\n"}, "Add helper")
    assert find_origin(r.root, "util.py", 2, 2).commit.sha == new


def test_formatter_trailing_comma_skipped_only_with_formatter_hint(make_repo):
    before = "def go(rv, env):\n    return wrap(\n        rv, env  # type: ignore\n    )\n"
    after = "def go(rv, env):\n    return wrap(\n        rv,  # type: ignore\n        env,\n    )\n"

    r = make_repo()
    origin = r.commit({"app.py": before}, "Add go")
    r.commit({"app.py": after}, "use ruff linter and formatter")
    assert find_origin(r.root, "app.py", 3, 4).commit.sha == origin


def test_trailing_comma_without_formatter_hint_is_meaningful(make_repo):
    r = make_repo()
    r.commit({"app.py": "x = 1\n"}, "Add x")
    change = r.commit({"app.py": "x = 1,\n"}, "Make x a tuple")
    assert find_origin(r.root, "app.py", 1, 1).commit.sha == change


def test_tuple_comma_in_a_formatter_commit_is_meaningful(make_repo):
    # The comma ends the hunk but no bracket follows it in the file: it makes a tuple.
    r = make_repo()
    r.commit({"app.py": "x = 1\n\n\ndef f():\n    return x\n"}, "Add x")
    change = r.commit({"app.py": "x = 1,\n\n\ndef f():\n    return x\n"}, "ruff format")
    assert find_origin(r.root, "app.py", 1, 1).commit.sha == change


def test_trailing_comma_before_bracket_on_unchanged_line_is_cosmetic(make_repo):
    before = "ITEMS = [\n    'a',\n    'b'\n]\n"
    r = make_repo()
    origin = r.commit({"app.py": before}, "Add items")
    r.commit({"app.py": before.replace("'b'\n", "'b',\n")}, "Run black")
    assert find_origin(r.root, "app.py", 3, 3).commit.sha == origin


JS_NO_SEMI = "export function f(a) {\n  const b = a + 1\n  return b\n}\n"
JS_SEMI = "export function f(a) {\n  const b = a + 1;\n  return b;\n}\n"


@pytest.mark.parametrize("name", ["app.js", "app.ts", "app.jsx", "app.tsx"])
def test_prettier_semicolons_are_cosmetic_in_js_and_ts(make_repo, name):
    r = make_repo()
    origin = r.commit({name: JS_NO_SEMI}, "Add f")
    r.commit({name: JS_SEMI}, "Run prettier")
    assert find_origin(r.root, name, 2, 3).commit.sha == origin


def test_semicolons_without_formatter_hint_or_outside_js_are_meaningful(make_repo):
    r = make_repo()
    r.commit({"app.js": JS_NO_SEMI}, "Add f")
    change = r.commit({"app.js": JS_SEMI}, "Add semicolons")
    assert find_origin(r.root, "app.js", 2, 2).commit.sha == change

    # Semicolons are required in C: the lenient rule is for JS/TS only.
    r = make_repo()
    r.commit({"app.c": "int f() {\n  return g();\n}\n"}, "Add f")
    change = r.commit({"app.c": "int f() {\n  return g()\n}\n"}, "Run formatter")
    assert find_origin(r.root, "app.c", 2, 2).commit.sha == change


def test_python_trailing_semicolon_is_the_same_syntax_tree(make_repo):
    r = make_repo()
    origin = r.commit({"app.py": "a = 1;\nb = 2;\n"}, "Add a, b")
    r.commit({"app.py": "a = 1\nb = 2\n"}, "Drop semicolons")
    assert find_origin(r.root, "app.py", 1, 1).commit.sha == origin


REINDENT_BEFORE = "def f(x):\n    if x:\n        a()\n    b()\n"
REINDENT_AFTER = "def f(x):\n    if x:\n        a()\n        b()\n"


def test_python_reindent_into_an_existing_block_is_meaningful(make_repo):
    # v2 called this structural and walked on to where b() was written. Nothing was added
    # around the line: the commit's whole change is which block runs it (v3).
    r = make_repo()
    r.commit({"app.py": REINDENT_BEFORE}, "Add f")
    fix = r.commit({"app.py": REINDENT_AFTER}, "Only call b when x is set")
    result = find_origin(r.root, "app.py", 4, 4)
    assert result.commit.sha == fix
    assert result.structural == []
    assert "existing block" in result.verdict.reason


def test_python_reindent_by_formatter_is_cosmetic(make_repo):
    r = make_repo()
    origin = r.commit({"app.py": "def f(x):\n  return x\n"}, "Add f")
    r.commit({"app.py": "def f(x):\n    return x\n"}, "Reformat with black")
    assert find_origin(r.root, "app.py", 2, 2).commit.sha == origin


def test_eval_csv_expands_home(make_repo, tmp_path, monkeypatch):
    from tracelore.evaluation.origin_check import run_cases

    r = make_repo()
    origin = r.commit({"app.py": "x = 1\n"}, "Add x")
    monkeypatch.setenv("HOME", str(r.root.parent))
    monkeypatch.setenv("USERPROFILE", str(r.root.parent))
    row = {"repo": "~/repo", "rev": "HEAD", "path": "app.py", "start": "1", "end": "1",
           "expected_sha": origin[:8]}
    assert run_cases([row])[0].tracelore_ok


def test_line_wrapped_in_new_try_block_is_structural(make_repo):
    before = "def f(rv):\n    rv = coerce(rv)\n    return rv\n"
    after = ("def f(rv):\n    try:\n        rv = coerce(rv)\n    except TypeError:\n"
             "        raise\n    return rv\n")
    r = make_repo()
    origin = r.commit({"app.py": before}, "Add f")
    wrap = r.commit({"app.py": after}, "Refactor f to be easier to follow")
    result = find_origin(r.root, "app.py", 3, 3)
    assert result.commit.sha == origin
    assert [s.commit.sha for s in result.structural] == [wrap]


# -- v3: whole-file blame, Python syntax trees, moved imports, re-indents --------------------

LOADER = (
    "import os\n"
    "import sys\n"
    "\n"
    "LIMIT = 0x100\n"
    "\n"
    "\n"
    "def load(path, strict):\n"
    "    if os.path.getsize(path) > LIMIT and not strict:\n"
    "        raise ValueError(path)\n"
    "    return (open(path).read())\n"
)


def test_python_same_syntax_tree_is_cosmetic_and_maps_the_line(make_repo):
    r = make_repo()
    origin = r.commit({"load.py": LOADER}, "Add load")
    split = LOADER.replace(
        "    if os.path.getsize(path) > LIMIT and not strict:\n",
        "    if (\n        os.path.getsize(path) > LIMIT\n        and not strict\n    ):\n",
    ).replace("return (open(path).read())", "return open(path).read()")
    fmt = r.commit({"load.py": split}, "Tidy")        # no formatter hint needed: same tree
    for needle in ("and not strict", "return open(path).read()"):
        line = split.splitlines().index(next(ln for ln in split.splitlines() if needle in ln)) + 1
        result = find_origin(r.root, "load.py", line, line)
        assert result.commit.sha == origin, needle
        assert [s.commit.sha for s in result.skipped] == [fmt]
        assert "syntax tree" in result.skipped[0].verdict.reason


def test_python_hex_case_is_cosmetic_but_a_new_value_is_not(make_repo):
    r = make_repo()
    origin = r.commit({"load.py": LOADER.replace("0x100", "0X100")}, "Add load")
    r.commit({"load.py": LOADER}, "ruff format")
    assert find_origin(r.root, "load.py", 4, 4).commit.sha == origin
    change = r.commit({"load.py": LOADER.replace("0x100", "0x200")}, "ruff format")
    assert find_origin(r.root, "load.py", 4, 4).commit.sha == change


def test_python_dedent_out_of_a_block_is_meaningful_even_in_a_reformat_commit(make_repo):
    inside = ("def total(items):\n    n = 0\n    for i in items:\n        if i:\n"
              "            log(i)\n            n += 1\n    return n\n")
    r = make_repo()
    r.commit({"stats.py": inside}, "Add total")
    dedent = r.commit({"stats.py": inside.replace("            n += 1", "        n += 1")},
                      "Reformat")
    result = find_origin(r.root, "stats.py", 6, 6)
    assert result.commit.sha == dedent
    assert "existing block" in result.verdict.reason


def test_reordered_imports_map_to_their_old_lines(make_repo):
    r = make_repo()
    origin = r.commit({"load.py": LOADER.replace("import os\nimport sys\n",
                                                 "import sys\nimport os\n")}, "Add load")
    sort = r.commit({"load.py": LOADER}, "Sort imports")
    result = find_origin(r.root, "load.py", 2, 2)       # import sys
    assert result.commit.sha == origin
    assert [s.commit.sha for s in result.skipped] == [sort]
    assert "imports reordered" in result.skipped[0].verdict.reason


def test_a_new_import_is_not_a_reordered_one(make_repo):
    r = make_repo()
    r.commit({"load.py": LOADER}, "Add load")
    added = r.commit({"load.py": "import json\n" + LOADER}, "Sort imports")
    assert find_origin(r.root, "load.py", 1, 1).commit.sha == added


def test_whole_file_blame_follows_a_function_moved_within_a_js_file(make_repo):
    main = ("export async function load(path) {\n  const text = await read(path)\n"
            "  return JSON.parse(text)\n}\n")
    helper = ("export function formatBytes(n) {\n  const units = ['B', 'KB', 'MB']\n"
              "  let i = 0\n  while (n >= 1024 && i < units.length - 1) {\n    n /= 1024\n"
              "    i++\n  }\n  return n + ' ' + units[i]\n}\n")
    r = make_repo()
    origin = r.commit({"load.js": main}, "Add load")
    r.commit({"load.js": main + "\n" + helper}, "Add formatBytes")
    r.commit({"load.js": helper + "\n" + main}, "Put helpers first")
    line = (helper + "\n" + main).splitlines().index("  return JSON.parse(text)") + 1
    assert find_origin(r.root, "load.js", line, line).commit.sha == origin
    # v2 blamed only the selected line, which hides the move from git.
    v2 = find_origin(r.root, "load.js", line, line, whole_file=False)
    assert v2.commit.sha != origin


def test_whole_file_blame_follows_copy_then_delete(make_repo):
    r = make_repo()
    origin = r.commit({"load.py": LOADER}, "Add load")
    r.commit({"pkg/__init__.py": "", "pkg/load.py": LOADER}, "Copy load into pkg")
    r.commit({"load.py": None}, "Remove the old load")
    assert find_origin(r.root, "pkg/load.py", 9, 9).commit.sha == origin
