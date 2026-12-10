# TraceLore frontend

Next.js app (App Router, TypeScript, Tailwind, Shiki). Pick a public GitHub repository, select
lines in the code viewer (click a line number, shift-click or drag to extend), and watch the
investigation stream in: steps, the answer with citation chips, confidence, timeline and evidence.

```bash
npm install
NEXT_PUBLIC_API_URL=http://localhost:8000 npm run dev    # API: `tracelore serve` in ../backend
```

`NEXT_PUBLIC_API_URL` is read at build time. The Docker image builds with
`NEXT_OUTPUT=standalone`.
