/**
 * Runs before every request (Next 16's `proxy`, formerly middleware).
 *
 * 1. `auth0().middleware` serves Auth0's own routes — /auth/login,
 *    /auth/callback, /auth/logout, /auth/profile — and extends ("rolls") the
 *    session cookie on activity. That is why the matcher is broad, /api
 *    included: an owner watching a 40-minute run makes API requests and
 *    navigates nowhere, and must not be signed out for it.
 * 2. The landing page is for everyone, and is what a signed-out visitor to
 *    `/` gets. Any other page requested without a session is sent to the login
 *    page, and back to where it was going afterwards. /api answers 401 itself instead
 *    (`src/lib/office.ts`): a redirect is useless to `fetch`.
 *
 * 3. A built site's own address gets that site and nothing else.
 *
 * This is a convenience, not the lock. The lock is the office checking the
 * token on every request; this only decides where a signed-out browser goes.
 */
import { NextResponse, type NextRequest } from "next/server";

import { auth0, authOff } from "@/lib/auth0";
import { previewKey, servedOnPreviewHost } from "@/lib/preview-host";

export async function proxy(request: NextRequest) {
  const { pathname, search } = request.nextUrl;
  // A built site's own address: nothing of the console exists there.
  if (previewKey(request)) {
    return servedOnPreviewHost(pathname)
      ? NextResponse.next()
      : new NextResponse("Not found", { status: 404 });
  }
  // The front door's own addresses (cloudflare/front). Reaching here means there
  // is none, and a plain "no" is how the browser learns that nothing sleeps.
  if (pathname.startsWith("/_sparrow/")) return new NextResponse("Not found", { status: 404 });
  if (authOff() || isPublic(pathname)) return unframed(NextResponse.next());

  const response = await auth0().middleware(request);
  if (pathname.startsWith("/auth/") || pathname.startsWith("/api/")) return response;

  const session = await auth0().getSession(request);
  if (!session) {
    if (pathname === "/") {
      return NextResponse.redirect(new URL("/welcome", request.nextUrl.origin));
    }
    const login = new URL("/auth/login", request.nextUrl.origin);
    login.searchParams.set("returnTo", `${pathname}${search}`);
    return NextResponse.redirect(login);
  }
  return unframed(response);
}

/** The landing page, its pictures, the links to the sites it shows, the tab icon,
 *  and what a visitor sees before there is a session: /start, /waking, /ready. */
function isPublic(path: string): boolean {
  return /^\/(welcome$|start$|waking$|ready$|welcome\/|showcase\/|icon\.svg$)/.test(path);
}

/** No other site may show the console inside itself: a page laid over it could
 *  steer the user's clicks onto Build. */
function unframed(response: NextResponse): NextResponse {
  response.headers.set("content-security-policy", "frame-ancestors 'none'");
  return response;
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico|sitemap.xml|robots.txt).*)"],
};
