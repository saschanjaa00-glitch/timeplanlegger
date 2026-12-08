import { PHASE_DEVELOPMENT_SERVER } from "next/constants.js";

export default function nextConfig(phase) {
  const isDevServer = phase === PHASE_DEVELOPMENT_SERVER;
  // STATIC_EXPORT=1 builds plain files into out/ for the desktop zip (served by the backend).
  const staticExport = process.env.STATIC_EXPORT === "1";

  /** @type {import('next').NextConfig} */
  return {
    reactStrictMode: true,
    // Keep dev and build artifacts separate to avoid missing-chunk runtime errors
    // when "next dev" and "next build" run around the same time.
    // With output "export", distDir is where the plain website files end up.
    distDir: staticExport ? "out" : isDevServer ? ".next-dev" : ".next-build",
    ...(staticExport ? { output: "export" } : {}),
  };
}
