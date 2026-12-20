import type { Schemas } from "./api/client";

const ADMIN = new Set(["owner", "admin"]);

/** UI hint only: the API enforces the same rule. */
export function isOrgAdmin(user: Schemas["User"] | undefined, organizationId: number | undefined): boolean {
  if (!user || organizationId === undefined) return false;
  const membership = user.organizations.find((o) => o.id === organizationId);
  return !!membership && ADMIN.has(membership.role ?? "");
}

export function orgName(user: Schemas["User"] | undefined, organizationId: number | undefined): string {
  return user?.organizations.find((o) => o.id === organizationId)?.name ?? "—";
}

export const ADMIN_ONLY = "Only owners and admins can connect or disconnect repositories";
