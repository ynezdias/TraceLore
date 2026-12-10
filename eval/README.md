# Evaluation

TraceLore is scored on a hand-labeled benchmark (plan section 9) against two baselines:

| System | What it does |
|---|---|
| `b0` | Plain `git blame` on the lines, then the model summarizes that one commit. No verifier. |
| `b1` | TraceLore phase 1 (Origin Finder + evidence) with synthesis, but no agent and no verifier. |
| `full` | Everything: Origin Finder, evidence tiers, bounded agent, synthesis, verifier. |
| `no_classifier` | `full` without the cosmetic-commit classifier (ablation). |
| `no_review_comments` | `full` without line-anchored review comments (ablation). |
| `no_verifier` | `full` without the claim verifier (ablation). |

Metrics: origin-commit accuracy, evidence recall@5 (against the gold supporting artifacts),
citation precision (a judge model checks each claim against its cited excerpts), abstention F1
(the positive class is "should abstain"), latency p50/p95, cost per question, and the manual time
it took to answer each question by hand.

## Labeling questions

```bash
cd backend
tracelore bench new src/flask/app.py:1186-1187 --repo ~/flask --rev 54e05a28 -q "Why pass request.environ?"
```

This writes `benchmark/questions/qNNN.yaml` with the gold section empty. Fill it in **by hand**
from the history on GitHub (blame view, PRs, issues), not from TraceLore's output, or the
benchmark only measures agreement with itself. Questions with an empty `gold.origin_sha` are skipped.

Aim for about 50 questions across the four categories (`documented`, `cosmetic_crossing`,
`multi_change`, `unanswerable`), and mark 5–10 small ones `ci: true`.

## Running

```bash
cd backend
ant auth login          # or set ANTHROPIC_API_KEY; GITHUB_TOKEN raises the GitHub rate limit
tracelore bench run --systems b0,b1,full,no_classifier,no_review_comments,no_verifier \
  --repo-map pallets/flask=~/flask
```

Every GitHub and model response is recorded under `fixtures/` (`github/` and `llm/`). Later runs
with `--replay` use only those recordings: no network, no cost, same numbers. CI runs
`tracelore bench run --ci --replay` once `fixtures/llm/` exists, so commit the fixtures for the
`ci: true` questions.

Results go to `results/run-<timestamp>.json` (every prediction, claim judgment and version)
and a markdown table next to it for the README.

Note: changing a prompt, model or effort setting changes the request, so old recordings no longer
match. Re-record (run without `--replay`) after such changes.
