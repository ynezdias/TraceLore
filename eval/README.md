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

## Metrics

A metric with no data is shown as `–`, never as zero.

| Metric | Meaning |
|---|---|
| Origin accuracy | The predicted origin commit matches the gold SHA. |
| Evidence recall@5 | Share of the gold supporting artifacts among the top 5 evidence items. |
| Citation precision | Share of final claims a judge model finds supported by their cited excerpts (every judgment is saved for spot checks). |
| Abstention accuracy / F1 | Said "not documented" exactly when gold says `answerable: false`; F1 treats "should abstain" as the positive class. |
| Claims removed / answer | Draft claims dropped by the citation check plus the fact-checking verifier. |
| Latency p50 / p95, time per stage | Wall time per question, and the median per stage: origin, github (evidence gathering), agent, synthesize, verify. |
| Cost / question | From token counts and the price table in `backend/tracelore/llm.py`. |
| GitHub calls, cache hit rate | HTTP requests per question; share of lookups answered from the cache. |
| No agent loop | Share of questions answered without the gap-filling agent ("deterministic first"). |
| Median time saved | Per question with a recorded `manual_minutes`: manual time minus TraceLore's time. |

Every `tracelore ask` and every web investigation also appends one line to
`.tracelore/metrics.jsonl` (gitignored; `schema_version` 1) with stage timings, tokens, cost,
GitHub traffic, agent use, claim counts and confidence.

## Labeling questions

```bash
cd backend
tracelore label new --repo ~/flask
```

It asks for the revision, file, lines, question and category, then **starts a timer**. Answer
the question by hand (git blame, git log, the GitHub UI), without TraceLore, and press Enter
when you have it: that time becomes `manual_minutes`. It then asks for the origin commit, the
supporting artifacts (`pr:12, issue:34, review_comment:56`), whether it is answerable and a
one-line rationale, and writes `benchmark/questions/qNNN.yaml`. Add `--compare` to see what
TraceLore finds, only after the label is saved.

Label by hand, not from TraceLore's output, or the benchmark only measures agreement with
itself. (`tracelore bench new FILE:LINES` still writes an empty template, without timing.)

Aim for 30–50 questions across the four categories (`documented`, `cosmetic_crossing`,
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

Each run is saved as `results/run-<timestamp>.json` (every prediction, claim judgment and
version) with a Markdown table next to it. A run over all labeled questions (no `--ci`, no
`--limit`) also replaces [`results.md`](results.md) and `results.json`, which the README links to.

Note: changing a prompt, model or effort setting changes the request, so old recordings no longer
match. Re-record (run without `--replay`) after such changes.
