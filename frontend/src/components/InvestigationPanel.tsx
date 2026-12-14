"use client";

import { useEffect, useState } from "react";

import AnswerView from "@/components/AnswerView";
import { api, ApiError, type Investigation, type Step } from "@/lib/api";

const PHASE_LABEL: Record<string, string> = {
  validate: "check",
  phase1: "history",
  phase2: "gaps",
  agent: "agent",
  synthesis: "answer",
  verify: "verify",
  done: "done",
};

function StepList({ steps, live }: { steps: Step[]; live: boolean }) {
  return (
    <ol className="space-y-1 text-xs">
      {steps.map((s) => (
        <li key={s.seq} className="flex gap-2">
          <span className="w-12 shrink-0 text-right font-mono text-slate-400">{s.at.toFixed(1)}s</span>
          <span className="w-14 shrink-0 rounded bg-slate-200 px-1 text-center text-slate-600">
            {PHASE_LABEL[s.phase] ?? s.phase}
          </span>
          <span className={s.status === "error" ? "text-red-700" : "text-slate-700"}>{s.summary}</span>
        </li>
      ))}
      {live && (
        <li className="flex gap-2 text-slate-400">
          <span className="w-12" />
          <span className="animate-pulse">working…</span>
        </li>
      )}
    </ol>
  );
}

export default function InvestigationPanel({ id }: { id: string }) {
  const [inv, setInv] = useState<Investigation | null>(null);
  const [steps, setSteps] = useState<Step[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [showSteps, setShowSteps] = useState(true);

  useEffect(() => {
    let source: EventSource | null = null;
    let stop = false;

    const finish = async () => {
      source?.close();
      try {
        const full = await api.investigation(id);
        if (!stop) {
          setInv(full);
          setSteps(full.steps);
          setShowSteps(full.status === "failed");
        }
      } catch (e) {
        if (!stop) setError(e instanceof ApiError ? e.message : String(e));
      }
    };

    (async () => {
      try {
        const first = await api.investigation(id);
        if (stop) return;
        setInv(first);
        setSteps(first.steps);
        if (first.status === "done" || first.status === "failed") {
          setShowSteps(first.status === "failed");
          return;
        }
        // The browser resends Last-Event-ID on reconnect, so no step is shown twice.
        source = new EventSource(api.eventsUrl(id));
        source.addEventListener("step", (ev) => {
          const step = JSON.parse((ev as MessageEvent).data) as Step;
          setSteps((prev) => (prev.some((p) => p.seq === step.seq) ? prev : [...prev, step]));
        });
        source.addEventListener("done", () => void finish());
        source.addEventListener("failed", () => void finish());
      } catch (e) {
        if (!stop) setError(e instanceof ApiError ? e.message : String(e));
      }
    })();

    return () => {
      stop = true;
      source?.close();
    };
  }, [id]);

  if (error) return <p className="p-4 text-sm text-red-700">{error}</p>;
  if (!inv) return <p className="p-4 text-sm text-slate-500">Loading…</p>;

  const live = inv.status === "queued" || inv.status === "running";

  return (
    <div className="space-y-4 p-4">
      <div className="text-xs text-slate-500">
        <span className="font-mono">
          {inv.path}:{inv.start_line}
          {inv.end_line !== inv.start_line ? `-${inv.end_line}` : ""} @ {inv.sha.slice(0, 12)}
        </span>
        <div className="mt-0.5 text-slate-700">{inv.question}</div>
      </div>

      <section>
        <button
          type="button"
          className="text-xs font-medium text-slate-600 hover:text-slate-900"
          onClick={() => setShowSteps((v) => !v)}
          aria-expanded={showSteps || live}
        >
          {showSteps || live ? "▾" : "▸"} Steps ({steps.length})
          {inv.duration_s != null && ` · ${inv.duration_s.toFixed(1)}s`}
          {inv.usage?.cost_usd ? ` · $${inv.usage.cost_usd.toFixed(3)}` : ""}
        </button>
        {(showSteps || live) && (
          <div className="mt-2">
            <StepList steps={steps} live={live} />
          </div>
        )}
      </section>

      {inv.recorded && (
        <p className="rounded border border-indigo-200 bg-indigo-50 px-3 py-2 text-xs text-indigo-900">
          Recorded answer from {new Date(inv.recorded.at).toLocaleDateString()}: a real run, saved
          so this demo line opens instantly without using the model quota. Select other lines for a
          live answer.
        </p>
      )}
      {inv.notice && (
        <p className="rounded border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900">
          {inv.notice}
        </p>
      )}
      {inv.status === "failed" && (
        <p className="rounded border border-red-200 bg-red-50 p-3 text-sm text-red-800">
          The investigation failed: {inv.error}
        </p>
      )}
      {inv.answer && <AnswerView answer={inv.answer} evidence={inv.evidence} origin={inv.origin} />}
    </div>
  );
}
