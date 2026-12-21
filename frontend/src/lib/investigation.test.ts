import { describe, expect, it } from "vitest";

import type { Schemas } from "./api/client";
import { timeline } from "./investigation";

const change = (from: string, to: string, at: string, reason = "") =>
  ({ from_status: from, to_status: to, reason, created_at: at }) as Schemas["StatusChange"];

describe("timeline", () => {
  it("marks the current stage active and lists what is still to come", () => {
    const steps = timeline({
      status: "validating",
      status_history: [
        change("pending", "fetching_logs", "2026-12-20T18:00:00Z"),
        change("fetching_logs", "analyzing", "2026-12-20T18:00:02Z"),
        change("analyzing", "generating_patch", "2026-12-20T18:00:09Z"),
        change("generating_patch", "validating", "2026-12-20T18:00:21Z"),
      ],
    } as Schemas["InvestigationDetail"]);
    expect(steps.map((s) => [s.label, s.kind])).toEqual([
      ["Fetching logs", "done"],
      ["Analyzing", "done"],
      ["Generating patch", "done"],
      ["Validating", "active"],
      ["Creating PR", "todo"],
      ["Completed", "todo"],
    ]);
    expect(steps[3]?.t).toBe("00:21");
  });

  it("shows retries and the final failure", () => {
    const steps = timeline({
      status: "unable_to_fix",
      status_history: [
        change("validating", "retrying", "2026-12-20T18:00:00Z"),
        change("validating", "unable_to_fix", "2026-12-20T18:00:30Z", "All 3 patch attempts failed validation"),
      ],
    } as Schemas["InvestigationDetail"]);
    expect(steps.map((s) => s.kind)).toEqual(["retry", "fail"]);
    expect(steps[1]?.reason).toBe("All 3 patch attempts failed validation");
  });
});

describe("validation statuses", () => {
  it("knows the new statuses and which ones may become a PR", async () => {
    const { VALIDATION, isAccepted } = await import("./investigation");
    expect(VALIDATION.passed_with_preexisting_failures?.label).toBe("Passed · pre-existing failures remain");
    expect(VALIDATION.inconclusive?.label).toBe("Inconclusive");
    expect(isAccepted("passed")).toBe(true);
    expect(isAccepted("passed_with_preexisting_failures")).toBe(true);
    expect(isAccepted("inconclusive")).toBe(false);
    expect(isAccepted(undefined)).toBe(false);
  });
});
