import { expect, test, type Page } from "@playwright/test";

// One test per acceptance scenario, against the live stack (real models; nothing is mocked).
// SCREENSHOTS=1 also saves 1440x900 screenshots to test-results/screenshots/.
//
// The "backend outage and resume" test needs a person or script to stop and restart the backend
// while it waits (it cannot do that from inside the browser container): see README, "Frontend".

const SHOTS = process.env.SCREENSHOTS === "1";
const TERMINAL = /^(Succeeded with flags|Succeeded|Failed validation|Blocked|Failed)$/;
const RUN_URL = /\/runs\/[0-9a-f-]{36}$/;

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  await page.screenshot({ path: `test-results/screenshots/${name}.png` });
  await page.screenshot({ path: `test-results/screenshots/${name}.full.png`, fullPage: true });
}

async function designId(page: Page, name: string): Promise<string> {
  const res = await page.request.get("/api/v1/designs?limit=200");
  expect(res.status()).toBe(200);
  const designs = (await res.json()) as { id: string; name: string }[];
  const found = designs.find((d) => d.name === name);
  if (found === undefined) throw new Error(`design ${name} not found`);
  return found.id;
}

/** Fill the run form on /runs (optionally on a base design and version) and submit it. */
async function startRun(page: Page, prompt: string, base?: { design: string; version: number }) {
  await page.goto("/runs");
  await page.getByLabel("What should change?").fill(prompt);
  if (base !== undefined) {
    await page.getByLabel("Base design").selectOption(await designId(page, base.design));
    await expect(page.locator(`#base-version option[value="${base.version}"]`)).toHaveCount(1);
    await page.getByLabel("Version").selectOption(String(base.version));
  }
  await page.getByRole("button", { name: "Start run" }).click();
  await expect(page).toHaveURL(RUN_URL, { timeout: 30_000 });
  return page.url().split("/").pop() as string;
}

function runHeader(page: Page) {
  return page.getByRole("main").locator("header").first();
}

/** The page must reach a terminal status by polling, without a reload. */
async function waitForTerminal(page: Page): Promise<string> {
  await expect(runHeader(page).getByText("Final status")).toBeVisible();
  return (await runHeader(page).getByText(TERMINAL).textContent()) ?? "";
}

test("2. handle 10 mm longer on demo1 v4 ends succeeded with downloads and 20 passing results", async ({ page }) => {
  await startRun(page, "Make the handle 10 mm longer", { design: "demo1", version: 4 });
  // Live: the page first shows a running status, then the final one, with no reload.
  await expect(runHeader(page).getByText(/^Live: refreshing every 2 s$/)).toBeVisible({ timeout: 10_000 });
  // With the regression threshold at 20 % the length change (at most 8.5 % volume) passes every rule.
  expect(await waitForTerminal(page)).toBe("Succeeded");

  const result = page.locator("section", { has: page.getByRole("heading", { name: "Result", exact: true }) });
  await expect(result.getByRole("link", { name: /^demo1 v\d+$/ })).toBeVisible();
  const step = result.locator('a[data-artifact-kind="step"]');
  const iges = result.locator('a[data-artifact-kind="iges"]');
  const stepRes = await page.request.get((await step.getAttribute("href")) ?? "");
  expect(stepRes.status()).toBe(200);
  expect((await stepRes.text()).startsWith("ISO-10303-21")).toBe(true);
  const igesRes = await page.request.get((await iges.getAttribute("href")) ?? "");
  expect(igesRes.status()).toBe(200);
  expect((await igesRes.body()).length).toBeGreaterThan(0);

  await expect(result.getByText("20 results:")).toBeVisible();
  await expect(result.getByText(/^\d+ pass$/)).toHaveText("20 pass");
  await expect(result.getByText(/^\d+ flag$/)).toHaveText("0 flag");
  await expect(result.getByText(/^\d+ fail$/)).toHaveText("0 fail");
  await expect(page.getByText("handle.length_mm").first()).toBeVisible();
  await shot(page, "run-succeeded");
});

