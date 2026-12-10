"""One LLM interface, so the provider and model can be swapped without code changes.

Requests use the Messages API shape (`messages`, `tools`, `output_config`, ...) everywhere.
`AnthropicLLM` sends them to Claude; `GeminiLLM` (tracelore.gemini) translates them for Gemini;
`FakeLLM` answers with labeled placeholders (only with TRACELORE_LLM_PROVIDER=fake, for tests).
`RecordReplayLLM` records responses to disk keyed by provider and exact request, then replays
them, which makes evaluation runs repeatable and free. `ScriptedLLM` returns canned responses
for tests.

Responses are normalized to plain dicts (`LLMResponse.content`), so assistant turns can be sent
back unchanged, thinking blocks and Gemini thought signatures included, as multi-turn tool use
requires.

Which provider and models (all overridable from the environment):
  TRACELORE_LLM_PROVIDER   gemini | anthropic | fake. Default: gemini if GEMINI_API_KEY is set,
                           else anthropic if ANTHROPIC_API_KEY is set, else evidence-only mode
                           (with a notice). The fake model runs only when named here.
  TRACELORE_MODEL          answers and the agent
  TRACELORE_VERIFIER_MODEL the fact-checking pass
  TRACELORE_JUDGE_MODEL    the benchmark's citation-precision judge
  TRACELORE_GEMINI_TIER    free (default) | paid
  TRACELORE_THINKING_AGENT, _SYNTHESIS, _VERIFIER, _JUDGE
                           thinking level per role. Gemini: minimal | low | medium | high
                           (defaults low, low, minimal, medium; Gemini 3 always thinks, so this
                           is a recorded setting). Claude: low | medium | high | xhigh | max.
  TRACELORE_LLM_TIMEOUT_S  per-request timeout in seconds (default 60); callers with a budget
                           (the agent step) pass a tighter `timeout_s` with the request
  TRACELORE_MODEL_FALLBACKS
                           comma-separated fallback chain. When a request fails with 503
                           UNAVAILABLE or a timeout, it is retried once on the next model in the
                           chain. Gemini default: gemini-3.6-flash,gemini-3.5-flash-lite. Set it
                           to an empty value to turn fallbacks off. Every fallback is recorded
                           (`Usage.fallbacks`) and shown; none happens silently.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_VERIFIER_MODEL = "claude-sonnet-5-5"   # the plan's "second, cheaper pass"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that get server-side refusal fallbacks: if a safety classifier declines a request,
# the API re-runs it on a fallback model inside the same call.
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5"}

PROVIDERS = ("gemini", "anthropic", "fake")
# (answer/agent model, verifier model, judge model). Gemini defaults are stable models with a
# free tier (AI Studio, December 2026); the judge differs from the answer model.
DEFAULT_MODELS = {
    "anthropic": (DEFAULT_MODEL, DEFAULT_VERIFIER_MODEL, DEFAULT_MODEL),
    "gemini": ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.6-flash"),
    "fake": ("fake-model", "fake-model", "fake-judge"),
    "none": ("", "", ""),
}
ROLES = ("agent", "synthesis", "verifier", "judge")
# Per-role thinking level, sent as output_config.effort (Gemini: thinking_level).
THINKING_DEFAULTS = {
    "gemini": {"agent": "low", "synthesis": "low", "verifier": "minimal", "judge": "medium"},
    "anthropic": {"agent": "medium", "synthesis": "high", "verifier": "medium", "judge": "high"},
    "fake": {"agent": "low", "synthesis": "low", "verifier": "low", "judge": "low"},
    "none": {},
}
THINKING_LEVELS = {
    "gemini": ("minimal", "low", "medium", "high"),
    "anthropic": ("low", "medium", "high", "xhigh", "max"),
    "fake": ("minimal", "low", "medium", "high", "xhigh", "max"),
    "none": (),
}
DEFAULT_TIMEOUT_S = 60.0
# Fallback chain per provider (TRACELORE_MODEL_FALLBACKS overrides; empty turns it off).
DEFAULT_FALLBACKS = {"gemini": ("gemini-3.6-flash", "gemini-3.5-flash-lite")}
MIN_FALLBACK_SECONDS = 3.0   # a fallback inside a caller's budget needs at least this much time
FREE_TIER_WARNING = "Free-tier prompts may be used by Google; use public repos only."
NO_PROVIDER_NOTICE = ("No GEMINI_API_KEY or ANTHROPIC_API_KEY is set, so TraceLore runs in "
                      "evidence-only mode: cited evidence, no written answer. Put a key in .env "
                      "(or, after `ant auth login`, set TRACELORE_LLM_PROVIDER=anthropic).")

# Paid-tier USD per million tokens: (in effect from, input, output, cache read). The latest
# entry whose date has passed applies. Anthropic cache writes cost 1.25x input. A model missing
# here gets no cost estimate (reported as empty, never as $0).
PRICES: dict[str, dict[str, list[tuple[str, float, float, float]]]] = {
    "anthropic": {
        "claude-opus-5-5": [("2000-01-01", 4.00, 20.00, 0.40)],
        "claude-sonnet-5-5": [("2000-01-01", 2.00, 10.00, 0.20)],
        "claude-haiku-5-5": [("2000-01-01", 0.10, 0.50, 0.01)],
    },
    "gemini": {   # https://ai.google.dev/gemini-api/docs/pricing (Standard tier; thinking = output)
        "gemini-3.8-flash": [("2000-01-01", 0.75, 3.75, 0.075),
                             ("2027-01-01", 1.50, 7.50, 0.15)],
        "gemini-3.6-flash": [("2000-01-01", 0.75, 3.75, 0.075),
                             ("2027-01-01", 1.50, 7.50, 0.15)],
        "gemini-3.5-flash-lite": [("2000-01-01", 0.30, 2.50, 0.03)],
        "gemini-3.1-flash-lite": [("2000-01-01", 0.25, 1.50, 0.025)],
    },
}


def provider_of(model: str) -> str:
    return "gemini" if model.startswith("gemini") else "fake" if model.startswith("fake") \
        else "anthropic"


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    model: str
    verifier_model: str
    judge_model: str
    free_tier: bool = False
    warning: str = ""
    thinking: dict[str, str] = field(default_factory=dict)   # role -> level (see ROLES)
    fallbacks: tuple[str, ...] = ()   # retry chain on 503 or timeout (TRACELORE_MODEL_FALLBACKS)

    @property
    def enabled(self) -> bool:
        """False in evidence-only mode (no provider configured)."""
        return self.provider != "none"

    def as_versions(self) -> dict[str, Any]:
        return {"provider": self.provider, "model": self.model,
                "verifier_model": self.verifier_model, "judge_model": self.judge_model,
                "free_tier": self.free_tier, "thinking": dict(self.thinking),
                "fallbacks": list(self.fallbacks)}


def model_config(provider: str | None = None) -> ModelConfig:
    """Provider and model names from the environment (read on every call).

    TRACELORE_LLM_PROVIDER picks gemini, anthropic or fake. Unset, the provider follows the
    keys: Gemini, then Anthropic; with neither, it is "none" (evidence-only mode, with a
    notice). The fake model only runs when asked for by name.
    """
    env = os.environ
    warning = ""
    provider = (provider or env.get("TRACELORE_LLM_PROVIDER", "")).strip().lower()
    if not provider:
        if env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY"):
            provider = "gemini"
        elif env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN"):
            provider = "anthropic"
        else:
            provider, warning = "none", NO_PROVIDER_NOTICE
    if provider not in DEFAULT_MODELS:
        raise LLMError(f"TRACELORE_LLM_PROVIDER must be one of {', '.join(PROVIDERS)}, "
                       f"not {provider!r}")
    if provider == "none":
        return ModelConfig(provider="none", model="", verifier_model="", judge_model="",
                           warning=warning)
    answer, verifier, judge_model = DEFAULT_MODELS[provider]
    thinking = thinking_levels(provider)
    free = provider == "gemini" and env.get("TRACELORE_GEMINI_TIER", "free").lower() != "paid"
    if free:
        warning = FREE_TIER_WARNING
    return ModelConfig(provider=provider,
                       model=env.get("TRACELORE_MODEL") or answer,
                       verifier_model=env.get("TRACELORE_VERIFIER_MODEL") or verifier,
                       judge_model=env.get("TRACELORE_JUDGE_MODEL") or judge_model,
                       free_tier=free, warning=warning, thinking=thinking,
                       fallbacks=fallback_chain(provider))


def fallback_chain(provider: str) -> tuple[str, ...]:
    """TRACELORE_MODEL_FALLBACKS (comma-separated; empty = off), else the provider's default."""
    raw = os.environ.get("TRACELORE_MODEL_FALLBACKS")
    if raw is None:
        return DEFAULT_FALLBACKS.get(provider, ())
    return tuple(m.strip() for m in raw.split(",") if m.strip())


