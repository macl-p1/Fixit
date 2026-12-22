import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Schemas } from "@/lib/api/client";

import { PullRequestCard, RootCauseCard, SandboxCard, TestDiff } from "./Sections";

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

describe("PullRequestCard with pre-existing failures", () => {
  it("says the suite stays red instead of calling it fully validated", () => {
    render(
      <PullRequestCard
        pr={{ id: 1, number: 2, url: "https://github.com/acme/demo/pull/2", status: "open" }}
        base="main"
        partial
      />,
    );
    expect(screen.getByRole("heading", { name: /pre-existing failures remain/i })).toBeInTheDocument();
    expect(screen.getByText(/CI checks may remain red/)).toBeInTheDocument();
    expect(screen.queryByText("Validated fix ready for review")).toBeNull();
  });
});

describe("TestDiff", () => {
  const report = {
    policy_version: 1,
    targets_fixed: ["tests/test_cart.py::test_total"],
    preexisting_failures: [EVIL],
    new_failures: [],
    potentially_flaky: ["tests/test_net.py::test_slow"],
    ci_not_reproduced: [{ test: "tests/test_env.py::test_gpu", reason: "passed in the sandbox without the patch (environment-dependent)" }],
  };

  it("states only what the file checks prove", () => {
    render(<TestDiff status="passed_with_preexisting_failures" report={report} />);
    expect(
      screen.getByText(
        "The PR does not modify the remaining failing tests or their associated fixtures. Changes to shared production code may still affect them.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/leaves them alone/)).toBeNull();
  });

  it("lists tests the project skips itself in a fixed module", () => {
    render(
      <TestDiff
        status="passed"
        report={{
          policy_version: 2,
          targets_fixed: ["tests/test_release.py"],
          skipped_in_targets: ["tests/test_release.py::T::test_backend"],
        }}
      />,
    );
    expect(screen.getByText("Skipped by the project itself (1)")).toBeInTheDocument();
    expect(screen.getByText("tests/test_release.py::T::test_backend")).toBeInTheDocument();
  });

  it("says a fix whose targets only skip is not verified (audit_2 M1)", () => {
    render(
      <TestDiff
        status="passed_with_preexisting_failures"
        report={{
          policy_version: 2,
          targets_fixed: ["tests/a.py::t"],
          skipped_in_targets: ["tests/a.py::t"],
          targets_only_skipped: true,
        }}
      />,
    );
    expect(screen.getByText("Accepted · targets skipped, not verified")).toBeInTheDocument();
    expect(screen.queryByText("Passed · pre-existing failures remain")).not.toBeInTheDocument();
    expect(screen.getByText(/No target test was seen to pass/)).toBeInTheDocument();
  });

  it("warns when the fix changes the failing test itself", () => {
    render(
      <TestDiff
        status="passed"
        report={{ policy_version: 2, targets_fixed: ["tests/a.py::t"], target_tests_changed: ["tests/a.py"] }}
      />,
    );
    expect(screen.getByText("Fix changes the failing test itself (1)")).toBeInTheDocument();
  });

  it("lists claimed failures the fix leaves as they were", () => {
    render(
      <TestDiff
        status="passed_with_preexisting_failures"
        report={{ policy_version: 2, targets_fixed: ["tests/a.py::t"], targets_not_fixed: ["tests/env.py::r"] }}
      />,
    );
    expect(screen.getByText("Failures the fix leaves as they were (1)")).toBeInTheDocument();
  });

  it("shows changed and disappeared tests", () => {
    render(
      <TestDiff
        status="failed"
        report={{
          policy_version: 2,
          changed_failures: [{ test: "tests/a.py::t", before: ["failed", "call", "AssertionError"], after: ["failed", "call", "TypeError"] }],
          disappeared: ["tests/b.py::gone"],
        }}
      />,
    );
    expect(screen.getByText(/tests\/a.py::t: failed \(AssertionError\) → failed \(TypeError\)/)).toBeInTheDocument();
    expect(screen.getByText("tests/b.py::gone")).toBeInTheDocument();
  });

  it("lists each group of tests as plain text", () => {
    const { container } = render(<TestDiff status="passed_with_preexisting_failures" report={report} />);
    expect(screen.getByText("Passed · pre-existing failures remain")).toBeInTheDocument();
    expect(screen.getByText("tests/test_cart.py::test_total")).toBeInTheDocument();
    expect(screen.getByText(EVIL)).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText(/Potentially flaky/)).toBeInTheDocument();
    expect(screen.getByText(/environment-dependent/)).toBeInTheDocument();
  });

  it("shows why a result was inconclusive", () => {
    render(<TestDiff status="inconclusive" report={{ policy_version: 1, inconclusive_reason: "the JUnit test report was missing" }} />);
    expect(screen.getByText("Inconclusive")).toBeInTheDocument();
    expect(screen.getByText(/report was missing/)).toBeInTheDocument();
  });

  it("renders nothing for older fixes without a report", () => {
    const { container } = render(<TestDiff status="passed" report={{}} />);
    expect(container).toBeEmptyDOMElement();
  });
});
