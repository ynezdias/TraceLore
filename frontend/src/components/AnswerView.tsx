"use client";

import { useState } from "react";

import type { Answer, Evidence, Investigation, Level } from "@/lib/api";

const LEVEL_STYLE: Record<Level, string> = {
  high: "bg-emerald-100 text-emerald-800",
  medium: "bg-amber-100 text-amber-800",
  low: "bg-rose-100 text-rose-800",
};

const KIND_LABEL: Record<string, string> = {
  commit: "commit",
  pull_request: "PR",
  review_comment: "review",
  pr_comment: "PR comment",
  issue: "issue",
  file: "file",
};

const TIER_LABEL: Record<number, string> = {
  1: "tier 1 · directly linked",
  2: "tier 2 · linked from the PR",
  3: "tier 3 · followed reference",
  4: "tier 4 · possibly related",
};

const anchor = (id: string) => `ev-${id.replace(/[^A-Za-z0-9_-]/g, "_")}`;

function jumpTo(id: string) {
  const el = document.getElementById(anchor(id));
  if (!el) return;
  el.scrollIntoView({ behavior: "smooth", block: "center" });
  el.classList.add("ring-2", "ring-indigo-400");
  setTimeout(() => el.classList.remove("ring-2", "ring-indigo-400"), 1500);
}

function Cite({ id, known }: { id: string; known: boolean }) {
  return (
    <button
      type="button"
      onClick={() => jumpTo(id)}
      disabled={!known}
      className="mr-1 rounded bg-indigo-50 px-1.5 font-mono text-[11px] text-indigo-700 hover:bg-indigo-100 disabled:text-slate-400"
      title={known ? "Show this evidence" : "Not in the evidence list"}
    >
      {id}
    </button>
  );
}

function Confidence({ c }: { c: Answer["confidence"] }) {
  const rows: [string, Level][] = [
    ["Rationale documented", c.rationale_documented],
    ["Evidence completeness", c.evidence_completeness],
    ["Historical consistency", c.historical_consistency],
  ];
  return (
    <dl className="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1 text-xs">
      {rows.map(([label, level]) => (
        <div key={label} className="contents">
          <dt className="text-slate-600">{label}</dt>
          <dd>
            <span className={`rounded px-1.5 py-0.5 font-medium ${LEVEL_STYLE[level]}`}>{level}</span>
          </dd>
        </div>
      ))}
    </dl>
  );
}

function EvidenceCard({ e }: { e: Evidence }) {
  const [open, setOpen] = useState(false);
  const long = e.excerpt.length > 400;
  return (
    <article id={anchor(e.id)} className="rounded border border-slate-200 bg-white p-3 transition-shadow">
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className="rounded bg-slate-100 px-1.5 py-0.5 font-medium text-slate-700">
          {KIND_LABEL[e.kind] ?? e.kind}
        </span>
        <span className="font-mono text-slate-500">{e.id}</span>
        <span className="text-slate-400">{TIER_LABEL[e.tier] ?? `tier ${e.tier}`}</span>
        {e.provenance === "agent" && (
          <span className="rounded bg-violet-100 px-1.5 py-0.5 text-violet-700" title="Found by the agent in phase 2">
            agent
          </span>
        )}
      </div>
      <h4 className="mt-1 text-sm font-medium">
        {e.url ? (
          <a href={e.url} target="_blank" rel="noreferrer" className="hover:underline">
            {e.title || e.id}
          </a>
        ) : (
          e.title || e.id
        )}
      </h4>
      <div className="text-xs text-slate-500">
        {[e.relation.replaceAll("_", " "), e.author, e.date?.slice(0, 10)].filter(Boolean).join(" · ")}
      </div>
      {e.excerpt && (
        <>
          <p className="excerpt mt-2 text-xs text-slate-700">
            {long && !open ? e.excerpt.slice(0, 400) + "…" : e.excerpt}
          </p>
          {long && (
            <button type="button" className="mt-1 text-xs text-indigo-700" onClick={() => setOpen(!open)}>
              {open ? "Show less" : "Show more"}
            </button>
          )}
        </>
      )}
    </article>
  );
}

