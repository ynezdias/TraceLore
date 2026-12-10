"""Phase 2: decide whether the evidence leaves gaps, and if so, fill them with a bounded agent.

assess_gaps() is plain rules, and the agent only runs when one of them is a concrete gap
(CONCRETE_GAPS: an unfollowed #N or commit reference, no pull request for the origin or a block
change, a revert with no stated reason). Its first turn must call a tool (tool_choice "any",
Gemini function-calling mode ANY), so a run never ends with no lookups made.
run_agent() is a small LangGraph graph (agent -> tools -> agent ...) that stops at whichever
budget runs out first: tool calls, wall-clock time or tokens. The time budget is enforced, not just
checked afterwards: each model call gets the time that is left as its deadline and is abandoned
when it passes. When the tool budget runs out it gets one last turn, with tools switched off, to
report which gaps are still open.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from tracelore.agent.prompts import AGENT_SYSTEM
from tracelore.agent.tools import TOOLS, ToolBox
from tracelore.git_engine.git import GitError, run_git
from tracelore.git_engine.origin import Origin
from tracelore.llm import LLM, LLMError, LLMTimeout, Usage
from tracelore.pipeline.evidence import EvidenceReport

_ISSUE_NUM = re.compile(r"(?<![\w/#])#(\d+)\b")
_SHA_REF = re.compile(r"\b(?:commit|revert(?:s|ed)?|see|in|from)\s+([0-9a-f]{7,40})\b", re.I)
MAX_REFERENCE_GAPS = 3
MIN_CALL_SECONDS = 3.0    # less time left than this: don't start another model call
# Gap kinds that start the agent. "dubious_link" and "question" are passed along when it runs,
# but don't start it on their own: there is nothing specific to look up.
CONCRETE_GAPS = ("no_pr", "reference", "revert")
_REVERT_LINE = re.compile(r"^this reverts commit [0-9a-f]{7,40}\.?$", re.I)
_TRAILER = re.compile(r"^[A-Za-z-]+: \S")

Emit = Callable[[str, dict[str, Any]], None]


@dataclass
class Budget:
    max_tool_calls: int = 8
    max_seconds: float = 60.0
    max_tokens: int = 200_000


@dataclass
class Gap:
    kind: str     # no_pr | reference | revert | dubious_link | question
    text: str


def needs_agent(gaps: list[Gap]) -> bool:
    """True if any gap is concrete enough to send the agent after."""
    return any(g.kind in CONCRETE_GAPS for g in gaps)


def revert_reason(message: str) -> str:
    """What a revert's message says beyond its subject, "This reverts commit X." and trailers."""
    body = message.strip().partition("\n")[2]
    kept = [ln.strip() for ln in body.splitlines()
            if ln.strip() and not _REVERT_LINE.match(ln.strip()) and not _TRAILER.match(ln.strip())]
    return " ".join(kept)


@dataclass
class AgentRun:
    tool_calls: int = 0
    turns: int = 0
    stop: str = ""                 # done | tool_budget | time_budget | token_budget | error: …
    notes: str = ""                # the agent's closing gap report
    open_gaps: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    transcript: list[dict[str, Any]] = field(default_factory=list)


