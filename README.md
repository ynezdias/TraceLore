# TraceLore

**Understand the code. Uncover the why.**

TraceLore explains why any line of code exists. Select a line, and it traces the line back to the change that actually introduced it (skipping formatting, rename and lint commits), gathers the pull request, review comments and issues behind that change, and returns a short explanation where every claim is cited. When the history doesn't record a reason, it says so instead of guessing.

> Status: weeks 1–5 built (CLI, API, web app, eval harness). Benchmark labeling and the first
> live eval run are in progress, so there are no results to report yet. See the
> [project plan](docs/TraceLore_Project_Plan_v2.pdf) and [roadmap](docs/ROADMAP.md).

## How it works

```
select lines ─▶ Origin Finder ─▶ evidence (tiers 1-4) ─▶ gaps? ─▶ bounded agent ─▶ synthesis ─▶ checks ─▶ answer
                 git only          GitHub API, cached      rules     read-only tools   LLM        code + verifier
```

1. **Origin Finder (deterministic).** `git blame -w -M -C -C` with `--ignore-revs`, repeated, walks
   past formatting, rename, lint and bulk commits to the change that gave the lines their meaning.
   Re-indents into a new block are reported as block changes, not skipped silently.
2. **Evidence (deterministic).** The origin commit is linked to its PR (commit-to-PR API, `(#N)`
   subjects, merge messages), then to line-anchored review comments and linked issues. A block
   change's PR is fetched too, with the issues its description references. Every item
   gets a stable ID (`pr:4812`, `review_comment:991`, `commit:abc123def456`) and a tier: 1 directly
   linked, 2 linked from the PR, 3 followed reference, 4 possibly related.
3. **Gap check (rules).** The agent runs only for a concrete gap: an unfollowed `#N` or commit
   reference, no PR for the origin or for a block change, or a revert whose message gives no
   reason. An unconfirmed `closes #N` or a custom question is passed to the agent when it runs,
   but doesn't start it. No concrete gap, no agent.
4. **Bounded agent (LLM, LangGraph).** Read-only tools (`get_issue`, `get_pr_discussion`,
   `get_commit_diff`, `search_history`, ...). Its first turn must call a tool (`tool_choice`
   "any"; Gemini function-calling mode `ANY`). Hard budgets: 8 tool calls, 30 s
   (`TRACELORE_AGENT_BUDGET_S`), 200k tokens. The time budget is enforced: each model call gets
   the time left as its deadline and is cut off there, and the answer notes what was skipped.
   Repository text is wrapped as untrusted data, and the agent cannot run code or write anything.
5. **Synthesis and checks.** The model writes claims that each cite evidence IDs. Code drops claims
   citing unknown IDs. A second, cheaper model marks each claim supported, partial or
   unsupported, and unsupported claims are removed. Confidence comes from rules over the
   evidence, not from the model. TraceLore **abstains** (says "no documented reason") unless a
   direct claim backed by tier 1–2 evidence survives.

Models: **Gemini** (free tier works) or **Claude**, chosen with `TRACELORE_LLM_PROVIDER` or by
which key is set (`GEMINI_API_KEY` first, then `ANTHROPIC_API_KEY`). Keys are read from a
`.env` file (repo root or any parent of the working directory; never committed). With no key,
TraceLore runs in evidence-only mode and says so: the origin, timeline and ranked evidence,
without a written answer (`TRACELORE_LLM=off` does the same on purpose). A fake model that writes
labeled placeholders runs only with `TRACELORE_LLM_PROVIDER=fake`, for tests.

| Provider | Answers and agent | Verifier | Benchmark judge |
|---|---|---|---|
| `gemini` | `gemini-3.8-flash` | `gemini-3.5-flash-lite` | `gemini-3.6-flash` |
| `anthropic` | `claude-opus-5-5` | `claude-sonnet-5-5` | `claude-opus-5-5` |

Override any of them with `TRACELORE_MODEL`, `TRACELORE_VERIFIER_MODEL`, `TRACELORE_JUDGE_MODEL`.

