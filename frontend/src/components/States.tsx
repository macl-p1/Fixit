import Link from "next/link";

export function LoadingBlock({ height = 120 }: { height?: number }) {
  return <div className="bf-skel" style={{ height }} aria-busy="true" aria-label="Loading" />;
}

export function ErrorBanner({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="bf-banner bf-banner-danger" role="alert">
      <div style={{ display: "grid", gap: 6 }}>
        <div style={{ fontWeight: 500 }}>Couldn&apos;t load this</div>
        <div className="bf-cap" style={{ color: "var(--ink)" }}>{message}</div>
        {onRetry ? (
          <div>
            <button className="bf-btn bf-btn-secondary" type="button" onClick={onRetry}>
              Try again
            </button>
          </div>
        ) : null}
      </div>
    </div>
  );
}

/** The wireframe's 404: an investigation you can't access looks the same as a missing one. */
export function NotFound({ what = "Page" }: { what?: string }) {
  return (
    <div className="pg-wrap" style={{ minHeight: 600, placeItems: "center", textAlign: "center" }}>
      <div style={{ display: "grid", gap: 12, justifyItems: "center", maxWidth: 460 }}>
        <span className="bf-cap bf-mono">404</span>
        <h1 className="bf-title">{what} not found</h1>
        <p className="bf-muted" style={{ margin: 0 }}>
          It may have been removed, or it belongs to an organization you&apos;re not part of.
        </p>
        <div style={{ display: "flex", gap: 8, marginTop: 8, flexWrap: "wrap", justifyContent: "center" }}>
          <Link className="bf-btn bf-btn-primary" href="/">
            Back to dashboard
          </Link>
          <Link className="bf-btn bf-btn-secondary" href="/repositories">
            Repositories
          </Link>
        </div>
      </div>
    </div>
  );
}
