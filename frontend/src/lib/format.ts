import type { Json } from "../api/types";

export function shortId(id: string): string {
  return id.slice(0, 8);
}

export function formatDateTime(iso: string | null): string {
  if (iso === null) return "–";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function formatMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "–";
  if (ms < 1000) return `${ms} ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)} s`;
  const m = Math.floor(s / 60);
  return `${m} min ${Math.round(s - m * 60)} s`;
}

/** Duration between two ISO timestamps; null end means "still running". */
export function durationMs(startIso: string | null, endIso: string | null): number | null {
  if (startIso === null || endIso === null) return null;
  const ms = new Date(endIso).getTime() - new Date(startIso).getTime();
  return Number.isFinite(ms) && ms >= 0 ? ms : null;
}

export function formatBytes(n: number | undefined): string {
  if (n === undefined) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

/** Compact one-line rendering of a JSON value (measured values, thresholds, spec fields). */
export function formatValue(value: Json | undefined): string {
  if (value === undefined || value === null) return "–";
  if (typeof value === "number") return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(4)));
  if (typeof value === "string") return value;
  if (typeof value === "boolean") return value ? "true" : "false";
  if (Array.isArray(value)) return `[${value.map((v) => formatValue(v)).join(", ")}]`;
  return Object.entries(value)
    .map(([k, v]) => `${k}: ${formatValue(v)}`)
    .join(", ");
}

/** A threshold as the rules engine stores it: {min,max}, {equals}, or a bare limit. */
export function formatThreshold(threshold: Json | undefined, unit: string | null | undefined): string {
  const u = unit ? ` ${unit}` : "";
  if (threshold === undefined || threshold === null) return "not set";
  if (typeof threshold === "object" && !Array.isArray(threshold)) {
    const { min, max, equals } = threshold;
    if (equals !== undefined) return `= ${formatValue(equals)}${u}`;
    if (min !== undefined && max !== undefined) return `${formatValue(min)}–${formatValue(max)}${u}`;
  }
  return `${formatValue(threshold)}${u}`;
}
