/**
 * "Open the site" on the landing page. A built site's address changes daily
 * (backend `preview_link.py`), so the page links here and this looks up
 * today's. No session: the office answers only for sites its owner listed.
 */
import type { NextRequest } from "next/server";

import { showcaseAddress } from "@/lib/office";

export const dynamic = "force-dynamic";

export async function GET(
  _request: NextRequest,
  { params }: { params: Promise<{ name: string }> }
): Promise<Response> {
  const { name } = await params;
  const location = (await showcaseAddress(name)) ?? "/welcome#sites";
  return new Response(null, {
    status: 307,
    headers: { location, "cache-control": "no-store" },
  });
}
