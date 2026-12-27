/**
 * The forwarding half of the console's server: browser → here → office API.
 *
 * The browser only ever talks to this origin, with its session cookie. For
 * each request this checks the session, takes the user's access token out of
 * it, and forwards the request to the office (FastAPI, reachable only on the
 * server's own network) as `Authorization: Bearer <token>`. The answer — JSON,
 * an image, the preview's HTML, or a live SSE stream — is passed straight back.
 *
 * What this buys, over the browser calling the office itself:
 * - the token never reaches browser JavaScript, so an XSS has nothing to steal;
 * - the office is never on the internet, so it cannot be probed directly;
 * - `<img>` works, because the cookie rides along on its own
 *   requests where no code could have added an Authorization header.
 *
 * Server-side only. The route files under `src/app` call `forwardToOffice`;
 * transport lives here, per the layering rule.
 */
import type { NextRequest } from "next/server";

import { auth0, authOff } from "@/lib/auth0";
import {
  fromAnotherSite,
  previewHeaders,
  servedOnPreviewHost,
  withInspector,
} from "@/lib/preview-host";

/** Where the office listens. Server-side, never NEXT_PUBLIC_: the browser
 *  must not even learn the address. */
const OFFICE = (process.env.SPARROW_API_URL ?? "http://127.0.0.1:8000").replace(/\/$/, "");

/** The only office paths reachable through the console's address. Built sites
 *  have an address of their own (`forwardPreview`); the office's docs and
 *  OpenAPI schema stay on the box. */
const FORWARDED = /^\/v1\//;

/** Request headers passed on. Not the cookie — the office never sees the
 *  session — and not any Authorization the browser sent: the only token the
 *  office gets is the one added here. */
const REQUEST_HEADERS = ["accept", "content-type", "if-none-match", "if-modified-since", "range"];

/** Response headers passed back. Not content-encoding or content-length:
 *  fetch has already decompressed the body, so both would be wrong. */
const RESPONSE_HEADERS = [
  "content-type",
  "cache-control",
  "etag",
  "last-modified",
  "location",
  "retry-after",
  "ratelimit-limit",
  "ratelimit-remaining",
  "ratelimit-reset",
  "www-authenticate",
  "x-accel-buffering",
  "accept-ranges",
  "content-range",
];

/** Who the visitor is, for the office's per-IP limit: to the office every
 *  forwarded request comes from 127.0.0.1. Behind Cloudflare the real address
 *  is CF-Connecting-IP; behind another proxy, the first X-Forwarded-For hop.
 *  Only as trustworthy as what is in front of this server — which is why the
 *  limits that guard money are per signed-in user, not per IP. */
export function clientIp(request: NextRequest): string | null {
  const forwarded = request.headers.get("x-forwarded-for")?.split(",")[0]?.trim();
  return (
    request.headers.get("cf-connecting-ip") ??
    (forwarded || null) ??
    request.headers.get("x-real-ip")
  );
}

/** An RFC 9457 problem document, the same shape the office answers with, so
 *  the browser has one error format whichever side refused. */
export function problem(status: number, title: string, detail: string): Response {
  return Response.json(
    { type: "about:blank", title, status, detail },
    { status, headers: { "content-type": "application/problem+json" } }
  );
}

/** The office's own redirects name the office's address; the browser can only
 *  follow them through this origin. `/v1/…` is served here under `/api/v1/…`. */
export function browserLocation(location: string): string {
  const local = location.startsWith(OFFICE) ? location.slice(OFFICE.length) : location;
  return local.startsWith("/v1/") ? `/api${local}` : local;
}

/** `/projects/x/preview` → `/projects/x/preview/`: the office only serves the
 *  slashed form, and its redirect would point the browser at the office. */
export function officePath(path: string): string {
  return /^\/projects\/[^/]+\/preview$/.test(path) ? `${path}/` : path;
}

async function bearer(): Promise<string | Response | null> {
  if (authOff()) return null;
  const session = await auth0().getSession();
  if (!session) return problem(401, "Unauthorized", "sign in first");
  try {
    // Renews the token with the refresh token if it has expired, and saves
    // the renewed one in the session cookie — route handlers may set cookies.
    const { token } = await auth0().getAccessToken();
    return token;
  } catch {
    return problem(401, "Unauthorized", "your session has expired — sign in again");
  }
}

export async function forwardToOffice(request: NextRequest, path: string): Promise<Response> {
  if (!FORWARDED.test(path)) return problem(404, "Not Found", "no such route");
  if (fromAnotherSite(request)) {
    return problem(403, "Forbidden", "this request came from another website");
  }

  const token = await bearer();
  if (token instanceof Response) return token;

  const res = await relay(request, path, token ? { authorization: `Bearer ${token}` } : {});
  // Projects hold files a model or a user made. Opened on their own from here,
  // an HTML or SVG one must not run as the console.
  res.headers.set(
    "content-security-policy",
    "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"
  );
  res.headers.set("x-content-type-options", "nosniff");
  return res;
}

/** A built site, for a request to its own address. The key in that address is
 *  the permission, and the office checks it; no session is involved. */
export async function forwardPreview(request: NextRequest, key: string): Promise<Response> {
  const path = request.nextUrl.pathname;
  if (!servedOnPreviewHost(path)) return problem(404, "Not Found", "no such page");
  const res = await relay(request, officePath(path), { "x-sparrow-preview-key": key });
  previewHeaders(res.headers);
  const html = (res.headers.get("content-type") ?? "").startsWith("text/html");
  if (request.method !== "GET" || res.status !== 200 || !html) return res;
  return new Response(withInspector(await res.text()), { status: 200, headers: res.headers });
}

/** Whether the office answers yet (`/ready`). */
export async function officeReady(): Promise<boolean> {
  try {
    const res = await fetch(`${OFFICE}/health`, {
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Where a site on the landing page is open to anyone right now, or null when
 *  the office does not list it (`SPARROW_SHOWCASE`) or cannot be reached. */
export async function showcaseAddress(name: string): Promise<string | null> {
  try {
    const res = await fetch(`${OFFICE}/showcase/${encodeURIComponent(name)}`, {
      cache: "no-store",
    });
    if (!res.ok) return null;
    const { url } = (await res.json()) as { url?: unknown };
    return typeof url === "string" ? url : null;
  } catch {
    return null;
  }
}

async function relay(
  request: NextRequest,
  path: string,
  permission: Record<string, string>
): Promise<Response> {
  const headers = new Headers(permission);
  for (const name of REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const ip = clientIp(request);
  if (ip) headers.set("x-sparrow-client-ip", ip);

  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  let upstream: Response;
  try {
    upstream = await fetch(`${OFFICE}${path}${request.nextUrl.search}`, {
      method: request.method,
      headers,
      // Buffered rather than streamed: uploads are capped at 25 MB by the
      // office, and a buffered body needs no `duplex` streaming support.
      body: hasBody ? await request.arrayBuffer() : undefined,
      redirect: "manual",
      cache: "no-store",
      // The browser closing the tab ends the upstream request too, so a
      // dropped event stream does not hold an office connection open.
      signal: request.signal,
    });
  } catch {
    return problem(502, "Bad Gateway", "the Sparrow API is not reachable");
  }

  const out = new Headers();
  for (const name of RESPONSE_HEADERS) {
    const value = upstream.headers.get(name);
    if (value) out.set(name, name === "location" ? browserLocation(value) : value);
  }
  return new Response(upstream.body, { status: upstream.status, headers: out });
}
