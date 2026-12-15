"""TraceLore HTTP API (plan section 10).

  POST /api/repositories              register and clone a public GitHub repo
  GET  /api/repositories/{id}         status of a repo (cloning | ready | failed)
  GET  /api/repositories/{id}/tree    file list at a revision
  GET  /api/repositories/{id}/file    file contents at a revision
  POST /api/investigations            start an investigation
  GET  /api/investigations/{id}       status, answer and evidence
  GET  /api/investigations/{id}/events  live step summaries (Server-Sent Events)

TRACELORE_PRELOAD_REPOS (comma-separated GitHub URLs) registers and clones repos at startup.
Demo mode (tracelore/api/demo.py): recorded answers for preset lines, a daily limit of live answers
per visitor (TRACELORE_LIVE_ANSWERS_PER_DAY), and evidence-only answers once Gemini's daily quota
is used up.
Clones and investigations run on a small thread pool. Steps are written to the database as they
happen, and the SSE endpoint streams them from there, so a page reload can replay the stream.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from tracelore import __version__
from tracelore.api.db import (
    AgentStep,
    EvidenceRow,
    Investigation,
    Repository,
    make_sessionmaker,
    now,
)
from tracelore.api.demo import (
    LIMIT_NOTICE,
    QUOTA_NOTICE,
    LiveLimit,
    QuotaGuard,
    Recordings,
    client_ip,
)
from tracelore.api.repos import (
    RepoError,
    check_repo,
    clone_or_update,
    list_files,
    parse_repo_url,
    read_file,
    resolve,
)
from tracelore.env import load_env
from tracelore.git_engine.git import GitError
from tracelore.github.client import GitHubClient
from tracelore.investigation import (
    DEFAULT_QUESTION,
    InvestigationError,
    Options,
    Step,
    investigate,
    read_selection,
)
from tracelore.llm import LLMError, default_llm, llm_disabled, model_config
from tracelore.metrics import log_metrics, metrics_record

load_env()   # keys and settings from .env (never printed), before app.state reads the environment

log = logging.getLogger("tracelore")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Said once at startup, in the server log; /api/health carries it for the web page.
    try:
        config = model_config()
        warning = config.warning
        if config.enabled and not llm_disabled():
            log.info("LLM provider %s: answers %s, verifier %s", config.provider, config.model,
                     config.verifier_model)
    except LLMError as exc:
        warning = str(exc)
    if warning and not llm_disabled():
        log.warning(warning)
    preload_repos()
    yield


def preload_repos() -> list[str]:
    """Register and clone the repos in TRACELORE_PRELOAD_REPOS (comma-separated GitHub URLs)
    at startup, so a demo deploy opens with them ready. Same checks as POST /api/repositories:
    public github.com repos only."""
    started = []
    for url in filter(None, (u.strip() for u in
                             os.environ.get("TRACELORE_PRELOAD_REPOS", "").split(","))):
        try:
            started.append(add_repository(RepoIn(url=url))["id"])
        except HTTPException as exc:
            log.warning("Not preloading %s: %s", url, exc.detail)
    return started


app = FastAPI(title="TraceLore", version=__version__, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.environ.get(
        "TRACELORE_CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000").split(",")],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
app.state.sessions = None                     # created on first use (tests swap in their own)
app.state.llm_factory = default_llm
app.state.github_factory = GitHubClient.from_env
app.state.clone_dir = Path(os.environ.get("TRACELORE_CLONE_DIR", ".tracelore/clones"))
app.state.executor = ThreadPoolExecutor(max_workers=int(os.environ.get("TRACELORE_WORKERS", 4)))
app.state.demos = None                        # recorded answers, loaded on first use
app.state.live_limit = LiveLimit.from_env()
app.state.quota = QuotaGuard()
app.state.proxy_hops = int(os.environ.get("TRACELORE_PROXY_HOPS", 0))


def demos() -> Recordings:
    if app.state.demos is None:
        app.state.demos = Recordings.load()
    return app.state.demos


def visitor(request: Request) -> str:
    return client_ip(request.client.host if request.client else None,
                     request.headers.get("x-forwarded-for"), app.state.proxy_hops)


def sessions():
    if app.state.sessions is None:
        app.state.sessions = make_sessionmaker()
    return app.state.sessions


def _get(model: Any, key: str) -> Any:
    with sessions()() as s:
        row = s.get(model, key)
    if row is None:
        raise HTTPException(404, f"{model.__name__} not found")
    return row


def _ready_repo(repo_id: str) -> Repository:
    repo = _get(Repository, repo_id)
    if repo.status != "ready":
        raise HTTPException(409, f"Repository is {repo.status}")
    return repo


# -- repositories ------------------------------------------------------------------------------


class RepoIn(BaseModel):
    url: str


@app.get("/api/health")
def health(request: Request) -> dict[str, Any]:
    llm = app.state.llm_factory()
    body: dict[str, Any] = {"ok": True, "version": __version__,
                            "llm": "off" if llm is None else getattr(llm, "provider", "unknown"),
                            "github_token": bool(os.environ.get("GITHUB_TOKEN")),
                            "demo": {"recordings": len(demos()),
                                     "live_answers_per_day": app.state.live_limit.per_day or None,
                                     "quota_used_up": app.state.quota.exhausted(),
                                     # the address the daily limit counts (check it after a deploy)
                                     "client_ip": visitor(request)}}
    if llm is not None:
        config = model_config()
        body.update(models={"answer": config.model, "verifier": config.verifier_model},
                    free_tier=config.free_tier, warning=config.warning)
    elif not llm_disabled() and (notice := model_config().warning):
        body["warning"] = notice                      # why it is evidence-only (no key set)
    return body


@app.get("/api/repositories")
def list_repositories() -> list[dict[str, Any]]:
    with sessions()() as s:
        return [r.to_dict() for r in s.scalars(select(Repository).order_by(Repository.created_at))]


@app.post("/api/repositories")
def add_repository(body: RepoIn) -> dict[str, Any]:
    try:
        owner, name = parse_repo_url(body.url)
    except RepoError as exc:
        raise HTTPException(422, str(exc)) from exc
    with sessions()() as s:
        repo = s.scalars(select(Repository).where(Repository.owner == owner,
                                                  Repository.name == name)).first()
        if repo and repo.status in ("ready", "cloning"):
            return repo.to_dict()
        if repo is None:
            repo = Repository(id=str(uuid.uuid4()), url=f"https://github.com/{owner}/{name}",
                              owner=owner, name=name,
                              clone_path=str(app.state.clone_dir / owner / name))
            s.add(repo)
        repo.status, repo.error = "cloning", None
        s.commit()
        out = repo.to_dict()
    app.state.executor.submit(_clone_job, out["id"])
    return out


def _clone_job(repo_id: str) -> None:
    with sessions()() as s:
        repo = s.get(Repository, repo_id)
        owner, name, dest = repo.owner, repo.name, Path(repo.clone_path)
    try:
        check_repo(app.state.github_factory(), owner, name)
        branch, head = clone_or_update(owner, name, dest)
        update = {"status": "ready", "default_branch": branch, "head_sha": head,
                  "synced_at": now(), "error": None}
    except (RepoError, GitError) as exc:
        update = {"status": "failed", "error": str(exc)}
    except Exception:   # a job's exception is otherwise lost and the repo stays "cloning"
        log.exception("Cloning %s/%s failed", owner, name)
        update = {"status": "failed", "error": "Cloning failed on the server; try again"}
    with sessions()() as s:
        repo = s.get(Repository, repo_id)
        for k, v in update.items():
            setattr(repo, k, v)
        s.commit()


@app.get("/api/repositories/{repo_id}")
def get_repository(repo_id: str) -> dict[str, Any]:
    return _get(Repository, repo_id).to_dict()


@app.get("/api/repositories/{repo_id}/tree")
def repository_tree(repo_id: str, rev: str = Query("HEAD")) -> dict[str, Any]:
    repo = _ready_repo(repo_id)
    try:
        sha = resolve(Path(repo.clone_path), rev)
        return {"rev": sha, "files": list_files(Path(repo.clone_path), sha)}
    except (RepoError, GitError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/repositories/{repo_id}/file")
def repository_file(repo_id: str, path: str = Query(...),
                    rev: str = Query("HEAD")) -> dict[str, Any]:
    repo = _ready_repo(repo_id)
    try:
        sha = resolve(Path(repo.clone_path), rev)
        content = read_file(Path(repo.clone_path), sha, path)
    except RepoError as exc:
        raise HTTPException(422, str(exc)) from exc
    except GitError as exc:
        raise HTTPException(404, f"{path} not found at {rev}") from exc
    return {"rev": sha, "path": path, "content": content,
            "url": f"{repo.url}/blob/{sha}/{path}"}


# -- investigations ----------------------------------------------------------------------------


class InvestigationIn(BaseModel):
    repo_id: str
    sha: str = "HEAD"
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    question: str = Field(default="", max_length=500)


@app.post("/api/investigations")
def start_investigation(body: InvestigationIn, request: Request) -> dict[str, Any]:
    repo = _ready_repo(body.repo_id)
    try:
        sha, _ = read_selection(Path(repo.clone_path), body.sha, body.path, body.start_line,
                                body.end_line)
    except InvestigationError as exc:
        raise HTTPException(422, str(exc)) from exc
    inv = Investigation(id=str(uuid.uuid4()), repo_id=repo.id, sha=sha, path=body.path,
                        start_line=body.start_line, end_line=body.end_line,
                        question=body.question.strip() or DEFAULT_QUESTION)
    recording = demos().find(repo.url, sha, inv.path, inv.start_line, inv.end_line, inv.question)
    if recording is not None:
        _replay(inv, recording)
        return {"id": inv.id, "status": "done", "sha": sha, "recorded": True}
    notice = None
    if app.state.quota.exhausted():
        notice = QUOTA_NOTICE
    elif app.state.llm_factory() is not None and not app.state.live_limit.take(visitor(request)):
        notice = LIMIT_NOTICE.format(n=app.state.live_limit.per_day)
    with sessions()() as s:
        s.add(inv)
        s.commit()
    app.state.executor.submit(_investigation_job, inv.id, notice)
    return {"id": inv.id, "status": inv.status, "sha": sha, "notice": notice}


def _store_step(inv_id: str, step: dict[str, Any]) -> None:
    detail = dict(step.get("detail") or {})
    with sessions()() as s:
        s.add(AgentStep(investigation_id=inv_id, seq=step["seq"], phase=step["phase"],
                        tool=detail.get("tool"), input_json=detail.get("input"),
                        summary=step["summary"], detail=detail,
                        status=detail.get("status", "ok"),
                        duration_ms=detail.get("duration_ms"), at=step["at"]))
        s.commit()


def _store_evidence(s: Any, inv_id: str, evidence: list[dict[str, Any]]) -> None:
    for e in evidence:
        d = dict(e)
        d["ref"] = d.pop("id")
        s.add(EvidenceRow(investigation_id=inv_id, **d))


def _replay(inv: Investigation, recording: dict[str, Any]) -> None:
    """Serve a recorded answer: instant, and no model or GitHub calls."""
    data = {**recording["result"], "recorded": {"at": recording["recorded_at"]}}
    inv.status, inv.answer_json, inv.result_json = "done", data["answer"], data
    inv.versions, inv.finished_at = data.get("versions"), now()
    with sessions()() as s:
        s.add(inv)
        _store_evidence(s, inv.id, data.get("evidence", []))
        s.commit()
    for step in data.get("steps", []):
        _store_step(inv.id, step)


def _investigation_job(inv_id: str, notice: str | None = None) -> None:
    with sessions()() as s:
        inv = s.get(Investigation, inv_id)
        repo = s.get(Repository, inv.repo_id)
        inv.status = "running"
        s.commit()
        args = (Path(repo.clone_path), inv.path, inv.start_line, inv.end_line)
        repo_url = repo.url
        rev, question = inv.sha, inv.question

    def on_step(step: Step) -> None:
        _store_step(inv_id, asdict(step))

    try:
        # Past the visitor's daily limit or Gemini's daily quota: evidence only, with a notice.
        llm = None if notice else app.state.llm_factory()
        if llm is not None:
            llm = app.state.quota.wrap(llm)
        result = investigate(*args, rev=rev, options=Options(question=question),
                             llm=llm, github=app.state.github_factory(), on_step=on_step)
        data = result.to_dict()
        if llm is not None and llm.tripped:
            notice = QUOTA_NOTICE
        if notice:
            data["notice"] = notice
        # The same record goes on the investigation and into .tracelore/metrics.jsonl.
        data["metrics"] = metrics_record(result, source="api", repo=repo_url)
        log_metrics(data["metrics"])
        with sessions()() as s:
            inv = s.get(Investigation, inv_id)
            inv.status, inv.answer_json, inv.result_json = "done", data["answer"], data
            inv.versions, inv.finished_at = result.versions, now()
            _store_evidence(s, inv_id, [asdict(e) for e in result.evidence])
            s.commit()
    except Exception as exc:  # noqa: BLE001 - any failure must end the stream, not hang it
        with sessions()() as s:
            inv = s.get(Investigation, inv_id)
            inv.status, inv.error, inv.finished_at = "failed", f"{type(exc).__name__}: {exc}", now()
            s.commit()


@app.get("/api/investigations/{inv_id}")
def get_investigation(inv_id: str) -> dict[str, Any]:
    inv = _get(Investigation, inv_id)
    with sessions()() as s:
        steps = s.scalars(select(AgentStep).where(AgentStep.investigation_id == inv_id)
                          .order_by(AgentStep.seq)).all()
    result = inv.result_json or {}
    return {"id": inv.id, "repo_id": inv.repo_id, "status": inv.status, "error": inv.error,
            "sha": inv.sha, "path": inv.path, "start_line": inv.start_line,
            "end_line": inv.end_line, "question": inv.question,
            "answer": inv.answer_json, "evidence": result.get("evidence", []),
            "origin": result.get("origin"), "usage": result.get("usage"),
            "duration_s": result.get("duration_s"), "metrics": result.get("metrics"),
            "versions": inv.versions, "notice": result.get("notice"),
            "recorded": result.get("recorded"),
            "steps": [st.to_dict() for st in steps]}


def _sse(event: str, data: Any, event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data)}\n\n"


@app.get("/api/investigations/{inv_id}/events")
async def investigation_events(inv_id: str, request: Request,
                               last_event_id: str | None = Header(None)) -> StreamingResponse:
    _get(Investigation, inv_id)
    seen = int(last_event_id) if (last_event_id or "").isdigit() else 0

    async def stream():
        nonlocal seen
        quiet = 0.0
        while not await request.is_disconnected():
            with sessions()() as s:
                steps = s.scalars(select(AgentStep).where(
                    AgentStep.investigation_id == inv_id, AgentStep.seq > seen)
                    .order_by(AgentStep.seq)).all()
                status = s.get(Investigation, inv_id).status
            for st in steps:
                seen = st.seq
                yield _sse("step", st.to_dict(), st.seq)
            if status in ("done", "failed"):
                yield _sse(status, {"status": status})
                return
            quiet = 0.0 if steps else quiet + 0.3
            if quiet >= 15:
                quiet = 0.0
                yield ": keep-alive\n\n"
            await asyncio.sleep(0.3)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
