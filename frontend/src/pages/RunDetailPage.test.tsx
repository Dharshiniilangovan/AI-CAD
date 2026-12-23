import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { OrchestratorRunOut, RunPlan } from "../api/types";
import { FetchMock } from "../test/fetchMock";
import { DESIGN_ID, RUN_ID, VALIDATION_ID, design, fullResults, run, step, validationRun } from "../test/fixtures";
import { renderApp } from "../test/render";

const RUN_URL = `/api/v1/orchestrator/runs/${RUN_ID}`;
const PLAN_ID = "77777777-7777-7777-7777-777777777777";
const NEW_RUN_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";

const PLAN: RunPlan = {
  plan_id: PLAN_ID,
  status: "ready",
  steps: [{ step_id: "s1", agent_name: "ergonomics_handle_agent", agent_version: 4, purpose: "Lengthen the handle", depends_on: [] }],
  parallel_groups: [["s1"]],
  skipped_agents: [{ agent_name: "dfm_agent", reason: "Checks manufacturability, not handle length." }],
  gaps: [],
  latency_ms: 26000,
  attempts: 1,
};

let api: FetchMock;

beforeEach(() => {
  api = new FetchMock()
    .get(/^\/api\/v1\/designs\?/, { body: [design()] })
    .get(`/api/v1/plans/${PLAN_ID}`, {
      body: { id: PLAN_ID, status: "ready", prompt: "x", plan: { requirements: [{ need: "Longer handle", covered_by: "ergonomics_handle_agent", why: "owns the handle" }] } },
    })
    .install();
});

afterEach(() => {
  vi.useRealTimers();
});

function finished(overrides: Partial<OrchestratorRunOut>): OrchestratorRunOut {
  return run({
    plan: PLAN,
    steps: [step()],
    design_id: DESIGN_ID,
    design_version: 25,
    finished_at: "2026-12-23T08:00:40Z",
    artifacts: [
      { id: "step-art", kind: "step", filename: "demo1.step", size_bytes: 104877 },
      { id: "iges-art", kind: "iges", filename: "demo1.iges", size_bytes: 113319 },
    ],
    validation_run_id: VALIDATION_ID,
    spec_changes: [{ path: "handle.length_mm", from: 150, to: 160 }],
    ...overrides,
  });
}

