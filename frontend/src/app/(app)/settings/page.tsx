"use client";

import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";

import { ConfirmDialog } from "@/components/ConfirmDialog";
import { GitHubLink } from "@/components/ExternalLink";
import { Icon } from "@/components/Icon";
import { OpenAIKeyCard } from "@/components/settings/OpenAIKeyCard";
import { ErrorBanner, LoadingBlock } from "@/components/States";
import type { Schemas } from "@/lib/api/client";
import { day } from "@/lib/format";
import { installError } from "@/lib/installMessages";
import { GITHUB_ORIGIN, githubRepoUrl } from "@/lib/links";
import {
  useAvailableRepositories,
  useConnect,
  useDisconnect,
  useInstallations,
  useMe,
  useRepositories,
  useUpdateMe,
} from "@/lib/queries";
import { ADMIN_ONLY, isOrgAdmin } from "@/lib/roles";

const MANAGE_URL = `${GITHUB_ORIGIN}/settings/installations`;

function Locked({ label, reason }: { label: string; reason: string }) {
  return (
    <span className="bf-btn bf-btn-secondary" aria-disabled="true" tabIndex={0} title={reason} style={{ opacity: 0.55, cursor: "not-allowed" }}>
      <Icon name="lock" size={14} />
      {label}
    </span>
  );
}

function InstallationBlock({
  installation,
  user,
  connectedIds,
}: {
  installation: Schemas["GitHubInstallation"];
  user: Schemas["User"];
  connectedIds: Map<number, Schemas["Repository"]>;
}) {
  // Rights come from the organization that owns this installation, not the user's first org.
  const admin = isOrgAdmin(user, installation.organization);
  const suspended = !!installation.suspended_at;
  const locked = !admin || suspended;
  const lockReason = suspended ? "Installation suspended on GitHub" : ADMIN_ONLY;
  const available = useAvailableRepositories(installation.id, true);
  const connect = useConnect(installation.id);
  const disconnect = useDisconnect();
  const [confirm, setConfirm] = useState<Schemas["Repository"] | null>(null);

  return (
    <>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 12, alignItems: "center", padding: "12px 14px", border: "1px solid var(--hairline)", borderRadius: "var(--radius-md)", marginBottom: 16 }}>
        <span className="bf-avatar">{installation.account_login.charAt(0).toUpperCase()}</span>
        <div style={{ flex: "1 1 200px", minWidth: 0 }}>
          <div style={{ fontWeight: 500 }}>
            {installation.account_login}{" "}
            <span className="bf-cap">· {installation.account_type === "Organization" ? "Organization" : "User account"}</span>
          </div>
          <div className="bf-cap">
            Installation {installation.installation_id} · installed {day(installation.created_at, true)}
          </div>
        </div>
        {suspended ? (
          <span className="bf-badge bf-badge-warning">
            <Icon name="alert" />
            Suspended
          </span>
        ) : null}
        <GitHubLink className="bf-link bf-cap" href={MANAGE_URL}>Manage on GitHub</GitHubLink>
      </div>
      <h3 className="bf-cap" style={{ margin: "0 0 8px", fontSize: 12, letterSpacing: ".02em" }}>
        REPOSITORIES THIS INSTALLATION CAN SEE
      </h3>
      {connect.isError ? <ErrorBanner message={connect.error.message} /> : null}
      {disconnect.isError ? <ErrorBanner message={disconnect.error.message} /> : null}
      {available.isError ? (
        <ErrorBanner message={available.error.message} onRetry={() => void available.refetch()} />
      ) : !available.data ? (
        <LoadingBlock height={64} />
      ) : available.data.length === 0 ? (
        <div className="bf-cap" style={{ padding: "12px 0" }}>
          The App can&apos;t see any repositories yet. Choose repositories in its settings on GitHub.
        </div>
      ) : (
        <div className="bf-list">
          {available.data.map((repo) => {
            const ours = connectedIds.get(repo.github_repository_id);
            const busy = connect.isPending && connect.variables === repo.github_repository_id;
            return (
              <div className="bf-repo" key={repo.github_repository_id}>
                <span className="bf-muted">
                  <Icon name="repo" size={20} />
                </span>
                <div className="bf-repo-main">
                  <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                    <span style={{ fontWeight: 500 }}>{repo.name}</span>
                    {repo.connected ? (
                      <span className="bf-badge bf-badge-success">
                        <Icon name="check" />
                        Connected
                      </span>
                    ) : null}
                  </div>
                  <div className="bf-cap">
                    <GitHubLink className="bf-link" href={githubRepoUrl(repo.full_name)}>{repo.full_name}</GitHubLink> ·{" "}
                    <span className="bf-mono">{repo.default_branch}</span>
                  </div>
                </div>
                {locked ? (
                  <Locked label={repo.connected ? "Disconnect" : "Connect"} reason={lockReason} />
                ) : busy ? (
                  <button className="bf-btn bf-btn-primary" aria-busy="true" disabled type="button">
                    <span className="bf-spin" aria-hidden="true" />
                    Connecting…
                  </button>
                ) : repo.connected ? (
                  <button className="bf-btn bf-btn-ghost" type="button" disabled={!ours} onClick={() => ours && setConfirm(ours)}>
                    Disconnect
                  </button>
                ) : (
                  <button className="bf-btn bf-btn-primary" type="button" disabled={connect.isPending} onClick={() => connect.mutate(repo.github_repository_id)}>
                    Connect
                  </button>
                )}
              </div>
            );
          })}
        </div>
      )}
      {confirm ? (
        <ConfirmDialog
          title={`Disconnect ${confirm.full_name}?`}
          confirmLabel="Disconnect"
          busy={disconnect.isPending}
          onCancel={() => setConfirm(null)}
          onConfirm={() => disconnect.mutate(confirm.id, { onSettled: () => setConfirm(null) })}
        >
          <p className="bf-muted" style={{ margin: 0 }}>
            BuildFix will stop watching this repository&apos;s CI runs. Its past investigations and their pull requests
            stay in your history. You can reconnect at any time.
          </p>
        </ConfirmDialog>
      ) : null}
    </>
  );
}

