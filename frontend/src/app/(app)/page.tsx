"use client";

import Link from "next/link";

import { Icon } from "@/components/Icon";
import { InvestigationRow, RowsHeader } from "@/components/InvestigationRows";
import { SecondsAgo, UpdatedAgo } from "@/components/Live";
import { ErrorBanner, LoadingBlock } from "@/components/States";
import { StatusBadge } from "@/components/StatusBadge";
import { useDashboard, useInstallations } from "@/lib/queries";
import { WaitingRuns } from "@/components/dashboard/WaitingRuns";
import { useNow } from "@/lib/useNow";

function FirstRun({ installed, connected }: { installed: boolean; connected: boolean }) {
  const steps = [
    { title: "Install the GitHub App", sub: "Owners and admins · takes you to GitHub and back", done: installed },
    { title: "Connect a repository", sub: "Pick from the repos the App can see", done: connected },
    { title: "Push code", sub: "We watch the next failed GitHub Actions run", done: false },
  ];
  const nextIndex = steps.findIndex((s) => !s.done);
  return (
    <>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 24, alignItems: "stretch" }}>
        <div
          className="bf-brand-panel bf-brand-panel-fresh"
          style={{ flex: "1 1 380px", padding: 32, display: "flex", flexDirection: "column", justifyContent: "space-between", gap: 48, minHeight: 360 }}
        >
          <span style={{ font: "500 13px/1 var(--font-sans)", opacity: 0.9 }}>Welcome to BuildFix AI</span>
          <div>
            <div style={{ font: "500 40px/1.02 var(--font-display)", letterSpacing: "-1.8px" }}>
              Failed build in,
              <br />
              reviewed-ready fix out.
            </div>
            <p style={{ margin: "12px 0 0", fontSize: 15, lineHeight: 1.5, maxWidth: 420 }}>
              When CI fails on a connected Python repo, BuildFix finds the cause, writes a patch, proves it in a sandbox
              and opens a pull request. It never merges.
            </p>
          </div>
        </div>
        <div style={{ flex: "1 1 440px", display: "grid", gap: 14, alignContent: "center" }}>
          <h2 className="bf-title" style={{ fontSize: 22 }}>Set up BuildFix in three steps</h2>
          <p className="bf-muted" style={{ margin: 0 }}>
            Nothing to investigate yet. Once a connected repository&apos;s CI fails, the investigation appears here by itself.
          </p>
          <ol className="bf-check">
            {steps.map((step, i) => (
              <li key={step.title} data-state={step.done ? "done" : i === nextIndex ? "next" : undefined}>
                <span className="bf-check-num">{step.done ? <Icon name="check" size={13} /> : i + 1}</span>
                <span style={{ flex: 1, display: "grid" }}>
                  <span style={{ fontWeight: 500 }}>{step.title}</span>
                  <span className="bf-cap">{step.sub}</span>
                </span>
                {i === nextIndex && i < 2 ? (
                  <Link className="bf-btn bf-btn-primary" href="/settings">Go to Settings</Link>
                ) : null}
              </li>
            ))}
          </ol>
        </div>
      </div>
      <div className="bf-empty">
        <span className="bf-muted">
          <Icon name="clock" size={22} />
        </span>
        <h3 className="bf-h">No investigations yet</h3>
        <p className="bf-cap" style={{ margin: 0, maxWidth: 420 }}>
          Each failed CI run on a connected repository starts one. This page refreshes every 10 seconds.
        </p>
      </div>
    </>
  );
}

