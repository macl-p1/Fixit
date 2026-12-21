"use client";

import Link from "next/link";
import { useParams } from "next/navigation";

import { GitHubLink } from "@/components/ExternalLink";
import { Icon } from "@/components/Icon";
import { LogBlock } from "@/components/investigation/CodeBlocks";
import {
  AgentSteps,
  EarlierRuns,
  PatchCard,
  PullRequestCard,
  RootCauseCard,
  SandboxCard,
  Timeline,
} from "@/components/investigation/Sections";
import { Elapsed, SecondsAgo } from "@/components/Live";
import { ErrorBanner, LoadingBlock, NotFound } from "@/components/States";
import { keyUsedText } from "@/lib/llmKeys";
import { ApiError } from "@/lib/api/client";
import { dateTime, duration, shortSha } from "@/lib/format";
import { fixesFor, isAccepted, MAX_ATTEMPTS, STAGE_NOTE, STAGES, stageIndex } from "@/lib/investigation";
import { GITHUB_ORIGIN, githubRepoUrl } from "@/lib/links";
import { useInvestigation, useInvestigationLogs, usePullRequest, useRetry } from "@/lib/queries";
import { isFinal, RETRYABLE, statusInfo } from "@/lib/status";

function RetryButton({ id, primary }: { id: number; primary?: boolean }) {
  const retry = useRetry(id);
  return (
    <button
      className={`bf-btn ${primary ? "bf-btn-primary" : "bf-btn-secondary"}`}
      type="button"
      disabled={retry.isPending}
      aria-busy={retry.isPending}
      onClick={() => retry.mutate()}
      title={retry.isError ? retry.error.message : undefined}
    >
      {retry.isPending ? <span className="bf-spin" aria-hidden="true" /> : <Icon name="retry" size={14} />}
      {primary ? "Retry investigation" : "Retry"}
    </button>
  );
}

