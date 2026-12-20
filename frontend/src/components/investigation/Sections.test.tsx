import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Schemas } from "@/lib/api/client";

import { PullRequestCard, RootCauseCard, SandboxCard } from "./Sections";

const EVIL = '<img src=x onerror="alert(1)"><script>alert(2)</script>';

function inv(over: Partial<Schemas["InvestigationDetail"]> = {}): Schemas["InvestigationDetail"] {
  return {
    id: 6,
    repository: { id: 1, full_name: "acme/demo" },
    workflow_name: "CI",
    branch: "main",
    commit_sha: "0dfb66a0000",
    status: "completed",
    created_at: "2026-12-20T18:02:11Z",
    pull_request: null,
    workflow_run_id: 1,
    run_url: "https://github.com/acme/demo/actions/runs/1/attempts/1",
    status_history: [],
    fixes: [],
    sandbox_runs: [],
    ...over,
  } as Schemas["InvestigationDetail"];
}

describe("untrusted text renders as text", () => {
  it("shows HTML in model output literally", () => {
    const { container } = render(
      <RootCauseCard inv={inv({ root_cause: EVIL, explanation: EVIL, affected_files: [EVIL] })} />,
    );
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getAllByText(EVIL, { exact: false }).length).toBeGreaterThan(0);
  });
});

describe("PullRequestCard", () => {
  it("links to the PR on GitHub", () => {
    render(<PullRequestCard pr={{ id: 1, number: 2, url: "https://github.com/acme/demo/pull/2", status: "open" }} base="main" />);
    const link = screen.getByRole("link", { name: /Review PR #2/ });
    expect(link).toHaveAttribute("href", "https://github.com/acme/demo/pull/2");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  });

  it("does not link anywhere but GitHub", () => {
    render(<PullRequestCard pr={{ id: 1, number: 2, url: "https://evil.example/pull/2", status: "open" }} base="main" />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText(/Review PR #2/)).toBeInTheDocument();
  });
});

describe("SandboxCard", () => {
  const run = (kind: "baseline" | "patched", exit: number, failures: number) =>
    ({
      id: kind === "baseline" ? 1 : 2,
      run_number: 1,
      attempt_number: 1,
      kind,
      status: "finished",
      check_command: ["pytest", "-q"],
      install_commands: [],
      phase: "",
      install_ok: true,
      exit_code: exit,
      timed_out: false,
      output_tail: "",
      junit: { tests: 4, failures, errors: 0, skipped: 0 },
      error: "",
      image: "",
      duration_ms: 2280,
      created_at: "",
      started_at: null,
      finished_at: null,
    }) as Schemas["SandboxRun"];

  it("shows the before/after verdict", () => {
    render(<SandboxCard inv={inv({ sandbox_runs: [run("baseline", 1, 4), run("patched", 0, 0)] })} />);
    expect(
      screen.getByRole("heading", { name: "Without fix: 4 of 4 tests failed → With fix: 4 of 4 passed" }),
    ).toBeInTheDocument();
    expect(screen.getByText("4 / 4 failed")).toBeInTheDocument();
    expect(screen.getByText("4 / 4 passed")).toBeInTheDocument();
  });

  it("waits for the patched run", () => {
    render(<SandboxCard inv={inv({ status: "validating", sandbox_runs: [run("baseline", 1, 4)] })} />);
    expect(screen.getByText("Waiting for sandbox…")).toBeInTheDocument();
  });
});
