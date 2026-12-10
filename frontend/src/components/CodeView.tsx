"use client";

import { useEffect, useRef, useState } from "react";

import type { Token } from "@/lib/highlight";

export interface Range {
  start: number;
  end: number;
}

/** Highlighted code. Click a line number to select it, shift-click or drag to extend. */
export default function CodeView({
  lines,
  selection,
  onSelect,
  maxLines,
}: {
  lines: Token[][];
  selection: Range | null;
  onSelect: (r: Range) => void;
  maxLines: number;
}) {
  const anchor = useRef<number | null>(null);
  const [dragging, setDragging] = useState(false);
  const firstSelected = useRef<HTMLDivElement | null>(null);
  const scrolledFor = useRef<string | null>(null);

  useEffect(() => {
    const stop = () => setDragging(false);
    window.addEventListener("mouseup", stop);
    return () => window.removeEventListener("mouseup", stop);
  }, []);

  // Scroll a preselected range (from the URL) into view once.
  useEffect(() => {
    const key = selection ? `${selection.start}` : null;
    if (key && scrolledFor.current !== key && firstSelected.current) {
      scrolledFor.current = key;
      firstSelected.current.scrollIntoView({ block: "center" });
    }
  }, [selection, lines]);

  const extend = (to: number) => {
    const from = anchor.current ?? to;
    let start = Math.min(from, to);
    let end = Math.max(from, to);
    if (end - start + 1 > maxLines) {
      if (to >= from) end = start + maxLines - 1;
      else start = end - maxLines + 1;
    }
    onSelect({ start, end });
  };

  const width = String(lines.length).length;

  return (
    <div className="min-w-max py-2 font-mono text-[13px] leading-5 select-text">
      {lines.map((tokens, i) => {
        const n = i + 1;
        const inSel = selection && n >= selection.start && n <= selection.end;
        return (
          <div
            key={n}
            ref={inSel && n === selection!.start ? firstSelected : undefined}
            className={`flex ${inSel ? "bg-amber-100" : "hover:bg-slate-50"}`}
            onMouseEnter={() => dragging && extend(n)}
          >
            <button
              type="button"
              className={`sticky left-0 shrink-0 cursor-pointer select-none border-r px-3 text-right ${
                inSel
                  ? "border-amber-300 bg-amber-200 text-amber-900"
                  : "border-slate-200 bg-white text-slate-400 hover:text-slate-700"
              }`}
              style={{ width: `${width + 3}ch` }}
              aria-label={`Select line ${n}`}
              onMouseDown={(e) => {
                e.preventDefault();
                if (e.shiftKey && anchor.current !== null) {
                  extend(n);
                } else {
                  anchor.current = n;
                  onSelect({ start: n, end: n });
                }
                setDragging(true);
              }}
            >
              {n}
            </button>
            <code className="whitespace-pre pr-6 pl-4">
              {tokens.length === 0 || (tokens.length === 1 && tokens[0].content === "")
                ? " "
                : tokens.map((t, j) => (
                    <span key={j} style={t.color ? { color: t.color } : undefined}>
                      {t.content}
                    </span>
                  ))}
            </code>
          </div>
        );
      })}
    </div>
  );
}
