// Syntax highlighting with Shiki, kept as tokens so each line stays clickable.

import { bundledLanguages, codeToTokens, type BundledLanguage } from "shiki";

export interface Token {
  content: string;
  color?: string;
}

const BY_EXTENSION: Record<string, string> = {
  py: "python", pyi: "python", js: "javascript", mjs: "javascript", cjs: "javascript",
  jsx: "jsx", ts: "typescript", tsx: "tsx", go: "go", rs: "rust", rb: "ruby", java: "java",
  kt: "kotlin", c: "c", h: "c", cc: "cpp", cpp: "cpp", hpp: "cpp", cs: "csharp", php: "php",
  sh: "shellscript", bash: "shellscript", md: "markdown", rst: "rst", json: "json",
  yml: "yaml", yaml: "yaml", toml: "toml", html: "html", css: "css", scss: "scss",
  sql: "sql", swift: "swift", scala: "scala", lua: "lua", ini: "ini", cfg: "ini",
};

export function languageFor(path: string): string {
  const name = path.split("/").pop() ?? "";
  if (name === "Dockerfile") return "docker";
  if (name === "Makefile") return "make";
  const ext = name.includes(".") ? name.split(".").pop()!.toLowerCase() : "";
  return BY_EXTENSION[ext] ?? "text";
}

const MAX_HIGHLIGHT_CHARS = 300_000;

export async function highlight(code: string, path: string): Promise<Token[][]> {
  const lines = code.replace(/\n$/, "").split("\n");
  const plain = lines.map((l) => [{ content: l }]);
  const lang = languageFor(path);
  if (lang === "text" || !(lang in bundledLanguages) || code.length > MAX_HIGHLIGHT_CHARS) {
    return plain;
  }
  try {
    const { tokens } = await codeToTokens(code.replace(/\n$/, ""), {
      lang: lang as BundledLanguage,
      theme: "github-light",
    });
    return tokens.map((line) => line.map((t) => ({ content: t.content, color: t.color })));
  } catch {
    return plain;
  }
}
