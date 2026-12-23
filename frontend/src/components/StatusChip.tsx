import type { StatusMeta, Tone } from "../api/status";

const TONE_CLASSES: Record<Tone, string> = {
  neutral: "bg-slate-100 text-slate-700 ring-slate-300",
  progress: "bg-sky-50 text-sky-800 ring-sky-300",
  success: "bg-emerald-50 text-emerald-800 ring-emerald-300",
  warning: "bg-amber-50 text-amber-900 ring-amber-400",
  danger: "bg-red-50 text-red-800 ring-red-300",
  blocked: "bg-violet-50 text-violet-800 ring-violet-300",
};

/** A status as text on a tinted chip: the label is always there, color only repeats it. */
export function StatusChip({ meta, title }: { meta: StatusMeta; title?: string }) {
  return (
    <span
      className={`inline-flex items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 text-xs font-semibold ring-1 ring-inset ${TONE_CLASSES[meta.tone]}`}
      data-tone={meta.tone}
      title={title}
    >
      {!meta.terminal && <span aria-hidden="true" className="size-1.5 animate-pulse rounded-full bg-current" />}
      {meta.label}
    </span>
  );
}
