import type {
  DesignOut,
  OrchestratorRunOut,
  OrchestratorRunSummary,
  StepOut,
  ValidationResultOut,
  ValidationRunOut,
  VersionOut,
} from "../api/types";

export const DESIGN_ID = "535ab40f-4239-409f-8da6-ce78a5bf35b0";
export const RUN_ID = "11111111-2222-3333-4444-555555555555";
export const VALIDATION_ID = "99999999-8888-7777-6666-555555555555";
const T0 = "2026-12-23T08:00:00Z";

export function design(overrides: Partial<DesignOut> = {}): DesignOut {
  return {
    id: DESIGN_ID,
    name: "demo1",
    created_by: "cad-mcp",
    created_at: T0,
    latest_version: 5,
    version_count: 5,
    ...overrides,
  };
}

export function version(n: number, overrides: Partial<VersionOut> = {}): VersionOut {
  return {
    id: `00000000-0000-0000-0000-00000000000${n}`,
    design_id: DESIGN_ID,
    version: n,
    parent_version: n > 1 ? n - 1 : null,
    run_id: null,
    spec_sha256: "ab".repeat(32),
    spec: { handle: { length_mm: 150, wall_thickness_mm: 1.9 } },
    metrics: {},
    features: [],
    mates: [],
    roundtrip: {},
    created_by: "cad-mcp",
    created_at: T0,
    artifacts: [],
    ...overrides,
  };
}

export function step(overrides: Partial<StepOut> = {}): StepOut {
  return {
    step_id: "s1",
    group_index: 0,
    position: 0,
    depends_on: [],
    purpose: "Make the handle longer",
    agent_name: "ergonomics_handle_agent",
    agent_version: 4,
    kind: "tool",
    tool_name: "build_handle",
    status: "succeeded",
    reused_from_step_id: null,
    output: { handle_parameters: { length_mm: 160 } },
    spec_changes: [{ path: "handle.length_mm", from: 150, to: 160 }],
    tool_result: null,
    warnings: [],
    error: null,
    llm_attempts: 1,
    llm_latency_ms: 9400,
    tool_latency_ms: 380,
    started_at: T0,
    finished_at: T0,
    ...overrides,
  };
}

export function run(overrides: Partial<OrchestratorRunOut> = {}): OrchestratorRunOut {
  return {
    run_id: RUN_ID,
    status: "executing",
    run_status: "running",
    message: null,
    prompt: "Make the handle 10 mm longer",
    idempotency_key: null,
    base_design_id: DESIGN_ID,
    base_version: 4,
    plan: null,
    steps: [],
    spec_changes: null,
    design_id: null,
    design_version: null,
    artifacts: [],
    validation_run_id: null,
    outcome: null,
    error: null,
    current_step_id: null,
    resumed_from_run_id: null,
    resumed_as_run_id: null,
    created_by: "web-ui",
    created_at: T0,
    started_at: T0,
    finished_at: null,
    trace: `/api/v1/runs/${RUN_ID}/trace`,
    ...overrides,
  };
}

export function summary(overrides: Partial<OrchestratorRunSummary> = {}): OrchestratorRunSummary {
  return {
    run_id: RUN_ID,
    status: "succeeded_with_flags",
    prompt: "Make the handle 10 mm longer",
    plan_id: null,
    design_id: DESIGN_ID,
    design_version: 25,
    validation_run_id: null,
    error: null,
    resumed_from_run_id: null,
    created_by: "web-ui",
    created_at: T0,
    finished_at: "2026-12-23T08:00:40Z",
    ...overrides,
  };
}

let resultSeq = 0;

export function result(gate: string, gateOrder: number, rule: string, status = "pass", overrides: Partial<ValidationResultOut> = {}): ValidationResultOut {
  resultSeq += 1;
  return {
    id: `r-${resultSeq}`,
    gate,
    gate_order: gateOrder,
    rule,
    description: `${rule} description`,
    status,
    measured_value: 1,
    unit: "mm",
    threshold: 1,
    message: `${rule}: ok`,
    details: {},
    audit_event_id: `a-${resultSeq}`,
    created_at: T0,
    ...overrides,
  };
}

/** A full validation: 20 results over the six gates; the regression rule flags. */
export function fullResults(wallThickness = 1.9): ValidationResultOut[] {
  const wallFails = wallThickness < 1;
  const rows: [string, number, string][] = [
    ["geometric_validity", 1, "geometric_validity.brep_valid"],
    ["geometric_validity", 1, "geometric_validity.solids_per_part"],
    ["geometric_validity", 1, "geometric_validity.step_solids"],
    ["geometric_validity", 1, "geometric_validity.step_volume_error"],
    ["geometric_validity", 1, "geometric_validity.iges_solids"],
    ["geometric_validity", 1, "geometric_validity.iges_volume_error"],
    ["dfm", 2, "dfm.min_wall_thickness"],
    ["dfm", 2, "dfm.min_draft_angle"],
    ["ergonomics", 3, "ergonomics.handle_diameter"],
    ["ergonomics", 3, "ergonomics.handle_length"],
    ["assembly_fit", 4, "assembly_fit.coupling_clearance"],
    ["assembly_fit", 4, "assembly_fit.cavity_margin"],
    ["assembly_fit", 4, "assembly_fit.cavity_inside_body"],
    ["sealing_ipx7", 5, "sealing_ipx7.groove_present.end_cap_joint"],
    ["sealing_ipx7", 5, "sealing_ipx7.oring_squeeze.end_cap_joint"],
    ["sealing_ipx7", 5, "sealing_ipx7.groove_fill.end_cap_joint"],
    ["sealing_ipx7", 5, "sealing_ipx7.groove_present.coupling_shaft"],
    ["sealing_ipx7", 5, "sealing_ipx7.oring_squeeze.coupling_shaft"],
    ["sealing_ipx7", 5, "sealing_ipx7.groove_fill.coupling_shaft"],
    ["regression", 6, "regression.max_deviation"],
  ];
  return rows.map(([gate, order, rule]) => {
    if (rule === "dfm.min_wall_thickness" && wallFails) {
      return result(gate, order, rule, "fail", {
        measured_value: wallThickness,
        message: `dfm.min_wall_thickness: measured ${wallThickness.toFixed(2)} mm < minimum 1.00 mm`,
      });
    }
    if (rule === "regression.max_deviation") {
      return result(gate, order, rule, "flag", {
        unit: "%",
        threshold: null,
        message: "regression.max_deviation: threshold not configured (on hold)",
      });
    }
    return result(gate, order, rule);
  });
}

export function validationRun(overrides: Partial<ValidationRunOut> = {}): ValidationRunOut {
  const results = overrides.results ?? fullResults();
  return {
    id: VALIDATION_ID,
    design_version_id: "dv-1",
    design_id: DESIGN_ID,
    version: 25,
    overall_status: results.some((r) => r.status === "fail") ? "failed" : "passed_with_flags",
    halt_on_fail: false,
    halted_after_gate: null,
    gates_not_run: [],
    baseline_version: 24,
    regression_override: null,
    rules_snapshot: {},
    rules_sha256: "cd".repeat(32),
    run_id: null,
    started_event_id: "e-1",
    created_by: "orchestrator",
    created_at: T0,
    results,
    ...overrides,
  };
}