Each role also has a thinking level, set with `TRACELORE_THINKING_AGENT`, `_SYNTHESIS`,
`_VERIFIER` and `_JUDGE`. Gemini defaults: agent `low`, synthesis `low`, verifier `minimal`,
judge `medium` (Gemini levels: minimal, low, medium, high). Claude keeps medium, high, medium,
high. **Gemini 3 models always think** (there is no "off"), so the level is a recorded setting:
it is stored with every investigation's metrics, in recordings, and in the benchmark's
`results.json`, and thinking tokens are logged separately. Each model request also has a timeout
(`TRACELORE_LLM_TIMEOUT_S`, default 60 s).

**Fallback chain.** When a model answers 503 UNAVAILABLE or times out, the request is retried
once on the next model in `TRACELORE_MODEL_FALLBACKS` (Gemini default:
`gemini-3.6-flash,gemini-3.5-flash-lite`; an empty value turns it off). It never happens
silently: the CLI and the web app show each fallback and which model wrote the answer, and
`answered_by` plus every fallback (role, requested model, model used, reason) are stored in the
answer, `metrics.jsonl` and the benchmark's `results.json`.
On Gemini's free tier Google may use prompts to improve its products, so TraceLore warns at
startup: use public repositories only (set `TRACELORE_GEMINI_TIER=paid` on a paid key).

## Getting started

Requires Python 3.11+, git and Node 22 (for the web app).

```bash
cd backend
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev,server]"

cp ../.env.example ../.env  # then fill in GEMINI_API_KEY (free key from Google AI Studio) and,
                           # optionally, GITHUB_TOKEN. For Claude: ant auth login (then
                           # TRACELORE_LLM_PROVIDER=anthropic) or ANTHROPIC_API_KEY.

tracelore trace src/flask/app.py:1186 --repo ~/flask --rev 54e05a28   # origin only, no network
tracelore ask src/flask/app.py:1186-1187 --repo ~/flask --rev 54e05a28   # cited answer
tracelore ask src/flask/app.py:1186 --repo ~/flask --rev 54e05a28 --no-llm   # evidence only
pytest
```

Web app:

```bash
cd backend && tracelore serve                               # API on http://localhost:8000
cd frontend && npm install && npm run dev                   # UI on http://localhost:3000
```

Or everything (Postgres, API, web) with Docker: `docker compose up --build`.

## Stack

| Part | Tools |
|---|---|
| Git analysis | git CLI (blame, log -L, diff) through a safe subprocess wrapper |
| GitHub | REST API via httpx, ETag cache on disk, recorded responses for replay |
| Models | One Messages-API-shaped interface: Gemini through the google-genai SDK (function calling, JSON-schema output, thought signatures, 429 backoff), or Claude through the Anthropic SDK (server-side refusal fallbacks) |
| Agent loop | LangGraph state graph with tool, time and token budgets |
| API | FastAPI, Server-Sent Events, SQLAlchemy (SQLite locally, Postgres in Docker) |
| Web | Next.js 16, React 19, TypeScript, Tailwind, Shiki |
| Quality | pytest (130 tests, no network), ruff, ESLint, GitHub Actions |

## Repository layout

```
backend/
  tracelore/
    git_engine/   # blame, log -L, diffs, Origin Finder, cosmetic-commit classifier
    github/       # PR, review comment and issue retrieval with caching
    pipeline/     # phase 1 deterministic evidence gathering and ranking
    agent/        # phase 2 gap-filling loop, tools, prompts, synthesis, verifier, confidence
    api/          # FastAPI app, SSE streaming, storage, repository cloning
    evaluation/   # benchmark runner and metrics
    investigation.py  # the end-to-end pipeline used by the CLI, API and benchmark
    llm.py        # provider config, Claude client, prices, record/replay, fake and test models
    gemini.py     # Gemini client: request/response translation, retries
    metrics.py    # one metrics.jsonl line per investigation
  tests/
frontend/         # Next.js web app
eval/
  benchmark/      # labeled questions and gold answers
  synthetic/      # synthetic origin benchmark results (tracelore eval-synthetic)
  live/           # live reliability runs (tracelore bench live)
  fixtures/       # recorded GitHub and model responses for repeatable eval runs
docs/             # project plan and roadmap
```

## Evaluation

TraceLore is compared with a `git blame` + LLM summary baseline (B0), phase 1 without the agent
or verifier (B1), and ablations without the classifier, review comments or verifier, on
hand-labeled questions (`tracelore label new` times how long each took to answer by hand).