def thinking_levels(provider: str) -> dict[str, str]:
    """Per-role thinking levels: TRACELORE_THINKING_<ROLE>, else the provider's defaults."""
    levels = dict(THINKING_DEFAULTS[provider])
    for role in ROLES:
        value = os.environ.get(f"TRACELORE_THINKING_{role.upper()}", "").strip().lower()
        if not value:
            continue
        if value not in THINKING_LEVELS[provider]:
            raise LLMError(f"TRACELORE_THINKING_{role.upper()} must be one of "
                           f"{', '.join(THINKING_LEVELS[provider])} for {provider}, not {value!r}")
        levels[role] = value
    return levels


def request_timeout_s() -> float:
    """TRACELORE_LLM_TIMEOUT_S: how long one model request may take."""
    try:
        return max(1.0, float(os.environ.get("TRACELORE_LLM_TIMEOUT_S") or DEFAULT_TIMEOUT_S))
    except ValueError:
        return DEFAULT_TIMEOUT_S


class LLMError(RuntimeError):
    """The model could not be called (credentials, network, rate limit, API error)."""


class LLMRefusal(LLMError):
    """The model (and any fallback) declined the request."""


class LLMTimeout(LLMError):
    """The request ran past its timeout (or the caller's time budget) and was abandoned."""