def assess_gaps(repo: Any, origin: Origin, report: EvidenceReport,
                question: str | None = None) -> list[Gap]:
    """Rules for what the phase 1 evidence leaves unexplained."""
    gaps: list[Gap] = []
    ev = report.evidence
    known = {e.id for e in ev}
    c = origin.commit

    if report.slug and report.pull_request is None:
        body = report.origin_message.partition("\n")[2].strip()
        what = ("and its message is only a subject line" if not body
                else "though its message has a body")
        gaps.append(Gap("no_pr", f"No pull request is linked to the origin commit "
                                 f"commit:{c.sha[:12]} ('{c.subject}'), {what}. Look for the "
                                 f"discussion behind it: references in its message, related "
                                 f"commits around {c.date}, or issues that mention it."))

    if report.slug:
        refs: list[tuple[str, int]] = []
        for e in ev:
            if e.tier > 2 and e.kind != "pr_comment":
                continue
            for m in _ISSUE_NUM.finditer(e.excerpt or ""):
                n = int(m[1])
                if f"issue:{n}" not in known and f"pr:{n}" not in known and (e.id, n) not in refs:
                    refs.append((e.id, n))
        for eid, n in refs[:MAX_REFERENCE_GAPS]:
            gaps.append(Gap("reference", f"{eid} mentions #{n}, which has not been looked at."))

    shas = {m[1].lower() for m in _SHA_REF.finditer(report.origin_message)}
    for sha in sorted(shas)[:2]:
        if any(k.startswith(f"commit:{sha[:12]}") for k in known):
            continue
        try:
            run_git(repo, ["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"])
        except GitError:
            continue
        gaps.append(Gap("reference", f"The origin commit message refers to commit {sha}, "
                                     f"which has not been looked at."))

    if report.slug and origin.structural and not any(e.relation == "restructured_in" for e in ev):
        s = origin.structural[0].commit
        gaps.append(Gap("no_pr", f"No pull request is linked to the block change commit:"
                                 f"{s.sha[:12]} ('{s.subject}') that moved these lines into their "
                                 f"current block. Look for why the block was added."))

    # A revert is a gap only when nothing says why: no reason in its message and, for the
    # origin, no linked pull request.
    if (c.subject.lower().startswith("revert") and not revert_reason(report.origin_message)
            and report.pull_request is None):
        gaps.append(Gap("revert", f"The origin commit commit:{c.sha[:12]} ('{c.subject}') is a "
                                  f"revert with no stated reason: find the change it undid and "
                                  f"why it was undone."))
    for e in ev:
        if e.relation == "reverted_by" and not revert_reason(e.excerpt or ""):
            gaps.append(Gap("revert", f"{e.id} ('{e.title}') reverted a change to these lines "
                                      f"with no stated reason; find out why."))
        elif e.relation == "claims_to_close":
            gaps.append(Gap("dubious_link", f"{e.id} is referenced as closed by this change but "
                                            f"didn't close then; check whether the reference is "
                                            f"right or meant for another repository."))

    if question:
        gaps.append(Gap("question", f"The user asked a specific question: \"{question}\". Check "
                                    f"whether the evidence answers it, and look further if not."))
    return gaps


class _State(TypedDict):
    messages: list[dict[str, Any]]
    stop: str