Measured: origin-commit accuracy, evidence recall@5, citation precision, abstention accuracy,
claims removed by the checker, latency per stage, cost, GitHub calls and cache hit rate, share
answered without the agent loop, and time saved against the manual answer.

**Results: [eval/results.md](eval/results.md)**, written by the latest full `tracelore bench run`.
None yet: the benchmark is still being labeled. How to label and run it:
[eval/README.md](eval/README.md).

**Origin Finder on synthetic histories: [eval/synthetic/results.md](eval/synthetic/results.md)**
(`tracelore eval-synthetic`, no model, no network). Scripted repositories where the right
commit is known by construction: formatter runs, quote and comment changes, renames, moves
across files, `.git-blame-ignore-revs`, bot commits, block changes, and 21 controls with a
real logic change that must not be skipped (62 cases: 28 dev, 34 held-out; see Results).
Scored against plain `git blame` and `git blame -w -M -C -C` on the whole file (with and without
the ignore-revs file); the misses are listed too.

**Live runs: `eval/live/`** (`tracelore bench live LINES --repo PATH --max-rpm N`): real lines,
the configured model, no gold labels. They report cited-answer rate, model failures, fallbacks,
latency per stage and tokens (thinking included), not correctness.

## Results

Measured on 2026-12-10. Percentages round down; times and costs round up. Every number links to
the file it comes from; nothing here is estimated.

### 1. Synthetic origin benchmark (no model)

Scripted git histories with a known origin commit ([eval/synthetic/](eval/synthetic/),
`tracelore eval-synthetic`). Controls make a real logic change, so skipping it is an error.
**v1** is the classifier as first published (commit 26b922d); **v2** forgives a trailing comma
only before a closing bracket and treats Prettier semicolon changes in JS/TS as cosmetic (both
only in formatter-looking commits). The **dev** cases are the ones v2 was fixed on, so its dev
score is optimistic; the **held-out** cases were written after the v2 fix was committed and run
once, with no changes made because of them.

| Case set | Cases | `git blame` | `git blame -w -M -C -C` | + ignore-revs file | TraceLore v1 | TraceLore v2 |
|---|---|---|---|---|---|---|
| v1 run as published ([v1/](eval/synthetic/v1/results.md)); blame baselines used `-L` | 28 | 12/28 (42%) | 17/28 (60%) | 18/28 (64%) | 26/28 (92%) | – |
| Dev | 28 | 12/28 (42%) | 18/28 (64%) | 19/28 (67%) | 26/28 (92%) | 28/28 (100%) |
| **Held-out** | 34 | 10/34 (29%) | 21/34 (61%) | 22/34 (64%) | 24/34 (70%) | 27/34 (79%) |
| All | 62 | 22/62 (35%) | 39/62 (62%) | 41/62 (66%) | 50/62 (80%) | 55/62 (88%) |

Held-out by category:

| Category | Cases | `git blame` | `-w -M -C -C` | + ignore-revs file | TraceLore v1 | TraceLore v2 |
|---|---|---|---|---|---|---|
| Cosmetic edits | 14 | 0/14 (0%) | 3/14 (21%) | 4/14 (28%) | 8/14 (57%) | 10/14 (71%) |
| Renames and moves | 6 | 1/6 (16%) | 6/6 (100%) | 6/6 (100%) | 4/6 (66%) | 4/6 (66%) |
| Re-indented into a new block | 4 | 0/4 (0%) | 4/4 (100%) | 4/4 (100%) | 4/4 (100%) | 4/4 (100%) |
| Controls (real logic change) | 10 | 9/10 (90%) | 8/10 (80%) | 8/10 (80%) | 8/10 (80%) | 9/10 (90%) |

- TraceLore v2's held-out misses: `isort` (imports reordered), `redundant_parens` and `hex_case`
  (ruff normalizations that change tokens), `black_split_condition` (black adds parentheses),
  `copy_then_delete` (a copy in one commit, the delete in the next), `move_within_file_js`, and
  one false skip, `dedent_format_msg` (a real re-indent out of an `if`, in a commit titled
  "Reformat").