test("3. wall thickness 0.8 mm on demo1 v4 ends failed_validation with the DFM message in red", async ({ page }) => {
  await startRun(page, "Set the handle wall thickness to 0.8 mm", { design: "demo1", version: 4 });
  expect(await waitForTerminal(page)).toBe("Failed validation");
  const message = page.locator('li[data-rule-status="fail"]', {
    hasText: "dfm.min_wall_thickness: measured 0.80 mm < minimum 1.00 mm",
  });
  await expect(message).toBeVisible();
  await expect(message).toHaveClass(/text-red-800/);
  console.log(`failed rule color: ${await message.evaluate((el) => getComputedStyle(el).color)}`);
  await shot(page, "run-failed-validation");
});

test("4. a Bluetooth module ends blocked and shows the gap and the factory hint", async ({ page }) => {
  await startRun(page, "add a Bluetooth module");
  expect(await waitForTerminal(page)).toBe("Blocked");
  const panel = page.locator("section", { has: page.getByRole("heading", { name: "Blocked: missing capability" }) });
  await expect(panel.getByText(/^Gap g\d+: .*Bluetooth/i).first()).toBeVisible();
  await expect(panel.getByText(/Ask the agent factory for each gap/)).toBeVisible();
  await expect(panel.getByText(/POST \/api\/v1\/agent-factory\/requests/).first()).toBeVisible();
  await shot(page, "run-blocked");
});

