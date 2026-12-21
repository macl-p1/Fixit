"use client";

import Link from "next/link";

import { Icon } from "@/components/Icon";
import { ErrorBanner, LoadingBlock } from "@/components/States";
import { RunStatus } from "@/components/StatusBadge";
import { day } from "@/lib/format";
import { useRepositories } from "@/lib/queries";

export default function RepositoriesPage() {
  const repos = useRepositories();
  const rows = repos.data?.results ?? [];

  return (
    <>
      <div className="pg-top">
        <h1 className="bf-title">Repositories</h1>
        <span style={{ marginLeft: "auto", display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
          <Link className="bf-btn bf-btn-primary" href="/settings">
            <Icon name="plus" size={14} />
            Connect repository
          </Link>
        </span>
      </div>
      <div className="pg-wrap">
        <p className="bf-muted" style={{ margin: 0 }}>
          Repositories BuildFix is watching. Each failed GitHub Actions run on one of them starts an investigation.
        </p>
        {repos.isError ? (
          <ErrorBanner message={repos.error.message} onRetry={() => void repos.refetch()} />
        ) : !repos.data ? (
          <LoadingBlock />
        ) : rows.length ? (
          <div className="bf-list">
            {rows.map((repo) => (
              <Link key={repo.id} className="bf-repo" href={`/repositories/${repo.id}`} style={{ color: "inherit", textDecoration: "none" }}>
                <span className="bf-muted">
                  <Icon name="repo" size={20} />
                </span>
                <div className="bf-repo-main">
                  <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                    <span style={{ fontWeight: 600 }}>{repo.name}</span>
                    <span className="bf-badge bf-badge-success">
                      <Icon name="check" />
                      Connected
                    </span>
                  </div>
                  <div className="bf-cap">
                    {repo.full_name} · <span className="bf-mono">{repo.default_branch}</span> · connected {day(repo.created_at)}
                  </div>
                </div>
                <div style={{ display: "grid", gap: 4, justifyItems: "end" }}>
                  <span className="bf-cap">Latest</span>
                  {repo.latest_status ? <RunStatus status={repo.latest_status} fixStatus={repo.latest_fix_status} /> : <span className="bf-muted">—</span>}
                </div>
                <div style={{ display: "grid", gap: 4, justifyItems: "end", minWidth: 110 }}>
                  <span className="bf-cap">Investigations</span>
                  <span style={{ font: "500 20px/1 var(--font-display)" }} className="bf-tnum">
                    {repo.investigation_count}
                  </span>
                </div>
                <span className="bf-muted">
                  <Icon name="arrow" />
                </span>
              </Link>
            ))}
          </div>
        ) : null}
        <div className="bf-empty" style={{ padding: "32px 24px" }}>
          <h3 className="bf-h">{rows.length ? "Watch another repository" : "No repositories connected yet"}</h3>
          <p className="bf-cap" style={{ margin: 0 }}>
            Repositories the GitHub App can see are listed in Settings, each with a Connect button.
          </p>
          <Link className="bf-btn bf-btn-secondary" href="/settings" style={{ marginTop: 6 }}>
            Open Settings
          </Link>
        </div>
        <p className="bf-cap" style={{ margin: 0 }}>
          Repository links open on GitHub. Python repositories only for now.
        </p>
      </div>
    </>
  );
}
