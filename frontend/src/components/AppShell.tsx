"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useRef, useState, type ReactNode } from "react";

import type { Schemas } from "@/lib/api/client";
import { useLogout } from "@/lib/queries";
import { useTheme } from "@/lib/theme";

import { Icon, type IconName } from "./Icon";

const NAV: { href: string; label: string; icon: IconName }[] = [
  { href: "/", label: "Dashboard", icon: "dashboard" },
  { href: "/repositories", label: "Repositories", icon: "repo" },
  { href: "/settings", label: "Settings", icon: "settings" },
];

function isCurrent(pathname: string, href: string): boolean {
  if (href === "/") return pathname === "/" || pathname.startsWith("/investigations");
  return pathname === href || pathname.startsWith(`${href}/`);
}

function NavLinks({ pathname, onNavigate }: { pathname: string; onNavigate?: () => void }) {
  return (
    <>
      {NAV.map((item) => (
        <Link
          key={item.href}
          className="bf-nav-item"
          href={item.href}
          aria-current={isCurrent(pathname, item.href) ? "page" : undefined}
          onClick={onNavigate}
        >
          <Icon name={item.icon} />
          <span className="bf-nav-label">{item.label}</span>
        </Link>
      ))}
    </>
  );
}

/** The wireframes' shell: 232px sidebar, 64px rail at 1024, a top bar below 640. */
export function AppShell({ user, children }: { user: Schemas["User"]; children: ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const logout = useLogout();
  const { theme, toggle } = useTheme();
  const [menuOpen, setMenuOpen] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);

  const org = user.organizations[0];
  const initial = (user.first_name || user.email).charAt(0).toUpperCase();

  useEffect(() => {
    if (!menuOpen) return;
    const close = (event: MouseEvent | KeyboardEvent) => {
      if (event instanceof KeyboardEvent ? event.key === "Escape" : !menuRef.current?.contains(event.target as Node)) {
        setMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", close);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", close);
    };
  }, [menuOpen]);

  async function signOut() {
    await logout.mutateAsync().catch(() => undefined);
    router.replace("/login");
  }

  return (
    <div className="pg-shell">
      <aside className="pg-side" aria-label="Main navigation">
        <div className="bf-logo">
          <span className="bf-mark">
            <Icon name="bolt" size={13} />
          </span>
          <span>BuildFix AI</span>
        </div>
        <nav style={{ display: "grid", gap: 4 }}>
          <NavLinks pathname={pathname} />
        </nav>
        <div ref={menuRef} style={{ position: "relative", marginTop: "auto" }}>
          {menuOpen ? (
            <div className="app-menu" role="menu">
              <button role="menuitem" type="button" onClick={toggle}>
                <Icon name="moon" size={14} />
                {theme === "dark" ? "Light theme" : "Dark theme"}
              </button>
              <button role="menuitem" type="button" onClick={signOut}>
                <Icon name="logout" size={14} />
                Sign out
              </button>
            </div>
          ) : null}
          <button
            className="bf-user"
            type="button"
            style={{ background: "transparent", color: "inherit", textAlign: "left", cursor: "pointer", font: "inherit", width: "100%" }}
            aria-label={`Account menu: ${user.email}`}
            aria-haspopup="menu"
            aria-expanded={menuOpen}
            onClick={() => setMenuOpen((open) => !open)}
          >
            <span className="bf-avatar">{initial}</span>
            <span className="bf-user-text" style={{ minWidth: 0, display: "grid" }}>
              <span className="bf-ellipsis" style={{ fontWeight: 500, fontSize: 13 }}>
                {user.email}
              </span>
              <span className="bf-ellipsis bf-cap" style={{ fontSize: 12 }}>
                {org ? `${org.name.replace(/organization$/, "org")} · ${org.role ?? "member"}` : "No organization"}
              </span>
            </span>
          </button>
        </div>
      </aside>
      <main className="pg-main">
        <div className="pg-mbar" style={{ alignItems: "center", gap: 10, padding: "10px 16px", borderBottom: "1px solid var(--hairline)" }}>
          <span className="bf-mark">
            <Icon name="bolt" size={13} />
          </span>
          <span style={{ font: "500 15px/1 var(--font-display)" }}>BuildFix AI</span>
          <button
            className="bf-btn bf-btn-ghost bf-btn-icon"
            style={{ marginLeft: "auto" }}
            aria-label={mobileOpen ? "Close menu" : "Open menu"}
            aria-expanded={mobileOpen}
            type="button"
            onClick={() => setMobileOpen((open) => !open)}
          >
            <Icon name="menu" />
          </button>
        </div>
        {mobileOpen ? (
          <nav className="app-mnav" aria-label="Main navigation">
            <NavLinks pathname={pathname} onNavigate={() => setMobileOpen(false)} />
            <button className="bf-nav-item" type="button" onClick={toggle} style={{ background: "transparent", border: 0, font: "inherit", textAlign: "left", cursor: "pointer" }}>
              <Icon name="moon" />
              <span className="bf-nav-label">{theme === "dark" ? "Light theme" : "Dark theme"}</span>
            </button>
            <button className="bf-nav-item" type="button" onClick={signOut} style={{ background: "transparent", border: 0, font: "inherit", textAlign: "left", cursor: "pointer" }}>
              <Icon name="logout" />
              <span className="bf-nav-label">Sign out</span>
            </button>
          </nav>
        ) : null}
        {children}
      </main>
    </div>
  );
}
