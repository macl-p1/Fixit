import type { Schemas } from "./api/client";

export type Provider = Schemas["ProviderEnum"];

/** The model an OpenRouter key uses unless another is chosen (the API's default). */
export const DEFAULT_OPENROUTER_MODEL = "z-ai/glm-5.3:free";

/** Per provider: display name, key prefix, and default model ("" = BuildFix's OpenAI model). */
export const PROVIDERS: Record<Provider, { name: string; prefix: string; defaultModel: string }> = {
  openai: { name: "OpenAI", prefix: "sk-", defaultModel: "" },
  openrouter: { name: "OpenRouter", prefix: "sk-or-", defaultModel: DEFAULT_OPENROUTER_MODEL },
  nvidia: { name: "NVIDIA", prefix: "nvapi-", defaultModel: "nvidia/nemotron-3-ultra-550b-a55b" },
};

/** Same shape the API accepts (it checks again, then asks OpenAI). Trimmed first. */
export function looksLikeOpenAIKey(value: string): boolean {
  return /^sk-[A-Za-z0-9_-]{20,200}$/.test(value.trim());
}

/** The key shape for the chosen provider: OpenRouter keys start with sk-or-, OpenAI's don't. */
export function looksLikeKey(value: string, provider: Provider): boolean {
  const v = value.trim();
  if (provider === "nvidia") return /^nvapi-[A-Za-z0-9_-]{20,200}$/.test(v);
  if (!looksLikeOpenAIKey(v)) return false;
  return provider === "openrouter" ? v.startsWith("sk-or-") : !v.startsWith("sk-or-");
}

/** "author/model[:variant]", e.g. z-ai/glm-5.3:free (the API checks again). */
export function looksLikeModelId(value: string): boolean {
  return /^[a-z0-9][a-z0-9._-]{0,60}\/[A-Za-z0-9][A-Za-z0-9._-]{0,100}(?::[a-z0-9-]{1,30})?$/.test(value.trim());
}

export function providerLabel(key: Schemas["LLMKey"]): string {
  const p = PROVIDERS[key.provider] ?? PROVIDERS.openai;
  const base = p.defaultModel ? `${p.name} · ${key.model || p.defaultModel}` : p.name;
  return key.strong_model ? `${base} (+ ${key.strong_model} for fixes)` : base;
}

/** Which key paid for an investigation's current run, as plain text ("" = not run yet). */
export function keyUsedText(used: Schemas["LLMKeyUsed"] | undefined): string {
  if (!used || !used.kind) return "";
  if (used.kind === "platform") return "BuildFix's OpenAI key";
  if (used.kind === "organization") return "the organization's API key";
  return used.user ? `${used.user}'s API key` : "an individual API key";
}

/** Organizations where this user may set the organization key (UI hint; the API decides). */
export function manageableOrganizations(user: Schemas["User"] | undefined): Schemas["Membership"][] {
  return (user?.organizations ?? []).filter((o) => o.role === "owner" || o.role === "admin");
}

export function scopeLabel(key: Schemas["LLMKey"]): string {
  return key.scope === "personal" ? "Individual" : `Organization · ${key.organization?.name ?? "—"}`;
}
