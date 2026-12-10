# Synthetic origin benchmark

Scripted git histories where the gold origin is known by construction (see
`backend/tracelore/evaluation/synthetic.py`). No model, no network; rerun with
`tracelore eval-synthetic`. Controls make a real logic change, so skipping past it
is an error. Percentages are rounded down.

TraceLore classifier: this checkout.

## Dev cases (written before the v2 fix; the fix was made on these)

| Category | Cases | git blame | git blame -w -M -C -C | git blame -w -M -C -C + ignore-revs file | TraceLore Origin Finder |
|---|---|---|---|---|---|
| Cosmetic edits after the origin (gold: the origin) | 11 | 0/11 (0%) | 3/11 (27%) | 4/11 (36%) | 11/11 (100%) |
| Renames and moves (gold: the origin) | 5 | 2/5 (40%) | 3/5 (60%) | 3/5 (60%) | 5/5 (100%) |
| Re-indented into a new block (gold: the origin of the text) | 1 | 0/1 (0%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) |
| Controls: a real logic change (gold: that change) | 11 | 10/11 (90%) | 10/11 (90%) | 10/11 (90%) | 11/11 (100%) |
| **All** | 28 | 12/28 (42%) | 17/28 (60%) | 18/28 (64%) | 28/28 (100%) |

## Per case

| Case | Split | Category | What happened | plain | strong | strong_irf | tracelore |
|---|---|---|---|---|---|---|---|
| `trailing_whitespace` | dev | cosmetic | Trailing spaces added to the line | ✗ | ✓ | ✓ | ✓ |
| `quote_style` | dev | cosmetic | Double quotes changed to single quotes | ✗ | ✗ | ✗ | ✓ |
| `formatter_line_split` | dev | cosmetic | black splits the call over lines and adds a trailing comma | ✗ | ✗ | ✗ | ✓ |
| `formatter_line_join` | dev | cosmetic | A formatter joins a split call into one line | ✗ | ✗ | ✗ | ✓ |
| `comment_added` | dev | cosmetic | A trailing comment added to the line | ✗ | ✗ | ✗ | ✓ |
| `js_reindent` | dev | cosmetic | JavaScript re-indented from 2 to 4 spaces | ✗ | ✓ | ✓ | ✓ |
| `js_semicolons` | dev | cosmetic | prettier adds semicolons (same behavior in JS) | ✗ | ✗ | ✗ | ✓ |
| `bot_format` | dev | cosmetic | pre-commit-ci[bot] adds a trailing comma inside a call (message says nothing) | ✗ | ✗ | ✗ | ✓ |
| `py_reindent_formatter` | dev | cosmetic | Python re-indented from 2 to 4 spaces by black | ✗ | ✓ | ✓ | ✓ |
| `ignore_revs_file` | dev | cosmetic | Line split by a commit listed in .git-blame-ignore-revs | ✗ | ✗ | ✓ | ✓ |
| `stacked_cosmetic` | dev | cosmetic | Quotes, then a comment, then a file move | ✗ | ✗ | ✗ | ✓ |
| `file_rename` | dev | move | File renamed (git mv) | ✓ | ✓ | ✓ | ✓ |
| `rename_and_edit` | dev | move | File renamed and edited in the same commit | ✓ | ✓ | ✓ | ✓ |
| `move_within_file` | dev | move | Function moved below another one | ✗ | ✓ | ✓ | ✓ |
| `move_to_other_file` | dev | move | Function moved into a new module | ✗ | ✗ | ✗ | ✓ |
| `rename_then_reformat` | dev | move | File renamed, then quotes changed | ✗ | ✗ | ✗ | ✓ |
| `wrap_in_block` | dev | block_change | Line re-indented into a new if-block | ✗ | ✓ | ✓ | ✓ |
| `constant_changed` | dev | control | Constant 30 -> 60 | ✓ | ✓ | ✓ | ✓ |
| `constant_changed_format_msg` | dev | control | Constant 30 -> 60 in a commit titled 'Reformat with black' | ✓ | ✓ | ✓ | ✓ |
| `mixed_format_and_logic` | dev | control | One commit splits the call (formatting) and doubles the timeout | ✓ | ✓ | ✓ | ✓ |
| `tuple_comma` | dev | control | Trailing comma turns 30 into a tuple | ✓ | ✓ | ✓ | ✓ |
| `tuple_comma_format_msg` | dev | control | Trailing comma turns 30 into a tuple, in a commit titled 'ruff format' | ✓ | ✓ | ✓ | ✓ |
| `string_content` | dev | control | String text changed, commit titled 'style: wording' | ✓ | ✓ | ✓ | ✓ |
| `operator_changed` | dev | control | range(retries) -> range(retries + 1) | ✓ | ✓ | ✓ | ✓ |
| `comment_text_changed` | dev | control | A comment's wording changed (three -> five) | ✓ | ✓ | ✓ | ✓ |
| `js_operator` | dev | control | JavaScript > changed to >= | ✓ | ✓ | ✓ | ✓ |
| `change_then_reformat` | dev | control | Wording changed, then quotes changed: the wording change is the answer | ✗ | ✗ | ✗ | ✓ |
| `change_then_move` | dev | control | Logic changed, then the file renamed: the logic change is the answer | ✓ | ✓ | ✓ | ✓ |
