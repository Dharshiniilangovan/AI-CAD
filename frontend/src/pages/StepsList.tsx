import { stepStatusMeta } from "../api/status";
import type { StepOut } from "../api/types";
import { StatusChip } from "../components/StatusChip";
import { Empty, JsonDetails, Section, SpecChanges } from "../components/ui";
import { formatMs } from "../lib/format";

function Step({ step, current }: { step: StepOut; current: boolean }) {
  return (
    <li
      className={`rounded-md border p-3 ${current ? "border-sky-300 bg-sky-50/40" : "border-slate-200"}`}
      aria-current={current ? "step" : undefined}
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className="font-mono text-xs text-slate-500">{step.step_id}</span>
        <span className="font-semibold">
          {step.agent_name} v{step.agent_version}
        </span>
        <StatusChip meta={stepStatusMeta(step.status)} />
        <span className="rounded bg-slate-100 px-1.5 py-0.5 text-xs text-slate-700">
          {step.kind === null ? "kind pending" : step.kind === "spec_only" ? "spec only" : step.kind}
        </span>
        {step.tool_name && <span className="font-mono text-xs text-slate-600">tool {step.tool_name}</span>}
        {current && <span className="text-xs font-medium text-sky-800">current step</span>}
      </div>
      {step.purpose && <p className="mt-1 text-sm text-slate-700">{step.purpose}</p>}
      <dl className="mt-2 flex flex-wrap gap-x-6 gap-y-1 text-xs text-slate-600">
        <div>
          <dt className="inline">LLM latency </dt>
          <dd className="inline font-medium text-slate-900">{formatMs(step.llm_latency_ms)}</dd>
        </div>
        <div>
          <dt className="inline">Tool latency </dt>
          <dd className="inline font-medium text-slate-900">{formatMs(step.tool_latency_ms)}</dd>
        </div>
        <div>
          <dt className="inline">LLM attempts </dt>
          <dd className="inline font-medium text-slate-900">{step.llm_attempts ?? "–"}</dd>
        </div>
        {step.reused_from_step_id !== null && (
          <div>
            <dt className="inline">Reused </dt>
            <dd className="inline font-medium text-slate-900">from the run this one resumes</dd>
          </div>
        )}
      </dl>
      {step.error && (
        <p role="alert" className="mt-2 rounded-md bg-red-50 px-2 py-1 text-sm text-red-800">
          {step.error}
        </p>
      )}
      {step.warnings.length > 0 && (
        <ul className="mt-2 space-y-1">
          {step.warnings.map((w, i) => (
            <li key={i} className="rounded-md border border-amber-300 bg-amber-50 px-2 py-1 text-sm text-amber-900">
              <span className="font-semibold">Warning{w.code ? ` (${w.code})` : ""}:</span> {w.message ?? ""}
            </li>
          ))}
        </ul>
      )}
      {step.spec_changes !== null && (
        <div className="mt-2">
          <h4 className="text-xs font-semibold text-slate-600">Spec changes</h4>
          <SpecChanges changes={step.spec_changes} />
        </div>
      )}
      {step.output !== null && (
        <div className="mt-2">
          <JsonDetails summary="Output JSON" value={step.output} />
        </div>
      )}
    </li>
  );
}

export function StepsList({ steps, currentStepId }: { steps: StepOut[]; currentStepId: string | null }) {
  const ordered = [...steps].sort((a, b) => a.group_index - b.group_index || a.position - b.position);
  return (
    <Section title={`Steps (${steps.length})`}>
      {ordered.length === 0 ? (
        <Empty>No steps ran.</Empty>
      ) : (
        <ol className="space-y-3">
          {ordered.map((s) => (
            <Step key={s.step_id} step={s} current={s.step_id === currentStepId && s.status === "running"} />
          ))}
        </ol>
      )}
    </Section>
  );
}
