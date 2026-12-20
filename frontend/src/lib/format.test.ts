import { describe, expect, it } from "vitest";

import { ago, clock, duration, shortSha } from "./format";

describe("format", () => {
  it("clock", () => {
    expect(clock(27_000)).toBe("00:27");
    expect(clock(12_229_000)).toBe("3:23:49");
  });
  it("duration", () => {
    expect(duration(30_000)).toBe("30 s");
    expect(duration(125_000)).toBe("2 min 5 s");
    expect(duration(7_260_000)).toBe("2 h 1 min");
  });
  it("ago", () => {
    const now = Date.parse("2026-12-20T12:00:00Z");
    expect(ago("2026-12-20T11:59:48Z", now)).toBe("12s ago");
    expect(ago("2026-12-20T11:56:00Z", now)).toBe("4 min ago");
    expect(ago("2026-12-18T12:00:00Z", now)).toBe("2 d ago");
  });
  it("shortSha", () => expect(shortSha("0dfb66a1234")).toBe("0dfb66a"));
});
