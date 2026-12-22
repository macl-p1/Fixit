"use client";

import { useState } from "react";

import type { Schemas } from "@/lib/api/client";
import {
  fixesFor,
  isAccepted,
  MAX_ATTEMPTS,
  NODE_LABEL,
  readReport,
  sandboxProof,
  timeline,
  VALIDATION,
} from "@/lib/investigation";

import { GitHubLink } from "../ExternalLink";
import { Icon } from "../Icon";
import { CopyButton, DiffView } from "./CodeBlocks";

type Detail = Schemas["InvestigationDetail"];

export function PullRequestCard({
  pr,
  base,
  head,
  partial = false,
}: {
  pr: Schemas["PullRequestRef"];
  base: string;
  head?: string;
  partial?: boolean;
}) {
  return (
    <section className="bf-pr" aria-label="Pull request">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
        <div style={{ display: "flex", gap: 10, alignItems: "center" }}>
          <span style={{ color: "var(--status-success-fg)" }}>
            <Icon name="pr" size={22} />
          </span>
          <div>
            <h2 className="bf-h" style={{ fontSize: 18 }}>
              {partial ? "Fix ready for review · pre-existing failures remain" : "Validated fix ready for review"}
            </h2>
            <div className="bf-cap">
              Pull request #{pr.number}
              {head ? (
                <>
                  {" · "}
                  <span className="bf-mono">{head}</span> → <span className="bf-mono">{base}</span>
                </>
              ) : null}
            </div>
          </div>
        </div>
        <span className={`bf-badge ${pr.status === "closed" ? "bf-badge-neutral" : "bf-badge-success"}`}>
          {pr.status === "merged" ? "Merged" : pr.status === "closed" ? "Closed" : "Open"}
        </span>
      </div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 12, alignItems: "center" }}>
        <GitHubLink className="bf-btn bf-btn-primary bf-btn-lg" href={pr.url}>
          <Icon name="pr" />
          Review PR #{pr.number} on GitHub
          <Icon name="external" size={14} />
        </GitHubLink>
        <span className="bf-cap" style={{ display: "flex", gap: 6, alignItems: "center" }}>
          <Icon name="info" size={14} />
          BuildFix never merges: review and merge it yourself.
        </span>
      </div>
      {partial ? (
        <p className="bf-cap" style={{ margin: 0, color: "var(--status-warning-fg)" }}>
          This PR fixes the targeted CI failures, but tests that already failed without it still fail, so its CI
          checks may remain red.
        </p>
      ) : null}
    </section>
  );
}

function TestList({ title, names, note }: { title: string; names: string[]; note?: string }) {
  if (!names.length) return null;
  return (
    <div style={{ display: "grid", gap: 4 }}>
      <div className="bf-cap" style={{ color: "var(--ink)", fontWeight: 500 }}>
        {title} ({names.length})
      </div>
      {note ? <div className="bf-cap">{note}</div> : null}
      <ul style={{ margin: 0, paddingLeft: 18, display: "grid", gap: 2 }}>
        {names.slice(0, 50).map((n) => (
          <li key={n} className="bf-mono" style={{ fontSize: 12, overflowWrap: "anywhere" }}>
            {n}
          </li>
        ))}
        {names.length > 50 ? <li className="bf-cap">…and {names.length - 50} more</li> : null}
      </ul>
    </div>
  );
}

