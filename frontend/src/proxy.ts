/**
 * Runs before every request (Next 16's `proxy`, formerly middleware).
 *
 * 1. `auth0().middleware` serves Auth0's own routes — /auth/login,
 *    /auth/callback, /auth/logout, /auth/profile — and extends ("rolls") the
 *    session cookie on activity. That is why the matcher is broad, /api
 *    included: an owner watching a 40-minute run makes API requests and
 *    navigates nowhere, and must not be signed out for it.
 * 2. A page requested without a session is sent to the login page, and back
 *    to where it was going afterwards. /api answers 401 itself instead
 *    (`src/lib/office.ts`): a redirect is useless to `fetch`.
 *
 * This is a convenience, not the lock. The lock is the office checking the
 * token on every request; this only decides where a signed-out browser goes.
 */
import { NextResponse, type NextRequest } from "next/server";

import { auth0, authOff } from "@/lib/auth0";

export async function proxy(request: NextRequest) {
  if (authOff()) return NextResponse.next();

  const response = await auth0().middleware(request);
  const { pathname, search } = request.nextUrl;
  if (pathname.startsWith("/auth/") || pathname.startsWith("/api/")) return response;

  const session = await auth0().getSession(request);
  if (!session) {
    const login = new URL("/auth/login", request.nextUrl.origin);
    login.searchParams.set("returnTo", `${pathname}${search}`);
    return NextResponse.redirect(login);
  }
  return response;
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico|sitemap.xml|robots.txt).*)"],
};
