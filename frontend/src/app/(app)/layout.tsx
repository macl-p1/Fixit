"use client";

import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, type ReactNode } from "react";

import { AppShell } from "@/components/AppShell";
import { ApiError } from "@/lib/api/client";
import { useMe } from "@/lib/queries";

function Guard({ children }: { children: ReactNode }) {
  const me = useMe();
  const router = useRouter();
  const pathname = usePathname();
  const search = useSearchParams();
  const signedOut = me.error instanceof ApiError && (me.error.status === 401 || me.error.status === 403);

  useEffect(() => {
    if (signedOut) {
      const here = pathname + (search.size ? `?${search.toString()}` : "");
      router.replace(`/login?next=${encodeURIComponent(here)}`);
    }
  }, [signedOut, pathname, search, router]);

  if (me.data) return <AppShell user={me.data}>{children}</AppShell>;
  if (me.isError && !signedOut) {
    return (
      <div className="pg-wrap" style={{ minHeight: "100vh", placeItems: "center", textAlign: "center" }}>
        <div style={{ display: "grid", gap: 12, justifyItems: "center", maxWidth: 460 }}>
          <h1 className="bf-title">Can&apos;t reach BuildFix</h1>
          <p className="bf-muted" style={{ margin: 0 }}>The API didn&apos;t answer. Check that the backend is running, then try again.</p>
          <button className="bf-btn bf-btn-primary" type="button" onClick={() => void me.refetch()}>
            Try again
          </button>
        </div>
      </div>
    );
  }
  return (
    <div className="pg-wrap" aria-busy="true" style={{ minHeight: "100vh" }}>
      <div className="bf-skel" style={{ height: 24, width: 200 }} />
      <div className="bf-skel" style={{ height: 120 }} />
    </div>
  );
}

export default function AppLayout({ children }: { children: ReactNode }) {
  return (
    <Suspense>
      <Guard>{children}</Guard>
    </Suspense>
  );
}
