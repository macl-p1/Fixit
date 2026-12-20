import type { Schemas } from "./api/client";

export type InvestigationStatus = Schemas["InvestigationStatusEnum"];
export type StatusKind = "neutral" | "progress" | "warning" | "success" | "danger";

/** One visual system for the 10 statuses (design system: lib/status.ts). */
export const STATUS: Record<InvestigationStatus, { label: string; kind: StatusKind; live: boolean }> =
  {
    pending: { label: "Pending", kind: "neutral", live: false },
    fetching_logs: { label: "Fetching logs", kind: "progress", live: true },
    analyzing: { label: "Analyzing", kind: "progress", live: true },
    generating_patch: { label: "Generating patch", kind: "progress", live: true },
    validating: { label: "Validating", kind: "progress", live: true },
    retrying: { label: "Retrying", kind: "warning", live: true },
    creating_pr: { label: "Creating PR", kind: "progress", live: true },
    completed: { label: "Completed", kind: "success", live: false },
    unable_to_fix: { label: "Unable to fix", kind: "warning", live: false },
    failed: { label: "Failed", kind: "danger", live: false },
  };

export const FINAL: ReadonlySet<string> = new Set(["completed", "unable_to_fix", "failed"]);
export const RETRYABLE: ReadonlySet<string> = new Set(["unable_to_fix", "failed"]);

export function isFinal(status: string | undefined | null): boolean {
  return !!status && FINAL.has(status);
}

export function statusInfo(status: string | undefined | null) {
  return STATUS[(status ?? "pending") as InvestigationStatus] ?? STATUS.pending;
}

/** Status filter groups used on the repository page. */
export const FILTERS = [
  { key: "all", label: "All" },
  { key: "progress", label: "In progress" },
  { key: "completed", label: "Completed" },
  { key: "unable_to_fix", label: "Unable to fix" },
  { key: "failed", label: "Failed" },
] as const;

export function matchesFilter(status: string | undefined, filter: string): boolean {
  if (filter === "all") return true;
  if (filter === "progress") return !isFinal(status);
  return status === filter;
}
