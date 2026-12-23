// Types for the backend API, copied from http://localhost:8000/openapi.json. Fields the OpenAPI
// declares only as a free-form object (run.plan, run.outcome, run.artifacts, step.output, ...) are
// typed from the backend code that fills them (orchestrator_service.describe/finish) and are read
// defensively: every such field is optional.

export type Uuid = string;
export type IsoDateTime = string;

/** A JSON value whose shape the API does not fix. */
export type Json = string | number | boolean | null | Json[] | { [key: string]: Json };
export type JsonObject = { [key: string]: Json };

// ---------------------------------------------------------------- orchestrator runs

export const RUN_STATUSES = [
  "pending",
  "planning",
  "executing",
  "validating",
  "succeeded",
  "succeeded_with_flags",
  "failed_validation",
  "blocked",
  "failed",
] as const;
export type RunStatus = (typeof RUN_STATUSES)[number];

/** OrchestratorRunIn */
export interface OrchestratorRunIn {
  prompt: string;
  design_id?: Uuid | null;
  design_version?: number | null;
  idempotency_key?: string | null;
}

/** One entry of run.spec_changes / step.spec_changes. */
export interface SpecChange {
  path: string;
  from?: Json;
  to?: Json;
}

/** One entry of step.warnings (StepOut.warnings is a list of objects). */
export interface StepWarning {
  code?: string;
  message?: string;
}

/** StepOut */
export interface StepOut {
  step_id: string;
  group_index: number;
  position: number;
  depends_on: string[];
  purpose: string;
  agent_name: string;
  agent_version: number;
  kind: string | null;
  tool_name: string | null;
  status: string;
  reused_from_step_id: Uuid | null;
  output: JsonObject | null;
  spec_changes: SpecChange[] | null;
  tool_result: JsonObject | null;
  warnings: StepWarning[];
  error: string | null;
  llm_attempts: number | null;
  llm_latency_ms: number | null;
  tool_latency_ms: number | null;
  started_at: IsoDateTime | null;
  finished_at: IsoDateTime | null;
}

/** run.plan.steps[] (the planner's PlanStep). */
export interface PlanStep {
  step_id: string;
  agent_name: string;
  agent_version?: number;
  purpose?: string;
  reason?: string;
  depends_on?: string[];
}

/** run.plan.skipped_agents[] */
export interface SkippedAgent {
  agent_name: string;
  reason?: string;
}

/** run.plan.gaps[] and run.outcome.gaps[] (the planner's PlanGap). */
export interface PlanGap {
  gap_id: string;
  capability: string;
  reason?: string;
  verdict?: string;
  tools_needed?: string[];
  required_inputs?: string[];
  required_outputs?: string[];
  closest_existing?: { agent_name: string; similarity: number } | null;
}

/** run.plan as orchestrator_service.describe() builds it. */
export interface RunPlan {
  plan_id: Uuid;
  status: string;
  steps: PlanStep[];
  parallel_groups: string[][];
  skipped_agents: SkippedAgent[];
  gaps: PlanGap[];
  latency_ms?: number | null;
  attempts?: number | null;
}

/** A rule entry of run.outcome.validation.failed / .flagged. */
export interface OutcomeRule {
  gate: string;
  rule: string;
  status: string;
  message: string;
  unit?: string | null;
  threshold?: Json;
  measured_value?: Json;
}

export interface OutcomeValidation {
  validation_run_id?: Uuid;
  overall_status?: string;
  rule_count?: number;
  failed?: OutcomeRule[];
  flagged?: OutcomeRule[];
}

export interface OutcomeHint {
  gap_id: string;
  capability?: string;
  request?: { method: string; path: string; body?: JsonObject };
}

export interface OutcomeWarning {
  step_id?: string;
  agent?: string;
  code?: string;
  message?: string;
}

/** run.outcome: each key is present only when that stage produced it. */
export interface RunOutcome {
  validation?: OutcomeValidation;
  graph?: { status?: string; event_id?: Uuid | null; note?: string; detail?: Json };
  gaps?: PlanGap[];
  hint?: OutcomeHint[];
  warnings?: OutcomeWarning[];
}

/** run.artifacts[] */
export interface RunArtifact {
  id: Uuid;
  kind: string;
  filename: string;
  object_key?: string;
  size_bytes?: number;
  sha256?: string;
}

