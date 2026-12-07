# TraceLore roadmap

## Week 1: Git engine + Origin Finder
- [x] Repo setup, CI, safe `git` subprocess wrapper
- [x] `tracelore blame` with `-w -M -C -C --line-porcelain` parsing
- [x] `git log -L` line-history wrapper
- [x] Cosmetic-commit classifier (whitespace, rename, token-equivalent, ignore-revs, bulk, bot)
- [x] `find_origin` loop using `--ignore-revs`
- [x] `tracelore trace` command printing origin, chain and skipped commits
- **Exit check:** correct origin on at least 8 of 10 hand-picked tricky lines

## Week 2: GitHub linking + storage
- [x] GitHub client with ETag cache on disk (Postgres later)
- [x] PR linking: commit-to-PR API, `(#N)` subject, merge-commit message
- [x] Review comments filtered to the selected hunk; linked issues
- [x] Evidence model and tiers
- [ ] Label the first 20 benchmark questions
- **Exit check:** CLI prints a ranked evidence list for any line

## Week 3: Agent + synthesis
- [ ] Phase 2 gap-filling loop (LangGraph) with budgets
- [ ] Answer schema, synthesis, claim verifier, rule-based confidence
- [ ] First eval run vs. B0 baseline
- **Exit check:** end-to-end cited answers from the CLI; first numbers recorded

## Week 4: Web UI
- [ ] Next.js app, code viewer, line selection
- [ ] SSE progress, answer, timeline, evidence cards
- **Exit check:** someone else can run an investigation unaided

## Week 5: Evaluation + launch
- [ ] 50 benchmark questions, B1 + ablations, fixtures in CI
- [ ] Deploy; README results table; 2-minute demo video; write-up
- **Exit check:** public URL, results table, video
