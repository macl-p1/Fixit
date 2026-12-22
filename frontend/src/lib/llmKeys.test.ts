import { describe, expect, it } from "vitest";

import type { Schemas } from "./api/client";
import { keyUsedText, looksLikeKey, looksLikeOpenAIKey, manageableOrganizations, scopeLabel } from "./llmKeys";

describe("looksLikeOpenAIKey", () => {
  it("accepts OpenAI-shaped keys, trimmed", () => {
    expect(looksLikeOpenAIKey("sk-proj-" + "a".repeat(40))).toBe(true);
    expect(looksLikeOpenAIKey("  sk-" + "B9_-".repeat(6) + "  ")).toBe(true);
  });

  it("refuses anything else", () => {
    for (const bad of ["", "sk-short", "pk-" + "a".repeat(40), "sk-" + "a".repeat(30) + " x", "sk-" + "$".repeat(30)]) {
      expect(looksLikeOpenAIKey(bad)).toBe(false);
    }
  });
});

describe("keyUsedText", () => {
  it("names who paid, never a key", () => {
    expect(keyUsedText(undefined)).toBe("");
    expect(keyUsedText({ kind: "", name: "", user: "" })).toBe("");
    expect(keyUsedText({ kind: "platform", name: "BuildFix's key", user: "" })).toBe("BuildFix's OpenAI key");
    expect(keyUsedText({ kind: "organization", name: "Organization key", user: "" })).toBe(
      "the organization's API key",
    );
    expect(keyUsedText({ kind: "personal", name: "Individual key", user: "ana@example.com" })).toBe(
      "ana@example.com's API key",
    );
  });
});

describe("manageableOrganizations", () => {
  it("keeps only orgs where the user is an owner or admin", () => {
    const user = {
      organizations: [
        { id: 1, name: "Mine", role: "owner" },
        { id: 2, name: "Team", role: "developer" },
        { id: 3, name: "Ops", role: "admin" },
      ],
    } as Schemas["User"];
    expect(manageableOrganizations(user).map((o) => o.id)).toEqual([1, 3]);
    expect(manageableOrganizations(undefined)).toEqual([]);
  });
});

describe("scopeLabel", () => {
  it("labels both scopes", () => {
    const base = { display: "sk-…abcd" } as Schemas["LLMKey"];
    expect(scopeLabel({ ...base, scope: "personal", organization: null })).toBe("Individual");
    expect(scopeLabel({ ...base, scope: "organization", organization: { id: 1, name: "Acme" } })).toBe(
      "Organization · Acme",
    );
  });
});


describe("looksLikeKey", () => {
  it("checks the shape for the chosen provider", () => {
    const openai = "sk-proj-" + "Zz9".repeat(15);
    const openrouter = "sk-or-v1-" + "ab12".repeat(16);
    expect(looksLikeKey(openai, "openai")).toBe(true);
    expect(looksLikeKey(openrouter, "openai")).toBe(false);
    expect(looksLikeKey(openrouter, "openrouter")).toBe(true);
    expect(looksLikeKey(openai, "openrouter")).toBe(false);
    const nvidia = "nvapi-" + "Ab3_".repeat(16);
    expect(looksLikeKey(nvidia, "nvidia")).toBe(true);
    expect(looksLikeKey(nvidia, "openai")).toBe(false);
    expect(looksLikeKey(openai, "nvidia")).toBe(false);
  });
});
