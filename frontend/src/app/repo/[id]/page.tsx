import { Suspense } from "react";

import Explorer from "@/components/Explorer";

async function RepoExplorer({ params }: { params: PageProps<"/repo/[id]">["params"] }) {
  const { id } = await params;
  return <Explorer repoId={id} />;
}

export default function RepoPage(props: PageProps<"/repo/[id]">) {
  // With Cache Components, params must be read inside a Suspense boundary.
  return (
    <Suspense fallback={<p className="p-6 text-sm text-slate-500">Loading…</p>}>
      <RepoExplorer params={props.params} />
    </Suspense>
  );
}
