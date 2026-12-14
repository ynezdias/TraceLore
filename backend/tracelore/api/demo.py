"""Demo mode for a public deploy: recorded answers, a daily limit per visitor, a quota guard.

Recorded answers: asking about a recorded selection (same repo, commit, path, lines and question)
returns the recording at once, with no model or GitHub calls. Recordings are JSON files in
tracelore/api/demos/ (TRACELORE_DEMO_DIR overrides), made by `tracelore record-demo` from a real
run; the answer says it is a recording and when it was made.

Live limit: TRACELORE_LIVE_ANSWERS_PER_DAY live answers per visitor (client IP) per day. Unset or
0 means no limit. Past it, investigations still run, evidence-only, with a notice. Counts are kept
in memory (a restart clears them) and reset at midnight Pacific, with Gemini's daily quota.
Behind a proxy, TRACELORE_PROXY_HOPS=n takes the client IP from the n-th X-Forwarded-For entry
from the right (the one the n-th proxy added), so a visitor can't pick their own.

Quota guard: once Gemini says its daily quota is used up, the model is skipped until midnight
Pacific, and answers are evidence-only with a notice.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tracelore.gemini import QuotaExhausted
from tracelore.llm import LLM, LLMResponse

DEMO_DIR = Path(__file__).parent / "demos"
RECORDING_KIND = "tracelore-demo-recording"

LIMIT_NOTICE = ("You've used all {n} of today's live answers, so this shows the evidence without a "
                "written answer. Live answers come back at midnight Pacific time, and the demo "
                "buttons still show full answers.")
QUOTA_NOTICE = ("This demo's free Gemini quota for today is used up, so this shows the evidence "
                "without a written answer. It resets at midnight Pacific time, and the demo "
                "buttons still show full answers.")

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


def pacific(moment: datetime) -> datetime:
    try:
        from zoneinfo import ZoneInfo

        return moment.astimezone(ZoneInfo("America/Los_Angeles"))
    except (ImportError, KeyError):        # no time zone database (Windows without tzdata):
        return moment.astimezone(timezone(timedelta(hours=-8)))   # standard time


def next_pacific_midnight(moment: datetime) -> datetime:
    local = pacific(moment)
    return (local.replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(days=1)).astimezone(UTC)


# -- recorded answers --------------------------------------------------------------------------


def _key(repo_url: str, sha: str, path: str, start: int, end: int,
         question: str) -> tuple[str, ...]:
    return (repo_url.lower().rstrip("/"), sha, path, str(start), str(end), question.strip())


def make_recording(data: dict[str, Any], repo_url: str, at: datetime | None = None,
                   ) -> dict[str, Any]:
    """A recording of a finished investigation (`data` as the API stores it)."""
    return {"kind": RECORDING_KIND, "repo": repo_url, "sha": data["rev"], "path": data["path"],
            "start_line": data["start"], "end_line": data["end"], "question": data["question"],
            "recorded_at": (at or utc_now()).isoformat(timespec="seconds"), "result": data}


def recording_name(rec: dict[str, Any]) -> str:
    repo = rec["repo"].rstrip("/").rsplit("/", 1)[-1]
    stem = rec["path"].replace("/", "-").removesuffix(".py")
    lines = (str(rec["start_line"]) if rec["start_line"] == rec["end_line"]
             else f"{rec['start_line']}-{rec['end_line']}")
    return f"{repo}-{stem}-{lines}-{rec['sha'][:10]}.json"


class Recordings:
    def __init__(self, recordings: list[dict[str, Any]]) -> None:
        self._by_key = {_key(r["repo"], r["sha"], r["path"], r["start_line"], r["end_line"],
                             r["question"]): r for r in recordings}

    @classmethod
    def load(cls, directory: Path | str | None = None) -> Recordings:
        directory = Path(directory or os.environ.get("TRACELORE_DEMO_DIR") or DEMO_DIR)
        found = []
        for f in sorted(directory.glob("*.json")) if directory.is_dir() else []:
            rec = json.loads(f.read_text(encoding="utf-8"))
            if rec.get("kind") == RECORDING_KIND:
                found.append(rec)
        return cls(found)

    def __len__(self) -> int:
        return len(self._by_key)

    def find(self, repo_url: str, sha: str, path: str, start: int, end: int,
             question: str) -> dict[str, Any] | None:
        return self._by_key.get(_key(repo_url, sha, path, start, end, question))


# -- live answers per visitor ------------------------------------------------------------------


def client_ip(peer: str | None, forwarded_for: str | None, hops: int) -> str:
    """The visitor's IP: the socket peer, or with `hops` proxies in front, the address the
    outermost of them saw (entries to its left were sent by the visitor and can be forged)."""
    if hops > 0 and forwarded_for:
        entries = [e.strip() for e in forwarded_for.split(",") if e.strip()]
        if len(entries) >= hops:
            return entries[-hops]
    return peer or "unknown"


class LiveLimit:
    """At most `per_day` live answers per visitor per Pacific day; 0 means no limit."""

    def __init__(self, per_day: int, clock: Clock = utc_now) -> None:
        self.per_day, self._clock = per_day, clock
        self._day: date | None = None
        self._counts: dict[str, int] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls) -> LiveLimit:
        raw = os.environ.get("TRACELORE_LIVE_ANSWERS_PER_DAY", "").strip()
        return cls(int(raw) if raw else 0)

    def take(self, client: str) -> bool:
        """Count one live answer for `client`; False when today's are used up."""
        if self.per_day <= 0:
            return True
        key = hashlib.sha256(client.encode()).hexdigest()   # no raw IPs kept
        with self._lock:
            today = pacific(self._clock()).date()
            if today != self._day:
                self._day, self._counts = today, {}
            used = self._counts.get(key, 0)
            if used >= self.per_day:
                return False
            self._counts[key] = used + 1
            return True


# -- Gemini daily quota ------------------------------------------------------------------------


class QuotaGuard:
    """Remembers a used-up daily quota until it resets, so later requests skip the model."""

    def __init__(self, clock: Clock = utc_now) -> None:
        self._clock = clock
        self.until: datetime | None = None

    def exhausted(self) -> bool:
        return self.until is not None and self._clock() < self.until

    def trip(self) -> None:
        self.until = next_pacific_midnight(self._clock())

    def wrap(self, llm: LLM) -> GuardedLLM:
        return GuardedLLM(llm, self)


class GuardedLLM:
    def __init__(self, inner: LLM, guard: QuotaGuard) -> None:
        self.inner, self.guard = inner, guard
        self.provider = getattr(inner, "provider", "unknown")
        self.tripped = False      # this investigation hit the quota

    def create(self, **params: Any) -> LLMResponse:
        if self.guard.exhausted():
            self.tripped = True
            raise QuotaExhausted("Gemini daily quota used up; it resets at midnight Pacific time")
        try:
            return self.inner.create(**params)
        except QuotaExhausted:
            self.guard.trip()
            self.tripped = True
            raise