/** Test-by-test comparison behind a fix's validation status. */
export function TestDiff({ status, report }: { status: string; report: unknown }) {
  const r = readReport(report);
  if (!r) return null;
  // audit_2 M1 (a): every fixed target only reached its skip, so nothing was seen to pass.
  const v = r.targets_only_skipped
    ? { cls: "bf-badge bf-badge-warning", label: "Accepted · targets skipped, not verified" }
    : (VALIDATION[status] ?? VALIDATION.pending!);
  return (
    <div style={{ display: "grid", gap: 12, marginTop: 14 }} aria-label="Test results">
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        <span className="bf-cap">Test results</span>
        <span className={v.cls}>{v.label}</span>
      </div>
      {r.inconclusive_reason ? <p className="bf-cap" style={{ margin: 0 }}>{r.inconclusive_reason}</p> : null}
      {r.targets_only_skipped ? (
        <p className="bf-cap" style={{ margin: 0 }}>
          No target test was seen to pass: every one ends skipped by the project&apos;s own conditions with the fix. Treat this fix as unverified and check each skip reason.
        </p>
      ) : null}
      <TestList
        title="Fix changes the failing test itself"
        names={r.target_tests_changed}
        note="The tests pass, but the fix edits the test it makes pass. Check whether the test was really wrong or whether the fix just makes it agree with the bug."
      />
      <TestList title="Target failures fixed" names={r.targets_fixed} />
      <TestList
        title="Failures the fix leaves as they were"
        names={r.targets_not_fixed}
        note="CI reported these and the diagnosis named them, but they fail exactly as before and the fix doesn't touch them. They likely need an environment change."
      />
      <TestList
        title="Pre-existing failures remaining"
        names={r.preexisting_failures}
        note="The PR does not modify the remaining failing tests or their associated fixtures. Changes to shared production code may still affect them."
      />
      <TestList
        title="Skipped by the project itself"
        names={r.skipped_in_targets}
        note="Claimed by the fix, but they end skipped by the project's own conditions (for example an optional dependency that isn't installed). The fix doesn't touch these tests, their conftest, fixtures or pytest settings, and deletes or renames no files; check the skip reason."
      />
      <TestList title="New failures" names={r.new_failures} />
      <TestList
        title="Failures that changed"
        names={r.changed_failures.map((c) => `${c.test}: ${c.before} → ${c.after}`)}
        note="Already failed without the patch, but fail differently with it."
      />
      <TestList title="Tests that stopped running" names={r.disappeared} />
      <TestList
        title="Potentially flaky"
        names={r.potentially_flaky}
        note="Failed in the full run with the patch but passed when re-run on their own: a flaky test or an order-dependent regression. No pull request is opened for this."
      />
      <TestList
        title="CI failures not reproduced"
        names={r.ci_not_reproduced.map((x) => `${x.test}: ${x.reason}`)}
      />
    </div>
  );
}

export function SandboxCard({ inv }: { inv: Detail }) {
  const proof = sandboxProof(inv);
  if (!proof) {
    return (
      <section className="bf-card" aria-label="Sandbox proof">
        <div className="bf-cap" style={{ marginBottom: 4 }}>Sandbox proof</div>
        <h2 className="bf-verdict" style={{ color: "var(--ink-muted)" }}>Not run yet</h2>
        <p className="bf-cap" style={{ margin: "8px 0 0" }}>
          Once a patch is ready, the failing tests run here twice: without the fix, then with it.
        </p>
      </section>
    );
  }
  const { base, after } = proof;
  const sideCls = (pass: boolean) => `bf-sbx-side ${pass ? "bf-sbx-pass" : "bf-sbx-fail"}`;
  const meta = (s: NonNullable<typeof base>) => (
    <div className="bf-sbx-meta">
      <span>{s.exit}</span>
      <span>{s.tests}</span>
      {s.errors ? <span>{s.errors}</span> : null}
      <span>{s.time}</span>
    </div>
  );
  const waiting = (label: string) => (
    <div className="bf-sbx-side" style={{ borderColor: "var(--hairline)", borderStyle: "dashed", background: "var(--surface-1)" }}>
      <div className="bf-sbx-k" style={{ color: "var(--status-progress-fg)" }}>
        <span className="bf-live" />
        {label}
      </div>
      <div className="bf-sbx-big" style={{ color: "var(--ink-muted)", fontSize: 20 }}>Waiting for sandbox…</div>
      <div className="bf-skel" style={{ height: 12, width: "70%" }} />
    </div>
  );
  return (
    <section className="bf-card" aria-label="Sandbox proof">
      <div className="bf-card-head" style={{ alignItems: "flex-start" }}>
        <div>
          <div className="bf-cap" style={{ marginBottom: 4 }}>
            Sandbox proof · attempt {proof.attempt} · <span className="bf-mono">{proof.command}</span>
          </div>
          <h2 className="bf-verdict">{proof.verdict}</h2>
        </div>
      </div>
      <div className="bf-sbx">
        {base ? (
          <div key="base" className={`${sideCls(base.pass)} app-swap`}>
            <div className="bf-sbx-k">
              <Icon name={base.pass ? "check" : "x"} size={15} />
              Without fix (baseline)
            </div>
            <div className="bf-sbx-big">{base.big}</div>
            {meta(base)}
          </div>
        ) : (
          waiting("Without fix (baseline)")
        )}
        <div className="bf-sbx-arrow">
          <Icon name="arrow" size={18} />
        </div>
        {after ? (
          <div key="after" className={`${sideCls(after.pass)} app-swap`}>
            <div className="bf-sbx-k">
              <Icon name={after.pass ? "check" : "x"} size={15} />
              With fix (patched)
            </div>
            <div className="bf-sbx-big">{after.big}</div>
            {meta(after)}
          </div>
        ) : (
          waiting("With fix (patched)")
        )}
      </div>
      {proof.fix ? <TestDiff status={proof.fix.validation_status ?? "pending"} report={proof.fix.validation_report} /> : null}
      {proof.output ? (
        <details style={{ marginTop: 14 }}>
          <summary className="bf-cap" style={{ cursor: "pointer" }}>Sandbox output</summary>
          <div className="bf-code" style={{ marginTop: 8 }}>
            <div className="bf-code-body">
              <pre>{proof.output}</pre>
            </div>
          </div>
        </details>
      ) : null}
    </section>
  );
}