export default function DashboardPage() {
  const dashboard = useDashboard();
  const installations = useInstallations();
  // Row ages only need to move every 30 s; the "updated" labels tick on their own.
  const now = useNow(30_000);
  const d = dashboard.data;
  const byStatus = d?.by_status ?? {};
  const unable = byStatus.unable_to_fix ?? 0;
  const failed = byStatus.failed ?? 0;

  return (
    <>
      <div className="pg-top">
        <h1 className="bf-title">Dashboard</h1>
        <span style={{ marginLeft: "auto", display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
          <UpdatedAgo at={dashboard.dataUpdatedAt} />
        </span>
      </div>
      <div className="pg-wrap">
        {dashboard.isError ? (
          <ErrorBanner message={dashboard.error.message} onRetry={() => void dashboard.refetch()} />
        ) : !d ? (
          <LoadingBlock height={360} />
        ) : null}
        {d && !dashboard.isError ? <WaitingRuns runs={d.waiting_runs ?? []} now={now} /> : null}
        {dashboard.isError || !d ? null : d.total_investigations === 0 ? (
          <FirstRun installed={(installations.data?.results.length ?? 0) > 0} connected={d.connected_repositories > 0} />
        ) : (
          <>
            <div className="app-stats" style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit,minmax(180px,1fr))", gap: 12 }}>
              <div className="bf-card bf-card-tight">
                <div className="bf-cap">Connected repos</div>
                <div className="bf-stat-num"><span key={d.connected_repositories} className="app-update">{d.connected_repositories}</span></div>
              </div>
              <div className="bf-card bf-card-tight">
                <div className="bf-cap">Investigations</div>
                <div className="bf-stat-num"><span key={d.total_investigations} className="app-update">{d.total_investigations}</span></div>
              </div>
              <div className="bf-card bf-card-tight">
                <div className="bf-cap">Full passes</div>
                <div className="bf-stat-num"><span key={d.successful_fixes} className="app-update">{d.successful_fixes}</span></div>
                <div className="bf-stat-sub">
                  {d.pull_requests_created} pull request{d.pull_requests_created === 1 ? "" : "s"} opened
                  {d.fixes_with_preexisting_failures
                    ? ` · ${d.fixes_with_preexisting_failures} more with pre-existing failures`
                    : ""}
                </div>
              </div>
              <div className="bf-card bf-card-tight">
                <div className="bf-cap">Failed</div>
                <div className="bf-stat-num"><span key={d.failed_investigations} className="app-update">{d.failed_investigations}</span></div>
                <div className="bf-stat-sub">
                  {unable} unable to fix · {failed} system error{failed === 1 ? "" : "s"}
                </div>
              </div>
              <div className="bf-card bf-card-tight" style={d.in_progress ? { borderColor: "var(--status-progress-fg)" } : undefined}>
                <div className="bf-cap" style={{ display: "flex", gap: 6, alignItems: "center", color: d.in_progress ? "var(--status-progress-fg)" : undefined }}>
                  {d.in_progress ? <span className="bf-live" /> : null}In progress
                </div>
                <div className="bf-stat-num"><span key={d.in_progress} className="app-update">{d.in_progress}</span></div>
                <div className="bf-stat-sub">
                  <SecondsAgo at={dashboard.dataUpdatedAt} />
                </div>
              </div>
            </div>
            <section style={{ display: "grid", gap: 12 }}>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 12, alignItems: "center", justifyContent: "space-between" }}>
                <h2 className="bf-h">Recent activity</h2>
                <div className="bf-cap" style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
                  By status{" "}
                  {d.successful_fixes ? <StatusBadge status="completed" label={`Full passes ${d.successful_fixes}`} /> : null}
                  {d.fixes_with_preexisting_failures ? (
                    <span className="bf-badge bf-badge-warning">Partial fixes {d.fixes_with_preexisting_failures}</span>
                  ) : null}
                  {d.in_progress ? <StatusBadge status="analyzing" label={`In progress ${d.in_progress}`} /> : null}
                  {unable ? <StatusBadge status="unable_to_fix" label={`Unable to fix ${unable}`} /> : null}
                  {failed ? <StatusBadge status="failed" label={`Failed ${failed}`} /> : null}
                </div>
              </div>
              <div className="bf-list" role="list">
                <RowsHeader />
                {d.recent_activity.map((row) => (
                  <InvestigationRow key={row.id} row={row} now={now} />
                ))}
              </div>
              <p className="bf-cap" style={{ margin: 0 }}>
                Showing the 10 most recent. In-progress investigations are marked with a violet edge and update live.
              </p>
            </section>
          </>
        )}
      </div>
    </>
  );
}
