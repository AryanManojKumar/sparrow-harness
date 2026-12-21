/**
 * The built site, at the path it was built for. Every export has
 * `basePath: /projects/<id>/preview` compiled in, so its pages, scripts and
 * images all ask for URLs under this path — they cannot be moved under /api.
 *
 * Served from this origin (same-origin with the console, so the preview's
 * address bar can follow the page the owner clicks to), through the same
 * forwarding as the API: the session is checked and the office is asked with
 * the owner's token. An iframe sends the cookie on its own; it could not have
 * sent a token. This replaces a rewrite in next.config.ts, which forwarded
 * blindly and could not add one.
 */
import type { NextRequest } from "next/server";

import { forwardToOffice } from "@/lib/office";

export const dynamic = "force-dynamic";

async function forward(request: NextRequest): Promise<Response> {
  return forwardToOffice(request, request.nextUrl.pathname);
}

export const GET = forward;
export const HEAD = forward;
