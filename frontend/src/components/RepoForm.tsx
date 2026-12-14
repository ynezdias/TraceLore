"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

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
    label: "Flask: why reset the app context after teardown?",
    url: "https://github.com/pallets/flask",
    path: "src/flask/ctx.py",
    lines: "498-498",
    rev: "49943b5a94",
  },
];

export default function RepoForm() {
  const router = useRouter();
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Provider notices from the API, e.g. that Gemini's free tier may use prompts.
  useEffect(() => {
    let live = true;
    api
      .health()
      .then((h) => {
        if (live && h.warning) setNotice(h.warning);
      })
      .catch(() => {
        /* the form reports an unreachable API when it is used */
      });
    return () => {
      live = false;
    };
  }, []);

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
      {notice && (
        <p className="mb-3 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900">
          {notice}
        </p>
      )}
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