class LLMUnavailable(LLMError):
    """The model is overloaded or down (HTTP 503 UNAVAILABLE); another model may still answer."""


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    thinking_tokens: int = 0    # part of output_tokens, when the provider reports it separately
    calls: int = 0
    cost_usd: float = 0.0
    unpriced_calls: int = 0     # calls to a model with no price entry: cost unknown, not zero
    # One record per request that a fallback model answered: requested, used, reason, detail
    # (and role, once the caller knows it). See FallbackLLM.
    fallbacks: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return (self.input_tokens + self.output_tokens + self.cache_read_input_tokens
                + self.cache_creation_input_tokens)

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_input_tokens += other.cache_read_input_tokens
        self.cache_creation_input_tokens += other.cache_creation_input_tokens
        self.thinking_tokens += other.thinking_tokens
        self.calls += other.calls
        self.cost_usd += other.cost_usd
        self.unpriced_calls += other.unpriced_calls
        self.fallbacks.extend(other.fallbacks)

    def to_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "cost_usd": round(self.cost_usd, 6),
                "fallbacks": [dict(f) for f in self.fallbacks]}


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
        usage = Usage(**{k: u.get(k, 0) for k in Usage.__dataclass_fields__ if k != "fallbacks"},
                      fallbacks=[dict(f) for f in u.get("fallbacks") or []])
        return cls(content=list(data.get("content") or []), stop_reason=data.get("stop_reason"),
                   model=data.get("model", ""), usage=usage)


class LLM(Protocol):
    def create(self, **params: Any) -> LLMResponse:
        """Send one Messages API request (same parameters as `messages.create`)."""
        ...


