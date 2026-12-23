import { usePlan } from "../api/queries";
import type { PlanGap, PlanStep, RunPlan } from "../api/types";
import { Empty, ErrorBox, Loading, Section } from "../components/ui";
import { formatMs } from "../lib/format";

export function GapList({ gaps }: { gaps: PlanGap[] }) {
  return (
    <ul className="space-y-3">
      {gaps.map((g) => (
        <li key={g.gap_id} className="rounded-md border border-violet-200 bg-violet-50 p-3 text-sm">
          <p className="font-semibold text-violet-900">
            Gap {g.gap_id}: {g.capability}
          </p>
          {g.reason && <p className="mt-1 text-violet-900">{g.reason}</p>}
          <dl className="mt-2 grid grid-cols-[max-content_1fr] gap-x-3 gap-y-0.5 text-xs text-violet-900">
            {g.verdict && (
              <>
                <dt className="text-violet-700">Verdict</dt>
                <dd>{g.verdict}</dd>
              </>
            )}
            {g.tools_needed && g.tools_needed.length > 0 && (
              <>
                <dt className="text-violet-700">Tools needed</dt>
                <dd className="font-mono">{g.tools_needed.join(", ")}</dd>
              </>
            )}
            {g.required_inputs && g.required_inputs.length > 0 && (
              <>
                <dt className="text-violet-700">Inputs</dt>
                <dd className="font-mono">{g.required_inputs.join(", ")}</dd>
              </>
            )}
            {g.required_outputs && g.required_outputs.length > 0 && (
              <>
                <dt className="text-violet-700">Outputs</dt>
                <dd className="font-mono">{g.required_outputs.join(", ")}</dd>
              </>
            )}
            {g.closest_existing && (
              <>
                <dt className="text-violet-700">Closest agent</dt>
                <dd>
                  {g.closest_existing.agent_name} (similarity {g.closest_existing.similarity.toFixed(2)})
                </dd>
              </>
            )}
          </dl>
        </li>
      ))}
    </ul>
  );
}

function Requirements({ planId }: { planId: string }) {
  const plan = usePlan(planId);
  if (plan.isPending) return <Loading label="Loading requirements…" />;
  if (plan.isError) return <ErrorBox error={plan.error} what="the requirements" />;
  const reqs = plan.data.plan.requirements;
  if (reqs.length === 0) return <Empty>The planner listed no requirements.</Empty>;
  return (
    <ul className="space-y-1 text-sm">
      {reqs.map((r, i) => (
        <li key={`${i}-${r.need}`}>
          <span className="font-medium">{r.need}</span>
          <span className="text-slate-500">
            {" "}
            → {r.covered_by ?? "not covered"}
            {r.why ? `: ${r.why}` : ""}
          </span>
        </li>
      ))}
    </ul>
  );
}

function groupSteps(plan: RunPlan): PlanStep[][] {
  const byId = new Map(plan.steps.map((s) => [s.step_id, s]));
  const grouped = plan.parallel_groups.map((ids) =>
    ids.map((id) => byId.get(id)).filter((s): s is PlanStep => s !== undefined),
  );
  const placed = new Set(plan.parallel_groups.flat());
  const rest = plan.steps.filter((s) => !placed.has(s.step_id));
  return rest.length > 0 ? [...grouped, rest] : grouped;
}

export function PlanSection({ plan, statusIsPlanning }: { plan: RunPlan | null; statusIsPlanning: boolean }) {
  if (plan === null) {
    return (
      <Section title="Plan">
        {statusIsPlanning ? <Loading label="The planner is working…" /> : <Empty>No plan was made.</Empty>}
      </Section>
    );
  }
  const groups = groupSteps(plan);
  return (
    <Section
      title="Plan"
      actions={
        <span className="text-xs text-slate-500">
          {plan.status} · planner {formatMs(plan.latency_ms)} · {plan.attempts ?? "–"} attempt
          {plan.attempts === 1 ? "" : "s"}
        </span>
      }
    >
      <div className="space-y-5">
        <div>
          <h3 className="mb-1 text-sm font-semibold text-slate-700">Requirements</h3>
          <Requirements planId={plan.plan_id} />
        </div>
        <div>
          <h3 className="mb-1 text-sm font-semibold text-slate-700">Steps</h3>
          {groups.length === 0 ? (
            <Empty>No steps.</Empty>
          ) : (
            <ol className="space-y-2">
              {groups.map((steps, gi) => (
                <li key={gi} className="rounded-md border border-slate-200 p-2">
                  <p className="mb-1 text-xs font-medium uppercase tracking-wide text-slate-500">
                    Group {gi + 1}
                    {steps.length > 1 ? " · runs in parallel" : ""}
                  </p>
                  <ul className="space-y-1 text-sm">
                    {steps.map((s) => (
                      <li key={s.step_id}>
                        <span className="font-mono text-xs text-slate-500">{s.step_id}</span>{" "}
                        <span className="font-medium">
                          {s.agent_name}
                          {s.agent_version !== undefined ? ` v${s.agent_version}` : ""}
                        </span>
                        {s.purpose && <span className="text-slate-600">: {s.purpose}</span>}
                        {s.depends_on && s.depends_on.length > 0 && (
                          <span className="text-xs text-slate-500"> (after {s.depends_on.join(", ")})</span>
                        )}
                      </li>
                    ))}
                  </ul>
                </li>
              ))}
            </ol>
          )}
        </div>
        <div>
          <h3 className="mb-1 text-sm font-semibold text-slate-700">Skipped agents</h3>
          {plan.skipped_agents.length === 0 ? (
            <Empty>None.</Empty>
          ) : (
            <ul className="space-y-0.5 text-sm">
              {plan.skipped_agents.map((a) => (
                <li key={a.agent_name}>
                  <span className="font-medium">{a.agent_name}</span>
                  {a.reason && <span className="text-slate-600">: {a.reason}</span>}
                </li>
              ))}
            </ul>
          )}
        </div>
        <div>
          <h3 className="mb-1 text-sm font-semibold text-slate-700">Gaps</h3>
          {plan.gaps.length === 0 ? <Empty>None.</Empty> : <GapList gaps={plan.gaps} />}
        </div>
      </div>
    </Section>
  );
}