test("5+7. backend outage: banner without a crash, then Resume on the interrupted run", async ({ page }) => {
  const runId = await startRun(page, "Make the handle 5 mm longer", { design: "demo1", version: 4 });
  console.log(`OUTAGE_RUN ${runId}`);
  await expect(runHeader(page).getByText("Executing")).toBeVisible();

  // An operator now runs `docker compose stop backend` (see README).
  await expect(page.getByText("Backend unreachable.")).toBeVisible();
  await expect(runHeader(page).getByRole("heading", { name: `Run ${runId.slice(0, 8)}` })).toBeVisible();
  await shot(page, "outage-run");
  // In-app navigation keeps what is already loaded (here the designs list) under the banner.
  await page.getByRole("link", { name: "Designs", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Designs", level: 1 })).toBeVisible();
  await expect(page.getByText("Backend unreachable.")).toBeVisible();
  await expect(page.getByRole("link", { name: "demo1", exact: true })).toBeVisible();
  // A fresh page load has nothing cached: banner plus the section's own error, no crash.
  await page.goto("/designs");
  await expect(page.getByRole("heading", { name: "Designs", level: 1 })).toBeVisible();
  await expect(page.getByText("Backend unreachable.")).toBeVisible();
  await expect(page.getByText("Could not load designs: the backend is unreachable.")).toBeVisible();
  await page.goto("/runs");
  await expect(page.getByRole("heading", { name: "Runs", level: 1 })).toBeVisible();
  await expect(page.getByText("Backend unreachable.")).toBeVisible();
  await expect(page.getByText("Could not load runs: the backend is unreachable.")).toBeVisible();
  await shot(page, "outage-runs");
  await page.goto(`/runs/${runId}`);
  await expect(page.getByText("Backend unreachable.")).toBeVisible();
  console.log("OUTAGE_CHECKED");

  // ... and then `docker compose start backend`: startup recovery fails the cut-off run.
  await expect(page.getByText("Backend unreachable.")).toBeHidden();
  expect(await waitForTerminal(page)).toBe("Failed");
  await expect(page.getByText(/^interrupted by a backend restart during /)).toBeVisible();
  await page.getByRole("button", { name: "Resume" }).click();
  await expect(page).not.toHaveURL(new RegExp(runId));
  await expect(page).toHaveURL(RUN_URL);
  const resumedId = page.url().split("/").pop() as string;
  console.log(`RESUMED_RUN ${resumedId}`);
  await expect(runHeader(page).getByRole("link", { name: `run ${runId.slice(0, 8)}` })).toBeVisible();
  expect(await waitForTerminal(page)).toBe("Succeeded");
});

test("6. designs list demo1 and val-demo; demo1 v4 shows parameters, downloads and the six gates", async ({ page }) => {
  await page.goto("/runs");
  await expect(page.getByRole("table")).toBeVisible();
  await shot(page, "runs");
  await page.goto("/designs");
  await expect(page.getByRole("link", { name: "demo1", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "val-demo", exact: true })).toBeVisible();
  await shot(page, "designs");
  await page.getByRole("link", { name: "demo1", exact: true }).click();
  await page.getByRole("navigation", { name: "Versions" }).getByRole("button", { name: /^v4\b/ }).click();
  await expect(page).toHaveURL(/version=4/);
  await expect(page.getByRole("heading", { name: "Version 4" })).toBeVisible();
  await expect(page.getByRole("row", { name: /length_mm 150/ }).first()).toBeVisible();
  for (const kind of ["step", "iges"]) {
    const href = await page.locator(`a[data-artifact-kind="${kind}"]`).getAttribute("href");
    expect((await page.request.get(href ?? "")).status()).toBe(200);
  }

  // Validate refreshes the view with the new run: six gates, 20 rule rows.
  await page.getByRole("button", { name: "Validate" }).click();
  await expect(page.getByText(/ by web-ui/)).toBeVisible();
  const gates = page.locator("section[data-gate]");
  await expect(gates).toHaveCount(6);
  expect(await gates.evaluateAll((els) => els.map((e) => e.getAttribute("data-gate")))).toEqual([
    "geometric_validity",
    "dfm",
    "ergonomics",
    "assembly_fit",
    "sealing_ipx7",
    "regression",
  ]);
  await expect(page.locator("section[data-gate] tbody tr")).toHaveCount(20);
  await page.locator('section[data-gate="geometric_validity"]').scrollIntoViewIfNeeded();
  await shot(page, "validation");
});

test("7. demo1 v43 shows the 3D model: a canvas that rotates, about 30 x 30 x 227 mm", async ({ page }) => {
  await page.goto("/designs");
  await page.getByRole("link", { name: "demo1", exact: true }).click();
  await page.getByRole("navigation", { name: "Versions" }).getByRole("button", { name: /^v43\b/ }).click();
  await expect(page).toHaveURL(/version=43/);

  const viewer = page.locator("section", { has: page.getByRole("heading", { name: "3D model" }) });
  const canvas = viewer.getByTestId("model-canvas");
  await expect(canvas).toBeVisible();
  await expect(viewer.getByRole("alert")).toHaveCount(0);
  await expect(viewer.getByRole("button", { name: "Reset view" })).toBeVisible();

  const size = viewer.getByTestId("model-size");
  const reported = ((await size.getAttribute("data-model-size")) ?? "").split(",").map(Number);
  console.log(`reported size: ${reported.join(" x ")} mm (${await size.textContent()})`);
  const expected = [30.06, 30.06, 227.06];
  expect(reported).toHaveLength(3);
  reported.forEach((value, axis) => {
    expect(Math.abs(value - expected[axis]) / expected[axis], `axis ${axis}: ${value}`).toBeLessThanOrEqual(0.01);
  });

  // Dragging orbits the camera: the picture changes.
  await page.waitForTimeout(500);
  const before = await canvas.screenshot();
  const box = await canvas.boundingBox();
  if (box === null) throw new Error("the canvas has no box");
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width / 2 + 160, box.y + box.height / 2 + 40, { steps: 10 });
  await page.mouse.up();
  await page.waitForTimeout(800);
  const after = await canvas.screenshot();
  expect(after.equals(before)).toBe(false);
  await shot(page, "model-viewer");
});