def price_for(model: str, provider: str | None = None, on: date | None = None,
              ) -> tuple[float, float, float] | None:
    """(input, output, cache read) USD per million tokens, or None when the model is unpriced."""
    entries = PRICES.get(provider or provider_of(model), {}).get(model)
    if not entries:
        return None
    today = (on or datetime.now(UTC).date()).isoformat()
    current = [e for e in entries if e[0] <= today] or entries[:1]
    return current[-1][1:]


def estimate_cost(model: str, usage: Usage, provider: str | None = None,
                  on: date | None = None) -> float | None:
    """Paid-tier price of one call, or None if the model has no price entry."""
    price = price_for(model, provider, on)
    if price is None:
        return None
    price_in, price_out, price_cache = price
    return (usage.input_tokens * price_in + usage.output_tokens * price_out
            + usage.cache_creation_input_tokens * price_in * 1.25
            + usage.cache_read_input_tokens * price_cache) / 1_000_000


def priced(usage: Usage, model: str, provider: str | None = None) -> Usage:
    """Fill in usage.cost_usd, or count the call as unpriced."""
    cost = estimate_cost(model, usage, provider)
    if cost is None:
        usage.unpriced_calls = usage.calls or 1
    else:
        usage.cost_usd = cost
    return usage


class AnthropicLLM:
    """Claude through the official Anthropic SDK.

    Credentials resolve the SDK's usual way: ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or a profile
    from `ant auth login`.
    """

    provider = "anthropic"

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
        budget = params.pop("timeout_s", None)
        timeout = max(1.0, min(request_timeout_s(), budget or float("inf")))
        try:
            # With a caller's budget, no SDK retries: a retry would run past the budget.
            client = self.client if budget is None else self.client.with_options(max_retries=0)
            if self.fallbacks and params.get("model") in FALLBACK_MODELS:
                message = client.beta.messages.create(
                    betas=[FALLBACK_BETA], fallbacks="default", timeout=timeout, **params)
            else:
                message = client.messages.create(timeout=timeout, **params)
        except a.AuthenticationError as exc:
            raise LLMError("Claude credentials missing or invalid: run `ant auth login` "
                           "or set ANTHROPIC_API_KEY") from exc
        except a.PermissionDeniedError as exc:
            raise LLMError(f"Claude API permission denied: {exc.message}") from exc
        except a.RateLimitError as exc:
            raise LLMError("Claude API rate limit reached; try again shortly") from exc
        except a.APIStatusError as exc:
            if exc.status_code in (503, 529):    # overloaded: another model may answer
                raise LLMUnavailable(f"Claude API {exc.status_code}: {exc.message}") from exc
            raise LLMError(f"Claude API error {exc.status_code}: {exc.message}") from exc
        except a.APITimeoutError as exc:
            raise LLMTimeout(f"Claude request timed out after {timeout:.0f}s") from exc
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
        priced(response.usage, response.model, "anthropic")
        return response


def request_key(params: dict[str, Any], provider: str = "anthropic") -> str:
    params = {k: v for k, v in params.items() if k != "timeout_s"}   # not part of the request
    keyed = {**params, "_provider": provider} if provider != "anthropic" else params
    return hashlib.sha256(json.dumps(keyed, sort_keys=True, default=str).encode()).hexdigest()


