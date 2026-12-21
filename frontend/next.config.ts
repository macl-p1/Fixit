import type { NextConfig } from "next";

// Django, reached by the Next server (not the browser). In Compose: http://api:8000.
const API_ORIGIN = process.env.API_ORIGIN ?? "http://localhost:8000";
const isDev = process.env.NODE_ENV !== "production";

// Next injects inline bootstrap scripts, and the design uses inline styles, so both need
// 'unsafe-inline'. Everything else is same-origin only; the API is proxied below.
const csp = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "font-src 'self'",
  `connect-src 'self'${isDev ? " ws:" : ""}`,
  "frame-ancestors 'none'",
  "base-uri 'self'",
  "form-action 'self'",
].join("; ");

const config: NextConfig = {
  output: "standalone",
  // Django's URLs end in "/": keep them as they are instead of redirecting.
  skipTrailingSlashRedirect: true,
  poweredByHeader: false,
  // The dev-mode badge sits on top of the account button in the sidebar.
  devIndicators: false,
  // Don't write AGENTS.md / upgrade notes into the repo on `next dev`.
  agentRules: false,
  experimental: { agentUpgrade: false },
  async rewrites() {
    // Same origin for the browser: session cookie and csrftoken work without CORS.
    return [
      { source: "/api/:path*/", destination: `${API_ORIGIN}/api/:path*/` },
      { source: "/api/:path*", destination: `${API_ORIGIN}/api/:path*` },
    ];
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "Content-Security-Policy", value: csp },
          { key: "Referrer-Policy", value: "same-origin" },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
        ],
      },
    ];
  },
};

export default config;
