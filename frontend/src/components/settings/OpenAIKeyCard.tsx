"use client";

import { useState } from "react";

import { ConfirmDialog } from "@/components/ConfirmDialog";
import { Icon } from "@/components/Icon";
import { ErrorBanner, LoadingBlock } from "@/components/States";
import type { Schemas } from "@/lib/api/client";
import { day, dateTime } from "@/lib/format";
import {
  PROVIDERS,
  looksLikeKey,
  looksLikeModelId,
  manageableOrganizations,
  providerLabel,
  scopeLabel,
  type Provider,
} from "@/lib/llmKeys";
import { useCheckLLMKey, useDeleteLLMKey, useLLMKeys, useSaveLLMKey } from "@/lib/queries";

type Scope = Schemas["ScopeEnum"];

/**
 * Bring your own OpenAI key. Write-only: the key is typed here once, sent to the API, and
 * never shown again (the API returns "sk-…" plus the last four characters at most).
 */
export function OpenAIKeyCard({ user }: { user: Schemas["User"] }) {
  const list = useLLMKeys();
  const save = useSaveLLMKey();
  const remove = useDeleteLLMKey();
  const check = useCheckLLMKey();
  const orgs = manageableOrganizations(user);
  const [scope, setScope] = useState<Scope>("personal");
  const [organization, setOrganization] = useState<number | undefined>(orgs[0]?.id);
  const [value, setValue] = useState("");
  const [provider, setProvider] = useState<Provider>("openai");
  const [model, setModel] = useState("");
  const [strongModel, setStrongModel] = useState("");
  const [confirm, setConfirm] = useState<Schemas["LLMKey"] | null>(null);

  const keys = list.data?.keys ?? [];
  const spec = PROVIDERS[provider];
  const hasModel = spec.defaultModel !== "";
  const openrouter = provider === "openrouter";
  const valid = looksLikeKey(value, provider);
  const modelOk = !hasModel || looksLikeModelId(model);
  const strongOk = strongModel.trim() === "" || /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$/.test(strongModel.trim());
  const orgScope = scope === "organization";
  const canSubmit = valid && modelOk && strongOk && !save.isPending && (!orgScope || organization !== undefined);
  const providerName = spec.name;
  const choose = (next: typeof provider) => {
    setProvider(next);
    setModel(PROVIDERS[next].defaultModel);
  };
  const replacing = keys.find((k) =>
    orgScope ? k.scope === "organization" && k.organization?.id === organization : k.scope === "personal",
  );

  return (
    <section className="bf-card" aria-labelledby="ai-h">
      <div className="bf-card-head">
        <h2 id="ai-h" className="bf-h">AI provider key</h2>
        <span className="bf-cap">Optional</span>
      </div>
      <p className="bf-cap" style={{ color: "var(--ink)", margin: "0 0 12px" }}>
        BuildFix uses its own OpenAI key unless you add yours, from <b>OpenAI</b>, <b>OpenRouter</b> (any model
        it offers, free ones included) or <b>NVIDIA</b> (Nemotron 3 Ultra by default). An <b>organization</b> key pays for every
        investigation in that organization; an <b>individual</b> key pays for the investigations you retry
        yourself, and comes first. If a chosen key is rejected, the investigation stops and says so: BuildFix
        never switches to another key. Keys are stored encrypted and are never shown again.
      </p>

      {list.isError ? <ErrorBanner message={`Couldn't load your keys: ${list.error.message}`} onRetry={() => void list.refetch()} /> : null}
      {list.isPending ? <LoadingBlock height={56} /> : null}
      {list.data && !list.data.platform_key_available && keys.length === 0 ? (
        <div className="bf-banner bf-banner-warning" role="status">
          <Icon name="alert" size={18} />
          <div className="bf-cap" style={{ color: "var(--ink)" }}>
            This BuildFix server has no OpenAI key of its own: add one here to run investigations.
          </div>
        </div>
      ) : null}

      {keys.length ? (
        <div className="bf-list" aria-label="Saved keys" style={{ marginBottom: 16 }}>
          {keys.map((k) => (
            <div className="bf-repo" key={k.id} style={{ flexWrap: "wrap", gap: 8 }}>
              <div className="bf-repo-main" style={{ minWidth: 0, flex: "1 1 260px" }}>
                <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                  <span className="bf-chip" data-testid="key-display">{k.display}</span>
                  <span className="bf-badge bf-badge-neutral">{scopeLabel(k)}</span>
                  <span className="bf-badge bf-badge-neutral">{providerLabel(k)}</span>
                </div>
                <div className="bf-cap" style={{ marginTop: 4 }}>
                  Added {day(k.updated_at, true)}
                  {k.created_by ? ` by ${k.created_by}` : ""}
                  {k.last_checked_at ? ` · checked ${dateTime(k.last_checked_at)}` : ""}
                </div>
                {k.last_error ? (
                  <div className="bf-error" role="alert" style={{ marginTop: 4 }}>
                    {k.last_error}
                  </div>
                ) : null}
              </div>
              {k.can_manage ? (
                <div style={{ display: "flex", gap: 8 }}>
                  <button
                    type="button"
                    className="bf-btn bf-btn-secondary"
                    onClick={() => check.mutate(k.id)}
                    disabled={check.isPending}
                    aria-busy={check.isPending && check.variables === k.id}
                  >
                    Check again
                  </button>
                  <button type="button" className="bf-btn bf-btn-secondary" onClick={() => setConfirm(k)}>
                    Remove
                  </button>
                </div>
              ) : (
                <span className="bf-cap">Managed by the organization&apos;s owners and admins</span>
              )}
            </div>
          ))}
        </div>
      ) : null}

      <form
        aria-label="Add an API key"
        onSubmit={(e) => {
          e.preventDefault();
          if (!canSubmit) return;
          save.mutate(
            {
              scope,
              api_key: value.trim(),
              ...(orgScope ? { organization } : {}),
              provider,
              ...(hasModel ? { model: model.trim() } : {}),
              ...(strongModel.trim() ? { strong_model: strongModel.trim() } : {}),
            },
            { onSuccess: () => setValue("") },
          );
        }}
      >
        <fieldset style={{ border: 0, padding: 0, margin: "0 0 12px", display: "flex", gap: 16, flexWrap: "wrap" }}>
          <legend className="bf-label" style={{ marginBottom: 6 }}>Who is this key for?</legend>
          <label style={{ display: "flex", gap: 6, alignItems: "center" }}>
            <input type="radio" name="scope" value="personal" checked={!orgScope} onChange={() => setScope("personal")} />
            Just for me (individual)
          </label>
          <label style={{ display: "flex", gap: 6, alignItems: "center", opacity: orgs.length ? 1 : 0.55 }}>
            <input
              type="radio"
              name="scope"
              value="organization"
              checked={orgScope}
              disabled={!orgs.length}
              onChange={() => setScope("organization")}
            />
            For an organization
          </label>
          {orgScope && orgs.length > 1 ? (
            <select
              className="bf-input"
              aria-label="Organization"
              value={organization}
              onChange={(e) => setOrganization(Number(e.target.value))}
              style={{ maxWidth: 240 }}
            >
              {orgs.map((o) => (
                <option key={o.id} value={o.id}>{o.name}</option>
              ))}
            </select>
          ) : null}
          {orgScope && orgs.length === 1 ? <span className="bf-cap">{orgs[0]?.name}</span> : null}
        </fieldset>
        {!orgs.length ? (
          <p className="bf-hint" style={{ margin: "0 0 12px" }}>
            Only an organization&apos;s owners and admins can set its key.
          </p>
        ) : null}
        <fieldset style={{ border: 0, padding: 0, margin: "0 0 12px", display: "flex", gap: 16, flexWrap: "wrap" }}>
          <legend className="bf-label" style={{ marginBottom: 6 }}>Provider</legend>
          <label style={{ display: "flex", gap: 6, alignItems: "center" }}>
            <input type="radio" name="provider" value="openai" checked={provider === "openai"} onChange={() => choose("openai")} />
            OpenAI
          </label>
          <label style={{ display: "flex", gap: 6, alignItems: "center" }}>
            <input type="radio" name="provider" value="openrouter" checked={openrouter} onChange={() => choose("openrouter")} />
            OpenRouter
          </label>
          <label style={{ display: "flex", gap: 6, alignItems: "center" }}>
            <input type="radio" name="provider" value="nvidia" checked={provider === "nvidia"} onChange={() => choose("nvidia")} />
            NVIDIA
          </label>
        </fieldset>
        {hasModel ? (
          <>
            <label className="bf-field" style={{ maxWidth: 520, marginBottom: 12 }}>
              <span className="bf-label">Model</span>
              <input
                className="bf-input"
                aria-label={`${providerName} model`}
                spellCheck={false}
                value={model}
                onChange={(e) => setModel(e.target.value)}
                aria-invalid={!modelOk}
              />
              <span className="bf-hint">
                {modelOk
                  ? `An ${providerName} model ID. Free tiers are rate-limited, and their providers may keep what you send.`
                  : `That doesn't look like an ${providerName} model ID (like ${spec.defaultModel}).`}
              </span>
            </label>
            <div className="bf-banner bf-banner-warning" role="note" style={{ marginBottom: 12 }}>
              <Icon name="alert" size={18} />
              <div className="bf-cap" style={{ color: "var(--ink)" }}>
                Runs paid by this key send your repository&apos;s code and CI logs to {providerName}
                {openrouter ? " and the model provider it routes to" : ""}. Check {providerName}&apos;s data and privacy
                terms, especially for free tiers.
                {model.trim().endsWith(":free") ? (
                  <>
                    {" "}
                    <b>
                      Free models (:free) may log your prompts, which include your code, and their
                      providers may use them for training.
                    </b>
                  </>
                ) : null}
              </div>
            </div>
          </>
        ) : null}
        <label className="bf-field" style={{ maxWidth: 520, marginBottom: 12 }}>
          <span className="bf-label">Model for diagnosis and patches (optional)</span>
          <input
            className="bf-input"
            aria-label="Model for diagnosis and patches"
            spellCheck={false}
            placeholder={hasModel ? "same as the model above" : "same as BuildFix's model"}
            value={strongModel}
            onChange={(e) => setStrongModel(e.target.value)}
            aria-invalid={!strongOk}
          />
          <span className="bf-hint">
            A stronger model for finding the root cause and writing the fix; the cheaper one does the rest.
          </span>
        </label>
        <label className="bf-field" style={{ maxWidth: 520 }}>
          <span className="bf-label">{replacing ? "Replace the key" : `${providerName} API key`}</span>
          <input
            className="bf-input"
            type="password"
            name="openai-api-key"
            autoComplete="off"
            spellCheck={false}
            placeholder={`${spec.prefix}…`}
            value={value}
            onChange={(e) => setValue(e.target.value)}
            aria-invalid={value !== "" && !valid}
          />
          <span className="bf-hint">
            {value !== "" && !valid
              ? provider === "openai"
                ? "That doesn't look like an OpenAI API key (it starts with sk-, not sk-or-)."
                : `That doesn't look like an ${providerName} API key (it starts with ${spec.prefix}).`
              : `BuildFix checks it with ${providerName} before saving (this costs no tokens).`}
          </span>
        </label>
        <div style={{ display: "flex", justifyContent: "flex-end", alignItems: "center", gap: 12, marginTop: 12 }}>
          {save.isSuccess && value === "" ? <span className="bf-cap" role="status">Key saved</span> : null}
          {save.isError ? <span className="bf-error" role="alert">{save.error.message}</span> : null}
          <button className="bf-btn bf-btn-primary" type="submit" disabled={!canSubmit} aria-busy={save.isPending}>
            {save.isPending ? "Checking…" : replacing ? "Replace key" : "Save key"}
          </button>
        </div>
      </form>

      {confirm ? (
        <ConfirmDialog
          title={`Remove ${confirm.display}?`}
          confirmLabel="Remove key"
          busy={remove.isPending}
          onCancel={() => setConfirm(null)}
          onConfirm={() => remove.mutate(confirm.id, { onSettled: () => setConfirm(null) })}
        >
          {confirm.scope === "organization"
            ? "Investigations in this organization will use BuildFix's key (or an individual key, for retries)."
            : "Your retries will use the organization's key, or BuildFix's."}
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
