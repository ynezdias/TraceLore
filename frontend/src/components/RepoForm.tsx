"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";

import { api, ApiError } from "@/lib/api";

const DEMOS = [
  {
    label: "Flask: why pass request.environ here?",
    url: "https://github.com/pallets/flask",
    path: "src/flask/app.py",
    lines: "1186-1187",
    rev: "54e05a28",
  },
  {
    label: "Flask: when are automatic OPTIONS added?",
    url: "https://github.com/pallets/flask",
    path: "src/flask/sansio/app.py",
    lines: "639-639",
    rev: "49943b5a",
  },
];

export default function RepoForm() {
  const router = useRouter();
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function open(repoUrl: string, query: Record<string, string> = {}) {
    setBusy(true);
    setError(null);
    try {
      const repo = await api.addRepository(repoUrl.trim());
      const qs = new URLSearchParams(query).toString();
      router.push(`/repo/${repo.id}${qs ? `?${qs}` : ""}`);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
      setBusy(false);
    }
  }

  return (
    <div className="mt-8">
      <form
        className="flex flex-col gap-2 sm:flex-row"
        onSubmit={(e) => {
          e.preventDefault();
          if (url.trim()) void open(url);
        }}
      >
        <input
          className="flex-1 rounded-md border border-slate-300 bg-white px-3 py-2 font-mono text-sm shadow-sm outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-200"
          placeholder="https://github.com/owner/repository"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          aria-label="GitHub repository URL"
          disabled={busy}
        />
        <button
          type="submit"
          className="rounded-md bg-indigo-600 px-4 py-2 text-sm font-medium text-white shadow-sm hover:bg-indigo-700 disabled:opacity-50"
          disabled={busy || !url.trim()}
        >
          {busy ? "Opening…" : "Open repository"}
        </button>
      </form>
      {error && <p className="mt-2 text-sm text-red-700">{error}</p>}
      <div className="mt-4 flex flex-wrap items-center gap-2 text-sm">
        <span className="text-slate-500">Try a demo:</span>
        {DEMOS.map((d) => (
          <button
            key={d.label}
            type="button"
            className="rounded-full border border-slate-300 bg-white px-3 py-1 hover:border-indigo-400 hover:text-indigo-700 disabled:opacity-50"
            disabled={busy}
            onClick={() => void open(d.url, { path: d.path, lines: d.lines, rev: d.rev })}
          >
            {d.label}
          </button>
        ))}
      </div>
    </div>
  );
}
