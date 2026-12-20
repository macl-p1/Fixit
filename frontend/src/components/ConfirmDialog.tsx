"use client";

import { useEffect, useRef, type ReactNode } from "react";

/** Modal confirm: Cancel is focused first, focus stays inside, Esc closes. */
export function ConfirmDialog({
  title,
  children,
  confirmLabel,
  busy,
  onConfirm,
  onCancel,
}: {
  title: string;
  children: ReactNode;
  confirmLabel: string;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  // Parents re-render often (polling, clocks): keep the latest callback without re-running
  // the effect, which would steal focus back to Cancel.
  const onCancelRef = useRef(onCancel);
  useEffect(() => {
    onCancelRef.current = onCancel;
  });

  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    cancelRef.current?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onCancelRef.current();
      if (event.key !== "Tab" || !ref.current) return;
      const focusable = ref.current.querySelectorAll<HTMLElement>("button:not([disabled])");
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (!first || !last) return;
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      previous?.focus();
    };
  }, []);

  return (
    <div className="bf-scrim" style={{ position: "fixed", inset: 0, zIndex: 10 }}>
      <div ref={ref} className="bf-dialog" role="dialog" aria-modal="true" aria-labelledby="dlg-t">
        <h2 id="dlg-t" className="bf-h" style={{ fontSize: 18 }}>
          {title}
        </h2>
        {children}
        <div className="bf-dialog-actions">
          <button ref={cancelRef} className="bf-btn bf-btn-ghost" type="button" onClick={onCancel}>
            Cancel
          </button>
          <button className="bf-btn bf-btn-danger" type="button" onClick={onConfirm} disabled={busy} aria-busy={busy}>
            {busy ? <span className="bf-spin" aria-hidden="true" /> : null}
            {confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
