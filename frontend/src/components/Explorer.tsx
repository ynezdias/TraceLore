"use client";

import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import CodeView, { type Range } from "@/components/CodeView";
import FileTree from "@/components/FileTree";
import InvestigationPanel from "@/components/InvestigationPanel";
import { api, ApiError, type Repository } from "@/lib/api";
import { highlight, type Token } from "@/lib/highlight";

const MAX_SELECTION = 200; // matches the backend limit

function parseLines(v: string | null): Range | null {
  const m = v?.match(/^(\d+)(?:-(\d+))?$/);
  if (!m) return null;
  const start = Number(m[1]);
  const end = Number(m[2] ?? m[1]);
  return start >= 1 && end >= start ? { start, end } : null;
}

export default function Explorer({ repoId }: { repoId: string }) {
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const path = params.get("path");
  const rev = params.get("rev") || "HEAD";
  const invId = params.get("inv");
  const selection = parseLines(params.get("lines"));

  const [repo, setRepo] = useState<Repository | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tree, setTree] = useState<{ rev: string; files: string[] } | null>(null);
  const [file, setFile] = useState<{ path: string; lines: Token[][]; url: string } | null>(null);
  const [fileError, setFileError] = useState<{ key: string; message: string } | null>(null);
  const [question, setQuestion] = useState("");
  const [starting, setStarting] = useState(false);

  const update = useCallback(
    (changes: Record<string, string | null>) => {
      const next = new URLSearchParams(params.toString());
      for (const [k, v] of Object.entries(changes)) {
        if (v === null) next.delete(k);
        else next.set(k, v);
      }
      router.replace(`${pathname}?${next.toString()}`, { scroll: false });
    },
    [params, pathname, router],
  );

  // Wait for the clone to finish.
  useEffect(() => {
    let stop = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const r = await api.repository(repoId);
        if (stop) return;
        setRepo(r);
        if (r.status === "cloning") timer = setTimeout(poll, 1500);
      } catch (e) {
        if (!stop) setError(e instanceof ApiError ? e.message : String(e));
      }
    };
    void poll();
    return () => {
      stop = true;
      clearTimeout(timer);
    };
  }, [repoId]);

  const ready = repo?.status === "ready";

  useEffect(() => {
    if (!ready) return;
    let stop = false;
    api
      .tree(repoId, rev)
      .then((t) => !stop && setTree(t))
      .catch((e) => !stop && setError(e instanceof ApiError ? e.message : String(e)));
    return () => {
      stop = true;
    };
  }, [ready, repoId, rev]);

  useEffect(() => {
    if (!ready || !path) return;
    let stop = false;
    const key = `${path}@${rev}`;
    api
      .file(repoId, path, rev)
      .then(async (f) => {
        const lines = await highlight(f.content, f.path);
        if (!stop) setFile({ path: f.path, lines, url: f.url });
      })
      .catch((e) => {
        if (!stop) {
          setFileError({ key, message: e instanceof ApiError ? e.message : String(e) });
        }
      });
    return () => {
      stop = true;
    };
  }, [ready, repoId, path, rev]);

  async function explain() {
    if (!path || !selection || !tree) return;
    setStarting(true);
    try {
      const inv = await api.startInvestigation({
        repo_id: repoId,
        sha: tree.rev,
        path,
        start_line: selection.start,
        end_line: selection.end,
        question: question.trim(),
      });
      update({ inv: inv.id, rev: tree.rev.slice(0, 12) });
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setStarting(false);
    }
  }

  if (error) {
    return <p className="m-6 rounded border border-red-200 bg-red-50 p-4 text-sm text-red-800">{error}</p>;
  }
  if (!repo || repo.status === "cloning") {
    return (
      <p className="m-6 text-sm text-slate-600">
        {repo ? `Cloning ${repo.owner}/${repo.name}… large repositories take a minute.` : "Loading…"}
      </p>
    );
  }
  if (repo.status === "failed") {
    return (
      <p className="m-6 rounded border border-red-200 bg-red-50 p-4 text-sm text-red-800">
        Could not open {repo.owner}/{repo.name}: {repo.error}
      </p>
    );
  }

  return (
    <div className="flex h-[calc(100vh-3rem)] min-h-0">
      <aside className="flex w-64 shrink-0 flex-col border-r border-slate-200 bg-white">
        <div className="border-b border-slate-200 px-3 py-2 text-sm">
          <a href={repo.url} target="_blank" rel="noreferrer" className="font-medium hover:underline">
            {repo.owner}/{repo.name}
          </a>
          <div className="font-mono text-xs text-slate-500" title={tree?.rev}>
            at {tree ? tree.rev.slice(0, 12) : "…"}
            {rev === "HEAD" && repo.default_branch ? ` (${repo.default_branch})` : ""}
          </div>
        </div>
        {tree ? (
          <FileTree
            files={tree.files}
            selected={path}
            onSelect={(p) => update({ path: p, lines: null, inv: null })}
          />
        ) : (
          <p className="p-3 text-sm text-slate-500">Loading files…</p>
        )}
      </aside>

      <section className="flex min-w-0 flex-1 flex-col bg-white">
        <div className="flex items-center gap-3 border-b border-slate-200 px-4 py-2 text-sm">
          <span className="truncate font-mono">{path ?? "Pick a file"}</span>
          {selection && (
            <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-900">
              lines {selection.start}
              {selection.end !== selection.start ? `–${selection.end}` : ""}
            </span>
          )}
          {file && path === file.path && (
            <a href={file.url} target="_blank" rel="noreferrer" className="ml-auto text-xs text-slate-500 hover:underline">
              view on GitHub
            </a>
          )}
        </div>
        <div className="min-h-0 flex-1 overflow-auto">
          {fileError && fileError.key === `${path}@${rev}` ? (
            <p className="p-4 text-sm text-red-700">{fileError.message}</p>
          ) : file && path === file.path ? (
            <CodeView
              lines={file.lines}
              selection={selection}
              maxLines={MAX_SELECTION}
              onSelect={(r) =>
                update({ lines: r.start === r.end ? `${r.start}` : `${r.start}-${r.end}`, inv: null })
              }
            />
          ) : path ? (
            <p className="p-4 text-sm text-slate-500">Loading {path}…</p>
          ) : (
            <p className="p-4 text-sm text-slate-500">Choose a file on the left, then click line numbers to select code.</p>
          )}
        </div>
      </section>

      <aside className="flex w-[480px] shrink-0 flex-col border-l border-slate-200 bg-slate-50">
        <div className="border-b border-slate-200 p-3">
          <label className="text-xs font-medium text-slate-600" htmlFor="question">
            Question (optional)
          </label>
          <div className="mt-1 flex gap-2">
            <input
              id="question"
              className="flex-1 rounded border border-slate-300 bg-white px-2 py-1 text-sm outline-none focus:border-indigo-500"
              placeholder="Why does this code exist?"
              maxLength={500}
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && void explain()}
            />
            <button
              type="button"
              className="rounded bg-indigo-600 px-3 py-1 text-sm font-medium text-white hover:bg-indigo-700 disabled:opacity-50"
              disabled={!selection || !path || !tree || starting}
              onClick={() => void explain()}
            >
              {starting ? "Starting…" : "Explain"}
            </button>
          </div>
          {!selection && <p className="mt-1 text-xs text-slate-500">Select one or more lines first.</p>}
        </div>
        <div className="min-h-0 flex-1 overflow-auto">
          {invId ? (
            <InvestigationPanel key={invId} id={invId} />
          ) : (
            <p className="p-4 text-sm text-slate-500">
              The answer appears here, with the steps TraceLore took to find it.
            </p>
          )}
        </div>
      </aside>
    </div>
  );
}
