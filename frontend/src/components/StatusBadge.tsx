import { statusInfo, type StatusKind } from "@/lib/status";

import { Icon } from "./Icon";

const ICON: Partial<Record<StatusKind, "check" | "alert" | "x">> = {
  success: "check",
  warning: "alert",
  danger: "x",
};

/** Colour plus a text label (never colour alone); live statuses get the pulsing dot. */
export function StatusBadge({ status, label }: { status: string | undefined; label?: string }) {
  const info = statusInfo(status);
  const icon = info.live ? null : ICON[info.kind];
  return (
    <span className={`bf-badge bf-badge-${info.kind}`}>
      {info.live ? <span className="bf-live" aria-hidden="true" /> : null}
      {icon ? <Icon name={icon} /> : null}
      {label ?? info.label}
    </span>
  );
}

/** An investigation's status, with a completed run whose PR leaves pre-existing failures shown
 *  as a warning ("Partial fix") instead of a plain success. */
export function RunStatus({ status, fixStatus }: { status: string | undefined; fixStatus?: string | null }) {
  if (status === "completed" && fixStatus === "passed_with_preexisting_failures") {
    return (
      <span
        className="bf-badge bf-badge-warning"
        title="The targeted CI failures are fixed, but tests that already failed still fail"
      >
        <Icon name="alert" />
        Partial fix
      </span>
    );
  }
  return <StatusBadge status={status} />;
}
