"""Gemini through the google-genai SDK, behind the same Messages-API-shaped interface.

Callers keep sending Anthropic-style requests; this module translates them:

  system / messages        -> system_instruction / contents (assistant -> role "model")
  tools (input_schema)     -> function declarations (parameters_json_schema)
  tool_choice none|any|auto-> function_calling_config mode NONE|ANY|AUTO
  tool_use / tool_result   -> function_call / function_response parts
  output_config.format     -> response_mime_type + response_json_schema
  output_config.effort     -> thinking_config.thinking_level
  cache_control            -> ignored (Gemini caches implicitly)

and turns the response back into content blocks. Gemini's thought signatures are kept on the
blocks (`gemini_thought_signature`, base64) and sent back on the same parts in the next turn, as
multi-turn function calling requires. Free-tier rate limits (429 RESOURCE_EXHAUSTED) are retried
with backoff, honoring the server's suggested delay; a used-up daily quota stops at once.

Gemini 3 models always think; `effort` only sets how much (thinking_level), so it is a recorded
setting. Each request attempt has an HTTP timeout (TRACELORE_LLM_TIMEOUT_S), and a request may
carry `timeout_s`, a deadline that covers its retries too: past it, LLMTimeout is raised.

The key comes from GEMINI_API_KEY (or GOOGLE_API_KEY), created in Google AI Studio.
"""

from __future__ import annotations

import base64
import os
import random
import re
import time
from collections.abc import Callable
from typing import Any

from tracelore.llm import (
    LLMError,
    LLMRefusal,
    LLMResponse,
    LLMTimeout,
    LLMUnavailable,
    Usage,
    priced,
    request_timeout_s,
)

SIGNATURE = "gemini_thought_signature"
CALL_ID = "gemini_call_id"
EFFORT_TO_LEVEL = {"minimal": "MINIMAL", "low": "LOW", "medium": "MEDIUM", "high": "HIGH",
                   "xhigh": "HIGH", "max": "HIGH"}
REFUSALS = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "IMAGE_SAFETY",
            "MODEL_ARMOR"}
RETRY_CODES = {429, 500, 502}   # 503 goes to the fallback chain
MIN_DEADLINE_S = 10.0   # the API refuses server deadlines under 10 s
# The SDK sends the request timeout to Google as a server deadline, so a slow request usually
# ends as 504 DEADLINE_EXCEEDED rather than a client timeout. Retrying it would repeat the wait.


class QuotaExhausted(LLMError):
    """A daily (or other long-window) quota is used up; retrying today will not help."""


