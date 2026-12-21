"use client";

import Link from "next/link";

import type { Schemas } from "@/lib/api/client";
import { ago, shortSha } from "@/lib/format";
import { isFinal } from "@/lib/status";

import { Icon } from "./Icon";
import { RunStatus } from "./StatusBadge";

type Row = Schemas["InvestigationList"];

export function RowsHeader() {
  return (
    <div className="bf-row bf-cap app-rows-head" style={{ fontSize: 12, paddingTop: 10, paddingBottom: 10 }}>
      <span>Status</span>
      <span>Repository · branch · commit</span>
      <span className="bf-hide-sm">Error</span>
      <span className="bf-hide-sm">Age</span>
      <span className="bf-hide-sm">PR</span>
      <span />
    </div>
  );
}

/** Dashboard rows (repository name on top) or repository-page rows ("#id · workflow"). */
export function InvestigationRow({ row, now, variant = "dashboard" }: { row: Row; now: number; variant?: "dashboard" | "repository" }) {
  const live = !isFinal(row.status);
  return (
    <Link className={live ? "bf-row bf-row-live" : "bf-row"} href={`/investigations/${row.id}`}>
      <RunStatus status={row.status} fixStatus={row.fix_status} />
      <div style={{ minWidth: 0 }}>
        {variant === "dashboard" ? (
          <>
            <div className="bf-ellipsis" style={{ fontWeight: 500 }}>{row.repository.full_name}</div>
            <div className="bf-cap bf-ellipsis">
              {row.workflow_name || "Workflow"} · <span className="bf-mono">{row.branch}</span> ·{" "}
              <span className="bf-mono">{shortSha(row.commit_sha)}</span>
            </div>
          </>
        ) : (
          <>
            <div className="bf-ellipsis" style={{ fontWeight: 500 }}>
              #{row.id} · {row.workflow_name || "Workflow"}
            </div>
            <div className="bf-cap bf-ellipsis">
              <span className="bf-mono">{row.branch}</span> · <span className="bf-mono">{shortSha(row.commit_sha)}</span>
            </div>
          </>
        )}
      </div>
      <div className="bf-hide-sm bf-ellipsis bf-mono" style={{ color: "var(--ink)" }}>
        {row.error_type || <span className="bf-muted">—</span>}
      </div>
      <div className="bf-hide-sm bf-cap">{ago(row.created_at, now)}</div>
      <div className="bf-hide-sm">
        {row.pull_request ? (
          <span className="bf-link bf-mono">#{row.pull_request.number}</span>
        ) : (
          <span className="bf-muted">—</span>
        )}
      </div>
      <div className="bf-hide-sm" style={{ textAlign: "right", color: "var(--ink-muted)" }}>
        <Icon name="arrow" size={15} />
      </div>
    </Link>
  );
}
