"use client";

import { clock } from "@/lib/format";
import { useNow } from "@/lib/useNow";

/*
 * Ticking text lives in these small leaf components so only they re-render every second,
 * not the whole page (lists, diffs and logs stay untouched between polls).
 */

function secondsSince(at: number, now: number): number {
  return at ? Math.max(0, Math.round((now - at) / 1000)) : 0;
}

/** "● Updated 4s ago" from a query's dataUpdatedAt. */
export function UpdatedAgo({ at, color = "var(--status-success-fg)" }: { at: number; color?: string }) {
  const now = useNow();
  return (
    <span className="bf-cap" style={{ display: "flex", gap: 6, alignItems: "center" }}>
      <span className="bf-live" style={{ color }} />
      {at ? `Updated ${secondsSince(at, now)}s ago` : "Loading…"}
    </span>
  );
}

/** Plain "Updated 4s ago" text (no dot). */
export function SecondsAgo({ at, prefix = "Updated " }: { at: number; prefix?: string }) {
  const now = useNow();
  return <>{`${prefix}${secondsSince(at, now)}s ago`}</>;
}

/** Live elapsed time since an ISO timestamp, as 00:27. */
export function Elapsed({ since }: { since: string }) {
  const now = useNow();
  return <>{clock(now - new Date(since).getTime())}</>;
}
