/**
 * Two kinds of address reach this one server: the console's, and one host per
 * previewed site, `p-<key>.<preview domain>` (backend `preview_link.py`).
 *
 * A built site is code a model wrote for a stranger. On the console's address
 * it could call `/api` as whoever was looking at it. So the console's address
 * never serves one, and a preview address serves nothing else: no console, no
 * API, no sign-in — and the browser never sends it the session cookie.
 *
 * Server-side only.
 */
import type { NextRequest } from "next/server";

const PREVIEW_HOST = /^(p-[a-z2-7]{32})\./i;
export const INSPECTOR = "/preview-inspector.js";

/** The key in a preview address, or null on the console's own. Read from Host,
 *  which is where the browser says it is — not from anything a page can set. */
export function previewKey(request: NextRequest): string | null {
  return PREVIEW_HOST.exec(request.headers.get("host") ?? "")?.[1]?.toLowerCase() ?? null;
}

/** What a preview address may be asked for. */
export function servedOnPreviewHost(path: string): boolean {
  return path === INSPECTOR || /^\/projects\/[a-z0-9][a-z0-9_-]{0,63}\/preview(\/|$)/.test(path);
}

/** True when another website's page made this request. The session cookie is
 *  not proof the user meant it: a subdomain is "same-site", so the browser
 *  sends the cookie along. Browsers state where a request came from and pages
 *  cannot change that. */
export function fromAnotherSite(request: NextRequest): boolean {
  const site = request.headers.get("sec-fetch-site");
  if (site) return site !== "same-origin" && site !== "none";
  // An old browser, or no browser at all.
  const origin = request.headers.get("origin");
  if (!origin) return false;
  try {
    return new URL(origin).host !== request.headers.get("host");
  } catch {
    return true; // "null": a sandboxed page
  }
}

/** The page with the inspector added. Async scripts in <head> are resources
 *  React leaves alone, so the site still hydrates as it was built. */
export function withInspector(html: string): string {
  const tag = `<script async src="${INSPECTOR}"></script>`;
  const at = html.search(/<\/head>/i);
  return at < 0 ? html + tag : html.slice(0, at) + tag + html.slice(at);
}

export function previewHeaders(headers: Headers): void {
  const console_ = new URL(process.env.APP_BASE_URL || "http://localhost:3000").origin;
  // Only the console may put a preview in a frame.
  headers.set("content-security-policy", `frame-ancestors ${console_}`);
  headers.set("x-content-type-options", "nosniff");
  // The address holds the key: not for other sites' logs, nor for search.
  headers.set("referrer-policy", "same-origin");
  headers.set("x-robots-tag", "noindex");
}
