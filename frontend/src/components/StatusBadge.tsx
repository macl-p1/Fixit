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
