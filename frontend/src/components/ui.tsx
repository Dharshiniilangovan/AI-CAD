import type { ReactNode } from "react";
import { isUnreachable } from "../api/client";
import type { Json, SpecChange } from "../api/types";
import { formatValue } from "../lib/format";

export function Section({
  title,
  actions,
  children,
  id,
}: {
  title: string;
  actions?: ReactNode;
  children: ReactNode;
  id?: string;
}) {
  const headingId = id ?? `section-${title.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`;
  return (
    <section aria-labelledby={headingId} className="rounded-lg border border-slate-200 bg-white shadow-sm">
      <header className="flex items-center justify-between gap-3 border-b border-slate-100 px-4 py-3">
        <h2 id={headingId} className="text-sm font-semibold uppercase tracking-wide text-slate-600">
          {title}
        </h2>
        {actions}
      </header>
      <div className="p-4">{children}</div>
    </section>
  );
}

export function Loading({ label = "Loading…" }: { label?: string }) {
  return (
    <p role="status" className="flex items-center gap-2 text-sm text-slate-500">
      <span aria-hidden="true" className="size-3 animate-spin rounded-full border-2 border-slate-300 border-t-slate-600" />
      {label}
    </p>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="text-sm italic text-slate-500">{children}</p>;
}

/** An error inside one section. "Backend down" is explained by the banner, so it stays short. */
export function ErrorBox({ error, what }: { error: unknown; what: string }) {
  const message = error instanceof Error ? error.message : String(error);
  return (
    <p role="alert" className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-800">
      {isUnreachable(error) ? `Could not load ${what}: the backend is unreachable.` : `Could not load ${what}: ${message}`}
    </p>
  );
}

export function BackendBanner() {
  return (
    <div role="alert" className="border-b border-amber-300 bg-amber-50">
      <p className="mx-auto max-w-7xl px-6 py-2 text-sm text-amber-900">
        <strong className="font-semibold">Backend unreachable.</strong> The API at /api is not answering. Start
        it with <code className="rounded bg-amber-100 px-1">docker compose start backend</code>; this page keeps
        retrying and recovers on its own.
      </p>
    </div>
  );
}

/** Expandable, keyboard-accessible JSON viewer. */
export function JsonDetails({ summary, value }: { summary: string; value: Json | undefined }) {
  return (
    <details className="group rounded-md border border-slate-200 bg-slate-50">
      <summary className="cursor-pointer select-none rounded-md px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100">
        {summary}
      </summary>
      <pre className="max-h-96 overflow-auto border-t border-slate-200 px-3 py-2 text-xs leading-relaxed text-slate-800">
        {JSON.stringify(value ?? null, null, 2)}
      </pre>
    </details>
  );
}

export function SpecChanges({ changes }: { changes: SpecChange[] }) {
  if (changes.length === 0) return <Empty>No parameter changed.</Empty>;
  return (
    <ul className="space-y-1 text-sm">
      {changes.map((c) => (
        <li key={c.path} className="font-mono text-xs">
          <span className="text-slate-900">{c.path}</span>:{" "}
          <span className="text-slate-500">{formatValue(c.from)}</span>
          <span aria-label="changed to"> → </span>
          <span className="font-semibold text-slate-900">{formatValue(c.to)}</span>
        </li>
      ))}
    </ul>
  );
}

/** Label/value pairs in a compact grid. */
export function Facts({ items }: { items: [string, ReactNode][] }) {
  return (
    <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-sm">
      {items.map(([label, value]) => (
        <div key={label} className="contents">
          <dt className="text-slate-500">{label}</dt>
          <dd className="text-slate-900">{value}</dd>
        </div>
      ))}
    </dl>
  );
}
