import type { Metadata } from "next";
import type { ReactNode } from "react";

import "./globals.css";
import { Providers } from "./providers";

export const metadata: Metadata = {
  title: { default: "BuildFix AI", template: "%s · BuildFix AI" },
  description: "Failed build in, reviewed-ready fix out.",
  // The app has its own dark and light themes: ask Dark Reader not to re-colour it.
  // (Dark Reader only checks that the tag exists; Next drops empty values.)
  other: { "darkreader-lock": "true" },
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    // Browser extensions (e.g. Dark Reader) add attributes to <html> before React loads.
    // This only silences attribute mismatches on this one element, not its children.
    <html lang="en" suppressHydrationWarning>
      <body>
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
