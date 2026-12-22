import type { Schemas } from "./api/client";
import { clock, seconds } from "./format";
import { isFinal, statusInfo } from "./status";

type Detail = Schemas["InvestigationDetail"];
type SandboxRun = Schemas["SandboxRun"];

export const MAX_ATTEMPTS = 3;

export const VALIDATION: Record<string, { cls: string; label: string }> = {
  passed: { cls: "bf-badge bf-badge-success", label: "Passed" },
  passed_with_preexisting_failures: { cls: "bf-badge bf-badge-warning", label: "Passed · pre-existing failures remain" },
  failed: { cls: "bf-badge bf-badge-danger", label: "Tests failed" },
  inconclusive: { cls: "bf-badge bf-badge-neutral", label: "Inconclusive" },
  patch_failed: { cls: "bf-badge bf-badge-danger", label: "Patch did not apply" },
  rejected: { cls: "bf-badge bf-badge-danger", label: "Rejected by patch rules" },
  pending: { cls: "bf-badge bf-badge-progress", label: "Pending" },
};

/** Validation results that may become a pull request. */
export function isAccepted(status: string | null | undefined): boolean {
  return status === "passed" || status === "passed_with_preexisting_failures";
}

export type ValidationReport = {
  policy_version?: number;
  targets_fixed?: string[];
  preexisting_failures?: string[];
  new_failures?: string[];
  potentially_flaky?: string[];
  ci_not_reproduced?: { test: string; reason: string }[];
  changed_failures?: { test: string; before: string; after: string }[];
  disappeared?: string[];
  skipped_in_targets?: string[];
  target_tests_changed?: string[];
  targets_not_fixed?: string[];
  targets_only_skipped?: boolean;
  inconclusive_reason?: string;
};

