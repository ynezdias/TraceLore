# Synthetic origin benchmark

Scripted git histories where the gold origin is known by construction (see
`backend/tracelore/evaluation/synthetic.py`). No model, no network; rerun with
`tracelore eval-synthetic`. Controls make a real logic change, so skipping past it
is an error. Percentages are rounded down. The `-w -M -C -C` baselines blame the
whole file and read the target line (v1 used `-L line,line`, which hides moves).

TraceLore classifier: Origin Finder as of 26b922d (26b922d).

## Dev cases (written before v2; v1 and v2 were tuned on these)

| Category | Cases | git blame | git blame -w -M -C -C | git blame -w -M -C -C + ignore-revs file | TraceLore Origin Finder |
|---|---|---|---|---|---|
| Cosmetic edits after the origin (gold: the origin) | 11 | 0/11 (0%) | 3/11 (27%) | 4/11 (36%) | 10/11 (90%) |
| Renames and moves (gold: the origin) | 5 | 2/5 (40%) | 4/5 (80%) | 4/5 (80%) | 5/5 (100%) |
| Re-indented into a new block (gold: the origin of the text) | 1 | 0/1 (0%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) |
| Controls: a real logic change (gold: that change) | 11 | 10/11 (90%) | 10/11 (90%) | 10/11 (90%) | 10/11 (90%) |
| **All** | 28 | 12/28 (42%) | 18/28 (64%) | 19/28 (67%) | 26/28 (92%) |

## v2 held-out cases (written after v2, never used to tune it; v3 was tuned on these)

| Category | Cases | git blame | git blame -w -M -C -C | git blame -w -M -C -C + ignore-revs file | TraceLore Origin Finder |
|---|---|---|---|---|---|
| Cosmetic edits after the origin (gold: the origin) | 14 | 0/14 (0%) | 3/14 (21%) | 4/14 (28%) | 8/14 (57%) |
| Renames and moves (gold: the origin) | 6 | 1/6 (16%) | 6/6 (100%) | 6/6 (100%) | 4/6 (66%) |
| Re-indented into a new block (gold: the origin of the text) | 4 | 0/4 (0%) | 4/4 (100%) | 4/4 (100%) | 4/4 (100%) |
| Controls: a real logic change (gold: that change) | 10 | 9/10 (90%) | 8/10 (80%) | 8/10 (80%) | 8/10 (80%) |
| **All** | 34 | 10/34 (29%) | 21/34 (61%) | 22/34 (64%) | 24/34 (70%) |

## v3 held-out cases (written after v3; never used for tuning)

| Category | Cases | git blame | git blame -w -M -C -C | git blame -w -M -C -C + ignore-revs file | TraceLore Origin Finder |
|---|---|---|---|---|---|
| Cosmetic edits after the origin (gold: the origin) | 15 | 1/15 (6%) | 3/15 (20%) | 3/15 (20%) | 8/15 (53%) |
| Renames and moves (gold: the origin) | 8 | 1/8 (12%) | 7/8 (87%) | 7/8 (87%) | 7/8 (87%) |
| Re-indented into a new block (gold: the origin of the text) | 4 | 0/4 (0%) | 4/4 (100%) | 4/4 (100%) | 4/4 (100%) |
| Controls: a real logic change (gold: that change) | 11 | 11/11 (100%) | 8/11 (72%) | 8/11 (72%) | 8/11 (72%) |
| **All** | 38 | 13/38 (34%) | 22/38 (57%) | 22/38 (57%) | 27/38 (71%) |

## All cases

