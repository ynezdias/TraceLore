// Typed client for the TraceLore API (backend/tracelore/api/app.py).

export const API_URL = (process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000").replace(
  /\/$/,
  "",
);

export type Level = "high" | "medium" | "low";

export interface Repository {
  id: string;
  url: string;
  owner: string;
  name: string;
  default_branch: string | null;
  head_sha: string | null;
  status: "cloning" | "ready" | "failed";
  error: string | null;
  synced_at: string | null;
}

export interface Claim {
  text: string;
  source_ids: string[];
  support: "direct" | "inferred";
}

export interface RemovedClaim {
  text: string;
  source_ids: string[];
  reason: string;
}

export interface TimelineEvent {
  date: string;
  event: string;
  source_ids: string[];
  kind: string;
}

export interface Answer {
  summary: string;
  abstained: boolean;
  headline?: string; // rule-based, e.g. "Origin undocumented (2011); current placement explained by PR #5917"
  origin: { commit: string; skipped: string[]; structural: string[] };
  timeline: TimelineEvent[];
  claims: Claim[];
  limitations: string[];
  confidence: {
    rationale_documented: Level;
    evidence_completeness: Level;
    historical_consistency: Level;
  };
  removed_claims: RemovedClaim[];
  mode: "full" | "evidence_only";
  answered_by?: string; // the model that actually wrote the answer
  fallbacks?: ModelFallback[]; // 503/timeout retries on the next model; never hidden
}

export interface ModelFallback {
  role: string; // agent | synthesis | verifier
  requested: string;
  used: string;
  reason: string; // unavailable | timeout
  detail?: string;
}

export interface Evidence {
  id: string;
  kind: string;
  tier: number;
  relation: string;
  title: string;
  excerpt: string;
  url: string;
  author: string;
  date: string;
  provenance: string;
}

export interface Step {
  seq: number;
  phase: string;
  summary: string;
  tool: string | null;
  status: string;
  at: number;
  detail: Record<string, unknown>;
}

export interface Investigation {
  id: string;
  repo_id: string;
  status: "queued" | "running" | "done" | "failed";
  error: string | null;
  sha: string;
  path: string;
  start_line: number;
  end_line: number;
  question: string;
  answer: Answer | null;
  evidence: Evidence[];
  origin: { sha: string; author: string; date: string; subject: string; reason: string } | null;
  usage: { input_tokens?: number; output_tokens?: number; cost_usd?: number } | null;
  duration_s: number | null;
  versions: Record<string, string> | null;
  notice?: string | null; // e.g. today's live answers or the model quota are used up
  recorded?: { at: string } | null; // a demo line's recorded answer, served without a model call
  steps: Step[];
}

export interface Health {
  ok: boolean;
  version: string;
  llm: string; // "off", or the provider: gemini | anthropic | fake
  models?: { answer: string; verifier: string };
  free_tier?: boolean;
  warning?: string; // e.g. the Gemini free-tier data-use notice
  github_token: boolean;
}

export class ApiError extends Error {}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    });
  } catch {
    throw new ApiError(`Could not reach the TraceLore API at ${API_URL}. Is it running?`);
  }
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (typeof body.detail === "string") message = body.detail;
      else if (Array.isArray(body.detail)) message = body.detail.map((d: { msg: string }) => d.msg).join("; ");
    } catch {
      /* keep the status text */
    }
    throw new ApiError(message);
  }
  return res.json() as Promise<T>;
}

export const api = {
  health: () => call<Health>("/api/health"),
  addRepository: (url: string) =>
    call<Repository>("/api/repositories", { method: "POST", body: JSON.stringify({ url }) }),
  repository: (id: string) => call<Repository>(`/api/repositories/${id}`),
  tree: (id: string, rev: string) =>
    call<{ rev: string; files: string[] }>(
      `/api/repositories/${id}/tree?rev=${encodeURIComponent(rev)}`,
    ),
  file: (id: string, path: string, rev: string) =>
    call<{ rev: string; path: string; content: string; url: string }>(
      `/api/repositories/${id}/file?path=${encodeURIComponent(path)}&rev=${encodeURIComponent(rev)}`,
    ),
  startInvestigation: (body: {
    repo_id: string;
    sha: string;
    path: string;
    start_line: number;
    end_line: number;
    question: string;
  }) =>
    call<{ id: string; status: string; sha: string }>("/api/investigations", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  investigation: (id: string) => call<Investigation>(`/api/investigations/${id}`),
  eventsUrl: (id: string) => `${API_URL}/api/investigations/${id}/events`,
};
