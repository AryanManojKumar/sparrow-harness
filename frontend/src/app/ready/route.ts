import { officeReady } from "@/lib/office";

/** For the front door: whether a visitor can be let in. Both halves must answer,
 *  or the first page after a wake would open onto an error. */
export const dynamic = "force-dynamic";

export async function GET(): Promise<Response> {
  const ok = await officeReady();
  return new Response(ok ? "ok" : "not yet", {
    status: ok ? 200 : 503,
    headers: { "cache-control": "no-store" },
  });
}
