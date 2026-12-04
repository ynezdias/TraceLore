# TraceLore

**Understand the code. Uncover the why.**

TraceLore explains why any line of code exists. Select a line, and it traces the line back to the change that actually introduced it (skipping formatting, rename and lint commits), gathers the pull request, review comments and issues behind that change, and returns a short explanation where every claim is cited. When the history doesn't record a reason, it says so instead of guessing.

> Status: early development (week 1 of 5). See the [project plan](docs/TraceLore_Project_Plan_v2.pdf).

## How it works

1. **Origin Finder.** Uses `git blame -w -M -C -C` with `--ignore-revs` to walk past cosmetic commits to the meaningful origin of a line.
2. **Evidence gathering.** Links commits to PRs, line-anchored review comments and linked issues, then ranks evidence into tiers.
3. **Bounded agent.** Fills remaining gaps with read-only tools, within strict tool-call, time and token budgets.
4. **Grounded answer.** Every claim cites evidence IDs; a verifier removes unsupported claims; confidence is computed from evidence rules.

## Repository layout

```
backend/
  tracelore/
    git_engine/   # blame, log -L, diffs, Origin Finder, cosmetic-commit classifier
    github/       # PR, review comment and issue retrieval with caching
    pipeline/     # phase 1 deterministic evidence gathering and ranking
    agent/        # phase 2 bounded gap-filling loop and synthesis
    api/          # FastAPI app and SSE streaming
  tests/
frontend/         # Next.js web app
eval/
  benchmark/      # labeled questions and gold answers
  fixtures/       # recorded GitHub responses for repeatable eval runs
docs/             # project plan and roadmap
```

## Getting started

Requires Python 3.11+ and git.

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

tracelore blame /path/to/repo src/module.py -L 40,45
pytest
```

## Roadmap

Detailed checklist: [docs/ROADMAP.md](docs/ROADMAP.md)

| Week | Milestone |
|---|---|
| 1 | Git engine and Origin Finder CLI (`tracelore trace`) |
| 2 | GitHub linking, caching, evidence tiers; start benchmark labeling |
| 3 | Bounded agent, synthesis, verifier; first eval vs. baseline |
| 4 | Web UI |
| 5 | Full evaluation, deployment, demo |

## Evaluation

Results will be reported here against a `git blame` + LLM summary baseline: origin-commit accuracy, evidence recall, citation precision and abstention F1.

## License

MIT
