import type { ReactNode } from "react";

import { safeGithubUrl } from "@/lib/links";

/** Renders a link only for a GitHub URL; anything else shows as plain text. */
export function GitHubLink({
  href,
  className,
  children,
  style,
}: {
  href: string | null | undefined;
  className?: string;
  children: ReactNode;
  style?: React.CSSProperties;
}) {
  const safe = safeGithubUrl(href);
  if (!safe) return <span className={className}>{children}</span>;
  return (
    <a className={className} style={style} href={safe} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  );
}
