import type { RunStatus } from "./types";

/** Visual tone of a status chip. Color is only a second cue: chips always show their label. */
export type Tone = "neutral" | "progress" | "success" | "warning" | "danger" | "blocked";

export interface StatusMeta {
  label: string;
  tone: Tone;
  terminal: boolean;
}

export const RUN_STATUS_META: Record<RunStatus, StatusMeta> = {
  pending: { label: "Pending", tone: "neutral", terminal: false },
  planning: { label: "Planning", tone: "progress", terminal: false },
  executing: { label: "Executing", tone: "progress", terminal: false },
  validating: { label: "Validating", tone: "progress", terminal: false },
  succeeded: { label: "Succeeded", tone: "success", terminal: true },
  // Still a success: a rule flagged (for example a missing measurement). The regression rule passes
  // within the configured threshold (20 %) and fails above it.
  succeeded_with_flags: { label: "Succeeded with flags", tone: "success", terminal: true },
  failed_validation: { label: "Failed validation", tone: "danger", terminal: true },
  blocked: { label: "Blocked", tone: "blocked", terminal: true },
  failed: { label: "Failed", tone: "danger", terminal: true },
};

export function isRunStatus(value: string): value is RunStatus {
  return Object.prototype.hasOwnProperty.call(RUN_STATUS_META, value);
}

export function runStatusMeta(status: string): StatusMeta {
  return isRunStatus(status)
    ? RUN_STATUS_META[status]
    : { label: status, tone: "neutral", terminal: false };
}

export function isTerminal(status: string): boolean {
  return runStatusMeta(status).terminal;
}

const STEP_STATUS_META: Record<string, StatusMeta> = {
  pending: { label: "Pending", tone: "neutral", terminal: false },
  running: { label: "Running", tone: "progress", terminal: false },
  succeeded: { label: "Succeeded", tone: "success", terminal: true },
  failed: { label: "Failed", tone: "danger", terminal: true },
  skipped: { label: "Skipped", tone: "neutral", terminal: true },
};

export function stepStatusMeta(status: string): StatusMeta {
  return STEP_STATUS_META[status] ?? { label: status, tone: "neutral", terminal: false };
}

const RULE_STATUS_META: Record<string, StatusMeta> = {
  pass: { label: "Pass", tone: "success", terminal: true },
  fail: { label: "Fail", tone: "danger", terminal: true },
  flag: { label: "Flag", tone: "warning", terminal: true },
};

export function ruleStatusMeta(status: string): StatusMeta {
  return RULE_STATUS_META[status] ?? { label: status, tone: "neutral", terminal: true };
}

const VALIDATION_STATUS_META: Record<string, StatusMeta> = {
  passed: { label: "Passed", tone: "success", terminal: true },
  passed_with_flags: { label: "Passed with flags", tone: "success", terminal: true },
  failed: { label: "Failed", tone: "danger", terminal: true },
};

export function validationStatusMeta(status: string): StatusMeta {
  return VALIDATION_STATUS_META[status] ?? { label: status, tone: "neutral", terminal: true };
}

const EVENT_STATUS_META: Record<string, StatusMeta> = {
  ok: { label: "ok", tone: "success", terminal: true },
  error: { label: "error", tone: "danger", terminal: true },
  blocked: { label: "blocked", tone: "blocked", terminal: true },
  flagged: { label: "flagged", tone: "warning", terminal: true },
};

export function eventStatusMeta(status: string): StatusMeta {
  return EVENT_STATUS_META[status] ?? { label: status, tone: "neutral", terminal: true };
}

/** G1: the API has no structured "interrupted" field; startup recovery writes this error text. */
export const INTERRUPTED_PREFIX = "interrupted by a backend restart";

export function isInterrupted(status: string, error: string | null): boolean {
  return status === "failed" && error !== null && error.startsWith(INTERRUPTED_PREFIX);
}
