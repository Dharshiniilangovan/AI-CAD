import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { StatusChip } from "../components/StatusChip";
import { RUN_STATUS_META, isInterrupted, isTerminal, runStatusMeta } from "./status";
import { RUN_STATUSES } from "./types";

const EXPECTED = {
  pending: ["Pending", "neutral", false],
  planning: ["Planning", "progress", false],
  executing: ["Executing", "progress", false],
  validating: ["Validating", "progress", false],
  succeeded: ["Succeeded", "success", true],
  succeeded_with_flags: ["Succeeded with flags", "success", true],
  failed_validation: ["Failed validation", "danger", true],
  blocked: ["Blocked", "blocked", true],
  failed: ["Failed", "danger", true],
} as const;

describe("run status mapping", () => {
  it("covers exactly the 9 API statuses", () => {
    expect(Object.keys(RUN_STATUS_META).sort()).toEqual([...RUN_STATUSES].sort());
    expect(RUN_STATUSES).toHaveLength(9);
  });

  it.each(RUN_STATUSES)("maps %s to its label, tone and terminal flag", (status) => {
    const [label, tone, terminal] = EXPECTED[status];
    expect(runStatusMeta(status)).toEqual({ label, tone, terminal });
    expect(isTerminal(status)).toBe(terminal);
  });

  it.each(RUN_STATUSES)("shows %s as text on the chip, not only as a color", (status) => {
    render(<StatusChip meta={runStatusMeta(status)} />);
    const chip = screen.getByText(EXPECTED[status][0]);
    expect(chip.textContent).toBe(EXPECTED[status][0]);
    expect(chip.getAttribute("data-tone")).toBe(EXPECTED[status][1]);
  });

  it("treats an unknown status as non-terminal and shows it verbatim", () => {
    expect(runStatusMeta("archived")).toEqual({ label: "archived", tone: "neutral", terminal: false });
  });

  it("recognises an interrupted run only by the recovery error text", () => {
    expect(isInterrupted("failed", "interrupted by a backend restart during executing (step s4)")).toBe(true);
    expect(isInterrupted("failed", "step s3 (x) failed: boom")).toBe(false);
    expect(isInterrupted("failed", null)).toBe(false);
    expect(isInterrupted("blocked", "interrupted by a backend restart during planning")).toBe(false);
  });
});
