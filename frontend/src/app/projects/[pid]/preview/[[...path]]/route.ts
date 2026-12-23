/**
 * The built site, at the path it was built for. Every export has
 * `basePath: /projects/<id>/preview` compiled in, so its pages, scripts and
 * images all ask for URLs under this path.
 *
 * Served only on the site's own address (`src/lib/preview-host.ts`). On the
 * console's address its code would run as the signed-in user, so there the same
 * path — an old link or bookmark — opens the project in the workspace instead.
 */
import type { NextRequest } from "next/server";

import { forwardPreview } from "@/lib/office";
import { previewKey } from "@/lib/preview-host";

export const dynamic = "force-dynamic";

async function forward(request: NextRequest): Promise<Response> {
  const key = previewKey(request);
  if (key) return forwardPreview(request, key);
  const id = encodeURIComponent(request.nextUrl.pathname.split("/")[2] ?? "");
  // Relative, so it stays on whatever address the browser used.
  return new Response(null, {
    status: 307,
    headers: { location: `/build?id=${id}&resume=1&preview=1` },
  });
}

export const GET = forward;
export const HEAD = forward;