- On held-out **moves**, whole-file `git blame -w -M -C -C` beats TraceLore (6/6 vs 4/6).
  TraceLore's own blame uses `-L`, which hides moves from git's copy detection; changing that
  would be tuning on the held-out set, so it is left for a later version.
- The v1 table understated the blame baselines: blaming one line with `-L` hides moves from
  `-M`/`-C`. The baselines now blame the whole file; the v1 file is kept unchanged.
- The held-out cases were written by the same author as the classifier fix, so they are less
  independent than cases written by someone else.

### 2. Live run on Flask (Gemini free tier, no gold labels)

[eval/live/live-20261210-191746.md](eval/live/live-20261210-191746.md): 15 Flask lines at
`49943b5a94`, answers `gemini-3.6-flash`, verifier `gemini-3.5-flash-lite`, fallback chain
`gemini-3.6-flash` → `gemini-3.5-flash-lite`, `--max-rpm 10`. This run used the earlier agent
rule (agent for any gap, no forced tool call).

| Metric | Value |
|---|---|
| Cited answers | 12/15 (80%), one of which abstained |
| Model failures | 3/15 (20%): all three hit the free-tier **daily quota** for `gemini-3.6-flash` and returned evidence only |
| Fallback used | 6/15 lines (40%): five 503 "high demand", one 60 s timeout; 6 of the 12 answers were written by `gemini-3.5-flash-lite` |
| Cited answers under 45 s / 60 s | 7/12 / 9/12 |
| Latency p50 / p95 (all 15 lines) | 27.3 s / 110.7 s; the slowest line took 546.4 s (a retry bug, fixed in 26b922d) |
| Median time per stage | origin 0.7 s, GitHub 1.4 s, agent 33.1 s, synthesis 11.4 s, verifier 5.2 s |
| Agent | ran on 5 lines, stopped at its 30 s budget every time, 0 tool calls |
| Claims removed by the checks | 0 over 12 written answers (19 final claims) |
| Abstention rate | 1/12 written answers (8%) |
| Citation precision | not measured for this run: it did not save claim texts or cited excerpts |
| Model calls / tokens in, out, thinking | 26 / 39,878, 4,395, 95 |
| Cost (paid-tier estimate; nothing was billed) | $0.0313 total, $0.0021 per line |
| GitHub requests (no token) | 57 |

<!-- live-rerun:pending -->
**Pending:** a rerun after the quota reset with the new agent rule (agent only for a concrete
gap, first turn must call a tool), an ablation without the agent on the same lines, and citation
precision from a judge model that did not write the answers (`gemini-3.8-flash`, no fallback),
with every judgment in `eval/results/judge_check.csv` for hand checking.
<!-- /live-rerun:pending -->

Free-tier caveats: Gemini's free tier has a daily request quota (it resets at midnight Pacific)
and frequent 503s at peak load, so failures and fallbacks above reflect Google's load as much as
TraceLore. Model names are Gemini preview models as of the run date. Costs are what the paid
tier would have charged.

### 3. Hand-verified Flask lines

[eval/origin_cases.csv](eval/origin_cases.csv): three Flask lines whose origin commit was checked
by hand (`tracelore eval-origin ../eval/origin_cases.csv`, no model).

| Line | What hides the origin | `git blame` | `-w -M -C -C` | + ignore-revs file | TraceLore |
|---|---|---|---|---|---|
| `src/flask/app.py:1186-1187` @ 54e05a28 | ruff formatter split, a move, type-ignore comments | ✗ | ✗ | ✗ | ✓ `cf1641e5b` (4 commits skipped) |
| `src/flask/app.py:1276-1277` @ 54e05a28 | ruff formatter split, type-ignore change | ✗ | ✗ | ✗ | ✓ `44ffe6c6d` (2 skipped) |
| `src/flask/sansio/app.py:639` @ 49943b5a | re-indented into an `if` block by a 2026 fix | ✗ | ✓ | ✓ | ✓ `3b31df81a` (block change e82db2ca3a reported) |
| **Total** | | 0/3 | 1/3 | 1/3 | 3/3 |

Flask has no `.git-blame-ignore-revs`, so that column equals the one before it. Three lines are
a spot check, not a benchmark.

## License

MIT