class GeminiLLM:
    provider = "gemini"

    def __init__(self, client: Any = None, *, max_retries: int = 5, base_delay: float = 2.0,
                 max_delay: float = 60.0, sleep: Callable[[float], None] = time.sleep) -> None:
        from google.genai import errors, types

        self._types, self._errors = types, errors
        self._client = client
        self.max_retries, self.base_delay, self.max_delay = max_retries, base_delay, max_delay
        self._sleep = sleep
        self.retries = 0

    @property
    def client(self) -> Any:
        if self._client is None:
            key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            if not key:
                raise LLMError("Gemini API key missing: create one in Google AI Studio and set "
                               "GEMINI_API_KEY")
            from google import genai

            self._client = genai.Client(api_key=key,
                                        http_options=self._types.HttpOptions(timeout=180_000))
        return self._client

    # -- request ------------------------------------------------------------------------------

    def create(self, **params: Any) -> LLMResponse:
        params = dict(params)
        budget = params.pop("timeout_s", None)
        model = params["model"]
        contents = to_contents(self._types, params.get("messages") or [])
        config = to_config(self._types, params)
        response = self._generate(model, contents, config, budget)
        return from_response(response, model)

    def _generate(self, model: str, contents: Any, config: Any,
                  budget: float | None = None) -> Any:
        per_attempt = request_timeout_s()
        # The whole call, retries included, fits in the caller's budget or, without one, in
        # one request timeout: retrying 429/500s must not stretch a 60 s call to minutes. A
        # fallback model (FallbackLLM) then gets its own window.
        deadline = time.monotonic() + (budget or per_attempt)
        limit = f"its {budget:.0f}s budget" if budget else f"{per_attempt:.0f}s"

        def remaining() -> float:
            return deadline - time.monotonic()

        for attempt in range(self.max_retries + 1):
            timeout = min(per_attempt, remaining())
            if timeout < MIN_DEADLINE_S:
                # Google rejects a shorter deadline with 400 INVALID_ARGUMENT: stop instead.
                raise LLMTimeout(f"Gemini request stopped at {limit} "
                                 f"({timeout:.0f}s left, under the API's {MIN_DEADLINE_S:.0f}s "
                                 f"minimum deadline)")
            config.http_options = self._types.HttpOptions(timeout=int(timeout * 1000))
            try:
                return self.client.models.generate_content(model=model, contents=contents,
                                                           config=config)
            except self._errors.APIError as exc:
                code = exc.code or 0
                if code == 504 or exc.status == "DEADLINE_EXCEEDED":
                    raise LLMTimeout(f"Gemini request timed out after {timeout:.0f}s "
                                     f"(DEADLINE_EXCEEDED; limit: {limit})") from exc
                if code == 503 or exc.status == "UNAVAILABLE":
                    # Overloaded: retrying the same model rarely helps; FallbackLLM tries the
                    # next model in the chain instead.
                    raise LLMUnavailable(f"Gemini {model} unavailable (503 "
                                         f"{exc.status or 'UNAVAILABLE'}): "
                                         f"{(exc.message or '')[:200]}") from exc
                if code == 429 and _long_window_quota(exc.details):
                    raise QuotaExhausted(
                        "Gemini daily quota used up; it resets at midnight Pacific time "
                        "(rerun the benchmark with --resume then)") from exc
                if code not in RETRY_CODES and exc.status != "RESOURCE_EXHAUSTED":
                    raise _error(exc, model) from exc
                if attempt == self.max_retries:
                    raise _error(exc, model) from exc
                delay = _suggested_delay(exc.details)
                if delay is None:
                    delay = min(self.max_delay, self.base_delay * 2 ** attempt)
                    delay *= 0.5 + random.random() / 2
                delay = min(delay, self.max_delay)
                if delay >= remaining():
                    raise LLMTimeout(f"Gemini rate limit: a retry in {delay:.0f}s would pass "
                                     f"{limit}") from exc
                self.retries += 1
                self._sleep(delay)
            except LLMError:
                raise
            except Exception as exc:  # noqa: BLE001 - network and SDK errors become LLMError
                if _is_timeout(exc):
                    # Retrying a slow request rarely helps and would double the wait.
                    raise LLMTimeout(f"Gemini request timed out after {timeout:.0f}s "
                                     f"(limit: {limit})") from exc
                delay = min(self.max_delay, self.base_delay * 2 ** attempt)
                if attempt == self.max_retries or delay >= remaining():
                    raise LLMError(f"Could not reach the Gemini API: {exc}") from exc
                self.retries += 1
                self._sleep(delay)
        raise LLMError("unreachable")


def _is_timeout(exc: BaseException) -> bool:
    import httpx

    while exc is not None:
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _error(exc: Any, model: str) -> LLMError:
    code, msg = exc.code, exc.message or str(exc)
    if code in (401, 403) or exc.status in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
        return LLMError(f"Gemini key missing or invalid ({code}): check GEMINI_API_KEY")
    if code == 404:
        return LLMError(f"Gemini model {model!r} not found; set TRACELORE_MODEL to a current one")
    if code == 429:
        return LLMError("Gemini rate limit reached after retries; slow down with --max-rpm")
    return LLMError(f"Gemini API error {code} {exc.status or ''}: {msg}".strip())


