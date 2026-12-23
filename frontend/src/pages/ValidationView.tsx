import { ruleStatusMeta, validationStatusMeta } from "../api/status";
import { GATES, type ValidationResultOut, type ValidationRunOut } from "../api/types";
import { StatusChip } from "../components/StatusChip";
import { Empty } from "../components/ui";
import { formatDateTime, formatThreshold, formatValue } from "../lib/format";

export interface GateGroup {
  gate: string;
  results: ValidationResultOut[];
  notRun: boolean;
}

/** The six gates in their fixed order (any gate the API adds later goes after them). */
export function groupByGate(run: ValidationRunOut): GateGroup[] {
  const known: string[] = [...GATES];
  const extra = [...new Set(run.results.map((r) => r.gate))].filter((g) => !known.includes(g));
  return [...known, ...extra].map((gate) => ({
    gate,
    results: run.results.filter((r) => r.gate === gate),
    notRun: run.gates_not_run.includes(gate),
  }));
}

const ROW_TONE: Record<string, string> = {
  fail: "bg-red-50 text-red-900",
  flag: "bg-amber-50 text-amber-950",
};

function gateSummary(group: GateGroup): string {
  if (group.notRun) return "not run";
  if (group.results.length === 0) return "no rules";
  const n = (s: string) => group.results.filter((r) => r.status === s).length;
  const parts = [`${n("pass")} pass`];
  if (n("fail") > 0) parts.push(`${n("fail")} fail`);
  if (n("flag") > 0) parts.push(`${n("flag")} flag`);
  return parts.join(", ");
}

export function ValidationView({ run }: { run: ValidationRunOut }) {
  const groups = groupByGate(run);
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <StatusChip meta={validationStatusMeta(run.overall_status)} />
        <span className="text-slate-600">
          {run.results.length} results · {formatDateTime(run.created_at)} · by {run.created_by ?? "unknown"}
          {run.baseline_version !== null && ` · baseline v${run.baseline_version}`}
          {run.halted_after_gate !== null && ` · halted after ${run.halted_after_gate}`}
        </span>
      </div>
      {groups.map((group, i) => (
        <section key={group.gate} aria-labelledby={`gate-${group.gate}`} data-gate={group.gate}>
          <h3 id={`gate-${group.gate}`} className="mb-1 flex items-baseline gap-2 text-sm font-semibold text-slate-800">
            <span className="text-slate-400">{i + 1}.</span>
            {group.gate}
            <span className="text-xs font-normal text-slate-500">({gateSummary(group)})</span>
          </h3>
          {group.results.length === 0 ? (
            <Empty>{group.notRun ? "This gate did not run." : "No rule results."}</Empty>
          ) : (
            <div className="overflow-x-auto rounded-md border border-slate-200">
              <table className="w-full table-fixed text-left text-sm">
                <colgroup>
                  <col className="w-[32%]" />
                  <col className="w-[8%]" />
                  <col className="w-[11%]" />
                  <col className="w-[11%]" />
                  <col className="w-[38%]" />
                </colgroup>
                <thead className="bg-slate-50 text-xs uppercase tracking-wide text-slate-500">
                  <tr>
                    <th scope="col" className="px-3 py-1.5 font-medium">Rule</th>
                    <th scope="col" className="px-3 py-1.5 font-medium">Status</th>
                    <th scope="col" className="px-3 py-1.5 font-medium">Measured</th>
                    <th scope="col" className="px-3 py-1.5 font-medium">Limit</th>
                    <th scope="col" className="px-3 py-1.5 font-medium">Message</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {group.results.map((r) => (
                    <tr key={r.id} className={`align-top ${ROW_TONE[r.status] ?? ""}`} data-rule={r.rule}>
                      <td className="break-words px-3 py-1.5">
                        <span className="font-mono text-xs">{r.rule}</span>
                        <p className="text-xs text-slate-500">{r.description}</p>
                      </td>
                      <td className="px-3 py-1.5">
                        <StatusChip meta={ruleStatusMeta(r.status)} />
                      </td>
                      <td className="px-3 py-1.5">
                        {formatValue(r.measured_value)}
                        {r.unit && r.measured_value !== null ? ` ${r.unit}` : ""}
                      </td>
                      <td className="px-3 py-1.5">{formatThreshold(r.threshold, r.unit)}</td>
                      <td className="px-3 py-1.5 text-xs">{r.message}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      ))}
    </div>
  );
}
