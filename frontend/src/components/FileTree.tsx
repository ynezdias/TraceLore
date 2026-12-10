"use client";

import { useMemo, useState } from "react";

interface Dir {
  dirs: Map<string, Dir>;
  files: string[];
}

function build(paths: string[]): Dir {
  const root: Dir = { dirs: new Map(), files: [] };
  for (const p of paths) {
    const parts = p.split("/");
    let node = root;
    for (const part of parts.slice(0, -1)) {
      if (!node.dirs.has(part)) node.dirs.set(part, { dirs: new Map(), files: [] });
      node = node.dirs.get(part)!;
    }
    node.files.push(p);
  }
  return root;
}

function DirView({
  dir,
  prefix,
  depth,
  selected,
  open,
  toggle,
  onSelect,
}: {
  dir: Dir;
  prefix: string;
  depth: number;
  selected: string | null;
  open: Set<string>;
  toggle: (p: string) => void;
  onSelect: (p: string) => void;
}) {
  const pad = { paddingLeft: `${depth * 12 + 8}px` };
  return (
    <>
      {[...dir.dirs.keys()].sort().map((name) => {
        const full = prefix + name;
        const isOpen = open.has(full);
        return (
          <div key={full}>
            <button
              type="button"
              style={pad}
              className="block w-full truncate py-0.5 pr-2 text-left text-slate-700 hover:bg-slate-100"
              onClick={() => toggle(full)}
              aria-expanded={isOpen}
            >
              <span className="inline-block w-3 text-slate-400">{isOpen ? "▾" : "▸"}</span> {name}
            </button>
            {isOpen && (
              <DirView
                dir={dir.dirs.get(name)!}
                prefix={full + "/"}
                depth={depth + 1}
                selected={selected}
                open={open}
                toggle={toggle}
                onSelect={onSelect}
              />
            )}
          </div>
        );
      })}
      {[...dir.files].sort().map((p) => (
        <button
          key={p}
          type="button"
          style={pad}
          title={p}
          className={`block w-full truncate py-0.5 pr-2 text-left hover:bg-slate-100 ${
            p === selected ? "bg-indigo-50 font-medium text-indigo-700" : "text-slate-600"
          }`}
          onClick={() => onSelect(p)}
        >
          <span className="inline-block w-3" /> {p.split("/").pop()}
        </button>
      ))}
    </>
  );
}

function parents(path: string | null): string[] {
  if (!path) return [];
  const parts = path.split("/");
  return parts.slice(0, -1).map((_, i) => parts.slice(0, i + 1).join("/"));
}

export default function FileTree({
  files,
  selected,
  onSelect,
}: {
  files: string[];
  selected: string | null;
  onSelect: (path: string) => void;
}) {
  const [filter, setFilter] = useState("");
  const [open, setOpen] = useState<Set<string>>(() => new Set(parents(selected)));
  const tree = useMemo(() => build(files), [files]);
  const matches = useMemo(() => {
    const f = filter.trim().toLowerCase();
    return f ? files.filter((p) => p.toLowerCase().includes(f)).slice(0, 300) : null;
  }, [files, filter]);

  const toggle = (p: string) =>
    setOpen((prev) => {
      const next = new Set(prev);
      if (next.has(p)) next.delete(p);
      else next.add(p);
      return next;
    });

  return (
    <div className="flex h-full flex-col text-sm">
      <input
        className="m-2 rounded border border-slate-300 px-2 py-1 text-sm outline-none focus:border-indigo-500"
        placeholder={`Filter ${files.length} files`}
        value={filter}
        onChange={(e) => setFilter(e.target.value)}
        aria-label="Filter files"
      />
      <div className="flex-1 overflow-auto pb-4">
        {matches ? (
          matches.map((p) => (
            <button
              key={p}
              type="button"
              title={p}
              className={`block w-full truncate px-2 py-0.5 text-left hover:bg-slate-100 ${
                p === selected ? "bg-indigo-50 text-indigo-700" : "text-slate-600"
              }`}
              onClick={() => onSelect(p)}
            >
              {p}
            </button>
          ))
        ) : (
          <DirView
            dir={tree}
            prefix=""
            depth={0}
            selected={selected}
            open={open}
            toggle={toggle}
            onSelect={onSelect}
          />
        )}
      </div>
    </div>
  );
}
