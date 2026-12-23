import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { GATES } from "../api/types";
import { FetchMock } from "../test/fetchMock";
import { DESIGN_ID, VALIDATION_ID, design, fullResults, result, validationRun, version } from "../test/fixtures";
import { renderApp } from "../test/render";
import { ValidationView, groupByGate } from "./ValidationView";

describe("validation grouping", () => {
  it("groups the rule results under the six gates in their fixed order", () => {
    const shuffled = [...fullResults()].reverse();
    const groups = groupByGate(validationRun({ results: shuffled }));
    expect(groups.map((g) => g.gate)).toEqual([...GATES]);
    expect(groups.map((g) => g.results.length)).toEqual([6, 2, 2, 3, 6, 1]);
    expect(groups.every((g) => g.results.every((r) => r.gate === g.gate))).toBe(true);
  });

  it("keeps a gate that did not run, and puts an unknown gate last", () => {
    const groups = groupByGate(
      validationRun({
        results: [result("dfm", 2, "dfm.min_wall_thickness", "fail"), result("future_gate", 7, "future.rule")],
        gates_not_run: ["ergonomics", "assembly_fit", "sealing_ipx7", "regression"],
        halted_after_gate: "dfm",
      }),
    );
    expect(groups.map((g) => g.gate)).toEqual([...GATES, "future_gate"]);
    expect(groups.find((g) => g.gate === "ergonomics")?.notRun).toBe(true);
    expect(groups.find((g) => g.gate === "dfm")?.notRun).toBe(false);
  });

  it("renders each gate as a section with its rules, statuses as text, measured value and limit", () => {
    render(<ValidationView run={validationRun({ results: fullResults(0.8) })} />);
    const sections = screen.getAllByRole("region");
    expect(sections.map((s) => s.getAttribute("data-gate"))).toEqual([...GATES]);
    const dfm = sections[1];
    const wall = within(dfm).getByText("dfm.min_wall_thickness").closest("tr") as HTMLElement;
    expect(within(wall).getByText("Fail")).toBeTruthy();
    expect(within(wall).getByText("0.8 mm")).toBeTruthy();
    expect(within(wall).getByText("1 mm")).toBeTruthy();
    expect(within(wall).getByText("dfm.min_wall_thickness: measured 0.80 mm < minimum 1.00 mm")).toBeTruthy();
    expect(within(sections[5]).getByText("Flag")).toBeTruthy();
    expect(within(sections[5]).getByText("not set")).toBeTruthy();
    expect(within(sections[0]).getByText(/6 pass/)).toBeTruthy();
  });
});

describe("Design page", () => {
  let api: FetchMock;

  beforeEach(() => {
    api = new FetchMock()
      .get(`/api/v1/designs/${DESIGN_ID}`, { body: design() })
      .get(/^\/api\/v1\/designs\/[^/]+\/versions\?limit=200&offset=0$/, {
        body: [1, 2, 3, 4, 5].map((n) =>
          version(n, {
            artifacts: [
              { artifact_id: `step-${n}`, design_id: DESIGN_ID, version: n, kind: "step", filename: "demo1.step", object_key: "k", sha256: "s", size_bytes: 2048, content_type: "application/step", created_at: "2026-12-23T08:00:00Z" },
            ],
          }),
        ),
      })
      .get(/\/versions\/4\/validations\?/, { body: [validationRun({ version: 4 })] })
      .get(`/api/v1/validation-runs/${VALIDATION_ID}`, { body: validationRun({ version: 4 }) })
      .install();
  });

  it("shows versions newest first, the selected version's parameters, downloads and gates", async () => {
    renderApp(`/designs/${DESIGN_ID}?version=4`);
    const nav = await screen.findByRole("navigation", { name: "Versions" });
    const buttons = await within(nav).findAllByRole("button");
    expect(buttons.map((b) => b.textContent?.slice(0, 2))).toEqual(["v5", "v4", "v3", "v2", "v1"]);
    expect(buttons[1].getAttribute("aria-current")).toBe("true");
    expect(await screen.findByText("length_mm")).toBeTruthy();
    expect(screen.getByRole("link", { name: /STEP · demo1.step/ }).getAttribute("href")).toBe("/api/v1/artifacts/step-4/download");
    expect(await screen.findByRole("heading", { name: /geometric_validity/ })).toBeTruthy();
    expect(screen.getAllByRole("region").filter((r) => r.hasAttribute("data-gate"))).toHaveLength(6);
  });

  it("validates the version and shows the new run", async () => {
    const fresh = validationRun({ id: "fresh-run", version: 4, created_by: "web-ui" });
    api.post(`/api/v1/designs/${DESIGN_ID}/versions/4/validate`, { status: 201, body: fresh });
    renderApp(`/designs/${DESIGN_ID}?version=4`);
    await screen.findByRole("heading", { name: /geometric_validity/ });
    api.get(/\/versions\/4\/validations\?/, { body: [fresh, validationRun({ version: 4 })] });

    await userEvent.click(screen.getByRole("button", { name: "Validate" }));
    expect(await screen.findByText(/by web-ui/)).toBeTruthy();
    expect(api.callsTo("POST", `/api/v1/designs/${DESIGN_ID}/versions/4/validate`)[0].headers["x-actor"]).toBe("web-ui");
    await waitFor(() => expect(api.callsTo("GET", /\/versions\/4\/validations\?/).length).toBeGreaterThanOrEqual(2));
  });
});
