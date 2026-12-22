import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { WaitingRuns } from "./WaitingRuns";

const run = {
  id: 1,
  repository: "macl-p1/itsdangerous",
  workflow_run_id: 51072461071,
  workflow_name: "CI",
  branch: "ft/s9-1",
  commit_sha: "b".repeat(40),
  reason: "Daily limit reached: 40 investigation runs per organization in 24 hours.",
  created_at: new Date(Date.now() - 3 * 60_000).toISOString(),
};

describe("WaitingRuns", () => {
  it("shows runs waiting for the daily limit and says they start on their own", () => {
    render(<WaitingRuns runs={[run]} now={Date.now()} />);
    expect(screen.getByText("Daily limit reached")).toBeInTheDocument();
    expect(screen.getByText(/start automatically/)).toBeInTheDocument();
    expect(screen.getByText("macl-p1/itsdangerous")).toBeInTheDocument();
    expect(screen.getByText(/ft\/s9-1/)).toBeInTheDocument();
    expect(screen.getByText(run.reason)).toBeInTheDocument();
    const link = screen.getByRole("link", { name: /run 51072461071/ });
    expect(link).toHaveAttribute(
      "href",
      "https://github.com/macl-p1/itsdangerous/actions/runs/51072461071",
    );
  });

  it("renders nothing when no run is waiting", () => {
    const { container } = render(<WaitingRuns runs={[]} now={Date.now()} />);
    expect(container).toBeEmptyDOMElement();
  });
});