| Category | Cases | git blame | git blame -w -M -C -C | git blame -w -M -C -C + ignore-revs file | TraceLore Origin Finder |
|---|---|---|---|---|---|
| Cosmetic edits after the origin (gold: the origin) | 40 | 1/40 (2%) | 9/40 (22%) | 11/40 (27%) | 26/40 (65%) |
| Renames and moves (gold: the origin) | 19 | 4/19 (21%) | 17/19 (89%) | 17/19 (89%) | 16/19 (84%) |
| Re-indented into a new block (gold: the origin of the text) | 9 | 0/9 (0%) | 9/9 (100%) | 9/9 (100%) | 9/9 (100%) |
| Controls: a real logic change (gold: that change) | 32 | 30/32 (93%) | 26/32 (81%) | 26/32 (81%) | 26/32 (81%) |
| **All** | 100 | 35/100 (35%) | 61/100 (61%) | 63/100 (63%) | 77/100 (77%) |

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
| `ts_semicolons_bot` | v2_heldout | cosmetic | github-actions[bot] adds semicolons to TypeScript | ✗ | ✗ | ✗ | ✗ |
| `tsx_trailing_comma` | v2_heldout | cosmetic | prettier adds a trailing comma to an object literal in a .tsx file | ✗ | ✗ | ✗ | ✓ |
| `black_explode_list` | v2_heldout | cosmetic | black explodes a long list into one item per line | ✗ | ✗ | ✗ | ✓ |
| `isort` | v2_heldout | cosmetic | isort swaps two imports | ✗ | ✗ | ✗ | ✗ |
| `gofmt_align` | v2_heldout | cosmetic | gofmt aligns struct fields (Go) | ✗ | ✓ | ✓ | ✓ |
| `redundant_parens` | v2_heldout | cosmetic | ruff format removes redundant parentheses | ✗ | ✗ | ✗ | ✗ |
| `implicit_concat` | v2_heldout | cosmetic | Two adjacent string literals merged into one | ✗ | ✗ | ✗ | ✓ |
| `hex_case` | v2_heldout | cosmetic | ruff format lowercases a hex literal (0X -> 0x) | ✗ | ✗ | ✗ | ✗ |
| `crlf_to_lf` | v2_heldout | cosmetic | CRLF line endings normalized to LF | ✗ | ✓ | ✓ | ✓ |
| `tabs_to_spaces` | v2_heldout | cosmetic | Python tabs converted to spaces | ✗ | ✓ | ✓ | ✓ |
| `prettier_quotes_semis` | v2_heldout | cosmetic | prettier changes quotes and adds semicolons in one commit | ✗ | ✗ | ✗ | ✗ |
| `black_split_condition` | v2_heldout | cosmetic | black wraps a long if-condition in parentheses over lines | ✗ | ✗ | ✗ | ✗ |
| `stacked_three` | v2_heldout | cosmetic | Quotes, then a move into a package, then trailing spaces | ✗ | ✗ | ✗ | ✓ |
| `ignore_revs_two` | v2_heldout | cosmetic | Two cleanup commits (quotes, then a split), both in .git-blame-ignore-revs | ✗ | ✗ | ✓ | ✓ |
| `move_to_package` | v2_heldout | move | Function moved into a new package module | ✗ | ✓ | ✓ | ✓ |
| `rename_dir` | v2_heldout | move | Directory renamed (src -> lib) | ✓ | ✓ | ✓ | ✓ |
| `copy_then_delete` | v2_heldout | move | File copied in one commit, original deleted in the next | ✗ | ✓ | ✓ | ✗ |
| `split_constants` | v2_heldout | move | Constants split out into their own module | ✗ | ✓ | ✓ | ✓ |
| `move_within_file_js` | v2_heldout | move | JavaScript function moved below a longer helper | ✗ | ✓ | ✓ | ✗ |
| `rename_heavy_edit` | v2_heldout | move | File renamed and heavily edited (too different for git's rename detection) | ✗ | ✓ | ✓ | ✓ |
| `wrap_in_try` | v2_heldout | block_change | Line re-indented into a new try block | ✗ | ✓ | ✓ | ✓ |
| `wrap_in_with` | v2_heldout | block_change | Line re-indented into a new with block | ✗ | ✓ | ✓ | ✓ |
| `into_class` | v2_heldout | block_change | Module function moved into a class as a static method (re-indented) | ✗ | ✓ | ✓ | ✓ |
| `js_wrap_in_if` | v2_heldout | block_change | JavaScript line wrapped in a new if block | ✗ | ✓ | ✓ | ✓ |
| `js_operator_in_prettier` | v2_heldout | control | prettier commit also changes > to >= on the line | ✓ | ✓ | ✓ | ✓ |
| `return_tuple` | v2_heldout | control | Trailing comma makes a return value a tuple, commit titled 'Format code' | ✓ | ✓ | ✓ | ✗ |
| `black_default_arg` | v2_heldout | control | black-style split of a signature that also flips a default (False -> True) | ✓ | ✓ | ✓ | ✓ |
| `ts_value_style` | v2_heldout | control | TypeScript default 5000 -> 10000, commit titled 'style:' | ✓ | ✓ | ✓ | ✓ |
| `go_constant` | v2_heldout | control | Go constant 5 -> 10 minutes, commit titled 'gofmt' | ✓ | ✓ | ✓ | ✓ |
| `bot_version_bump` | v2_heldout | control | dependabot[bot] bumps a version string | ✓ | ✓ | ✓ | ✓ |
| `comment_out` | v2_heldout | control | A check commented out, commit titled 'Clean up' | ✓ | ✓ | ✓ | ✓ |
| `dedent_format_msg` | v2_heldout | control | A line dedented out of an if block (counts every item), commit titled 'Reformat' | ✓ | ✗ | ✗ | ✗ |
| `negation` | v2_heldout | control | 'and not self.strict' -> 'and self.strict' | ✓ | ✓ | ✓ | ✓ |
| `change_then_black` | v2_heldout | control | An item added to a long list, later exploded by black: the addition is the answer | ✗ | ✗ | ✗ | ✓ |
| `isort_reorder` | v3_heldout | cosmetic | isort reorders three plain imports | ✓ | ✓ | ✓ | ✓ |
| `isort_merge` | v3_heldout | cosmetic | isort merges two from-imports of one module into one line | ✗ | ✗ | ✗ | ✗ |
| `isort_section` | v3_heldout | cosmetic | isort moves a third-party import into its own section | ✗ | ✗ | ✗ | ✗ |
| `isort_split_combined` | v3_heldout | cosmetic | isort splits `import json, logging, re` into one import per line | ✗ | ✗ | ✗ | ✗ |
| `black_parens_return` | v3_heldout | cosmetic | black wraps a long return expression in parentheses over lines | ✗ | ✗ | ✗ | ✗ |
| `black_parens_with` | v3_heldout | cosmetic | black wraps a long with statement's context managers in parentheses | ✗ | ✗ | ✗ | ✗ |
| `magic_trailing_comma` | v3_heldout | cosmetic | ruff format explodes a call one argument per line with a trailing comma | ✗ | ✗ | ✗ | ✓ |
| `docstring_quotes` | v3_heldout | cosmetic | Docstring quotes ''' -> """ | ✗ | ✗ | ✗ | ✓ |
| `prettier_arrow_parens` | v3_heldout | cosmetic | prettier 2 adds parentheses around single arrow-function parameters | ✗ | ✗ | ✗ | ✗ |
| `prettier_object_wrap` | v3_heldout | cosmetic | prettier wraps an object literal one property per line with a trailing comma | ✗ | ✗ | ✗ | ✓ |
| `prettier_join` | v3_heldout | cosmetic | prettier joins a three-line method chain onto one line | ✗ | ✗ | ✗ | ✓ |
| `gofmt_imports` | v3_heldout | cosmetic | gofmt sorts a Go import block | ✗ | ✗ | ✗ | ✗ |
| `rustfmt` | v3_heldout | cosmetic | cargo fmt expands one-line Rust functions | ✗ | ✗ | ✗ | ✓ |
| `yaml_reindent` | v3_heldout | cosmetic | YAML re-indented from 2 to 4 spaces by a formatter | ✗ | ✓ | ✓ | ✓ |
| `rename_then_bot_whitespace` | v3_heldout | cosmetic | File moved into a package, then a bot strips trailing whitespace | ✗ | ✓ | ✓ | ✓ |
| `function_to_new_module` | v3_heldout | move | A function and its constant moved into a new module | ✗ | ✓ | ✓ | ✓ |
| `class_within_file` | v3_heldout | move | A class moved below a longer function in the same file | ✗ | ✓ | ✓ | ✓ |
| `ts_function_across_files` | v3_heldout | move | A TypeScript function moved to another file | ✗ | ✓ | ✓ | ✓ |
| `rename_then_move_within` | v3_heldout | move | A TypeScript file renamed, then its functions reordered | ✓ | ✓ | ✓ | ✓ |
| `copy_then_delete_js` | v3_heldout | move | A JavaScript file copied into src/, the original deleted in the next commit | ✗ | ✓ | ✓ | ✓ |
| `small_function_moved` | v3_heldout | move | A two-line function moved to another file (too short for git's -C) | ✗ | ✗ | ✗ | ✓ |
| `copy_then_delete_function` | v3_heldout | move | A function copied into a new module, deleted from the old one in a later commit | ✗ | ✓ | ✓ | ✗ |
| `go_func_across_files` | v3_heldout | move | A Go function moved to another file in the package | ✗ | ✓ | ✓ | ✓ |
| `wrap_if_else` | v3_heldout | block_change | A return wrapped in a new if/else | ✗ | ✓ | ✓ | ✓ |
| `wrap_in_localcontext` | v3_heldout | block_change | A line wrapped in a new `with localcontext()` block | ✗ | ✓ | ✓ | ✓ |
| `ts_wrap_in_try` | v3_heldout | block_change | A TypeScript return wrapped in try/catch | ✗ | ✓ | ✓ | ✓ |
| `wrap_in_main` | v3_heldout | block_change | Script code moved into a new main() function | ✗ | ✓ | ✓ | ✓ |
| `dedent_reformat` | v3_heldout | control | A log call dedented out of an if block (now logs every code), commit 'Reformat' | ✓ | ✗ | ✗ | ✗ |
| `indent_into_loop_reformat` | v3_heldout | control | `return applied` indented into the for loop (returns early), commit 'Reformat discounts' | ✓ | ✗ | ✗ | ✗ |
| `isort_swaps_module` | v3_heldout | control | A 'Sort imports' commit that also swaps json for simplejson | ✓ | ✓ | ✓ | ✓ |
| `black_parens_operator` | v3_heldout | control | A black-style split that also changes > to >= | ✓ | ✓ | ✓ | ✓ |
| `prettier_string_change` | v3_heldout | control | A prettier commit that also changes 'USD' to "EUR" | ✓ | ✓ | ✓ | ✓ |
| `move_and_change` | v3_heldout | control | A function moved to another file with toFixed(2) changed to toFixed(0) | ✓ | ✓ | ✓ | ✓ |
| `cargo_fmt_value` | v3_heldout | control | A 'cargo fmt' commit that also changes a + b | ✓ | ✓ | ✓ | ✓ |
| `swap_statements` | v3_heldout | control | Two statements swapped (the total now excludes gifts), commit 'Tidy finalize' | ✓ | ✗ | ✗ | ✗ |
| `yaml_value_in_format` | v3_heldout | control | A YAML formatter commit that also changes the CI command | ✓ | ✓ | ✓ | ✓ |
| `renovate_pin` | v3_heldout | control | renovate[bot] bumps a pinned dependency | ✓ | ✓ | ✓ | ✓ |
| `decimal_places` | v3_heldout | control | Tax rounding 0.01 -> 0.1, commit titled 'style:' | ✓ | ✓ | ✓ | ✓ |

TraceLore skipped a real change in: `tuple_comma_format_msg`, `return_tuple`, `dedent_format_msg`, `dedent_reformat`, `indent_into_loop_reformat`, `swap_statements`.

TraceLore missed the origin in: `js_semicolons`, `ts_semicolons_bot`, `isort`, `redundant_parens`, `hex_case`, `prettier_quotes_semis`, `black_split_condition`, `copy_then_delete`, `move_within_file_js`, `isort_merge`, `isort_section`, `isort_split_combined`, `black_parens_return`, `black_parens_with`, `prettier_arrow_parens`, `gofmt_imports`, `copy_then_delete_function`.

Origin Finder time: 54.53 s over 100 cases (slowest case 1.097 s), rounded up; small scripted repos, so this mostly measures git process start-up.
