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
| Cost / question | Paid-tier estimate from token counts and the per-provider price table in `backend/tracelore/llm.py` (empty for a model with no price). |
| GitHub calls, cache hit rate | HTTP requests per question; share of lookups answered from the cache. |
| No agent loop | Share of questions answered without the gap-filling agent ("deterministic first"). |
| Median time saved | Per question with a recorded `manual_minutes`: manual time minus TraceLore's time. |
| Error rate | Share of questions with no answer: model unavailable or timed out (after any fallback), quota, git or GitHub errors. Reported, never dropped. |
| Fallback rate | Share of questions where some request (agent, synthesis, verifier or judge) was answered by a fallback model. `results.json` lists every fallback and which model wrote each answer (`answered_by`). |

Every `tracelore ask` and every web investigation also appends one line to
`.tracelore/metrics.jsonl` (gitignored; `schema_version` 1) with stage timings, tokens, cost,
GitHub traffic, agent use, claim counts and confidence.

## Synthetic origin benchmark (no model)

```bash
cd backend
tracelore eval-synthetic                              # eval/synthetic/results.md and .json
tracelore eval-synthetic --finder-rev e94eec2         # same cases, v2 Origin Finder:
                                                      #   eval/synthetic/finder-e94eec2/
tracelore eval-synthetic --split v3_heldout           # print one split, publish nothing
tracelore bench origin-time ../eval/live/flask_lines.txt --repo ~/flask --rev 49943b5a94
                                                      # v2 vs v3 runtime on real files
```

**Versions and splits.** `eval/synthetic/v1/` is the first published run (v1 classifier,
commit 26b922d), kept unchanged as the baseline. v2 (e94eec2) changed two rules after v1 missed
two dev cases: a trailing comma is forgiven only when the next code token in the file is a
closing bracket (v1 also forgave a comma at the end of a diff hunk, so `TIMEOUT = 30,` in a "ruff
format" commit was skipped), and in `.js/.ts/.jsx/.tsx` semicolon-only differences count as
cosmetic. Both rules apply only when the commit looks like a formatter run (bot author or a
formatting word in the message). v3 (8a0d921) blames whole files so git's move detection works,
treats a Python statement with the same syntax tree as unchanged, maps import lines an import
sorter moved, and calls a Python re-indent into or out of an existing block a logic change.

Splits: the 28 **dev** cases are the ones v1 was measured on and v2 was fixed on. The 34
**v2_heldout** cases were written after v2 was committed and never used to change v2; v3 was then
built on them, so for v3 they are dev cases too. The 38 **v3_heldout** cases were written and
committed (00c0f24) after v3 and before v3 was run on them, then run once with no changes made
because of them. A version's score on the cases it was built on is not an unbiased estimate.
`--finder-rev` loads `origin.py` and `classifier.py` from an older commit, so every version can be
scored on every case.

Each case scripts a small git history where the gold commit is known by construction, then
hides it the way real histories do: trailing whitespace, quote style, formatter line splits and
joins, comments, 2-to-4-space re-indents (Python and JavaScript), prettier semicolons, a bot
commit, a commit listed in `.git-blame-ignore-revs`, renames, moves within and across files, a
re-indent into a new block, and stacks of these. **Controls** make a real logic change (a
constant, an operator, a tuple-making trailing comma, string or comment wording), sometimes under
a "Reformat with black" message or mixed into a formatting commit; their gold is that change,
so skipping it is an error. Commit dates are fixed, so SHAs and results repeat exactly.

Systems: plain `git blame`; the strong baseline `git blame -w -M -C -C`; the same with
`--ignore-revs-file`; and the Origin Finder. The table lists every miss, TraceLore's included.
This checks the Origin Finder only; it says nothing about the written answers.

## Live runs (no gold labels)

```bash
cd backend
tracelore bench live ../eval/live/flask_lines.txt --repo ~/flask --rev 49943b5a94 --max-rpm 10
```

Runs the full pipeline with the configured model on real lines and writes
`eval/live/live-<timestamp>.json` and `.md`: cited answers, abstentions, model failures
(evidence-only answers and errors, counted, never dropped), fallbacks and which model answered,
latency p50/p95, median time per stage, tokens (thinking separately) and cost. Each record keeps
the answer's claims, removed claims and the excerpts the claims cite. It does not score origin
correctness; that is what the labeled benchmark is for.

```bash
tracelore bench live ../eval/live/flask_lines.txt --repo ~/flask --rev 49943b5a94 --no-agent
tracelore bench judge-live ../eval/live/live-A.json ../eval/live/live-B.json \
    --judge-model gemini-3.8-flash          # eval/results/judge_check.csv + judge_summary.json
tracelore bench compare ../eval/live/live-A.json ../eval/live/live-B.json
```

`--no-agent` is the agent ablation. `judge-live` asks a judge model whether each final claim is
supported by its cited excerpts; the judge must differ from every model that answered in the run
and runs without fallbacks (a fallback could land on an answer model). `judge_check.csv` has the
claim, the cited excerpts, the verdict and an empty `human` column for spot checks; rerunning keeps
verdicts and human labels and only retries failed judgments. `compare` puts runs over the same
lines side by side: answers, claims, citation precision, latency and cost, then line by line.
Shares round down; times and costs round up.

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
export GEMINI_API_KEY=...     # or ANTHROPIC_API_KEY; GITHUB_TOKEN raises the GitHub rate limit
tracelore bench run --systems b0,b1,full,no_classifier,no_review_comments,no_verifier \
  --repo-map pallets/flask=~/flask --max-rpm 10
```

The run prints which provider and models it uses: answers, verifier and a **different** judge
model for citation precision (both are recorded in `results.md` and `results.json`).

**Thinking level is part of the configuration.** Gemini 3 models always think, so a run is only
comparable to another at the same per-role levels (`TRACELORE_THINKING_AGENT`, `_SYNTHESIS`,
`_VERIFIER`, `_JUDGE`; see the main README). The levels are written to `results.json` (under
`versions.thinking`), shown in `results.md`, stored in `llm/<provider>/models.json` with the
recordings, and part of the `--resume` fingerprint, so a changed level starts a fresh run.
`metrics.jsonl` logs thinking tokens separately from the rest of the output. It refuses
to score the fake model or evidence-only mode (no key).

**Free tier.** `--max-rpm` spaces live model calls; check your project's per-minute and per-day
limits in AI Studio (https://aistudio.google.com/rate-limit) and stay under them. A 429 is
retried with backoff (honoring Google's suggested delay). When the daily quota runs out the run
stops, keeping every finished prediction in `results/checkpoint.jsonl`; after the quota resets
(midnight Pacific), rerun the same command with `--resume`. A question where the model failed
counts as an error, not as an answer, and is run again on resume. Costs are logged as paid-tier
estimates, with `free_tier: true` in the metrics.

Every GitHub and model response is recorded under `fixtures/` (`github/` and
`llm/<provider>/`, where `models.json` names the models used). Later runs with `--replay` use
only those recordings and the provider and models they were made with: no keys, no network, no
cost, same numbers. CI runs `tracelore bench run --ci --replay` once `fixtures/llm/` exists, so
commit the fixtures for the `ci: true` questions.

Each run is saved as `results/run-<timestamp>.json` (every prediction, claim judgment and
version) with a Markdown table next to it. A run over all labeled questions (no `--ci`, no
`--limit`) also replaces [`results.md`](results.md) and `results.json`, which the README links to.

Note: changing a prompt, model or effort setting changes the request, so old recordings no longer
match. Re-record (run without `--replay`) after such changes.
