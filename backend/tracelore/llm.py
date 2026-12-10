"""One LLM interface, so the model can be swapped for eval runs without code changes.

`AnthropicLLM` calls Claude through the official SDK. `RecordReplayLLM` records responses to disk
keyed by the exact request, then replays them, which makes evaluation runs repeatable and free.
`ScriptedLLM` returns canned responses for tests.

Responses are normalized to plain dicts (`LLMResponse.content`), so assistant turns can be sent
back to the API unchanged, thinking blocks included, as multi-turn tool use requires.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_VERIFIER_MODEL = "claude-sonnet-5-5"   # the plan's "second, cheaper pass"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that get server-side refusal fallbacks: if a safety classifier declines a request,
# the API re-runs it on a fallback model inside the same call.
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5"}
# USD per million tokens (input, output); cache writes cost 1.25x input, cache reads 0.1x.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}


class LLMError(RuntimeError):
    """The model could not be called (credentials, network, rate limit, API error)."""


class LLMRefusal(LLMError):
    """The model (and any fallback) declined the request."""


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    calls: int = 0
    cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return (self.input_tokens + self.output_tokens + self.cache_read_input_tokens
                + self.cache_creation_input_tokens)

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_input_tokens += other.cache_read_input_tokens
        self.cache_creation_input_tokens += other.cache_creation_input_tokens
        self.calls += other.calls
        self.cost_usd += other.cost_usd

    def to_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "cost_usd": round(self.cost_usd, 6)}


@dataclass
class LLMResponse:
    content: list[dict[str, Any]]
    stop_reason: str | None
    model: str
    usage: Usage = field(default_factory=Usage)

    @property
    def text(self) -> str:
        return "".join(b.get("text", "") for b in self.content if b.get("type") == "text")

    def tool_uses(self) -> list[dict[str, Any]]:
        return [b for b in self.content if b.get("type") == "tool_use"]

    def to_dict(self) -> dict[str, Any]:
        return {"content": self.content, "stop_reason": self.stop_reason, "model": self.model,
                "usage": self.usage.to_dict()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LLMResponse:
        u = data.get("usage") or {}
        usage = Usage(**{k: u.get(k, 0) for k in Usage.__dataclass_fields__})
        return cls(content=list(data.get("content") or []), stop_reason=data.get("stop_reason"),
                   model=data.get("model", ""), usage=usage)


class LLM(Protocol):
    def create(self, **params: Any) -> LLMResponse:
        """Send one Messages API request (same parameters as `messages.create`)."""
        ...


def estimate_cost(model: str, usage: Usage) -> float:
    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    return (usage.input_tokens * price_in + usage.output_tokens * price_out
            + usage.cache_creation_input_tokens * price_in * 1.25
            + usage.cache_read_input_tokens * price_in * 0.1) / 1_000_000


class AnthropicLLM:
    """Claude through the official Anthropic SDK.

    Credentials resolve the SDK's usual way: ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or a profile
    from `ant auth login`.
    """

    def __init__(self, client: Any = None, fallbacks: bool = True) -> None:
        import anthropic

        self._anthropic = anthropic
        self._client = client
        self.fallbacks = fallbacks

    @property
    def client(self) -> Any:
        if self._client is None:   # created lazily, so a missing credential surfaces as LLMError
            try:
                self._client = self._anthropic.Anthropic(max_retries=2, timeout=180.0)
            except self._anthropic.AnthropicError as exc:
                raise LLMError(f"Claude client could not start: {exc}") from exc
        return self._client

    def create(self, **params: Any) -> LLMResponse:
        a = self._anthropic
        try:
            if self.fallbacks and params.get("model") in FALLBACK_MODELS:
                message = self.client.beta.messages.create(
                    betas=[FALLBACK_BETA], fallbacks="default", **params)
            else:
                message = self.client.messages.create(**params)
        except a.AuthenticationError as exc:
            raise LLMError("Claude credentials missing or invalid: run `ant auth login` "
                           "or set ANTHROPIC_API_KEY") from exc
        except a.PermissionDeniedError as exc:
            raise LLMError(f"Claude API permission denied: {exc.message}") from exc
        except a.RateLimitError as exc:
            raise LLMError("Claude API rate limit reached; try again shortly") from exc
        except a.APIStatusError as exc:
            raise LLMError(f"Claude API error {exc.status_code}: {exc.message}") from exc
        except a.APIConnectionError as exc:
            raise LLMError(f"Could not reach the Claude API: {exc}") from exc
        except a.AnthropicError as exc:   # e.g. no credentials configured at all
            raise LLMError(f"Claude request failed: {exc}") from exc

        data = message.to_dict()
        if data.get("stop_reason") == "refusal":
            details = data.get("stop_details") or {}
            raise LLMRefusal(f"the model declined the request ({details.get('category')})")
        response = LLMResponse.from_dict({**data, "usage": {}})
        u = data.get("usage") or {}
        response.usage = Usage(
            input_tokens=u.get("input_tokens") or 0,
            output_tokens=u.get("output_tokens") or 0,
            cache_read_input_tokens=u.get("cache_read_input_tokens") or 0,
            cache_creation_input_tokens=u.get("cache_creation_input_tokens") or 0,
            calls=1,
        )
        response.usage.cost_usd = estimate_cost(response.model, response.usage)
        return response


def request_key(params: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()


class RecordReplayLLM:
    """Replays recorded responses; records new ones when given a live `inner` LLM.

    With inner=None it is replay-only: an unrecorded request raises LLMError, so a changed prompt
    can't silently fall through to a live (billed) call during an eval run.
    """

    def __init__(self, fixtures_dir: Path | str, inner: LLM | None = None) -> None:
        self.dir = Path(fixtures_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.inner = inner
        self.replayed = 0
        self.recorded = 0

    def create(self, **params: Any) -> LLMResponse:
        path = self.dir / f"{request_key(params)}.json"
        if path.exists():
            self.replayed += 1
            return LLMResponse.from_dict(json.loads(path.read_text(encoding="utf-8")))
        if self.inner is None:
            raise LLMError(f"replay mode: no recorded response for this request ({path.name})")
        response = self.inner.create(**params)
        path.write_text(json.dumps(response.to_dict(), sort_keys=True), encoding="utf-8")
        self.recorded += 1
        return response


class ScriptedLLM:
    """Returns canned responses in order (or from a function); records every request. For tests."""

    def __init__(self, responses: Iterable[LLMResponse | dict[str, Any]] | None = None,
                 handler: Callable[[dict[str, Any]], LLMResponse | dict[str, Any]] | None = None,
                 ) -> None:
        self.responses = list(responses or [])
        self.handler = handler
        self.requests: list[dict[str, Any]] = []

    def create(self, **params: Any) -> LLMResponse:
        self.requests.append(params)
        if self.handler is not None:
            out = self.handler(params)
        elif self.responses:
            out = self.responses.pop(0)
        else:
            raise LLMError("ScriptedLLM has no responses left")
        if isinstance(out, dict):
            out = LLMResponse.from_dict(out)
        if out.usage.calls == 0:
            out.usage.calls = 1
        return out


def text_response(text: str, model: str = DEFAULT_MODEL) -> LLMResponse:
    return LLMResponse(content=[{"type": "text", "text": text}], stop_reason="end_turn",
                       model=model, usage=Usage(input_tokens=100, output_tokens=50, calls=1))


def tool_response(calls: list[tuple[str, dict[str, Any]]], model: str = DEFAULT_MODEL,
                  ) -> LLMResponse:
    content = [{"type": "tool_use", "id": f"toolu_{i}_{name}", "name": name, "input": args}
               for i, (name, args) in enumerate(calls)]
    return LLMResponse(content=content, stop_reason="tool_use", model=model,
                       usage=Usage(input_tokens=100, output_tokens=50, calls=1))


def default_llm() -> LLM | None:
    """The LLM to use unless told otherwise; None when TRACELORE_LLM=off (evidence-only mode)."""
    if os.environ.get("TRACELORE_LLM", "").lower() in ("off", "none", "0"):
        return None
    llm: LLM = AnthropicLLM()
    fixtures = os.environ.get("TRACELORE_LLM_FIXTURES")
    if fixtures:
        replay_only = os.environ.get("TRACELORE_LLM_REPLAY_ONLY", "") not in ("", "0")
        llm = RecordReplayLLM(fixtures, None if replay_only else llm)
    return llm
