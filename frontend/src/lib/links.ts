/**
 * External links go only to GitHub (SPEC: untrusted content never becomes a link elsewhere).
 * The origin is configurable so the E2E GitHub stub's links render; default github.com.
 */
export const GITHUB_ORIGIN = (process.env.NEXT_PUBLIC_GITHUB_WEB_URL ?? "https://github.com").replace(
  /\/$/,
  "",
);

export function safeGithubUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  const allowed = new URL(GITHUB_ORIGIN);
  if (parsed.protocol !== allowed.protocol || parsed.host !== allowed.host) return null;
  if (parsed.username || parsed.password) return null;
  return parsed.toString();
}

export function githubRepoUrl(fullName: string): string {
  return `${GITHUB_ORIGIN}/${fullName.split("/").map(encodeURIComponent).join("/")}`;
}

/** Only same-site relative paths: "/x" but not "//evil" or "/\\evil" or "https://…". */
export function safeNext(next: string | null | undefined): string {
  if (!next || !next.startsWith("/") || next.startsWith("//") || next.startsWith("/\\")) {
    return "/";
  }
  if (/[\u0000-\u001f]/.test(next)) return "/";
  return next;
}
