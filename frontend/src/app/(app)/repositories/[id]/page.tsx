"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useState } from "react";

import { ConfirmDialog } from "@/components/ConfirmDialog";
import { GitHubLink } from "@/components/ExternalLink";
import { Icon } from "@/components/Icon";
import { InvestigationRow, RowsHeader } from "@/components/InvestigationRows";
import { UpdatedAgo } from "@/components/Live";
import { ErrorBanner, LoadingBlock, NotFound } from "@/components/States";
import { ApiError } from "@/lib/api/client";
import { day } from "@/lib/format";
import { githubRepoUrl } from "@/lib/links";
import { useDisconnect, useInvestigations, useMe, useRepository } from "@/lib/queries";
import { ADMIN_ONLY, isOrgAdmin, orgName } from "@/lib/roles";
import { FILTERS, matchesFilter } from "@/lib/status";
import { useNow } from "@/lib/useNow";

export default function RepositoryPage() {
  const id = Number(useParams<{ id: string }>().id);
  const router = useRouter();
  const me = useMe();
  const repo = useRepository(id);
  const history = useInvestigations({ repository: id, page_size: 100 });
  const disconnect = useDisconnect();
  const now = useNow(30_000); // row ages
  const [filter, setFilter] = useState<string>("all");
  const [confirming, setConfirming] = useState(false);

  if (!Number.isInteger(id) || (repo.error instanceof ApiError && repo.error.status === 404)) {
    return <NotFound what="Repository" />;
  }
  const r = repo.data;
  const rows = (history.data?.results ?? []).filter((row) => matchesFilter(row.status, filter));
  const admin = isOrgAdmin(me.data, r?.organization);

  return (
    <>
      <div className="pg-top">
        <nav className="pg-crumb" aria-label="Breadcrumb">
          <Link href="/repositories">Repositories</Link>
          <span>/</span>
          <span style={{ color: "var(--ink)" }}>{r?.full_name ?? "…"}</span>
        </nav>
        <span style={{ marginLeft: "auto" }}>
          <UpdatedAgo at={history.dataUpdatedAt} />
        </span>
      </div>
      <div className="pg-wrap">
        {repo.isError ? (
          <ErrorBanner message={repo.error.message} onRetry={() => void repo.refetch()} />
        ) : !r ? (
          <LoadingBlock />
        ) : (
          <>
            <header style={{ display: "flex", flexWrap: "wrap", gap: 16, alignItems: "flex-start", justifyContent: "space-between" }}>
              <div style={{ display: "grid", gap: 8 }}>
                <div style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap" }}>
                  <h1 className="bf-title">{r.name}</h1>
                  <span className="bf-badge bf-badge-success">
                    <Icon name="check" />
                    Watching
                  </span>
                </div>
                <div className="bf-cap" style={{ display: "flex", flexWrap: "wrap", gap: "6px 14px", alignItems: "center" }}>
                  <GitHubLink className="bf-link" href={githubRepoUrl(r.full_name)}>
                    {r.full_name}
                    <Icon name="external" size={12} />
                  </GitHubLink>
                  <span>
                    Default branch <span className="bf-chip">{r.default_branch}</span>
                  </span>
                  <span>Connected {day(r.created_at, true)}</span>
                  <span>Organization: {orgName(me.data, r.organization)}</span>
                </div>
              </div>
              {admin ? (
                <button className="bf-btn bf-btn-ghost" style={{ color: "var(--status-danger-fg)" }} type="button" onClick={() => setConfirming(true)}>
                  Disconnect
                </button>
              ) : (
                <span className="bf-btn bf-btn-secondary" aria-disabled="true" tabIndex={0} title={ADMIN_ONLY} style={{ opacity: 0.55, cursor: "not-allowed" }}>
                  <Icon name="lock" size={14} />
                  Disconnect
                </span>
              )}
            </header>
            {disconnect.isError ? <ErrorBanner message={disconnect.error.message} /> : null}
            <section style={{ display: "grid", gap: 12 }}>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 12, alignItems: "center", justifyContent: "space-between" }}>
                <h2 className="bf-h">Investigation history</h2>
                <div className="pg-filter" role="group" aria-label="Filter by status">
                  {FILTERS.map((f) => (
                    <button key={f.key} type="button" aria-pressed={filter === f.key} onClick={() => setFilter(f.key)}>
                      {f.label}
                    </button>
                  ))}
                </div>
              </div>
              <div className="bf-list">
                <RowsHeader />
                {rows.map((row) => (
                  <InvestigationRow key={row.id} row={row} now={now} variant="repository" />
                ))}
                {history.data && rows.length === 0 ? (
                  <div style={{ padding: 32, textAlign: "center" }} className="bf-cap">
                    {filter === "all" ? "No investigations yet. The next failed CI run starts one." : "No investigations with this status."}
                  </div>
                ) : null}
              </div>
            </section>
          </>
        )}
      </div>
      {confirming && r ? (
        <ConfirmDialog
          title={`Disconnect ${r.full_name}?`}
          confirmLabel="Disconnect"
          busy={disconnect.isPending}
          onCancel={() => setConfirming(false)}
          onConfirm={() =>
            disconnect.mutate(r.id, {
              onSuccess: () => router.push("/repositories"),
              onSettled: () => setConfirming(false),
            })
          }
        >
          <p className="bf-muted" style={{ margin: 0 }}>
            BuildFix will stop watching this repository&apos;s CI runs. Its {r.investigation_count} past investigation
            {r.investigation_count === 1 ? "" : "s"} and their pull requests stay in your history. You can reconnect at any
            time from Settings.
          </p>
        </ConfirmDialog>
      ) : null}
    </>
  );
}