function AccountCard({ user }: { user: Schemas["User"] }) {
  const update = useUpdateMe();
  const [first, setFirst] = useState(user.first_name ?? "");
  const [last, setLast] = useState(user.last_name ?? "");
  const dirty = first !== (user.first_name ?? "") || last !== (user.last_name ?? "");

  return (
    <section className="bf-card" aria-labelledby="acc-h">
      <div className="bf-card-head">
        <h2 id="acc-h" className="bf-h">Account</h2>
        <span className="bf-cap">Member since {day(user.created_at, true)}</span>
      </div>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          update.mutate({ first_name: first.trim(), last_name: last.trim() });
        }}
      >
        <div style={{ display: "grid", gridTemplateColumns: "repeat(2,minmax(0,1fr))", gap: "16px 20px" }}>
          <label className="bf-field" style={{ gridColumn: "1 / -1", maxWidth: 420 }}>
            <span className="bf-label">Email</span>
            <input className="bf-input" value={user.email} disabled />
            <span className="bf-hint">Your email can&apos;t be changed.</span>
          </label>
          <label className="bf-field">
            <span className="bf-label">First name</span>
            <input className="bf-input" value={first} maxLength={150} placeholder="Optional" onChange={(e) => setFirst(e.target.value)} />
          </label>
          <label className="bf-field">
            <span className="bf-label">Last name</span>
            <input className="bf-input" value={last} maxLength={150} placeholder="Optional" onChange={(e) => setLast(e.target.value)} />
          </label>
        </div>
        <div style={{ display: "flex", justifyContent: "flex-end", alignItems: "center", gap: 12, marginTop: 16 }}>
          {update.isSuccess && !dirty ? <span className="bf-cap" role="status">Saved</span> : null}
          {update.isError ? <span className="bf-error" role="alert">{update.error.message}</span> : null}
          <button className="bf-btn bf-btn-secondary" type="submit" disabled={!dirty || update.isPending} aria-busy={update.isPending}>
            Save changes
          </button>
        </div>
      </form>
      <h3 className="bf-cap" style={{ margin: "20px 0 8px", fontSize: 12, letterSpacing: ".02em" }}>ORGANIZATIONS</h3>
      <div className="bf-list">
        {user.organizations.map((org) => (
          <div className="bf-repo" key={org.id}>
            <div className="bf-repo-main" style={{ fontWeight: 500 }}>{org.name}</div>
            <span className="bf-badge bf-badge-neutral">{org.role}</span>
          </div>
        ))}
      </div>
    </section>
  );
}

