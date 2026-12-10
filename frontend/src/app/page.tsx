import RepoForm from "@/components/RepoForm";

export default function Home() {
  return (
    <main className="mx-auto w-full max-w-3xl flex-1 px-4 py-16">
      <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">
        Why does this code exist?
      </h1>
      <p className="mt-4 text-lg text-slate-600">
        Pick lines in a public GitHub repository. TraceLore skips formatting-only commits to find
        the change that gave them their meaning, reads the pull request, review comments and
        issues behind it, and answers with every claim cited. When nobody wrote the reason down,
        it says so instead of guessing.
      </p>
      <RepoForm />
      <section className="mt-16 grid gap-6 text-sm text-slate-600 sm:grid-cols-3">
        <div>
          <h2 className="font-medium text-slate-900">Finds the real origin</h2>
          <p className="mt-1">
            Plain blame stops at the last reformat or rename. TraceLore walks past them.
          </p>
        </div>
        <div>
          <h2 className="font-medium text-slate-900">Cites everything</h2>
          <p className="mt-1">
            Each claim links to the commit, PR, review comment or issue it came from, and a
            second model checks it.
          </p>
        </div>
        <div>
          <h2 className="font-medium text-slate-900">Says when it does not know</h2>
          <p className="mt-1">
            If the history records no reason, you get the evidence and an honest
            &ldquo;not documented&rdquo;.
          </p>
        </div>
      </section>
    </main>
  );
}
