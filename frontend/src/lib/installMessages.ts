/** Fixed messages for the install callback's `?github_error=<code>` (never text from the URL). */
export const INSTALL_ERRORS: Record<string, string> = {
  state: "The install link expired or was already used. Start the install again.",
  forbidden: "Only owners and admins can install the GitHub App.",
  missing_params: "GitHub didn't send the installation details back. Start the install again.",
  verify_failed: "BuildFix couldn't verify the installation with GitHub. Try again in a moment.",
  no_access: "Your GitHub account can't access that installation.",
  linked_elsewhere: "This installation is already linked to another BuildFix organization.",
  account_not_allowed: "This GitHub account isn't on the BuildFix private-beta allowlist.",
};

export function installError(code: string | null): string | null {
  if (!code) return null;
  return INSTALL_ERRORS[code] ?? "The GitHub App install didn't finish. Start it again.";
}