class RecordReplayLLM:
    """Replays recorded responses; records new ones when given a live `inner` LLM.

    Recordings live in <fixtures_dir>/<provider>/, one JSON file per request, each storing the
    provider and model; models.json there names the models they were recorded with, so a
    replay (in CI, with no keys) can pick the same ones. With inner=None it is replay-only: an
    unrecorded request raises LLMError, so a changed prompt can't silently fall through to a
    live (billed) call during an eval run.
    """

    def __init__(self, fixtures_dir: Path | str, inner: LLM | None = None,
                 provider: str | None = None, models: ModelConfig | None = None) -> None:
        self.provider = provider or model_config().provider
        self.dir = Path(fixtures_dir) / self.provider
        self.dir.mkdir(parents=True, exist_ok=True)
        self.inner = inner
        self.models = models
        self.replayed = 0
        self.recorded = 0

    def create(self, **params: Any) -> LLMResponse:
        path = self.dir / f"{request_key(params, self.provider)}.json"
        if path.exists():
            self.replayed += 1
            return LLMResponse.from_dict(json.loads(path.read_text(encoding="utf-8")))
        if self.inner is None:
            raise LLMError(f"replay mode: no recorded {self.provider} response for this "
                           f"request ({path.name})")
        response = self.inner.create(**params)
        path.write_text(json.dumps({**response.to_dict(), "provider": self.provider},
                                   sort_keys=True), encoding="utf-8")
        if self.models is not None and self.recorded == 0:
            (self.dir / "models.json").write_text(json.dumps(
                self.models.as_versions(), indent=2), encoding="utf-8")
        self.recorded += 1
        return response


def recorded_config(fixtures_dir: Path | str, provider: str | None = None) -> ModelConfig:
    """The provider and models a set of recordings was made with (for --replay)."""
    root = Path(fixtures_dir)
    provider = provider or os.environ.get("TRACELORE_LLM_PROVIDER", "").strip().lower() or None
    if provider is None:
        found = sorted(p.parent.name for p in root.glob("*/models.json"))
        if len(found) != 1:
            raise LLMError(f"cannot tell which provider's recordings to replay in {root} "
                           f"(found: {', '.join(found) or 'none'}); set TRACELORE_LLM_PROVIDER")
        provider = found[0]
    manifest = root / provider / "models.json"
    if not manifest.exists():
        raise LLMError(f"no {provider} recordings in {root} (missing {manifest.name})")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    return ModelConfig(provider=provider, model=data["model"],
                       verifier_model=data["verifier_model"], judge_model=data["judge_model"],
                       free_tier=bool(data.get("free_tier")),
                       thinking=data["thinking"] if "thinking" in data   # older recordings:
                       else dict(THINKING_DEFAULTS.get(provider, {})),      # provider defaults
                       fallbacks=tuple(data.get("fallbacks") or ()))


