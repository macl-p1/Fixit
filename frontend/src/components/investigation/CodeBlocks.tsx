"use client";

import { memo, useMemo, useRef, useState } from "react";

import { parseDiff } from "@/lib/diff";
import { ERROR_LINE } from "@/lib/investigation";

import { Icon } from "../Icon";

export function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      className="bf-btn bf-btn-ghost bf-btn-icon"
      style={{ minHeight: 28, width: 28 }}
      type="button"
      aria-label={copied ? "Copied" : label}
      title={copied ? "Copied" : label}
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(() => {
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1500);
        });
      }}
    >
      <span key={copied ? "done" : "copy"} className="app-icon-swap">
        <Icon name={copied ? "check" : "copy"} size={14} />
      </span>
    </button>
  );
}

/** Unified diff with line numbers and add/del colours. Text only; never wraps. */
export const DiffView = memo(function DiffView({ patch }: { patch: string }) {
  const files = useMemo(() => parseDiff(patch), [patch]);
  if (!files.length) {
    return (
      <div className="bf-code">
        <div className="bf-code-body">
          <pre>{patch || "No patch."}</pre>
        </div>
      </div>
    );
  }
  return (
    <div style={{ display: "grid", gap: 10 }}>
      {files.map((file, index) => (
        <div className="bf-code" key={`${file.path}-${index}`}>
          <div className="bf-code-head">
            <span>
              {file.path} <span style={{ color: "var(--diff-add-fg)" }}>+{file.added}</span>
              <span style={{ color: "var(--diff-del-fg)" }}>−{file.removed}</span>
            </span>
            {index === 0 ? <CopyButton text={patch} label="Copy patch" /> : null}
          </div>
          <div className="bf-code-body">
            <div className="pg-diff">
              {file.rows.map((row, i) => (
                <div
                  key={i}
                  className={`pg-dl-row${row.kind === "hunk" ? " pg-hunk" : row.kind === "add" ? " pg-add" : row.kind === "del" ? " pg-del" : ""}`}
                >
                  <span className="ln">{row.old}</span>
                  <span className="ln">{row.new}</span>
                  <span className="sg">{row.sign}</span>
                  <span>{row.text}</span>
                </div>
              ))}
            </div>
          </div>
        </div>
      ))}
    </div>
  );
});

/** Redacted CI log: numbered, scrollable, error lines tinted, with "Jump to first error". */
export const LogBlock = memo(function LogBlock({ log }: { log: string }) {
  const lines = useMemo(
    () =>
      (log ? log.replace(/\r\n/g, "\n").split("\n") : []).map((text) => ({ text, error: ERROR_LINE.test(text) })),
    [log],
  );
  const firstError = useMemo(() => lines.findIndex((line) => line.error), [lines]);
  const bodyRef = useRef<HTMLDivElement>(null);

  return (
    <section className="bf-code" aria-label="Failure log">
      <div className="bf-code-head">
        <span>Failure log · {lines.length.toLocaleString("en-US")} lines (redacted)</span>
        <span style={{ display: "flex", gap: 4 }}>
          <button
            className="bf-btn bf-btn-ghost"
            style={{ minHeight: 28, padding: "0 10px", fontSize: 12 }}
            type="button"
            disabled={firstError < 0}
            onClick={() => {
              const target = bodyRef.current?.querySelector<HTMLElement>(`[data-line="${firstError}"]`);
              if (target && bodyRef.current) bodyRef.current.scrollTop = target.offsetTop - 8;
            }}
          >
            Jump to first error
          </button>
          <CopyButton text={log} label="Copy log" />
        </span>
      </div>
      <div ref={bodyRef} className="bf-code-body" style={{ maxHeight: 240, padding: "8px 0", position: "relative" }} tabIndex={0}>
        {lines.length ? (
          lines.map((line, i) => (
            <div key={i} data-line={i} className={line.error ? "bf-log-line bf-log-err" : "bf-log-line"}>
              <span>{i + 1}</span>
              <span>{line.text}</span>
            </div>
          ))
        ) : (
          <div className="bf-log-line">
            <span />
            <span className="bf-muted">No log yet.</span>
          </div>
        )}
      </div>
    </section>
  );
});