/** OrchestratorRunOut */
export interface OrchestratorRunOut {
  run_id: Uuid;
  status: RunStatus;
  run_status: string;
  message?: string | null;
  prompt: string;
  idempotency_key: string | null;
  base_design_id: Uuid | null;
  base_version: number | null;
  plan: RunPlan | null;
  steps: StepOut[];
  spec_changes: SpecChange[] | null;
  design_id: Uuid | null;
  design_version: number | null;
  artifacts: RunArtifact[];
  validation_run_id: Uuid | null;
  outcome: RunOutcome | null;
  error: string | null;
  current_step_id: string | null;
  resumed_from_run_id: Uuid | null;
  resumed_as_run_id: Uuid | null;
  created_by: string;
  created_at: IsoDateTime;
  started_at: IsoDateTime | null;
  finished_at: IsoDateTime | null;
  trace: string;
}

/** OrchestratorRunSummary */
export interface OrchestratorRunSummary {
  run_id: Uuid;
  status: RunStatus;
  prompt: string;
  plan_id: Uuid | null;
  design_id: Uuid | null;
  design_version: number | null;
  validation_run_id: Uuid | null;
  error: string | null;
  resumed_from_run_id: Uuid | null;
  created_by: string;
  created_at: IsoDateTime;
  finished_at: IsoDateTime | null;
}

// ---------------------------------------------------------------- plans

/** Requirement */
export interface Requirement {
  need: string;
  covered_by: string | null;
  why: string;
}

/** PlanOut (only the fields the UI reads are listed; PlanDocument.requirements is one of them). */
export interface PlanOut {
  id: Uuid;
  status: string;
  prompt: string;
  plan: { requirements: Requirement[]; notes?: string[] };
}

// ---------------------------------------------------------------- trace

export type ActorType = "user" | "agent" | "system" | "policy";
export type EventStatus = "ok" | "error" | "blocked" | "flagged";

/** TraceNode */
export interface TraceNode {
  id: Uuid;
  seq: number;
  ts: IsoDateTime;
  actor: { type: ActorType; name: string };
  event_type: string;
  status: EventStatus;
  inputs: Json;
  reasoning: string | null;
  output: Json;
  metadata: Json;
  children: TraceNode[];
}

/** TraceOut */
export interface TraceOut {
  run_id: Uuid;
  event_count: number;
  roots: TraceNode[];
}

// ---------------------------------------------------------------- designs

/** DesignOut */
export interface DesignOut {
  id: Uuid;
  name: string;
  created_by: string | null;
  created_at: IsoDateTime;
  latest_version: number | null;
  version_count: number;
}

export type ArtifactKind = "step" | "iges";

/** ArtifactOut */
export interface ArtifactOut {
  artifact_id: Uuid;
  design_id: Uuid;
  version: number;
  kind: ArtifactKind;
  filename: string;
  object_key: string;
  sha256: string;
  size_bytes: number;
  content_type: string;
  created_at: IsoDateTime;
}

/** VersionOut (app.schemas.designs) */
export interface VersionOut {
  id: Uuid;
  design_id: Uuid;
  version: number;
  parent_version: number | null;
  run_id: Uuid | null;
  spec_sha256: string;
  spec: JsonObject;
  metrics: JsonObject;
  features: Json[];
  mates: Json[];
  roundtrip: JsonObject;
  created_by: string | null;
  created_at: IsoDateTime;
  artifacts: ArtifactOut[];
}

// ---------------------------------------------------------------- validation

export const GATES = [
  "geometric_validity",
  "dfm",
  "ergonomics",
  "assembly_fit",
  "sealing_ipx7",
  "regression",
] as const;
export type Gate = (typeof GATES)[number];

/** ValidationResultOut */
export interface ValidationResultOut {
  id: Uuid;
  gate: string;
  gate_order: number;
  rule: string;
  description: string;
  status: string;
  measured_value: Json;
  unit: string | null;
  threshold: Json;
  message: string;
  details: JsonObject;
  audit_event_id: Uuid;
  created_at: IsoDateTime;
}

/** ValidationRunSummary */
export interface ValidationRunSummary {
  id: Uuid;
  design_version_id: Uuid;
  design_id: Uuid;
  version: number;
  overall_status: string;
  halt_on_fail: boolean;
  halted_after_gate: string | null;
  gates_not_run: string[];
  baseline_version: number | null;
  regression_override: JsonObject | null;
  rules_snapshot: JsonObject;
  rules_sha256: string;
  run_id: Uuid | null;
  started_event_id: Uuid;
  created_by: string | null;
  created_at: IsoDateTime;
}

/** ValidationRunOut */
export interface ValidationRunOut extends ValidationRunSummary {
  results: ValidationResultOut[];
}