class RateLimitedLLM:
    """Spaces live calls to at most `rpm` per minute (free tiers count requests per minute)."""

    def __init__(self, inner: LLM, rpm: float, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.inner, self.interval = inner, 60.0 / rpm
        self.provider = getattr(inner, "provider", "unknown")
        self._clock, self._sleep = clock, sleep
        self._next = 0.0

    def create(self, **params: Any) -> LLMResponse:
        wait = self._next - self._clock()
        if wait > 0:
            self._sleep(wait)
        self._next = max(self._clock(), self._next) + self.interval
        return self.inner.create(**params)


class FallbackLLM:
    """Retries a request once on the next model in a chain when the model is overloaded (503
    UNAVAILABLE) or times out.

    The next model is the one after the requested model in the chain, or the chain's first model
    when the requested one is not in it; the last model in the chain has no fallback. A request
    with a caller's budget (`timeout_s`) only falls back if at least MIN_FALLBACK_SECONDS of it
    remain, and the retry gets what is left. Never silent: the response's `usage.fallbacks`
    records the requested and the answering model, and callers show it.
    """

    def __init__(self, inner: LLM, chain: Iterable[str],
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.inner, self.chain = inner, list(chain)
        self.provider = getattr(inner, "provider", "unknown")
        self._clock = clock

    def next_model(self, model: str) -> str | None:
        if model in self.chain:
            i = self.chain.index(model)
            return self.chain[i + 1] if i + 1 < len(self.chain) else None
        return self.chain[0] if self.chain else None

    def create(self, **params: Any) -> LLMResponse:
        started = self._clock()
        model = str(params.get("model") or "")
        try:
            return self.inner.create(**params)
        except (LLMUnavailable, LLMTimeout) as exc:
            nxt = self.next_model(model)
            if nxt is None:
                raise
            retry = {**params, "model": nxt}
            budget = params.get("timeout_s")
            if budget is not None:
                left = budget - (self._clock() - started)
                if left < MIN_FALLBACK_SECONDS:
                    raise
                retry["timeout_s"] = round(left, 1)
            record = {"requested": model, "used": nxt,
                      "reason": "timeout" if isinstance(exc, LLMTimeout) else "unavailable",
                      "detail": str(exc)[:300]}
            try:
                response = self.inner.create(**retry)
            except LLMError as second:
                # Keep the second error's type (a timeout stays a timeout for the agent loop).
                raise type(second)(f"{exc}; fallback to {nxt} also failed: {second}") from second
        response.usage.fallbacks.append(record)
        return response


class FakeLLM:
    """Labeled placeholder answers, so the whole pipeline runs without any API key (tests, demos).

    Only used when TRACELORE_LLM_PROVIDER=fake; with no key and no provider the app runs in
    evidence-only mode instead.

    It never claims to explain anything: the summary and the single claim say they are
    placeholders, and the benchmark refuses to score it.
    """

    provider = "fake"
    NOTE = "Generated by the fake model (TRACELORE_LLM_PROVIDER=fake): this is not an explanation."

    def create(self, **params: Any) -> LLMResponse:
        props = ((((params.get("output_config") or {}).get("format") or {}).get("schema") or {})
                 .get("properties") or {})
        text = _all_text(params.get("messages") or [])
        if "claims" in props:
            ids = re.findall(r'<evidence id="([^"]+)"', text)
            data: dict[str, Any] = {
                "summary": f"[Fake model] {self.NOTE}", "rationale_documented": bool(ids),
                "claims": [{"text": "[Fake model] Placeholder claim citing the first evidence "
                                    "item.", "source_ids": ids[:1], "support": "inferred"}]
                if ids else [],
                "limitations": [self.NOTE]}
            out = json.dumps(data)
        elif "verdicts" in props:
            n = len(re.findall(r'<claim n="\d+">', text))
            out = json.dumps({"verdicts": [{"claim": i, "verdict": "supported",
                                            "reason": "fake model"} for i in range(n)],
                              "summary_supported": True})
        else:
            out = "OPEN: all gaps - the fake model does not investigate"
        return LLMResponse(content=[{"type": "text", "text": out}], stop_reason="end_turn",
                           model=str(params.get("model") or "fake-model"),
                           usage=Usage(calls=1))


def _all_text(messages: list[dict[str, Any]]) -> str:
    parts = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            parts.append(content)
        else:
            parts += [b.get("text", "") for b in content or [] if isinstance(b, dict)]
    return "\n".join(parts)


class ScriptedLLM:
    """Returns canned responses in order (or from a function); records every request. For tests."""

    provider = "scripted"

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


def make_llm(config: ModelConfig | None = None) -> LLM:
    """A live LLM for the configured provider, with its fallback chain (if any)."""
    config = config or model_config()
    llm: LLM
    if config.provider == "gemini":
        from tracelore.gemini import GeminiLLM

        llm = GeminiLLM()
    elif config.provider == "anthropic":
        llm = AnthropicLLM()
    else:
        llm = FakeLLM()
    return FallbackLLM(llm, config.fallbacks) if config.fallbacks else llm


def llm_disabled() -> bool:
    """TRACELORE_LLM=off: evidence-only mode by choice."""
    return os.environ.get("TRACELORE_LLM", "").lower() in ("off", "none", "0")


def default_llm() -> LLM | None:
    """The LLM to use; None means evidence-only mode (TRACELORE_LLM=off, or no provider)."""
    if llm_disabled():
        return None
    config = model_config()
    if not config.enabled:
        return None
    llm: LLM = make_llm(config)
    fixtures = os.environ.get("TRACELORE_LLM_FIXTURES")
    if fixtures:
        replay_only = os.environ.get("TRACELORE_LLM_REPLAY_ONLY", "") not in ("", "0")
        llm = RecordReplayLLM(fixtures, None if replay_only else llm, provider=config.provider,
                              models=config)
    return llm