function describeFailure(value: unknown): string {
  if (!Array.isArray(value)) return "?";
  const [outcome, , exception] = value.map((v) => String(v ?? ""));
  return exception && exception !== "unknown" ? `${outcome} (${exception})` : outcome || "?";
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

/** The fix's test-level report, or null for fixes from before it existed. */
export function readReport(value: unknown): Required<Omit<ValidationReport, "policy_version">> | null {
  if (!value || typeof value !== "object") return null;
  const r = value as Record<string, unknown>;
  if (!r.policy_version) return null;
  const notReproduced = Array.isArray(r.ci_not_reproduced)
    ? r.ci_not_reproduced
        .filter((x): x is { test: unknown; reason: unknown } => !!x && typeof x === "object")
        .map((x) => ({ test: String(x.test ?? ""), reason: String(x.reason ?? "") }))
    : [];
  const changed = Array.isArray(r.changed_failures)
    ? r.changed_failures
        .filter((x): x is Record<string, unknown> => !!x && typeof x === "object")
        .map((x) => ({ test: String(x.test ?? ""), before: describeFailure(x.before), after: describeFailure(x.after) }))
    : [];
  return {
    changed_failures: changed,
    disappeared: strings(r.disappeared),
    skipped_in_targets: strings(r.skipped_in_targets),
    target_tests_changed: strings(r.target_tests_changed),
    targets_not_fixed: strings(r.targets_not_fixed),
    targets_fixed: strings(r.targets_fixed),
    preexisting_failures: strings(r.preexisting_failures),
    new_failures: strings(r.new_failures),
    potentially_flaky: strings(r.potentially_flaky),
    ci_not_reproduced: notReproduced,
    inconclusive_reason: typeof r.inconclusive_reason === "string" ? r.inconclusive_reason : "",
    targets_only_skipped: r.targets_only_skipped === true,
  };
}

/** The six-segment stage track on a running investigation. */
export const STAGES = ["Fetch logs", "Analyze", "Write patch", "Validate", "Open PR", "Done"];
const STAGE_INDEX: Record<string, number> = {
  pending: 0,
  fetching_logs: 0,
  analyzing: 1,
  generating_patch: 2,
  retrying: 2,
  validating: 3,
  creating_pr: 4,
  completed: 5,
};

export function stageIndex(status: string | undefined): number {
  return STAGE_INDEX[status ?? "pending"] ?? 0;
}

export const STAGE_NOTE: Record<string, string> = {
  pending: "Queued. A worker picks this up in a moment.",
  fetching_logs: "Downloading the failed run's logs from GitHub Actions.",
  analyzing: "Reading the failure log and the relevant code to find the root cause.",
  generating_patch: "Writing the smallest change that should fix the failure.",
  retrying: "The last attempt didn't pass. Writing a new patch with what it learned.",
  validating:
    "Running the failing tests in an isolated sandbox: first without the patch (they must fail), then with it (they must pass).",
  creating_pr: "The fix passed in the sandbox. Opening a pull request on a new buildfix/ branch.",
};

export const NODE_LABEL: Record<string, string> = {
  fetch_failure_logs: "Fetch logs",
  analyze_logs: "Analyze logs",
  retrieve_repository_context: "Read code",
  identify_root_cause: "Find root cause",
  generate_patch: "Write patch",
  apply_patch: "Apply patch",
  validate_patch: "Run in sandbox",
  evaluate_validation: "Check results",
  retry_patch: "Retry",
  create_pull_request: "Open PR",
  finalize_investigation: "Finish",
};

export function runNumber(inv: Detail): number {
  return inv.run_number ?? 1;
}

export function fixesFor(inv: Detail, run: number) {
  return inv.fixes
    .filter((f) => (f.run_number ?? 1) === run)
    .sort((a, b) => a.attempt_number - b.attempt_number);
}

type Junit = { tests?: number; failures?: number; errors?: number; skipped?: number };

function junitOf(run: SandboxRun | undefined): Junit | null {
  const j = run?.junit;
  return j && typeof j === "object" ? (j as Junit) : null;
}

export type SandboxSide = {
  pass: boolean;
  big: string;
  exit: string;
  tests: string;
  errors: string;
  time: string;
  output: string;
  timedOut: boolean;
};

function side(run: SandboxRun): SandboxSide {
  const j = junitOf(run);
  const total = j?.tests ?? 0;
  const bad = (j?.failures ?? 0) + (j?.errors ?? 0);
  const pass = run.exit_code === 0 && !run.timed_out;
  let big: string;
  if (run.timed_out) big = "Timed out";
  else if (run.status === "error") big = "Sandbox error";
  else if (j && total) big = pass ? `${total - bad} / ${total} passed` : `${bad} / ${total} failed`;
  else big = pass ? "Passed" : "Failed";
  return {
    pass,
    big,
    exit: run.exit_code == null ? "no exit code" : `exit ${run.exit_code}`,
    tests: j ? `${total} test${total === 1 ? "" : "s"}` : "no JUnit report",
    errors: j ? `${j.errors ?? 0} error${(j.errors ?? 0) === 1 ? "" : "s"}` : "",
    time: seconds(run.duration_ms),
    output: run.output_tail || run.error || "",
    timedOut: run.timed_out,
  };
}

function done(run: SandboxRun | undefined): run is SandboxRun {
  return !!run && (run.status === "finished" || run.status === "error");
}

/** Before/after sandbox comparison for the current run's latest attempt. */
export function sandboxProof(inv: Detail) {
  const run = runNumber(inv);
  const runs = inv.sandbox_runs.filter((r) => r.run_number === run);
  if (!runs.length) return null;
  const latestAttempt = Math.max(...runs.map((r) => r.attempt_number));
  const baselines = runs.filter((r) => r.kind === "baseline");
  const baseline = baselines[baselines.length - 1];
  const patched = runs.filter((r) => r.kind === "patched" && r.attempt_number === latestAttempt).pop();
  const command = Array.isArray((patched ?? baseline)?.check_command)
    ? ((patched ?? baseline)!.check_command as string[]).join(" ")
    : "pytest -q";

  const base = done(baseline) ? side(baseline) : null;
  const after = done(patched) ? side(patched) : null;
  const bj = junitOf(baseline);
  const pj = junitOf(patched);
  const left = base
    ? bj?.tests
      ? `Without fix: ${(bj.failures ?? 0) + (bj.errors ?? 0)} of ${bj.tests} tests failed`
      : `Without fix: ${base.pass ? "passed" : "failed"}`
    : "Without fix: running…";
  let right: string;
  if (!after) right = "With fix: running…";
  else if (pj?.tests) {
    const bad = (pj.failures ?? 0) + (pj.errors ?? 0);
    right = after.pass ? `With fix: ${pj.tests - bad} of ${pj.tests} passed` : `With fix: ${bad} of ${pj.tests} still fail`;
  } else right = `With fix: ${after.pass ? "passed" : "still failing"}`;

  const fix = fixesFor(inv, run).find((f) => f.attempt_number === latestAttempt);
  return {
    attempt: latestAttempt,
    fix,
    command,
    verdict: `${left} → ${right}`,
    base,
    after,
    output: after?.output ?? base?.output ?? "",
  };
}

export type Step = { key: string; label: string; reason: string; t: string; kind: "done" | "retry" | "fail" | "active" | "todo" };

const TODO_AFTER = ["fetching_logs", "analyzing", "generating_patch", "validating", "creating_pr", "completed"];

/** Timeline from the persisted status changes, plus the stages still to come. */
export function timeline(inv: Detail): Step[] {
  const history = inv.status_history;
  const first = history[0] ? new Date(history[0].created_at).getTime() : 0;
  const final = isFinal(inv.status);
  const steps: Step[] = history.map((change, i) => {
    const to = change.to_status;
    const last = i === history.length - 1;
    let kind: Step["kind"] = "done";
    if (to === "failed" || to === "unable_to_fix") kind = "fail";
    else if (to === "retrying") kind = "retry";
    else if (to === "pending" && i > 0) kind = "retry";
    else if (last && !final) kind = "active";
    const label = to === "pending" && i > 0 ? "Retried manually" : statusInfo(to).label;
    return {
      key: `${i}-${to}`,
      label,
      reason: change.reason ?? "",
      t: clock(new Date(change.created_at).getTime() - first),
      kind,
    };
  });
  if (!final) {
    const at = TODO_AFTER.indexOf(inv.status === "retrying" ? "generating_patch" : (inv.status ?? "pending"));
    for (const status of TODO_AFTER.slice(at + 1)) {
      steps.push({ key: `todo-${status}`, label: statusInfo(status).label, reason: "", t: "—", kind: "todo" });
    }
  }
  return steps;
}

export const ERROR_LINE = /(^E\s|error|exception|traceback|failed|^FAILED|exit code [1-9])/i;