export function PatchCard({ inv }: { inv: Detail }) {
  const run = inv.run_number ?? 1;
  const fixes = fixesFor(inv, run);
  const [picked, setPicked] = useState<number | null>(null);
  if (!fixes.length) {
    return (
      <section className="bf-card" aria-label="Patch">
        <div className="bf-card-head">
          <h2 className="bf-h">Patch</h2>
          <span className="bf-cap">0 used of {MAX_ATTEMPTS}</span>
        </div>
        <p className="bf-cap" style={{ margin: 0 }}>No patch yet.</p>
      </section>
    );
  }
  const current = fixes.find((f) => f.attempt_number === picked) ?? fixes[fixes.length - 1]!;
  const out = current.validation_output ?? "";
  return (
    <section className="bf-card" aria-label="Patch">
      <div className="bf-card-head">
        <h2 className="bf-h">Patch</h2>
        <span className="bf-cap">
          {fixes.length} used of {MAX_ATTEMPTS}
        </span>
      </div>
      <div className="pg-tabs" role="tablist" style={{ marginBottom: 12 }}>
        {fixes.map((fix) => {
          const on = fix.attempt_number === current.attempt_number;
          const v = VALIDATION[fix.validation_status ?? "pending"] ?? VALIDATION.pending!;
          return (
            <button
              key={fix.id}
              className={`bf-btn pg-tab${on ? " pg-tab-on" : ""}`}
              role="tab"
              aria-selected={on}
              type="button"
              onClick={() => setPicked(fix.attempt_number)}
            >
              Attempt {fix.attempt_number} <span className={v.cls} style={{ height: 18 }}>{v.label}</span>
            </button>
          );
        })}
      </div>
      <div key={current.id} className="app-swap">
        {current.explanation ? (
          <p className="bf-plain bf-muted" style={{ marginBottom: 12 }}>{current.explanation}</p>
        ) : null}
        <DiffView patch={current.patch ?? ""} />
      </div>
      {out ? (
        <details style={{ marginTop: 10 }}>
          <summary className="bf-cap" style={{ cursor: "pointer" }}>
            Validation output{current.exit_code != null ? ` · exit ${current.exit_code}` : ""}
          </summary>
          <div className="bf-code" style={{ marginTop: 8 }}>
            <div className="bf-code-head">
              <span>Output</span>
              <CopyButton text={out} label="Copy output" />
            </div>
            <div className="bf-code-body">
              <pre>{out}</pre>
            </div>
          </div>
        </details>
      ) : null}
    </section>
  );
}

function affected(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

export function RootCauseCard({ inv }: { inv: Detail }) {
  const files = affected(inv.affected_files);
  const pct = inv.confidence == null ? null : Math.round(inv.confidence * 100);
  if (!inv.root_cause) {
    return (
      <section className="bf-card" aria-label="Root cause">
        <div className="bf-card-head">
          <h2 className="bf-h">Root cause</h2>
          {inv.error_type ? <span className="bf-chip">{inv.error_type}</span> : null}
        </div>
        <div style={{ display: "grid", gap: 8 }}>
          <div className="bf-skel" style={{ height: 14, width: "80%" }} />
          <div className="bf-skel" style={{ height: 14, width: "60%" }} />
        </div>
      </section>
    );
  }
  return (
    <section className="bf-card" aria-label="Root cause">
      <div className="bf-card-head" style={{ flexWrap: "wrap" }}>
        <h2 className="bf-h">Root cause</h2>
        <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
          {inv.error_type ? <span className="bf-chip">{inv.error_type}</span> : null}
          {pct != null ? (
            <span className="bf-confidence bf-cap" title="An estimate from the model, not a guarantee">
              <span className="bf-meter">
                <i style={{ width: `${pct}%` }} />
              </span>
              {pct}% confidence (estimate)
            </span>
          ) : null}
        </div>
      </div>
      <p className="bf-plain" style={{ fontWeight: 500, marginBottom: 12 }}>{inv.root_cause}</p>
      {inv.explanation ? <p className="bf-plain bf-muted">{inv.explanation}</p> : null}
      {files.length ? (
        <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 16, flexWrap: "wrap" }}>
          <span className="bf-cap">Affected files</span>
          {files.map((f) => (
            <span key={f} className="bf-chip">{f}</span>
          ))}
        </div>
      ) : null}
    </section>
  );
}