def _details(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        err = payload.get("error", payload)
        return [d for d in err.get("details") or [] if isinstance(d, dict)]
    return []


def _suggested_delay(payload: Any) -> float | None:
    for d in _details(payload):
        if str(d.get("@type", "")).endswith("RetryInfo"):
            m = re.fullmatch(r"([\d.]+)s", str(d.get("retryDelay", "")))
            if m:
                return float(m.group(1))
    return None


def _long_window_quota(payload: Any) -> bool:
    for d in _details(payload):
        if str(d.get("@type", "")).endswith("QuotaFailure"):
            for v in d.get("violations") or []:
                if "perday" in str(v.get("quotaId", "")).lower():
                    return True
    return False


def _signature(block: dict[str, Any]) -> bytes | None:
    sig = block.get(SIGNATURE)
    return base64.b64decode(sig) if sig else None


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def to_contents(types: Any, messages: list[dict[str, Any]]) -> list[Any]:
    calls: dict[str, tuple[str, str | None]] = {}     # tool_use id -> (name, Gemini call id)
    contents = []
    for m in messages:
        blocks = m["content"]
        if isinstance(blocks, str):
            blocks = [{"type": "text", "text": blocks}]
        parts = []
        for b in blocks:
            kind, sig = b.get("type"), _signature(b)
            if kind == "text":
                if b.get("text") or sig:
                    parts.append(types.Part(text=b.get("text", ""), thought_signature=sig))
            elif kind == "tool_use":
                calls[b["id"]] = (b["name"], b.get(CALL_ID))
                parts.append(types.Part(
                    function_call=types.FunctionCall(id=b.get(CALL_ID), name=b["name"],
                                                     args=b.get("input") or {}),
                    thought_signature=sig))
            elif kind == "tool_result":
                name, call_id = calls.get(b["tool_use_id"], ("unknown", None))
                key = "error" if b.get("is_error") else "result"
                parts.append(types.Part(function_response=types.FunctionResponse(
                    id=call_id, name=name, response={key: _result_text(b.get("content"))})))
            # Anthropic thinking blocks never reach Gemini; anything else is skipped.
        if parts:
            contents.append(types.Content(role="model" if m["role"] == "assistant" else "user",
                                          parts=parts))
    return contents


def to_config(types: Any, params: dict[str, Any]) -> Any:
    system = params.get("system")
    if isinstance(system, list):
        system = "\n\n".join(b.get("text", "") for b in system)
    out = params.get("output_config") or {}
    cfg: dict[str, Any] = {
        "system_instruction": system or None,
        "max_output_tokens": params.get("max_tokens"),
        "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
    }
    effort = out.get("effort")
    if effort and not str(params.get("model", "")).startswith("gemini-2"):
        cfg["thinking_config"] = types.ThinkingConfig(
            thinking_level=EFFORT_TO_LEVEL.get(effort, "MEDIUM"))
    fmt = out.get("format") or {}
    if fmt.get("type") == "json_schema":
        cfg["response_mime_type"] = "application/json"
        cfg["response_json_schema"] = fmt["schema"]
    tools = params.get("tools") or []
    if tools:
        cfg["tools"] = [types.Tool(function_declarations=[
            types.FunctionDeclaration(name=t["name"], description=t.get("description"),
                                      parameters_json_schema=t["input_schema"])
            for t in tools])]
        choice = (params.get("tool_choice") or {}).get("type", "auto")
        mode = {"none": "NONE", "any": "ANY", "tool": "ANY"}.get(choice, "AUTO")
        names = [params["tool_choice"]["name"]] if choice == "tool" else None
        cfg["tool_config"] = types.ToolConfig(function_calling_config=types.FunctionCallingConfig(
            mode=mode, allowed_function_names=names))
    return types.GenerateContentConfig(**cfg)


# -- response ---------------------------------------------------------------------------------


def _name(value: Any) -> str:
    return getattr(value, "name", None) or str(value or "")


def from_response(response: Any, model: str) -> LLMResponse:
    if not response.candidates:
        feedback = getattr(response, "prompt_feedback", None)
        if feedback is not None and feedback.block_reason:
            raise LLMRefusal(f"Gemini blocked the request ({_name(feedback.block_reason)})")
        raise LLMError("Gemini returned no answer")
    cand = response.candidates[0]
    reason = _name(cand.finish_reason)
    if reason in REFUSALS:
        raise LLMRefusal(f"Gemini stopped the answer ({reason})")
    if reason in ("MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "MISSING_THOUGHT_SIGNATURE"):
        raise LLMError(f"Gemini could not complete the tool call ({reason})")

    blocks: list[dict[str, Any]] = []
    parts = (cand.content.parts if cand.content and cand.content.parts else None) or []
    for i, part in enumerate(parts):
        if part.thought:          # thought summaries (only sent if asked for) are not answer text
            continue
        if part.function_call:
            fc = part.function_call
            block: dict[str, Any] = {"type": "tool_use", "id": fc.id or f"gemini_{i}_{fc.name}",
                                     "name": fc.name, "input": dict(fc.args or {}),
                                     CALL_ID: fc.id}
        elif part.text is not None or part.thought_signature:
            block = {"type": "text", "text": part.text or ""}
        else:
            continue
        if part.thought_signature:
            block[SIGNATURE] = base64.b64encode(part.thought_signature).decode()
        blocks.append(block)

    stop = ("tool_use" if any(b["type"] == "tool_use" for b in blocks)
            else "max_tokens" if reason == "MAX_TOKENS" else "end_turn")
    um = response.usage_metadata
    prompt = (um.prompt_token_count or 0) if um else 0
    cached = (um.cached_content_token_count or 0) if um else 0
    thoughts = (um.thoughts_token_count or 0) if um else 0
    usage = Usage(
        input_tokens=prompt - cached + ((um.tool_use_prompt_token_count or 0) if um else 0),
        output_tokens=((um.candidates_token_count or 0) + thoughts)
        if um else 0,       # thinking is billed as output
        cache_read_input_tokens=cached, thinking_tokens=thoughts, calls=1)
    priced(usage, model, "gemini")
    return LLMResponse(content=blocks, stop_reason=stop,
                       model=getattr(response, "model_version", None) or model, usage=usage)