export default function AnswerView({
  answer,
  evidence,
  origin,
}: {
  answer: Answer;
  evidence: Evidence[];
  origin: Investigation["origin"];
}) {
  const known = new Set(evidence.map((e) => e.id));
  const [showRemoved, setShowRemoved] = useState(false);

  return (
    <div className="space-y-5">
      {answer.mode === "evidence_only" ? (
        <div className="rounded border border-sky-200 bg-sky-50 p-3 text-sm text-sky-900">
          Evidence only: no model wrote an answer, so here is what the history contains.
        </div>
      ) : answer.headline?.startsWith("Origin undocumented") ? (
        <div className="rounded border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">
          <strong>{answer.headline}.</strong> The commit that introduced this code records no
          reason; the later change that moved it into its current block does.
        </div>
      ) : answer.abstained ? (
        <div className="rounded border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">
          <strong>No documented reason found.</strong> TraceLore found where this code came from,
          but nothing in the history says why. The evidence is below.
        </div>
      ) : null}

      {(answer.fallbacks ?? []).length > 0 && (
        <div className="rounded border border-orange-300 bg-orange-50 p-3 text-sm text-orange-900">
          <strong>Fallback model used.</strong>
          <ul className="mt-1 list-disc pl-5">
            {(answer.fallbacks ?? []).map((f, i) => (
              <li key={i}>
                {f.role}: <code>{f.requested}</code>{" "}
                {f.reason === "timeout" ? "timed out" : "was unavailable (503)"}, answered by{" "}
                <code>{f.used}</code>
              </li>
            ))}
          </ul>
        </div>
      )}

      <section>
        <p className="text-sm leading-6 text-slate-900">{answer.summary}</p>
        {origin && (
          <p className="mt-2 text-xs text-slate-500">
            Origin: <Cite id={answer.origin.commit} known={known.has(answer.origin.commit)} />
            {origin.subject} ({origin.author}, {origin.date.slice(0, 10)})
          </p>
        )}
        {answer.answered_by && (
          <p className="mt-1 text-xs text-slate-500">
            Answered by <code>{answer.answered_by}</code>
          </p>
        )}
      </section>

      {answer.claims.length > 0 && (
        <section>
          <h3 className="mb-2 text-xs font-semibold tracking-wide text-slate-500 uppercase">Claims</h3>
          <ul className="space-y-2">
            {answer.claims.map((c, i) => (
              <li key={i} className="rounded border border-slate-200 bg-white p-2 text-sm">
                <div className="flex items-start gap-2">
                  <span
                    className={`mt-0.5 shrink-0 rounded px-1.5 text-[11px] font-medium ${
                      c.support === "direct" ? "bg-emerald-100 text-emerald-800" : "bg-slate-200 text-slate-700"
                    }`}
                    title={
                      c.support === "direct"
                        ? "The cited text states this"
                        : "Inferred from the cited text; not stated outright"
                    }
                  >
                    {c.support}
                  </span>
                  <span>{c.text}</span>
                </div>
                <div className="mt-1 pl-14">
                  {c.source_ids.map((id) => (
                    <Cite key={id} id={id} known={known.has(id)} />
                  ))}
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}

      <section>
        <h3 className="mb-2 text-xs font-semibold tracking-wide text-slate-500 uppercase">Confidence</h3>
        <Confidence c={answer.confidence} />
      </section>

      {answer.limitations.length > 0 && (
        <section>
          <h3 className="mb-2 text-xs font-semibold tracking-wide text-slate-500 uppercase">Limitations</h3>
          <ul className="list-disc space-y-1 pl-5 text-xs text-slate-700">
            {answer.limitations.map((l, i) => (
              <li key={i}>{l}</li>
            ))}
          </ul>
        </section>
      )}

      {answer.removed_claims.length > 0 && (
        <section>
          <button
            type="button"
            className="text-xs text-slate-500 hover:text-slate-800"
            onClick={() => setShowRemoved(!showRemoved)}
            aria-expanded={showRemoved}
          >
            {showRemoved ? "▾" : "▸"} {answer.removed_claims.length} claim
            {answer.removed_claims.length === 1 ? "" : "s"} removed by the checks
          </button>
          {showRemoved && (
            <ul className="mt-2 space-y-1 text-xs text-slate-500">
              {answer.removed_claims.map((c, i) => (
                <li key={i}>
                  <span className="line-through">{c.text}</span> — {c.reason}
                </li>
              ))}
            </ul>
          )}
        </section>
      )}

      {answer.timeline.length > 0 && (
        <section>
          <h3 className="mb-2 text-xs font-semibold tracking-wide text-slate-500 uppercase">Timeline</h3>
          <ol className="relative space-y-2 border-l border-slate-300 pl-4">
            {answer.timeline.map((t, i) => (
              <li key={i} className={t.kind === "skipped" ? "text-slate-400" : "text-slate-800"}>
                <span
                  className={`absolute -left-[5px] mt-1.5 h-2.5 w-2.5 rounded-full ${
                    t.kind === "origin"
                      ? "bg-indigo-600"
                      : t.kind === "skipped"
                        ? "bg-slate-300"
                        : t.kind === "reverted"
                          ? "bg-rose-500"
                          : "bg-slate-500"
                  }`}
                />
                <div className="text-xs">
                  <span className="font-mono text-slate-500">{t.date.slice(0, 10)}</span>{" "}
                  <span className="text-[11px] tracking-wide uppercase">{t.kind}</span>
                </div>
                <div className="text-sm">{t.event}</div>
                <div>
                  {t.source_ids.map((id) => (
                    <Cite key={id} id={id} known={known.has(id)} />
                  ))}
                </div>
              </li>
            ))}
          </ol>
        </section>
      )}

      <section>
        <h3 className="mb-2 text-xs font-semibold tracking-wide text-slate-500 uppercase">
          Evidence ({evidence.length})
        </h3>
        <div className="space-y-2">
          {evidence.map((e) => (
            <EvidenceCard key={e.id} e={e} />
          ))}
        </div>
      </section>
    </div>
  );
}