/** Earlier runs (before a manual retry), kept visible. */
export function EarlierRuns({ inv }: { inv: Detail }) {
  const run = inv.run_number ?? 1;
  if (run <= 1) return null;
  return (
    <>
      {Array.from({ length: run - 1 }, (_, i) => i + 1).map((n) => {
        const fixes = fixesFor(inv, n);
        const passed = fixes.some((f) => isAccepted(f.validation_status));
        return (
          <details key={n} className="bf-card" style={{ padding: "16px 20px" }}>
            <summary style={{ cursor: "pointer", display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
              <span className="bf-h" style={{ fontSize: 15 }}>Run {n}</span>
              <span className="bf-cap">
                {fixes.length} attempt{fixes.length === 1 ? "" : "s"}
                {fixes.length ? (passed ? " · one passed validation" : " · all failed validation") : ""}
              </span>
            </summary>
            <div style={{ display: "grid", gap: 8, marginTop: 12 }}>
              {fixes.length ? (
                fixes.map((f) => {
                  const v = VALIDATION[f.validation_status ?? "pending"] ?? VALIDATION.pending!;
                  return (
                    <div key={f.id} className="bf-cap">
                      Attempt {f.attempt_number} · {v.label}
                      {f.exit_code != null && f.validation_status === "failed" ? ` (exit ${f.exit_code})` : ""}
                    </div>
                  );
                })
              ) : (
                <div className="bf-cap">No patch attempts in this run.</div>
              )}
            </div>
          </details>
        );
      })}
    </>
  );
}

export function Timeline({ inv, live }: { inv: Detail; live: boolean }) {
  const steps = timeline(inv);
  return (
    <section className="bf-card" aria-label="Progress">
      <div className="bf-card-head">
        <h2 className="bf-h">Progress</h2>
        <span className="bf-cap">{live ? "Polling every 3 s" : "Final"}</span>
      </div>
      <ol className="bf-steps">
        {steps.map((s) => (
          <li key={s.key} className={`bf-step bf-step-${s.kind}`}>
            <span className="bf-node">
              {s.kind === "done" ? <Icon name="check" /> : null}
              {s.kind === "retry" ? <Icon name="retry" size={13} /> : null}
              {s.kind === "fail" ? <Icon name="x" size={13} /> : null}
              {s.kind === "active" ? <span className="bf-live" /> : null}
              {s.kind === "todo" ? <Icon name="clock" size={13} /> : null}
            </span>
            <div style={{ minWidth: 0 }}>
              <div style={{ fontWeight: 500 }}>{s.label}</div>
              {s.reason ? <div className="bf-cap" style={{ overflowWrap: "anywhere" }}>{s.reason}</div> : null}
            </div>
            <span className="bf-cap bf-tnum">{s.t}</span>
          </li>
        ))}
      </ol>
    </section>
  );
}

export function AgentSteps({ executions }: { executions: Schemas["AgentExecution"][] }) {
  return (
    <details className="bf-card" style={{ padding: "16px 20px" }}>
      <summary style={{ cursor: "pointer", display: "flex", justifyContent: "space-between", gap: 8 }}>
        <span className="bf-h" style={{ fontSize: 15 }}>Agent steps</span>
        <span className="bf-cap">for the curious</span>
      </summary>
      <div style={{ marginTop: 10 }}>
        {executions.length ? (
          executions.map((e) => {
            const color =
              e.status === "succeeded"
                ? "var(--status-success-fg)"
                : e.status === "failed"
                  ? "var(--status-danger-fg)"
                  : "var(--status-progress-fg)";
            return (
              <div key={e.id} className="pg-agent" title={e.error || e.output_summary || undefined}>
                <span style={{ color }}>
                  {e.status === "succeeded" ? <Icon name="check" size={14} /> : null}
                  {e.status === "failed" ? <Icon name="x" size={14} /> : null}
                  {e.status === "running" ? <span className="bf-live" /> : null}
                </span>
                <span className="bf-ellipsis">
                  {NODE_LABEL[e.node_name] ?? e.node_name}{" "}
                  <span className="bf-muted bf-mono" style={{ fontWeight: 400 }}>{e.node_name}</span>
                </span>
                <span className="bf-cap bf-tnum">
                  {e.status === "running" || e.duration_ms == null ? "…" : `${(e.duration_ms / 1000).toFixed(1)} s`}
                </span>
              </div>
            );
          })
        ) : (
          <div className="bf-cap">No steps recorded yet.</div>
        )}
      </div>
    </details>
  );
}
