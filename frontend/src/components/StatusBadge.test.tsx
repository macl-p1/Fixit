import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { RunStatus } from "./StatusBadge";

describe("RunStatus", () => {
  it("shows a partial fix as a warning, not a plain completion", () => {
    const { container } = render(<RunStatus status="completed" fixStatus="passed_with_preexisting_failures" />);
    expect(screen.getByText("Partial fix")).toBeInTheDocument();
    expect(container.querySelector(".bf-badge-warning")).not.toBeNull();
    expect(container.querySelector(".bf-badge-success")).toBeNull();
  });

  it("shows a full pass as completed", () => {
    const { container } = render(<RunStatus status="completed" fixStatus="passed" />);
    expect(screen.getByText("Completed")).toBeInTheDocument();
    expect(container.querySelector(".bf-badge-warning")).toBeNull();
  });

  it("leaves other statuses alone", () => {
    render(<RunStatus status="validating" fixStatus="passed_with_preexisting_failures" />);
    expect(screen.queryByText("Partial fix")).toBeNull();
  });
});