export default function InvestigationPage() {
  const id = Number(useParams<{ id: string }>().id);
  const query = useInvestigation(id);
  const inv = query.data;
  const live = !!inv && !isFinal(inv.status);
  const logs = useInvestigationLogs(id, { enabled: !!inv, live });
  const pr = usePullRequest(inv?.pull_request?.id);

  if (!Number.isInteger(id) || (query.error instanceof ApiError && query.error.status === 404)) {
    return <NotFound what="Investigation" />;
  }
  if (query.isError) {
    return (
      <div className="pg-wrap">
        <ErrorBanner message={query.error.message} onRetry={() => void query.refetch()} />
      </div>
    );
  }
  if (!inv) {
    return (
      <div className="pg-wrap">
        <LoadingBlock height={48} />
        <LoadingBlock height={240} />
      </div>
    );
  }

  const status = inv.status ?? "pending";
  const info = statusInfo(status);
  const run = inv.run_number ?? 1;
  const attempts = fixesFor(inv, run).length;
  const started = inv.started_at ?? inv.created_at;
  // Final investigations have a fixed duration; live ones tick in <Elapsed> only.
  const elapsed = inv.completed_at ? new Date(inv.completed_at).getTime() - new Date(started).getTime() : 0;
  const stage = stageIndex(status);
  const passedFix = fixesFor(inv, run).some((f) => isAccepted(f.validation_status));
  const partialFix = fixesFor(inv, run).some((f) => f.validation_status === "passed_with_preexisting_failures");
  const reason = inv.status_reason ?? "";
  const repoUrl = githubRepoUrl(inv.repository.full_name);

  return (
    <>
      <div className="pg-top">
        <nav className="pg-crumb" aria-label="Breadcrumb">
          <Link href="/repositories">Repositories</Link>
          <span>/</span>
          <Link href={`/repositories/${inv.repository.id}`}>{inv.repository.full_name}</Link>
          <span>/</span>
          <span style={{ color: "var(--ink)" }}>Investigation #{inv.id}</span>
        </nav>
        {live ? (
          <span className="bf-cap" style={{ marginLeft: "auto", display: "flex", gap: 6, alignItems: "center", color: "var(--status-progress-fg)" }}>
            <span className="bf-live" />
            Live · <SecondsAgo at={query.dataUpdatedAt} prefix="updated " />
          </span>
        ) : (
          <span className="bf-cap" style={{ marginLeft: "auto" }}>Finished in {duration(elapsed)}</span>
        )}
      </div>
      <div className="pg-wrap">
        <header style={{ display: "flex", flexWrap: "wrap", gap: 16, alignItems: "flex-start", justifyContent: "space-between" }}>
          <div style={{ display: "grid", gap: 10, minWidth: 0, flex: "1 1 280px" }}>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 12, alignItems: "center" }}>
              <h1 className="bf-title">Investigation #{inv.id}</h1>
              <span key={status} className={`bf-badge bf-badge-${info.kind} app-update`} role="status">
                {info.live ? <span className="bf-live" /> : null}
                {status === "completed" ? <Icon name="check" /> : null}
                {status === "unable_to_fix" ? <Icon name="alert" /> : null}
                {status === "failed" ? <Icon name="x" /> : null}
                {info.label}
              </span>
              {run > 1 ? (
                <span className="bf-badge bf-badge-neutral">
                  <Icon name="retry" />
                  Run {run}
                </span>
              ) : null}
            </div>
            <div className="bf-cap" style={{ display: "flex", flexWrap: "wrap", gap: "6px 14px", alignItems: "center" }}>
              <span style={{ color: "var(--ink)" }}>{inv.repository.full_name}</span>
              <span>Workflow {inv.workflow_name || "—"}</span>
              <span className="bf-chip">{inv.branch}</span>
              <span className="bf-chip">{shortSha(inv.commit_sha)}</span>
              <span>Run {inv.workflow_run_id}</span>
              <span>Started {dateTime(started)}</span>
              <span>Attempts {attempts}</span>
              {keyUsedText(inv.llm_key) ? <span>Paid with {keyUsedText(inv.llm_key)}</span> : null}
            </div>
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
            <GitHubLink className="bf-btn bf-btn-secondary" href={inv.run_url}>
              View run on GitHub
              <Icon name="external" size={14} />
            </GitHubLink>
            {RETRYABLE.has(status) ? <RetryButton id={inv.id} /> : null}
          </div>
        </header>

        <div className="pg-cols">
          <div className="pg-left">
            {live ? (
              <section className="bf-card" style={{ borderColor: "var(--status-progress-fg)" }} aria-label="Live progress">
                <div className="bf-card-head" style={{ marginBottom: 14 }}>
                  <div>
                    <div className="bf-cap" style={{ color: "var(--status-progress-fg)", display: "flex", gap: 6, alignItems: "center" }}>
                      <span className="bf-live" />
                      Working on it
                    </div>
                    <h2 className="bf-h" style={{ fontSize: 20, marginTop: 6 }}>
                      {info.label}
                      {stage >= 2 ? ` · attempt ${Math.max(1, (inv.retry_count ?? 0) + 1)} of ${MAX_ATTEMPTS}` : ""}
                    </h2>
                  </div>
                  <span className="bf-cap bf-tnum" style={{ fontSize: 20, color: "var(--ink)" }}>
                    <Elapsed since={started} />
                  </span>
                </div>
                <div className="pg-track" aria-hidden="true">
                  {STAGES.map((label, i) => (
                    <div key={label} style={{ display: "grid", gap: 6 }}>
                      <div className={`pg-seg${i < stage ? " pg-seg-done" : i === stage ? " pg-seg-active" : ""}`} />
                      <span className="bf-cap" style={{ fontSize: 12 }}>{label}</span>
                    </div>
                  ))}
                </div>
                <p className="bf-cap" style={{ margin: "14px 0 0" }}>{STAGE_NOTE[status] ?? ""}</p>
              </section>
            ) : null}

            {status === "unable_to_fix" ? (
              <section className="bf-banner bf-banner-warning" style={{ padding: 20 }} role="status">
                <Icon name="alert" size={18} />
                <div style={{ display: "grid", gap: 8, flex: 1 }}>
                  <div style={{ fontWeight: 600, fontSize: 15 }}>Unable to fix</div>
                  {reason ? <p className="bf-plain">{reason}</p> : null}
                  <p className="bf-cap" style={{ margin: 0, color: "var(--ink)" }}>
                    BuildFix opened no pull request and changed nothing in your repository.
                  </p>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center", marginTop: 4 }}>
                    <RetryButton id={inv.id} primary />
                    <span className="bf-cap">Starts a new run; these attempts stay visible.</span>
                  </div>
                </div>
              </section>
            ) : null}

            {status === "failed" ? (
              <section className="bf-banner bf-banner-danger" style={{ padding: 20 }} role="alert">
                <Icon name="x" size={18} />
                <div style={{ display: "grid", gap: 8, flex: 1 }}>
                  <div style={{ fontWeight: 600, fontSize: 15 }}>Failed: system error</div>
                  {reason ? (
                    <p className="bf-plain bf-mono" style={{ fontSize: 13, fontWeight: 400 }}>{reason}</p>
                  ) : null}
                  <p className="bf-cap" style={{ margin: 0, color: "var(--ink)" }}>
                    {passedFix
                      ? "The fix was validated, but the pull request couldn't be opened. Fix the cause above, then retry."
                      : "BuildFix opened no pull request and changed nothing in your repository."}
                  </p>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginTop: 4 }}>
                    <RetryButton id={inv.id} primary />
                    {/permission/i.test(reason) ? (
                      <GitHubLink className="bf-btn bf-btn-secondary" href={`${GITHUB_ORIGIN}/settings/installations`}>
                        App permissions on GitHub
                        <Icon name="external" size={14} />
                      </GitHubLink>
                    ) : null}
                  </div>
                </div>
              </section>
            ) : null}

            {run > 1 ? (
              <div className="bf-banner" style={{ background: "var(--surface-1)", borderColor: "var(--hairline)" }} role="status">
                <Icon name="info" size={18} />
                <div>
                  <div style={{ fontWeight: 500 }}>This is run {run}, started by a manual retry.</div>
                  <div className="bf-cap">Earlier runs&apos; attempts are kept below.</div>
                </div>
              </div>
            ) : null}

            {inv.pull_request ? (
              <PullRequestCard
                pr={inv.pull_request}
                base={pr.data?.base_branch ?? inv.branch}
                head={pr.data?.branch_name}
                partial={partialFix}
              />
            ) : null}
            <SandboxCard inv={inv} />
            <PatchCard inv={inv} />
            <RootCauseCard inv={inv} />
            <EarlierRuns inv={inv} />
            {logs.data ? <LogBlock log={logs.data.failure_logs ?? ""} /> : <LoadingBlock height={120} />}
          </div>

          <div className="pg-right">
            <Timeline inv={inv} live={live} />
            <section className="bf-card" aria-label="Details">
              <h2 className="bf-h" style={{ marginBottom: 14 }}>Details</h2>
              <dl className="pg-dl">
                <dt>Repository</dt>
                <dd>
                  <GitHubLink className="bf-link" href={repoUrl}>{inv.repository.full_name}</GitHubLink>
                </dd>
                <dt>Workflow</dt>
                <dd>{inv.workflow_name || "—"}</dd>
                <dt>Branch</dt>
                <dd className="bf-mono">{inv.branch}</dd>
                <dt>Commit</dt>
                <dd>
                  <GitHubLink className="bf-link bf-mono" href={`${repoUrl}/commit/${encodeURIComponent(inv.commit_sha)}`}>
                    {shortSha(inv.commit_sha)}
                  </GitHubLink>
                </dd>
                <dt>Run</dt>
                <dd>
                  <GitHubLink className="bf-link" href={inv.run_url}>{String(inv.workflow_run_id)}</GitHubLink>
                </dd>
                <dt>Started</dt>
                <dd>{dateTime(started)}</dd>
                <dt>Completed</dt>
                <dd>{dateTime(inv.completed_at)}</dd>
                <dt>Duration</dt>
                <dd>
                  {live ? (
                    <>
                      running · <Elapsed since={started} />
                    </>
                  ) : (
                    duration(elapsed)
                  )}
                </dd>
                <dt>Retries</dt>
                <dd>
                  {inv.retry_count ?? 0}
                  {attempts > 1 ? ` (${attempts} attempts used)` : ""}
                </dd>
              </dl>
            </section>
            <AgentSteps executions={logs.data?.executions ?? []} />
          </div>
        </div>
      </div>
    </>
  );
}
