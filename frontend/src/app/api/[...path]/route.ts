/**
 * `/api/*` → the office API, with the signed-in user's token added on the
 * server. The browser calls only this origin; see `src/lib/office.ts`.
 */
import type { NextRequest } from "next/server";

import { forwardToOffice } from "@/lib/office";

// Per request, never cached or prerendered: every answer depends on who is asking.
export const dynamic = "force-dynamic";

async function forward(request: NextRequest): Promise<Response> {
  // The path as the browser sent it, minus `/api` — not the joined params,
  // which would drop a trailing slash the office routes on.
  return forwardToOffice(request, request.nextUrl.pathname.replace(/^\/api/, ""));
}

export const GET = forward;
export const HEAD = forward;
export const POST = forward;
export const PUT = forward;
export const PATCH = forward;
export const DELETE = forward;