function SettingsContent() {
  const params = useSearchParams();
  const me = useMe();
  const installations = useInstallations();
  const repositories = useRepositories();
  const user = me.data;
  if (!user) return <LoadingBlock />;

  // Installs start from the user's first organization where they are an owner or admin.
  const org = user.organizations.find((o) => isOrgAdmin(user, o.id)) ?? user.organizations[0];
  const list = installations.data?.results ?? [];
  const admin = list.length ? list.some((i) => isOrgAdmin(user, i.organization)) : isOrgAdmin(user, org?.id);
  const none = installations.data !== undefined && list.length === 0;
  const anySuspended = list.find((i) => i.suspended_at);
  const justInstalled = params.get("github") === "installed";
  const requested = params.get("github") === "requested";
  const error = installError(params.get("github_error"));
  const connectedCount = repositories.data?.results.length ?? 0;
  const connectedIds = new Map((repositories.data?.results ?? []).map((r) => [r.github_repository_id, r]));
  const installHref = `/api/github/install/${org ? `?organization=${org.id}` : ""}`;

  return (
    <div className="pg-wrap" style={{ maxWidth: 960 }}>
      {error ? (
        <div className="bf-banner bf-banner-danger" role="alert">
          <Icon name="x" size={18} />
          <div>
            <div style={{ fontWeight: 500 }}>GitHub App not installed</div>
            <div className="bf-cap" style={{ color: "var(--ink)" }}>{error}</div>
          </div>
        </div>
      ) : null}
      {requested ? (
        <div className="bf-banner bf-banner-warning" role="status">
          <Icon name="clock" size={18} />
          <div>
            <div style={{ fontWeight: 500 }}>Install requested</div>
            <div className="bf-cap" style={{ color: "var(--ink)" }}>
              A GitHub organization owner has to approve it. Once they do, it shows up here.
            </div>
          </div>
        </div>
      ) : null}
      {admin && list.length > 0 && !anySuspended && (justInstalled || connectedCount === 0) ? (
        <div className="bf-banner bf-banner-success" role="status">
          <Icon name="check" size={18} />
          <div>
            <div style={{ fontWeight: 500 }}>GitHub App installed</div>
            <div className="bf-cap" style={{ color: "var(--ink)" }}>Connect a repository below to start watching its CI.</div>
          </div>
        </div>
      ) : null}
      {anySuspended ? (
        <div className="bf-banner bf-banner-warning" role="status">
          <Icon name="alert" size={18} />
          <div>
            <div style={{ fontWeight: 500 }}>Installation suspended</div>
            <div className="bf-cap" style={{ color: "var(--ink)" }}>
              The {anySuspended.account_login} installation is suspended on GitHub. Connecting repositories is disabled until
              it&apos;s restored there.
            </div>
          </div>
        </div>
      ) : null}
      {!admin ? (
        <div className="bf-banner" style={{ background: "var(--surface-1)", borderColor: "var(--hairline)" }} role="status">
          <Icon name="info" size={18} />
          <div>
            <div style={{ fontWeight: 500 }}>You&apos;re a developer in this organization</div>
            <div className="bf-cap">
              You can see everything here. Installing the GitHub App and connecting or disconnecting repositories is for
              owners and admins.
            </div>
          </div>
        </div>
      ) : null}

      <section className="bf-card" aria-labelledby="gh-h">
        <div className="bf-card-head" style={{ flexWrap: "wrap" }}>
          <div>
            <h2 id="gh-h" className="bf-h">GitHub</h2>
            <p className="bf-cap" style={{ margin: "4px 0 0" }}>BuildFix reads Actions logs and opens pull requests. It never merges.</p>
          </div>
          {none && admin ? (
            <a className="bf-btn bf-btn-primary" href={installHref}>
              Install GitHub App
              <Icon name="external" size={14} />
            </a>
          ) : null}
          {none && !admin ? <Locked label="Install GitHub App" reason="Only owners and admins can install the GitHub App" /> : null}
        </div>
        {installations.isError ? (
          <ErrorBanner message={installations.error.message} onRetry={() => void installations.refetch()} />
        ) : !installations.data ? (
          <LoadingBlock height={80} />
        ) : none ? (
          <div className="bf-empty" style={{ padding: "32px 24px", textAlign: "left", justifyItems: "start" }}>
            <h3 className="bf-h">No installation yet</h3>
            <p className="bf-cap" style={{ margin: 0, maxWidth: 560 }}>
              Install the App on your GitHub account or organization. GitHub will ask you to approve these permissions, then
              send you back here.
            </p>
            <ul className="bf-cap" style={{ margin: "4px 0 0", paddingLeft: 18, color: "var(--ink)", display: "grid", gap: 4 }}>
              <li>Actions: read (to fetch failed run logs)</li>
              <li>Contents: read &amp; write (to push the fix branch)</li>
              <li>Pull requests: read &amp; write (to open the PR)</li>
            </ul>
          </div>
        ) : (
          list.map((installation) => (
            <InstallationBlock key={installation.id} installation={installation} user={user} connectedIds={connectedIds} />
          ))
        )}
      </section>

      {/* Keyed on the saved names so the form resets when they change. */}
      <OpenAIKeyCard user={user} />
      <AccountCard key={`${user.first_name}|${user.last_name}`} user={user} />
    </div>
  );
}

export default function SettingsPage() {
  return (
    <>
      <div className="pg-top">
        <h1 className="bf-title">Settings</h1>
      </div>
      <Suspense>
        <SettingsContent />
      </Suspense>
    </>
  );
}
