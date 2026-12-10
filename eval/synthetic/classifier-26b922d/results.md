# Synthetic origin benchmark

Scripted git histories where the gold origin is known by construction (see
`backend/tracelore/evaluation/synthetic.py`). No model, no network; rerun with
`tracelore eval-synthetic`. Controls make a real logic change, so skipping past it
is an error. Percentages are rounded down. The `-w -M -C -C` baselines blame the
whole file and read the target line (v1 used `-L line,line`, which hides moves).

TraceLore classifier: `classify_commit` as of 26b922d (26b922d).

## Dev cases (written before the v2 fix; the fix was made on these)

| Category | Cases | git blame | git blame -w -M -C -C | git blame -w -M -C -C + ignore-revs file | TraceLore Origin Finder |
|---|---|---|---|---|---|
| Cosmetic edits after the origin (gold: the origin) | 11 | 0/11 (0%) | 3/11 (27%) | 4/11 (36%) | 10/11 (90%) |
| Renames and moves (gold: the origin) | 5 | 2/5 (40%) | 4/5 (80%) | 4/5 (80%) | 5/5 (100%) |
| Re-indented into a new block (gold: the origin of the text) | 1 | 0/1 (0%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) |
| Controls: a real logic change (gold: that change) | 11 | 10/11 (90%) | 10/11 (90%) | 10/11 (90%) | 10/11 (90%) |
| **All** | 28 | 12/28 (42%) | 18/28 (64%) | 19/28 (67%) | 26/28 (92%) |

## Held-out cases (written after the v2 fix; never used for tuning)

| Category | Cases | git blame | git blame -w -M -C -C | git blame -w -M -C -C + ignore-revs file | TraceLore Origin Finder |
|---|---|---|---|---|---|
| Cosmetic edits after the origin (gold: the origin) | 14 | 0/14 (0%) | 3/14 (21%) | 4/14 (28%) | 8/14 (57%) |
| Renames and moves (gold: the origin) | 6 | 1/6 (16%) | 6/6 (100%) | 6/6 (100%) | 4/6 (66%) |
| Re-indented into a new block (gold: the origin of the text) | 4 | 0/4 (0%) | 4/4 (100%) | 4/4 (100%) | 4/4 (100%) |
| Controls: a real logic change (gold: that change) | 10 | 9/10 (90%) | 8/10 (80%) | 8/10 (80%) | 8/10 (80%) |
| **All** | 34 | 10/34 (29%) | 21/34 (61%) | 22/34 (64%) | 24/34 (70%) |

## All cases

| Category | Cases | git blame | git blame -w -M -C -C | git blame -w -M -C -C + ignore-revs file | TraceLore Origin Finder |
|---|---|---|---|---|---|
| Cosmetic edits after the origin (gold: the origin) | 25 | 0/25 (0%) | 6/25 (24%) | 8/25 (32%) | 18/25 (72%) |
| Renames and moves (gold: the origin) | 11 | 3/11 (27%) | 10/11 (90%) | 10/11 (90%) | 9/11 (81%) |
| Re-indented into a new block (gold: the origin of the text) | 5 | 0/5 (0%) | 5/5 (100%) | 5/5 (100%) | 5/5 (100%) |
| Controls: a real logic change (gold: that change) | 21 | 19/21 (90%) | 18/21 (85%) | 18/21 (85%) | 18/21 (85%) |
| **All** | 62 | 22/62 (35%) | 39/62 (62%) | 41/62 (66%) | 50/62 (80%) |

## Per case

