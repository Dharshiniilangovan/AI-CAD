import { useState } from "react";
import { useTrace } from "../api/queries";
import { eventStatusMeta } from "../api/status";
import type { TraceNode } from "../api/types";
import { StatusChip } from "../components/StatusChip";
import { Empty, ErrorBox, JsonDetails, Loading } from "../components/ui";
import { formatDateTime } from "../lib/format";

function Event({ node }: { node: TraceNode }) {
  return (
    <li>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1 text-sm">
        <span className="w-12 font-mono text-xs text-slate-500">#{node.seq}</span>
        <span className="font-mono text-xs">{node.event_type}</span>
        <StatusChip meta={eventStatusMeta(node.status)} />
        <span className="text-xs text-slate-600">
          {node.actor.type}:{node.actor.name}
        </span>
        <span className="text-xs text-slate-500">{formatDateTime(node.ts)}</span>
      </div>
      {(node.inputs !== null || node.output !== null || node.reasoning !== null) && (
        <div className="mb-1 ml-14">
          <JsonDetails
            summary="Inputs and output"
            value={{ inputs: node.inputs, reasoning: node.reasoning, output: node.output }}
          />
        </div>
      )}
      {node.children.length > 0 && (
        <ol className="ml-6 border-l border-slate-200 pl-3">
          {node.children.map((c) => (
            <Event key={c.id} node={c} />
          ))}
        </ol>
      )}
    </li>
  );
}

function TraceBody({ runId, runFinished }: { runId: string; runFinished: boolean }) {
  const trace = useTrace(runId, true, runFinished);
  if (trace.isPending) return <Loading label="Loading trace…" />;
  if (trace.isError) return <ErrorBox error={trace.error} what="the trace" />;
  if (trace.data.roots.length === 0) return <Empty>No audit events yet.</Empty>;
  return (
    <>
      <p className="mb-2 text-xs text-slate-500">{trace.data.event_count} audit events, in order.</p>
      <ol>
        {trace.data.roots.map((n) => (
          <Event key={n.id} node={n} />
        ))}
      </ol>
    </>
  );
}

/** D9: the trace is fetched only once the panel is opened. */
export function TracePanel({ runId, runFinished }: { runId: string; runFinished: boolean }) {
  const [open, setOpen] = useState(false);
  return (
    <details
      className="rounded-lg border border-slate-200 bg-white shadow-sm"
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary className="cursor-pointer rounded-lg px-4 py-3 text-sm font-semibold uppercase tracking-wide text-slate-600 hover:bg-slate-50">
        Trace (audit events)
      </summary>
      <div className="border-t border-slate-100 p-4">{open && <TraceBody runId={runId} runFinished={runFinished} />}</div>
    </details>
  );
}
