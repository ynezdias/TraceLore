"""Small GitHub REST client with an on-disk ETag cache.

Conditional requests that come back 304 Not Modified don't use up the rate limit, so repeated
investigations of the same repo are nearly free. If GitHub is unreachable or rate-limited, cached
responses are served instead.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import httpx

API = "https://api.github.com"


class GitHubError(RuntimeError):
    """GitHub returned an error we can't recover from (and nothing is cached)."""


class GitHubClient:
    def __init__(
        self,
        token: str | None = None,
        cache_dir: Path | str = ".tracelore/cache/github",
        transport: httpx.BaseTransport | None = None,
        offline: bool = False,
    ) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tracelore",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.authenticated = bool(token)
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._http = httpx.Client(base_url=API, headers=headers, timeout=20, transport=transport)
        self.lookups = 0        # every get() call
        self.requests = 0       # HTTP requests actually sent (a 304 is one, but costs no quota)
        self.cache_hits = 0     # answered from the cache: offline replay or 304 Not Modified
        # Offline: answer only from the cache (recorded fixtures), never the network, so
        # evaluation runs are repeatable and free of rate limits.
        self.offline = offline

    @classmethod
    def from_env(cls) -> GitHubClient:
        return cls(token=os.environ.get("GITHUB_TOKEN") or None,
                   cache_dir=os.environ.get("TRACELORE_CACHE_DIR", ".tracelore/cache/github"),
                   offline=os.environ.get("TRACELORE_GITHUB_OFFLINE", "") not in ("", "0"))

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET a JSON resource. Returns None for 404."""
        self.lookups += 1
        key = hashlib.sha256(f"{path}?{json.dumps(params, sort_keys=True)}".encode()).hexdigest()
        cache_file = self.cache_dir / f"{key}.json"
        cached = (json.loads(cache_file.read_text(encoding="utf-8"))
                  if cache_file.exists() else None)
        if self.offline:
            if cached is None:
                raise GitHubError(f"offline: no recorded GitHub response for {path}")
            self.cache_hits += 1
            return cached["body"]
        headers = {"If-None-Match": cached["etag"]} if cached and cached.get("etag") else {}

        try:
            resp = self._http.get(path, params=params, headers=headers)
        except httpx.HTTPError as exc:
            if cached:
                return cached["body"]
            raise GitHubError(f"GitHub unreachable: {exc}") from exc
        self.requests += 1

        if resp.status_code == 304 and cached:
            self.cache_hits += 1
            return cached["body"]
        if resp.status_code == 404:
            # Recorded too, so offline replays see the same "not found".
            cache_file.write_text(json.dumps({"etag": None, "body": None}), encoding="utf-8")
            return None
        if resp.is_error:
            if cached:
                return cached["body"]
            if resp.headers.get("x-ratelimit-remaining") == "0":
                raise GitHubError("GitHub rate limit reached; set GITHUB_TOKEN or wait an hour")
            raise GitHubError(f"GitHub {resp.status_code} for {path}: {resp.text[:200]}")

        body = resp.json()
        cache_file.write_text(json.dumps({"etag": resp.headers.get("etag"), "body": body}),
                              encoding="utf-8")
        return body

    def get_all(self, path: str, max_pages: int = 5) -> list[Any]:
        """GET every page of a list endpoint (100 items per page, up to max_pages)."""
        items: list[Any] = []
        for page in range(1, max_pages + 1):
            batch = self.get(path, {"per_page": 100, "page": page}) or []
            items.extend(batch)
            if len(batch) < 100:
                break
        return items
