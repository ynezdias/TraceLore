# Synthetic origin benchmark

Scripted git histories where the gold origin is known by construction (see
`backend/tracelore/evaluation/synthetic.py`). No model, no network; rerun with
`tracelore eval-synthetic`. Controls make a real logic change, so skipping past it
is an error.

| Category | Cases | git blame | git blame -w -M -C -C | git blame -w -M -C -C + ignore-revs file | TraceLore Origin Finder |
|---|---|---|---|---|---|
| Cosmetic edits after the origin (gold: the origin) | 11 | 0/11 (0%) | 3/11 (27%) | 4/11 (36%) | 10/11 (91%) |
| Renames and moves (gold: the origin) | 5 | 2/5 (40%) | 3/5 (60%) | 3/5 (60%) | 5/5 (100%) |
| Re-indented into a new block (gold: the origin of the text) | 1 | 0/1 (0%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) |
| Controls: a real logic change (gold: that change) | 11 | 10/11 (91%) | 10/11 (91%) | 10/11 (91%) | 10/11 (91%) |
| **All** | 28 | 12/28 (43%) | 17/28 (61%) | 18/28 (64%) | 26/28 (93%) |

| Case | Category | What happened | plain | strong | strong_irf | tracelore |
|---|---|---|---|---|---|---|
| `trailing_whitespace` | cosmetic | Trailing spaces added to the line | ✗ | ✓ | ✓ | ✓ |
| `quote_style` | cosmetic | Double quotes changed to single quotes | ✗ | ✗ | ✗ | ✓ |
| `formatter_line_split` | cosmetic | black splits the call over lines and adds a trailing comma | ✗ | ✗ | ✗ | ✓ |
| `formatter_line_join` | cosmetic | A formatter joins a split call into one line | ✗ | ✗ | ✗ | ✓ |
| `comment_added` | cosmetic | A trailing comment added to the line | ✗ | ✗ | ✗ | ✓ |
| `js_reindent` | cosmetic | JavaScript re-indented from 2 to 4 spaces | ✗ | ✓ | ✓ | ✓ |
| `js_semicolons` | cosmetic | prettier adds semicolons (same behavior in JS) | ✗ | ✗ | ✗ | ✗ |
| `bot_format` | cosmetic | pre-commit-ci[bot] adds a trailing comma inside a call (message says nothing) | ✗ | ✗ | ✗ | ✓ |
| `py_reindent_formatter` | cosmetic | Python re-indented from 2 to 4 spaces by black | ✗ | ✓ | ✓ | ✓ |
| `ignore_revs_file` | cosmetic | Line split by a commit listed in .git-blame-ignore-revs | ✗ | ✗ | ✓ | ✓ |
| `stacked_cosmetic` | cosmetic | Quotes, then a comment, then a file move | ✗ | ✗ | ✗ | ✓ |
| `file_rename` | move | File renamed (git mv) | ✓ | ✓ | ✓ | ✓ |
| `rename_and_edit` | move | File renamed and edited in the same commit | ✓ | ✓ | ✓ | ✓ |
| `move_within_file` | move | Function moved below another one | ✗ | ✓ | ✓ | ✓ |
| `move_to_other_file` | move | Function moved into a new module | ✗ | ✗ | ✗ | ✓ |
| `rename_then_reformat` | move | File renamed, then quotes changed | ✗ | ✗ | ✗ | ✓ |
| `wrap_in_block` | block_change | Line re-indented into a new if-block | ✗ | ✓ | ✓ | ✓ |
| `constant_changed` | control | Constant 30 -> 60 | ✓ | ✓ | ✓ | ✓ |
| `constant_changed_format_msg` | control | Constant 30 -> 60 in a commit titled 'Reformat with black' | ✓ | ✓ | ✓ | ✓ |
| `mixed_format_and_logic` | control | One commit splits the call (formatting) and doubles the timeout | ✓ | ✓ | ✓ | ✓ |
| `tuple_comma` | control | Trailing comma turns 30 into a tuple | ✓ | ✓ | ✓ | ✓ |
| `tuple_comma_format_msg` | control | Trailing comma turns 30 into a tuple, in a commit titled 'ruff format' | ✓ | ✓ | ✓ | ✗ |
| `string_content` | control | String text changed, commit titled 'style: wording' | ✓ | ✓ | ✓ | ✓ |
| `operator_changed` | control | range(retries) -> range(retries + 1) | ✓ | ✓ | ✓ | ✓ |
| `comment_text_changed` | control | A comment's wording changed (three -> five) | ✓ | ✓ | ✓ | ✓ |
| `js_operator` | control | JavaScript > changed to >= | ✓ | ✓ | ✓ | ✓ |
| `change_then_reformat` | control | Wording changed, then quotes changed: the wording change is the answer | ✗ | ✗ | ✗ | ✓ |
| `change_then_move` | control | Logic changed, then the file renamed: the logic change is the answer | ✓ | ✓ | ✓ | ✓ |

TraceLore skipped a real change in: `tuple_comma_format_msg`.

TraceLore missed the origin in: `js_semicolons`.
