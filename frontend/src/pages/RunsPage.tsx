import { useState } from "react";
import { Link } from "react-router-dom";
import { useDesigns, useRuns, RUNS_LIST_LIMIT } from "../api/queries";
import { RUN_STATUS_META, isRunStatus, runStatusMeta } from "../api/status";
import { RUN_STATUSES, type DesignOut, type OrchestratorRunSummary, type RunStatus } from "../api/types";
import { StatusChip } from "../components/StatusChip";
import { Empty, ErrorBox, Loading, Section } from "../components/ui";
import { durationMs, formatDateTime, formatMs, shortId } from "../lib/format";
import { RunForm } from "./RunForm";

function ResultVersion({ run, designs }: { run: OrchestratorRunSummary; designs: DesignOut[] | undefined }) {
  if (run.design_id === null || run.design_version === null) return <span className="text-slate-400">–</span>;
  // G5: the summary carries no design name; join it from GET /designs.
  const name = designs?.find((d) => d.id === run.design_id)?.name ?? shortId(run.design_id);
  return (
    <Link to={`/designs/${run.design_id}?version=${run.design_version}`} className="text-sky-700 underline">
      {name} v{run.design_version}
    </Link>
  );
}

function RunsTable() {
  const [status, setStatus] = useState<RunStatus | null>(null);
  const runs = useRuns(status);
  const designs = useDesigns();

  const filter = (
    <div className="flex items-center gap-2">
      <label htmlFor="status-filter" className="text-sm text-slate-600">
        Status
      </label>
      <select
        id="status-filter"
        value={status ?? ""}
        onChange={(e) => setStatus(isRunStatus(e.target.value) ? e.target.value : null)}
        className="rounded-md border border-slate-300 bg-white px-2 py-1 text-sm"
      >
        <option value="">All</option>
        {RUN_STATUSES.map((s) => (
          <option key={s} value={s}>
            {RUN_STATUS_META[s].label}
          </option>
        ))}
      </select>
    </div>
  );

  return (
    <Section title={`Recent runs (latest ${RUNS_LIST_LIMIT})`} actions={filter}>
      {runs.isPending && <Loading label="Loading runs…" />}
      {runs.isError && runs.data === undefined && <ErrorBox error={runs.error} what="runs" />}
      {runs.data !== undefined && runs.data.length === 0 && (
        <Empty>{status === null ? "No runs yet. Start one above." : "No runs with this status."}</Empty>
      )}
      {runs.data !== undefined && runs.data.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead className="text-xs uppercase tracking-wide text-slate-500">
              <tr>
                <th scope="col" className="py-2 pr-4 font-medium">Status</th>
                <th scope="col" className="py-2 pr-4 font-medium">Prompt</th>
                <th scope="col" className="py-2 pr-4 font-medium">Started</th>
                <th scope="col" className="py-2 pr-4 font-medium">Duration</th>
                <th scope="col" className="py-2 font-medium">Result version</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {runs.data.map((run) => {
                const meta = runStatusMeta(run.status);
                const ms = durationMs(run.created_at, run.finished_at);
                return (
                  <tr key={run.run_id} className="align-top">
                    <td className="py-2 pr-4">
                      <StatusChip meta={meta} />
                    </td>
                    <td className="max-w-xl py-2 pr-4">
                      <Link to={`/runs/${run.run_id}`} className="text-slate-900 underline decoration-slate-300 hover:decoration-slate-900">
                        {run.prompt}
                      </Link>
                      {run.resumed_from_run_id !== null && (
                        <span className="ml-2 text-xs text-slate-500">(resumed from {shortId(run.resumed_from_run_id)})</span>
                      )}
                    </td>
                    <td className="whitespace-nowrap py-2 pr-4 text-slate-600">{formatDateTime(run.created_at)}</td>
                    <td className="whitespace-nowrap py-2 pr-4 text-slate-600">
                      {meta.terminal ? formatMs(ms) : "running"}
                    </td>
                    <td className="whitespace-nowrap py-2">
                      <ResultVersion run={run} designs={designs.data} />
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Section>
  );
}

export function RunsPage() {
  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-semibold tracking-tight">Runs</h1>
      <Section title="New run">
        <RunForm />
      </Section>
      <RunsTable />
    </div>
  );
}
