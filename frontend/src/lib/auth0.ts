/**
 * The console's Auth0 client. Server-side only: it reads AUTH0_CLIENT_SECRET
 * and AUTH0_SECRET, which must never reach the browser bundle — nothing under
 * `src/components` imports this file.
 *
 * The session lives in one encrypted, HttpOnly cookie that the browser sends
 * back on its own. Inside it is the user's access token for the Sparrow API;
 * the browser never sees that token, because the only code that reads it is
 * the forwarding route in `office.ts`, which runs on the server.
 */
import { Auth0Client } from "@auth0/nextjs-auth0/server";

/** Local development without Auth0: no login, and requests reach the office
 *  with no token. The office has to be told the same (SPARROW_AUTH=off there
 *  too), so turning this on by mistake in production locks everyone out
 *  rather than letting everyone in. */
export function authOff(): boolean {
  return (process.env.SPARROW_AUTH ?? "").trim().toLowerCase() === "off";
}

let client: Auth0Client | null = null;

/** Built on first use, not at import: the constructor throws without
 *  AUTH0_DOMAIN, and with sign-in off there is no domain to give it. */
export function auth0(): Auth0Client {
  client ??= new Auth0Client({
    authorizationParameters: {
      // The token is issued FOR the Sparrow API: the office rejects one whose
      // audience is anything else. `offline_access` gets a refresh token, so
      // an access token can stay short-lived and be renewed on the server.
      audience: process.env.AUTH0_AUDIENCE,
      scope: "openid profile email offline_access",
    },
    // Off: the SDK would otherwise serve the access token to browser
    // JavaScript at /auth/access-token, which is exactly what this design
    // exists to prevent — an XSS could read it and replay it elsewhere.
    enableAccessTokenEndpoint: false,
    session: {
      rolling: true,
      // Signed out after 2 hours without a request, and after 24 hours
      // whatever happens. A copied cookie is worth a day at most.
      inactivityDuration: 2 * 60 * 60,
      absoluteDuration: 24 * 60 * 60,
    },
  });
  return client;
}