def run_agent(
    *,
    llm: LLM,
    model: str,
    toolbox: ToolBox,
    context: str,
    gaps: list[Gap],
    budget: Budget,
    emit: Emit,
    effort: str = "medium",
) -> AgentRun:
    run = AgentRun()
    started = time.monotonic()
    gap_list = "\n".join(f"- {g.text}" for g in gaps)
    first = (f"{context}\n\n<gaps>\n{gap_list}\n</gaps>\n\nYou may make at most "
             f"{budget.max_tool_calls} tool calls in total. Close the gaps.")

    def time_left() -> float:
        return budget.max_seconds - (time.monotonic() - started)

    def over_time() -> bool:
        return time_left() <= 0

    def call(messages: list[dict[str, Any]], tools_off: bool = False) -> Any:
        params: dict[str, Any] = dict(
            model=model, max_tokens=8000, system=AGENT_SYSTEM, tools=TOOLS, messages=messages,
            output_config={"effort": effort}, cache_control={"type": "ephemeral"},
            timeout_s=round(time_left(), 1))
        if tools_off:
            params["tool_choice"] = {"type": "none"}
        elif run.turns == 0:
            # The agent only runs for a concrete gap, so its first turn must look something up.
            params["tool_choice"] = {"type": "any"}
        resp = llm.create(**params)
        run.usage.add(resp.usage)
        run.turns += 1
        return resp

    def agent_node(state: _State) -> dict[str, Any]:
        if time_left() < MIN_CALL_SECONDS:
            return {"stop": "time_budget"}
        if run.usage.total_tokens >= budget.max_tokens:
            return {"stop": "token_budget"}
        try:
            resp = call(state["messages"])
        except LLMTimeout:
            return {"stop": "time_budget"}      # the call was cut off at the deadline
        except LLMError as exc:
            return {"stop": f"error: {exc}"}
        messages = state["messages"] + [{"role": "assistant", "content": resp.content}]
        if resp.stop_reason == "tool_use" and resp.tool_uses():
            return {"messages": messages}
        run.notes = resp.text.strip()
        return {"messages": messages, "stop": "done"}

    def tools_node(state: _State) -> dict[str, Any]:
        uses = [b for b in state["messages"][-1]["content"] if b.get("type") == "tool_use"]
        results: list[dict[str, Any]] = []
        for use in uses:
            if run.tool_calls >= budget.max_tool_calls or over_time():
                results.append({"type": "tool_result", "tool_use_id": use["id"], "is_error": True,
                                "content": "Not run: the investigation's budget is used up."})
                continue
            t0 = time.monotonic()
            text, is_error, ids = toolbox.run(use["name"], use.get("input") or {})
            run.tool_calls += 1
            emit("agent", {"tool": use["name"], "input": use.get("input") or {},
                           "status": "error" if is_error else "ok", "evidence_ids": ids,
                           "duration_ms": int((time.monotonic() - t0) * 1000),
                           "summary": describe_call(use["name"], use.get("input") or {},
                                                    is_error, ids)})
            result = {"type": "tool_result", "tool_use_id": use["id"], "content": text}
            if is_error:
                result["is_error"] = True
            results.append(result)
        update: dict[str, Any] = {"messages": state["messages"] + [
            {"role": "user", "content": results}]}
        if run.tool_calls >= budget.max_tool_calls:
            update["stop"] = "tool_budget"
        elif over_time():
            update["stop"] = "time_budget"
        return update

    graph = StateGraph(_State)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", tools_node)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", lambda s: END if s["stop"] else "tools")
    graph.add_conditional_edges("tools", lambda s: END if s["stop"] else "agent")
    final = graph.compile().invoke(
        {"messages": [{"role": "user", "content": first}], "stop": ""},
        {"recursion_limit": 2 * budget.max_tool_calls + 10},
    )
    run.stop = final["stop"]
    messages = final["messages"]

    if run.stop == "tool_budget" and time_left() >= MIN_CALL_SECONDS:
        # One closing turn without tools, so the answer can say which gaps are still open.
        last = messages[-1]
        messages = messages[:-1] + [{"role": "user", "content": [*last["content"], {
            "type": "text", "text": "The tool budget is used up. Report the status of each gap "
                                    "now, one line each, as instructed."}]}]
        try:
            resp = call(messages, tools_off=True)
            messages = messages + [{"role": "assistant", "content": resp.content}]
            run.notes = resp.text.strip()
        except LLMError:
            pass

    run.transcript = messages
    run.open_gaps = open_gaps(run, gaps)
    return run


def open_gaps(run: AgentRun, gaps: list[Gap]) -> list[str]:
    reported = [line.split(":", 1)[1].strip() for line in run.notes.splitlines()
                if line.strip().upper().startswith("OPEN:")]
    if reported:
        return reported
    if run.stop == "done" and run.notes:
        return []
    return [g.text for g in gaps if g.kind != "question"]


def describe_call(name: str, args: dict[str, Any], is_error: bool, ids: list[str]) -> str:
    what = {
        "get_issue": lambda a: f"Looked up #{a.get('number')}",
        "get_pr_discussion": lambda a: f"Read the discussion on PR #{a.get('number')}",
        "get_commit": lambda a: f"Read commit {str(a.get('sha'))[:10]}",
        "get_commit_diff": lambda a: f"Read the diff of {str(a.get('sha'))[:10]} "
                                     f"to {a.get('path')}",
        "get_file_at_commit": lambda a: f"Read {a.get('path')} lines {a.get('start_line')}-"
                                        f"{a.get('end_line')} at {str(a.get('sha'))[:10]}",
        "search_history": lambda a: f"Searched history for \"{a.get('pattern')}\"",
        "get_line_history": lambda a: f"Listed commits on {a.get('path')} lines "
                                      f"{a.get('start_line')}-{a.get('end_line')}",
    }.get(name, lambda a: f"Called {name}")(args)
    if is_error:
        return f"{what} (failed)"
    return f"{what}: {len(ids)} item{'s' if len(ids) != 1 else ''}"
