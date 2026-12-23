import type { ReactNode } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { RUN_POLL_MS, useDesigns, useResumeRun, useRun } from "../api/queries";
import { isInterrupted, runStatusMeta } from "../api/status";
import type { OrchestratorRunOut } from "../api/types";
import { StatusChip } from "../components/StatusChip";
import { ErrorBox, Facts, Loading, Section } from "../components/ui";
import { durationMs, formatDateTime, formatMs, shortId } from "../lib/format";
import { GapList, PlanSection } from "./PlanSection";
import { ResultCard } from "./ResultCard";
import { StepsList } from "./StepsList";
import { TracePanel } from "./TracePanel";

function RunLink({ runId, children }: { runId: string; children?: string }) {
  return (
    <Link to={`/runs/${runId}`} className="text-sky-700 underline">
      {children ?? `run ${shortId(runId)}`}
    </Link>
  );
}

function BlockedPanel({ run }: { run: OrchestratorRunOut }) {
  const gaps = run.outcome?.gaps ?? run.plan?.gaps ?? [];
  const hints = run.outcome?.hint ?? [];
  return (
    <Section title="Blocked: missing capability">
      <div className="space-y-4">
        {run.error && <p className="text-sm text-violet-900">{run.error}</p>}
        <GapList gaps={gaps} />
        {hints.length > 0 && (
          <div>
            <h3 className="mb-1 text-sm font-semibold text-slate-700">How to close the gap</h3>
            <p className="mb-2 text-sm text-slate-600">
              Ask the agent factory for a new agent (API only; sign-off is not part of this UI):
            </p>
            <ul className="space-y-2">
              {hints.map((h) => (
                <li key={h.gap_id} className="text-sm">
                  <p className="font-medium">
                    {h.gap_id}
                    {h.capability ? `: ${h.capability}` : ""}
                  </p>
                  {h.request && (
                    <pre className="mt-1 overflow-x-auto rounded-md bg-slate-900 px-3 py-2 text-xs text-slate-100">
                      {`${h.request.method} ${h.request.path}\n${JSON.stringify(h.request.body ?? {}, null, 2)}`}
                    </pre>
                  )}
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </Section>
  );
}

function FailedPanel({ run }: { run: OrchestratorRunOut }) {
  const navigate = useNavigate();
  const resume = useResumeRun();
  const interrupted = isInterrupted(run.status, run.error);
  return (
    <Section title="Failed">
      <div className="space-y-3">
        <p role="alert" className="rounded-md border border-red-300 bg-red-50 px-3 py-2 text-sm text-red-800">
          {run.error ?? "The run failed without an error message."}
        </p>
        {run.resumed_as_run_id !== null ? (
          <p className="text-sm">
            This run was resumed as <RunLink runId={run.resumed_as_run_id} />.
          </p>
        ) : (
          interrupted && (
            <div className="flex flex-wrap items-center gap-3">
              <button
                type="button"
                disabled={resume.isPending}
                onClick={() =>
                  resume.mutate(run.run_id, { onSuccess: (next) => navigate(`/runs/${next.run_id}`) })
                }
                className="rounded-md bg-slate-900 px-4 py-2 text-sm font-semibold text-white hover:bg-slate-700 disabled:bg-slate-400"
              >
                {resume.isPending ? "Resuming…" : "Resume"}
              </button>
              <span className="text-sm text-slate-600">
                Starts a new linked run that reuses the steps that already succeeded.
              </span>
            </div>
          )
        )}
        {resume.isError && (
          <p role="alert" className="text-sm text-red-700">
            The run could not be resumed: {resume.error.message}
          </p>
        )}
      </div>
    </Section>
  );
}

function Header({ run }: { run: OrchestratorRunOut }) {
  const designs = useDesigns();
  const meta = runStatusMeta(run.status);
  const baseName =
    run.base_design_id === null
      ? null
      : (designs.data?.find((d) => d.id === run.base_design_id)?.name ?? shortId(run.base_design_id));
  const facts: [string, ReactNode][] = [
    [
      "Base design",
      baseName === null ? (
        "none"
      ) : (
        <Link to={`/designs/${run.base_design_id ?? ""}?version=${run.base_version ?? ""}`} className="text-sky-700 underline">
          {baseName} v{run.base_version}
        </Link>
      ),
    ],
    ["Created", formatDateTime(run.created_at)],
    ["Finished", run.finished_at === null ? "not yet" : formatDateTime(run.finished_at)],
    ["Duration", meta.terminal ? formatMs(durationMs(run.created_at, run.finished_at)) : "running"],
    ["Created by", run.created_by],
  ];
  if (run.resumed_from_run_id !== null) facts.push(["Resumed from", <RunLink runId={run.resumed_from_run_id} />]);
  if (run.resumed_as_run_id !== null) facts.push(["Resumed as", <RunLink runId={run.resumed_as_run_id} />]);
  return (
    <header className="space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-2xl font-semibold tracking-tight">Run {shortId(run.run_id)}</h1>
        <StatusChip meta={meta} />
        <span className="text-xs text-slate-500" aria-live="polite">
          {meta.terminal ? "Final status" : `Live: refreshing every ${RUN_POLL_MS / 1000} s`}
        </span>
      </div>
      <blockquote className="rounded-md border-l-4 border-slate-300 bg-white px-4 py-2 text-lg text-slate-800">
        {run.prompt}
      </blockquote>
      <Facts items={facts} />
    </header>
  );
}

export function RunDetailPage() {
  const { runId = "" } = useParams();
  const query = useRun(runId);
  if (query.isPending) return <Loading label="Loading run…" />;
  if (query.data === undefined) return <ErrorBox error={query.error} what={`run ${runId}`} />;
  const run = query.data;
  return (
    <div className="space-y-6">
      <p>
        <Link to="/runs" className="text-sm text-sky-700 underline">
          ← All runs
        </Link>
      </p>
      <Header run={run} />
      {run.status === "blocked" && <BlockedPanel run={run} />}
      {run.status === "failed" && <FailedPanel run={run} />}
      <ResultCard run={run} />
      <PlanSection plan={run.plan} statusIsPlanning={run.status === "pending" || run.status === "planning"} />
      <StepsList steps={run.steps} currentStepId={run.current_step_id} />
      <TracePanel runId={run.run_id} runFinished={runStatusMeta(run.status).terminal} />
    </div>
  );
}
