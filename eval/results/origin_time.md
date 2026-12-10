# Origin Finder runtime: e94eec2 vs. this checkout

`tracelore bench origin-time` on 15 lines of `flask` at `49943b5a94`: median of 3 runs per line, no line history, seconds rounded up. Old: Origin Finder as of e94eec2 (blames only the selected lines). New: this checkout (blames the whole file at each hop).

| Line | File lines | Old s | New s | Same origin |
|---|---|---|---|---|
| `src/flask/sansio/app.py:639` | 1014 | 0.93 | 2.82 | yes |
| `src/flask/app.py:1092` | 1686 | 0.40 | 2.29 | yes |
| `src/flask/helpers.py:543` | 679 | 0.41 | 1.24 | yes |
| `src/flask/ctx.py:498` | 540 | 0.74 | 1.56 | yes |
| `src/flask/config.py:126` | 367 | 0.41 | 1.04 | yes |
| `src/flask/sessions.py:362` | 385 | 0.40 | 1.08 | yes |
| `src/flask/json/provider.py:150` | 215 | 0.70 | 1.04 | yes |
| `src/flask/cli.py:698` | 1126 | 0.39 | 1.30 | yes |
| `src/flask/wrappers.py:55` | 255 | 0.41 | 1.10 | yes |
| `src/flask/views.py:56` | 191 | 0.40 | 1.01 | yes |
| `src/flask/sansio/scaffold.py:709` | 800 | 0.41 | 1.46 | yes |
| `src/flask/templating.py:123` | 212 | 0.38 | 0.99 | yes |
| `src/flask/testing.py:136` | 298 | 0.41 | 0.77 | yes |
| `src/flask/debughelpers.py:23` | 179 | 0.76 | 1.12 | yes |
| `src/flask/app.py:880` | 1686 | 2.15 | 5.83 | yes |

Total: old 9.27 s, new 24.58 s. Median per line: old 0.41 s, new 1.12 s. Slowest line: old 2.15 s, new 5.83 s.