describe("Run detail page", () => {
  it("polls every 2 s while the run is going and stops at a terminal status", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const sequence: OrchestratorRunOut[] = [
      run({ status: "planning" }),
      run({ status: "executing", plan: PLAN, steps: [step({ status: "running", kind: null })], current_step_id: "s1" }),
      finished({ status: "succeeded_with_flags" }),
    ];
    let served = 0;
    api.get(RUN_URL, () => ({ body: sequence[Math.min(served++, sequence.length - 1)] }));
    api.get(`/api/v1/validation-runs/${VALIDATION_ID}`, { body: validationRun() });

    renderApp(`/runs/${RUN_ID}`);
    expect(await screen.findByText("Planning")).toBeTruthy();
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(await screen.findByText("current step")).toBeTruthy();
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(await screen.findByText("Final status")).toBeTruthy();
    expect(api.callsTo("GET", RUN_URL)).toHaveLength(3);

    await act(() => vi.advanceTimersByTimeAsync(10000));
    expect(api.callsTo("GET", RUN_URL)).toHaveLength(3);
  });

  it("shows the result: new version, STEP and IGES links, 20 results with the regression flag", async () => {
    api.get(RUN_URL, { body: finished({ status: "succeeded_with_flags", outcome: { graph: { status: "built", event_id: "g" } } }) });
    api.get(`/api/v1/validation-runs/${VALIDATION_ID}`, { body: validationRun() });
    renderApp(`/runs/${RUN_ID}`);

    const result = (await screen.findByRole("heading", { name: "Result" })).closest("section") as HTMLElement;
    expect((await within(result).findByRole("link", { name: "demo1 v25" })).getAttribute("href")).toBe(`/designs/${DESIGN_ID}?version=25`);
    expect(within(result).getByRole("link", { name: /^STEP/ }).getAttribute("href")).toBe("/api/v1/artifacts/step-art/download");
    expect(within(result).getByRole("link", { name: /^IGES/ }).getAttribute("href")).toBe("/api/v1/artifacts/iges-art/download");
    expect(await within(result).findByText("results:")).toBeTruthy();
    expect(within(result).getByText("20").parentElement?.textContent).toBe("20 results:");
    expect(within(result).getByText("19").parentElement?.textContent).toBe("19 pass");
    const flagged = within(result).getByText("regression.max_deviation").closest("li") as HTMLElement;
    expect(flagged.getAttribute("data-rule-status")).toBe("flag");
    expect(flagged.className).toContain("amber");
    expect(within(result).getByText("built")).toBeTruthy();
    // Plan with its requirements, the step with its latency and attempts.
    expect(await screen.findByText("Longer handle")).toBeTruthy();
    expect(screen.getByText(/Checks manufacturability/)).toBeTruthy();
    expect(screen.getByText("9.4 s")).toBeTruthy();
  });

  it("renders a failed_validation run with the failing rule's message in red", async () => {
    const message = "dfm.min_wall_thickness: measured 0.80 mm < minimum 1.00 mm";
    const results = fullResults(0.8);
    const failed = results.filter((r) => r.status === "fail");
    api.get(RUN_URL, {
      body: finished({
        status: "failed_validation",
        error: message,
        outcome: { validation: { failed, flagged: results.filter((r) => r.status === "flag"), rule_count: 20, overall_status: "failed" } },
      }),
    });
    api.get(`/api/v1/validation-runs/${VALIDATION_ID}`, { body: validationRun({ results }) });
    renderApp(`/runs/${RUN_ID}`);

    expect(await screen.findByText("Failed validation")).toBeTruthy();
    const line = (await screen.findByText(message)).closest("li") as HTMLElement;
    expect(line.getAttribute("data-rule-status")).toBe("fail");
    expect(line.className).toContain("text-red-800");
    // The new version is kept and linked.
    expect(await screen.findByRole("link", { name: "demo1 v25" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
  });

  it("renders a blocked run with its gap and the agent factory hint", async () => {
    const gap = {
      gap_id: "g1",
      capability: "Design and integrate a Bluetooth module into the existing design",
      reason: "No candidate agent covers a Bluetooth module.",
      verdict: "confirmed",
      tools_needed: ["build_bluetooth_module"],
      closest_existing: { agent_name: "head_coupling_agent", similarity: 0.5603 },
    };
    api.get(RUN_URL, {
      body: run({
        status: "blocked",
        plan: { ...PLAN, status: "needs_agents", steps: [], parallel_groups: [], gaps: [gap] },
        error: "The plan needs 1 capability(ies) no published agent has. Ask the agent factory for each gap (see outcome.hint).",
        outcome: {
          gaps: [gap],
          hint: [
            {
              gap_id: "g1",
              capability: gap.capability,
              request: { method: "POST", path: "/api/v1/agent-factory/requests", body: { gap_id: "g1", plan_id: PLAN_ID } },
            },
          ],
        },
        finished_at: "2026-12-23T08:00:30Z",
      }),
    });
    renderApp(`/runs/${RUN_ID}`);

    const panel = (await screen.findByRole("heading", { name: "Blocked: missing capability" })).closest("section") as HTMLElement;
    expect(within(panel).getByText(`Gap g1: ${gap.capability}`)).toBeTruthy();
    expect(within(panel).getByText(/Ask the agent factory for each gap/)).toBeTruthy();
    expect(within(panel).getByText(/POST \/api\/v1\/agent-factory\/requests/).textContent).toContain(`"plan_id": "${PLAN_ID}"`);
    expect(within(panel).getByText("build_bluetooth_module")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Result" })).toBeNull();
  });

  it("offers Resume on an interrupted run and opens the linked run it creates", async () => {
    api.get(RUN_URL, {
      body: run({ status: "failed", error: "interrupted by a backend restart during executing (step s1)", finished_at: "2026-12-23T08:00:30Z" }),
    });
    api.post(`${RUN_URL}/resume`, { status: 202, body: run({ run_id: NEW_RUN_ID, status: "pending", resumed_from_run_id: RUN_ID }) });
    api.get(`/api/v1/orchestrator/runs/${NEW_RUN_ID}`, { body: run({ run_id: NEW_RUN_ID, status: "executing", resumed_from_run_id: RUN_ID }) });
    renderApp(`/runs/${RUN_ID}`);

    await userEvent.click(await screen.findByRole("button", { name: "Resume" }));
    expect(await screen.findByRole("heading", { name: `Run ${NEW_RUN_ID.slice(0, 8)}` })).toBeTruthy();
    const [post] = api.callsTo("POST", `${RUN_URL}/resume`);
    expect(post.headers["x-actor"]).toBe("web-ui");
    expect(screen.getByRole("link", { name: `run ${RUN_ID.slice(0, 8)}` })).toBeTruthy();
  });

  it("does not offer Resume on a failed run that was not interrupted", async () => {
    api.get(RUN_URL, { body: run({ status: "failed", error: "step s3 (travel_cap_agent) failed: names several build tools", finished_at: "2026-12-23T08:00:30Z" }) });
    renderApp(`/runs/${RUN_ID}`);
    expect(await screen.findByText(/names several build tools/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
  });

  it("links to the resumed run instead of offering Resume twice", async () => {
    api.get(RUN_URL, {
      body: run({ status: "failed", error: "interrupted by a backend restart during executing (step s4)", resumed_as_run_id: NEW_RUN_ID, finished_at: "2026-12-23T08:00:30Z" }),
    });
    renderApp(`/runs/${RUN_ID}`);
    expect(await screen.findByText(/This run was resumed as/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
  });

  it("loads the trace only when the panel is opened", async () => {
    api.get(RUN_URL, { body: finished({ status: "succeeded" }) });
    api.get(`/api/v1/validation-runs/${VALIDATION_ID}`, { body: validationRun() });
    api.get(`/api/v1/runs/${RUN_ID}/trace`, {
      body: {
        run_id: RUN_ID,
        event_count: 1,
        roots: [
          { id: "e1", seq: 7, ts: "2026-12-23T08:00:00Z", actor: { type: "agent", name: "orchestrator" }, event_type: "run.created", status: "ok", inputs: null, reasoning: null, output: null, metadata: null, children: [] },
        ],
      },
    });
    renderApp(`/runs/${RUN_ID}`);
    const summary = await screen.findByText("Trace (audit events)");
    expect(api.callsTo("GET", `/api/v1/runs/${RUN_ID}/trace`)).toHaveLength(0);
    await userEvent.click(summary);
    expect(await screen.findByText("run.created")).toBeTruthy();
    expect(api.callsTo("GET", `/api/v1/runs/${RUN_ID}/trace`)).toHaveLength(1);
  });

  it("explains an unknown run id", async () => {
    api.get(RUN_URL, { status: 404, body: { detail: `Orchestration run ${RUN_ID} not found` } });
    renderApp(`/runs/${RUN_ID}`);
    expect((await screen.findByRole("alert")).textContent).toContain("not found");
  });
});
