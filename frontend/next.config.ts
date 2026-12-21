import type { NextConfig } from "next";

// The console is a served app, not a static export: it signs users in, and
// its server forwards every API call and preview to the office with the
// user's token (src/lib/office.ts). Unlike `scaffold/`, which is pinned to
// `output: "export"` for generated sites, this project needs a live server.
const nextConfig: NextConfig = {
  // The generated sites are exported with trailingSlash, so their pages live
  // at /pricing/ and their relative URLs resolve against that slash. Next's
  // default redirect would strip it on the way to the preview route.
  skipTrailingSlashRedirect: true,
  experimental: {
    // The proxy (src/proxy.ts) runs on /api too, and Next buffers a request
    // body for it up to this size — 10 MB by default, which silently cut a
    // 25 MB upload (the office's limit) short. One MB of headroom over it.
    proxyClientMaxBodySize: "26mb",
  },
};

export default nextConfig;
