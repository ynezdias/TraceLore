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
- [x] Phase 2 gap-filling loop (LangGraph) with budgets (8 tool calls, 60 s, 200k tokens)
- [x] Read-only agent tools with input validation; untrusted repo text wrapped and escaped
- [x] Answer schema, synthesis, citation check, claim verifier (Sonnet), rule-based confidence
- [x] Abstention decided by code; evidence-only mode when no model is configured
- [x] Record/replay for GitHub and model responses
- [ ] First eval run vs. B0 baseline (needs labeled questions and a Claude login)
- **Exit check:** end-to-end cited answers from the CLI; first numbers recorded

## Week 4: Web UI
- [x] FastAPI: repositories (clone in background), tree, file, investigations, SSE events
- [x] Next.js app, Shiki code viewer, click/shift/drag line selection
- [x] Live steps, answer with citation chips, confidence, timeline, evidence cards
- [ ] Hallway test: someone else runs an investigation unaided
- **Exit check:** someone else can run an investigation unaided

## Week 5: Evaluation + launch
- [x] Benchmark runner: B0, B1, full and three ablations; metrics and results table
- [x] `tracelore bench new` for labeling; replay job in CI (runs once fixtures exist)
- [x] Dockerfiles and docker compose (Postgres, API, web)
- [ ] Label 50 benchmark questions (by hand, not from TraceLore output)
- [ ] Record fixtures and run the full eval; README results table
- [ ] Deploy (web on Vercel, API on Render/Fly); 2-minute demo video; write-up
- **Exit check:** public URL, results table, video

## Known gaps vs. the plan
- Schema is created with SQLAlchemy `create_all`; no Alembic migrations yet.
- Clones are full `--no-checkout` clones, not blobless (blame needs the blobs anyway).
- Evidence ranking has no BM25 tie-break yet.
- The timeline is built from evidence dates by code rather than written by the model.
