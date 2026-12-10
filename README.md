# TraceLore

**Understand the code. Uncover the why.**

TraceLore explains why any line of code exists. Select a line, and it traces the line back to the change that actually introduced it (skipping formatting, rename and lint commits), gathers the pull request, review comments and issues behind that change, and returns a short explanation where every claim is cited. When the history doesn't record a reason, it says so instead of guessing.

> Status: weeks 1–5 built (CLI, API, web app, eval harness). Benchmark labeling and the first
> live eval run are in progress, so there are no results to report yet. See the
> [project plan](docs/TraceLore_Project_Plan_v2.pdf) and [roadmap](docs/ROADMAP.md).

## How it works

```
select lines ─▶ Origin Finder ─▶ evidence (tiers 1-4) ─▶ gaps? ─▶ bounded agent ─▶ synthesis ─▶ checks ─▶ answer
                 git only          GitHub API, cached      rules     read-only tools   Claude     code + verifier
```

1. **Origin Finder (deterministic).** `git blame -w -M -C -C` with `--ignore-revs`, repeated, walks
   past formatting, rename, lint and bulk commits to the change that gave the lines their meaning.
   Re-indents into a new block are reported as block changes, not skipped silently.
2. **Evidence (deterministic).** The origin commit is linked to its PR (commit-to-PR API, `(#N)`
   subjects, merge messages), then to line-anchored review comments and linked issues. Every item
   gets a stable ID (`pr:4812`, `review_comment:991`, `commit:abc123def456`) and a tier: 1 directly
   linked, 2 linked from the PR, 3 followed reference, 4 possibly related.
3. **Gap check (rules).** Missing PR, unfollowed references, reverts, unconfirmed `closes #N`, or a
   custom question open a gap. No gaps, no agent.
4. **Bounded agent (Claude, LangGraph).** Read-only tools (`get_issue`, `get_pr_discussion`,
   `get_commit_diff`, `search_history`, ...) with hard budgets: 8 tool calls, 60 s, 200k tokens.
   Repository text is wrapped as untrusted data, and the agent cannot run code or write anything.
5. **Synthesis and checks.** Claude writes claims that each cite evidence IDs. Code drops claims
   citing unknown IDs. A second, cheaper model (Sonnet) marks each claim supported, partial or
   unsupported, and unsupported claims are removed. Confidence comes from rules over the
   evidence, not from the model. TraceLore **abstains** (says "no documented reason") unless a
   direct claim backed by tier 1–2 evidence survives.

Without a Claude login or API key, TraceLore still runs and shows the origin, timeline and ranked
evidence without a written answer.

## Getting started

Requires Python 3.11+, git and Node 22 (for the web app).

```bash
cd backend
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev,server]"

ant auth login            # Claude sign-in (or set ANTHROPIC_API_KEY); optional
export GITHUB_TOKEN=...   # optional, raises GitHub rate limits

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
| Model | Claude Opus 5.5 (agent, synthesis), Sonnet 5.5 (verifier), Anthropic Python SDK with server-side refusal fallbacks |
| Agent loop | LangGraph state graph with tool, time and token budgets |
| API | FastAPI, Server-Sent Events, SQLAlchemy (SQLite locally, Postgres in Docker) |
| Web | Next.js 16, React 19, TypeScript, Tailwind, Shiki |
| Quality | pytest (62 tests, no network), ruff, ESLint, GitHub Actions |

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
    llm.py        # Claude client, record/replay, scripted test model
  tests/
frontend/         # Next.js web app
eval/
  benchmark/      # labeled questions and gold answers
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

## License

MIT
