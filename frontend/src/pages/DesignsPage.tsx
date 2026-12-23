import { Link } from "react-router-dom";
import { useDesigns } from "../api/queries";
import { Empty, ErrorBox, Loading, Section } from "../components/ui";
import { formatDateTime, shortId } from "../lib/format";

export function DesignsPage() {
  const designs = useDesigns();
  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-semibold tracking-tight">Designs</h1>
      <Section title="All designs">
        {designs.isPending && <Loading label="Loading designs…" />}
        {designs.isError && designs.data === undefined && <ErrorBox error={designs.error} what="designs" />}
        {designs.data !== undefined && designs.data.length === 0 && <Empty>No designs yet.</Empty>}
        {designs.data !== undefined && designs.data.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead className="text-xs uppercase tracking-wide text-slate-500">
                <tr>
                  <th scope="col" className="py-2 pr-4 font-medium">Name</th>
                  <th scope="col" className="py-2 pr-4 font-medium">Id</th>
                  <th scope="col" className="py-2 pr-4 font-medium">Latest version</th>
                  <th scope="col" className="py-2 pr-4 font-medium">Versions</th>
                  <th scope="col" className="py-2 pr-4 font-medium">Created</th>
                  <th scope="col" className="py-2 font-medium">Created by</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {designs.data.map((d) => (
                  <tr key={d.id}>
                    <td className="py-2 pr-4">
                      <Link to={`/designs/${d.id}`} className="font-medium text-sky-700 underline">
                        {d.name}
                      </Link>
                    </td>
                    <td className="py-2 pr-4 font-mono text-xs text-slate-500">{shortId(d.id)}</td>
                    <td className="py-2 pr-4">{d.latest_version === null ? "–" : `v${d.latest_version}`}</td>
                    <td className="py-2 pr-4">{d.version_count}</td>
                    <td className="whitespace-nowrap py-2 pr-4 text-slate-600">{formatDateTime(d.created_at)}</td>
                    <td className="py-2 text-slate-600">{d.created_by ?? "–"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
    </div>
  );
}
