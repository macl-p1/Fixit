import type { Schemas } from "./api/client";

/** Same shape the API accepts (it checks again, then asks OpenAI). Trimmed first. */
export function looksLikeOpenAIKey(value: string): boolean {
  return /^sk-[A-Za-z0-9_-]{20,200}$/.test(value.trim());
}

/** Which key paid for an investigation's current run, as plain text ("" = not run yet). */
export function keyUsedText(used: Schemas["LLMKeyUsed"] | undefined): string {
  if (!used || !used.kind) return "";
  if (used.kind === "platform") return "BuildFix's OpenAI key";
  if (used.kind === "organization") return "the organization's OpenAI key";
  return used.user ? `${used.user}'s OpenAI key` : "an individual OpenAI key";
}

/** Organizations where this user may set the organization key (UI hint; the API decides). */
export function manageableOrganizations(user: Schemas["User"] | undefined): Schemas["Membership"][] {
  return (user?.organizations ?? []).filter((o) => o.role === "owner" || o.role === "admin");
}

export function scopeLabel(key: Schemas["LLMKey"]): string {
  return key.scope === "personal" ? "Individual" : `Organization · ${key.organization?.name ?? "—"}`;
}
