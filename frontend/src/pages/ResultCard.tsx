import { Link } from "react-router-dom";
import { artifactDownloadUrl } from "../api/client";
import { useDesigns, useValidationRun } from "../api/queries";
import { ruleStatusMeta, validationStatusMeta } from "../api/status";
import type { OrchestratorRunOut, OutcomeRule } from "../api/types";
import { StatusChip } from "../components/StatusChip";
import { Empty, ErrorBox, Facts, Loading, Section, SpecChanges } from "../components/ui";
import { formatBytes, shortId } from "../lib/format";

function RuleLines({ rules, tone }: { rules: OutcomeRule[]; tone: "fail" | "flag" }) {
  const cls =
    tone === "fail"
      ? "border-red-300 bg-red-50 text-red-800"
      : "border-amber-300 bg-amber-50 text-amber-900";
  return (
    <ul className="space-y-1">
      {rules.map((r) => (
        <li key={r.rule} className={`rounded-md border px-2 py-1 text-sm ${cls}`} data-rule-status={r.status}>
          <StatusChip meta={ruleStatusMeta(r.status)} /> <span className="font-medium">{r.rule}</span>
          <p className="mt-0.5">{r.message}</p>
        </li>
      ))}
    </ul>
  );
}

function ValidationSummary({ run }: { run: OrchestratorRunOut }) {
  const vrun = useValidationRun(run.validation_run_id);
  const outcome = run.outcome?.validation;
  if (run.validation_run_id === null) return <Empty>The new version was not validated.</Empty>;
  if (vrun.isPending) return <Loading label="Loading validation…" />;
  if (vrun.isError) return <ErrorBox error={vrun.error} what="the validation run" />;
  const results = vrun.data.results;
  const count = (s: string) => results.filter((r) => r.status === s).length;
  const failed: OutcomeRule[] = outcome?.failed ?? results.filter((r) => r.status === "fail");
  const flagged: OutcomeRule[] = outcome?.flagged ?? results.filter((r) => r.status === "flag");
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <StatusChip meta={validationStatusMeta(vrun.data.overall_status)} />
        <span>
          <strong>{results.length}</strong> results:
        </span>
        <span className="text-emerald-800">
          <strong>{count("pass")}</strong> pass
        </span>
        <span className="text-red-800">
          <strong>{count("fail")}</strong> fail
        </span>
        <span className="text-amber-900">
          <strong>{count("flag")}</strong> flag
        </span>
        <Link
          to={`/designs/${vrun.data.design_id}?version=${vrun.data.version}&validation=${vrun.data.id}`}
          className="text-sky-700 underline"
        >
          Open validation run {shortId(vrun.data.id)}
        </Link>
      </div>
      {failed.length > 0 && (
        <div>
          <h4 className="mb-1 text-xs font-semibold uppercase tracking-wide text-red-800">Failed rules</h4>
          <RuleLines rules={failed} tone="fail" />
        </div>
      )}
      {flagged.length > 0 && (
        <div>
          <h4 className="mb-1 text-xs font-semibold uppercase tracking-wide text-amber-900">Flagged rules</h4>
          <RuleLines rules={flagged} tone="flag" />
        </div>
      )}
    </div>
  );
}

export function ResultCard({ run }: { run: OrchestratorRunOut }) {
  const designs = useDesigns();
  if (run.design_id === null || run.design_version === null) return null;
  const name = designs.data?.find((d) => d.id === run.design_id)?.name ?? shortId(run.design_id);
  const graph = run.outcome?.graph;
  const warnings = run.outcome?.warnings ?? [];
  return (
    <Section title="Result">
      <div className="space-y-5">
        <Facts
          items={[
            [
              "New version",
              <Link to={`/designs/${run.design_id}?version=${run.design_version}`} className="font-medium text-sky-700 underline">
                {name} v{run.design_version}
              </Link>,
            ],
            [
              "Downloads",
              run.artifacts.length === 0 ? (
                <span className="text-slate-500">No files stored.</span>
              ) : (
                <span className="flex flex-wrap gap-3">
                  {run.artifacts.map((a) => (
                    <a
                      key={a.id}
                      href={artifactDownloadUrl(a.id)}
                      download={a.filename}
                      className="text-sky-700 underline"
                      data-artifact-kind={a.kind}
                    >
                      {a.kind.toUpperCase()} · {a.filename} {a.size_bytes !== undefined && `(${formatBytes(a.size_bytes)})`}
                    </a>
                  ))}
                </span>
              ),
            ],
            [
              "Graph",
              graph === undefined ? (
                <span className="text-slate-500">not reported</span>
              ) : (
                <span>
                  {graph.status ?? "unknown"}
                  {graph.note && <span className="text-slate-500">: {graph.note}</span>}
                </span>
              ),
            ],
          ]}
        />
        <div>
          <h3 className="mb-1 text-sm font-semibold text-slate-700">Spec changes</h3>
          <SpecChanges changes={run.spec_changes ?? []} />
        </div>
        {warnings.length > 0 && (
          <div>
            <h3 className="mb-1 text-sm font-semibold text-slate-700">Warnings</h3>
            <ul className="space-y-1">
              {warnings.map((w, i) => (
                <li key={i} className="rounded-md border border-amber-300 bg-amber-50 px-2 py-1 text-sm text-amber-900">
                  {w.step_id && <span className="font-mono text-xs">{w.step_id} </span>}
                  {w.message ?? w.code}
                </li>
              ))}
            </ul>
          </div>
        )}
        <div>
          <h3 className="mb-1 text-sm font-semibold text-slate-700">Validation</h3>
          <ValidationSummary run={run} />
        </div>
      </div>
    </Section>
  );
}