| Case | Split | Category | What happened | plain | strong | strong_irf | tracelore |
|---|---|---|---|---|---|---|---|
| `trailing_whitespace` | dev | cosmetic | Trailing spaces added to the line | ✗ | ✓ | ✓ | ✓ |
| `quote_style` | dev | cosmetic | Double quotes changed to single quotes | ✗ | ✗ | ✗ | ✓ |
| `formatter_line_split` | dev | cosmetic | black splits the call over lines and adds a trailing comma | ✗ | ✗ | ✗ | ✓ |
| `formatter_line_join` | dev | cosmetic | A formatter joins a split call into one line | ✗ | ✗ | ✗ | ✓ |
| `comment_added` | dev | cosmetic | A trailing comment added to the line | ✗ | ✗ | ✗ | ✓ |
| `js_reindent` | dev | cosmetic | JavaScript re-indented from 2 to 4 spaces | ✗ | ✓ | ✓ | ✓ |
| `js_semicolons` | dev | cosmetic | prettier adds semicolons (same behavior in JS) | ✗ | ✗ | ✗ | ✗ |
| `bot_format` | dev | cosmetic | pre-commit-ci[bot] adds a trailing comma inside a call (message says nothing) | ✗ | ✗ | ✗ | ✓ |
| `py_reindent_formatter` | dev | cosmetic | Python re-indented from 2 to 4 spaces by black | ✗ | ✓ | ✓ | ✓ |
| `ignore_revs_file` | dev | cosmetic | Line split by a commit listed in .git-blame-ignore-revs | ✗ | ✗ | ✓ | ✓ |
| `stacked_cosmetic` | dev | cosmetic | Quotes, then a comment, then a file move | ✗ | ✗ | ✗ | ✓ |
| `file_rename` | dev | move | File renamed (git mv) | ✓ | ✓ | ✓ | ✓ |
| `rename_and_edit` | dev | move | File renamed and edited in the same commit | ✓ | ✓ | ✓ | ✓ |
| `move_within_file` | dev | move | Function moved below another one | ✗ | ✓ | ✓ | ✓ |
| `move_to_other_file` | dev | move | Function moved into a new module | ✗ | ✓ | ✓ | ✓ |
| `rename_then_reformat` | dev | move | File renamed, then quotes changed | ✗ | ✗ | ✗ | ✓ |
| `wrap_in_block` | dev | block_change | Line re-indented into a new if-block | ✗ | ✓ | ✓ | ✓ |
| `constant_changed` | dev | control | Constant 30 -> 60 | ✓ | ✓ | ✓ | ✓ |
| `constant_changed_format_msg` | dev | control | Constant 30 -> 60 in a commit titled 'Reformat with black' | ✓ | ✓ | ✓ | ✓ |
| `mixed_format_and_logic` | dev | control | One commit splits the call (formatting) and doubles the timeout | ✓ | ✓ | ✓ | ✓ |
| `tuple_comma` | dev | control | Trailing comma turns 30 into a tuple | ✓ | ✓ | ✓ | ✓ |
| `tuple_comma_format_msg` | dev | control | Trailing comma turns 30 into a tuple, in a commit titled 'ruff format' | ✓ | ✓ | ✓ | ✗ |
| `string_content` | dev | control | String text changed, commit titled 'style: wording' | ✓ | ✓ | ✓ | ✓ |
| `operator_changed` | dev | control | range(retries) -> range(retries + 1) | ✓ | ✓ | ✓ | ✓ |
| `comment_text_changed` | dev | control | A comment's wording changed (three -> five) | ✓ | ✓ | ✓ | ✓ |
| `js_operator` | dev | control | JavaScript > changed to >= | ✓ | ✓ | ✓ | ✓ |
| `change_then_reformat` | dev | control | Wording changed, then quotes changed: the wording change is the answer | ✗ | ✗ | ✗ | ✓ |
| `change_then_move` | dev | control | Logic changed, then the file renamed: the logic change is the answer | ✓ | ✓ | ✓ | ✓ |
| `ts_semicolons_bot` | heldout | cosmetic | github-actions[bot] adds semicolons to TypeScript | ✗ | ✗ | ✗ | ✗ |
| `tsx_trailing_comma` | heldout | cosmetic | prettier adds a trailing comma to an object literal in a .tsx file | ✗ | ✗ | ✗ | ✓ |
| `black_explode_list` | heldout | cosmetic | black explodes a long list into one item per line | ✗ | ✗ | ✗ | ✓ |
| `isort` | heldout | cosmetic | isort swaps two imports | ✗ | ✗ | ✗ | ✗ |
| `gofmt_align` | heldout | cosmetic | gofmt aligns struct fields (Go) | ✗ | ✓ | ✓ | ✓ |
| `redundant_parens` | heldout | cosmetic | ruff format removes redundant parentheses | ✗ | ✗ | ✗ | ✗ |
| `implicit_concat` | heldout | cosmetic | Two adjacent string literals merged into one | ✗ | ✗ | ✗ | ✓ |
| `hex_case` | heldout | cosmetic | ruff format lowercases a hex literal (0X -> 0x) | ✗ | ✗ | ✗ | ✗ |
| `crlf_to_lf` | heldout | cosmetic | CRLF line endings normalized to LF | ✗ | ✓ | ✓ | ✓ |
| `tabs_to_spaces` | heldout | cosmetic | Python tabs converted to spaces | ✗ | ✓ | ✓ | ✓ |
| `prettier_quotes_semis` | heldout | cosmetic | prettier changes quotes and adds semicolons in one commit | ✗ | ✗ | ✗ | ✗ |
| `black_split_condition` | heldout | cosmetic | black wraps a long if-condition in parentheses over lines | ✗ | ✗ | ✗ | ✗ |
| `stacked_three` | heldout | cosmetic | Quotes, then a move into a package, then trailing spaces | ✗ | ✗ | ✗ | ✓ |
| `ignore_revs_two` | heldout | cosmetic | Two cleanup commits (quotes, then a split), both in .git-blame-ignore-revs | ✗ | ✗ | ✓ | ✓ |
| `move_to_package` | heldout | move | Function moved into a new package module | ✗ | ✓ | ✓ | ✓ |
| `rename_dir` | heldout | move | Directory renamed (src -> lib) | ✓ | ✓ | ✓ | ✓ |
| `copy_then_delete` | heldout | move | File copied in one commit, original deleted in the next | ✗ | ✓ | ✓ | ✗ |
| `split_constants` | heldout | move | Constants split out into their own module | ✗ | ✓ | ✓ | ✓ |
| `move_within_file_js` | heldout | move | JavaScript function moved below a longer helper | ✗ | ✓ | ✓ | ✗ |
| `rename_heavy_edit` | heldout | move | File renamed and heavily edited (too different for git's rename detection) | ✗ | ✓ | ✓ | ✓ |
| `wrap_in_try` | heldout | block_change | Line re-indented into a new try block | ✗ | ✓ | ✓ | ✓ |
| `wrap_in_with` | heldout | block_change | Line re-indented into a new with block | ✗ | ✓ | ✓ | ✓ |
| `into_class` | heldout | block_change | Module function moved into a class as a static method (re-indented) | ✗ | ✓ | ✓ | ✓ |
| `js_wrap_in_if` | heldout | block_change | JavaScript line wrapped in a new if block | ✗ | ✓ | ✓ | ✓ |
| `js_operator_in_prettier` | heldout | control | prettier commit also changes > to >= on the line | ✓ | ✓ | ✓ | ✓ |
| `return_tuple` | heldout | control | Trailing comma makes a return value a tuple, commit titled 'Format code' | ✓ | ✓ | ✓ | ✗ |
| `black_default_arg` | heldout | control | black-style split of a signature that also flips a default (False -> True) | ✓ | ✓ | ✓ | ✓ |
| `ts_value_style` | heldout | control | TypeScript default 5000 -> 10000, commit titled 'style:' | ✓ | ✓ | ✓ | ✓ |
| `go_constant` | heldout | control | Go constant 5 -> 10 minutes, commit titled 'gofmt' | ✓ | ✓ | ✓ | ✓ |
| `bot_version_bump` | heldout | control | dependabot[bot] bumps a version string | ✓ | ✓ | ✓ | ✓ |
| `comment_out` | heldout | control | A check commented out, commit titled 'Clean up' | ✓ | ✓ | ✓ | ✓ |
| `dedent_format_msg` | heldout | control | A line dedented out of an if block (counts every item), commit titled 'Reformat' | ✓ | ✗ | ✗ | ✗ |
| `negation` | heldout | control | 'and not self.strict' -> 'and self.strict' | ✓ | ✓ | ✓ | ✓ |
| `change_then_black` | heldout | control | An item added to a long list, later exploded by black: the addition is the answer | ✗ | ✗ | ✗ | ✓ |

TraceLore skipped a real change in: `tuple_comma_format_msg`, `return_tuple`, `dedent_format_msg`.

TraceLore missed the origin in: `js_semicolons`, `ts_semicolons_bot`, `isort`, `redundant_parens`, `hex_case`, `prettier_quotes_semis`, `black_split_condition`, `copy_then_delete`, `move_within_file_js`.
