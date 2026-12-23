import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import { FetchMock } from "../test/fetchMock";
import { DESIGN_ID, RUN_ID, design, run, summary, version } from "../test/fixtures";
import { renderApp } from "../test/render";

const RUNS = "/api/v1/orchestrator/runs";

let api: FetchMock;

beforeEach(() => {
  api = new FetchMock()
    .get(/^\/api\/v1\/orchestrator\/runs\?/, { body: [summary()] })
    .get(/^\/api\/v1\/designs\?/, { body: [design(), design({ id: "val-id", name: "val-demo", latest_version: 3, version_count: 3 })] })
    .get(/^\/api\/v1\/designs\/535ab40f-4239-409f-8da6-ce78a5bf35b0\/versions\?/, {
      body: [1, 2, 3, 4, 5].map((n) => version(n)),
    })
    .get(`${RUNS}/${RUN_ID}`, { body: run() })
    .install();
});

describe("Runs page", () => {
  it("lists recent runs with a status chip, prompt and result version", async () => {
    renderApp("/runs");
    const table = await screen.findByRole("table");
    expect(within(table).getByText("Succeeded with flags")).toBeTruthy();
    expect(within(table).getByRole("link", { name: "Make the handle 10 mm longer" }).getAttribute("href")).toBe(
      `/runs/${RUN_ID}`,
    );
    const versionLink = await within(table).findByRole("link", { name: "demo1 v25" });
    expect(versionLink.getAttribute("href")).toBe(`/designs/${DESIGN_ID}?version=25`);
    expect(within(table).getByText("40.0 s")).toBeTruthy();
  });

  it("filters the list by status through the API", async () => {
    renderApp("/runs");
    await screen.findByRole("table");
    await userEvent.selectOptions(screen.getByLabelText("Status"), "blocked");
    await waitFor(() => expect(api.callsTo("GET", /status=blocked&limit=50$/)).toHaveLength(1));
  });

  it("submits a prompt without a base design and opens the new run", async () => {
    api.post(RUNS, { status: 202, body: run({ status: "pending", base_design_id: null, base_version: null }) });
    renderApp("/runs");
    await userEvent.type(screen.getByLabelText("What should change?"), "Make the handle 10 mm longer");
    await userEvent.click(screen.getByRole("button", { name: "Start run" }));

    expect(await screen.findByRole("heading", { name: `Run ${RUN_ID.slice(0, 8)}` })).toBeTruthy();
    const [post] = api.callsTo("POST", RUNS);
    expect(post.headers["x-actor"]).toBe("web-ui");
    expect(post.body).toMatchObject({
      prompt: "Make the handle 10 mm longer",
      design_id: null,
      design_version: null,
    });
    expect((post.body as { idempotency_key: string }).idempotency_key).toMatch(/^web-ui-[0-9a-f]{32}$/);
  });

  it("submits with a base design and a chosen version", async () => {
    api.post(RUNS, { status: 202, body: run({ status: "pending" }) });
    renderApp("/runs");
    await screen.findByRole("option", { name: /demo1/ });
    await userEvent.selectOptions(screen.getByLabelText("Base design"), DESIGN_ID);
    // The version defaults to the latest one; pick v4.
    await screen.findByRole("option", { name: "v5 (latest)" });
    expect((screen.getByLabelText("Version") as HTMLSelectElement).value).toBe("5");
    await userEvent.selectOptions(screen.getByLabelText("Version"), "4");
    await userEvent.type(screen.getByLabelText("What should change?"), "Set the handle wall thickness to 0.8 mm");
    await userEvent.click(screen.getByRole("button", { name: "Start run" }));

    await screen.findByRole("heading", { name: `Run ${RUN_ID.slice(0, 8)}` });
    expect(api.callsTo("POST", RUNS)[0].body).toMatchObject({
      prompt: "Set the handle wall thickness to 0.8 mm",
      design_id: DESIGN_ID,
      design_version: 4,
    });
  });

  it("disables the submit button while the run is being created, so one click makes one run", async () => {
    let release: () => void = () => undefined;
    api.post(RUNS, () => new Promise((resolve) => (release = () => resolve({ status: 202, body: run() }))));
    renderApp("/runs");
    await userEvent.type(screen.getByLabelText("What should change?"), "Make the handle 10 mm longer");
    await userEvent.click(screen.getByRole("button", { name: "Start run" }));

    const button = await screen.findByRole("button", { name: "Starting…" });
    expect((button as HTMLButtonElement).disabled).toBe(true);
    await userEvent.click(button);
    release();
    await screen.findByRole("heading", { name: `Run ${RUN_ID.slice(0, 8)}` });
    expect(api.callsTo("POST", RUNS)).toHaveLength(1);
  });

  it("shows the API's reason when a run cannot be started", async () => {
    api.post(RUNS, { status: 422, body: { detail: "design 535ab40f has no version 99" } });
    renderApp("/runs");
    await userEvent.type(screen.getByLabelText("What should change?"), "x");
    await userEvent.click(screen.getByRole("button", { name: "Start run" }));
    expect((await screen.findByText(/could not be started/)).textContent).toContain("has no version 99");
  });

  it("shows the backend banner when the API cannot be reached, without crashing", async () => {
    api.get(/^\/api\//, {
      status: 502,
      headers: { "x-backend-unreachable": "1" },
      body: { detail: "The backend at http://backend:8000 could not be reached." },
    });
    renderApp("/runs");
    expect(await screen.findByText("Backend unreachable.")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Runs" })).toBeTruthy();
    expect(await screen.findByText("Could not load runs: the backend is unreachable.")).toBeTruthy();
  });
});
