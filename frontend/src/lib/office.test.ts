import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The session and the token are Auth0's business; these tests decide what
// Auth0 would have said, and check what the forwarding does with it.
const session = vi.hoisted(() => ({
  user: { sub: "google-oauth2|alice" } as unknown,
  token: "eyJ.alices.token" as string | null,
}));
vi.mock("@/lib/auth0", () => ({
  authOff: () => false,
  auth0: () => ({
    getSession: async () => (session.user ? { user: session.user } : null),
    getAccessToken: async () => {
      if (!session.token) throw new Error("refresh failed");
      return { token: session.token };
    },
  }),
}));

import {
  browserLocation,
  clientIp,
  forwardPreview,
  forwardToOffice,
  officePath,
  showcaseAddress,
} from "@/lib/office";

const OFFICE = "http://127.0.0.1:8000";

function stubOffice(res: Response) {
  const calls: { url: string; init: RequestInit }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init: RequestInit) => {
      calls.push({ url, init });
      return Promise.resolve(res);
    })
  );
  return calls;
}

const request = (path: string, init?: ConstructorParameters<typeof NextRequest>[1]) =>
  new NextRequest(`http://localhost:3000${path}`, init);

beforeEach(() => {
  session.user = { sub: "google-oauth2|alice" };
  session.token = "eyJ.alices.token";
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("forwardToOffice", () => {
  it("forwardToOffice_signedIn_addsTheTokenAndDropsTheCookie", async () => {
    const calls = stubOffice(Response.json({ items: [] }));
    const res = await forwardToOffice(
      request("/api/v1/projects?limit=5", {
        headers: { cookie: "appSession=secret", authorization: "Bearer forged", accept: "*/*" },
      }),
      "/v1/projects"
    );
    expect(res.status).toBe(200);
    expect(calls[0].url).toBe(`${OFFICE}/v1/projects?limit=5`);
    const sent = new Headers(calls[0].init.headers);
    expect(sent.get("authorization")).toBe("Bearer eyJ.alices.token");
    expect(sent.get("cookie")).toBeNull();
    expect(sent.get("accept")).toBe("*/*");
  });

  it("forwardToOffice_noSession_is401AndNeverCallsTheOffice", async () => {
    session.user = null;
    const calls = stubOffice(Response.json({}));
    const res = await forwardToOffice(request("/api/v1/projects"), "/v1/projects");
    expect(res.status).toBe(401);
    expect(res.headers.get("content-type")).toBe("application/problem+json");
    expect(calls).toHaveLength(0);
  });

  it("forwardToOffice_tokenCannotBeRenewed_is401", async () => {
    session.token = null;
    stubOffice(Response.json({}));
    const res = await forwardToOffice(request("/api/v1/projects"), "/v1/projects");
    expect(res.status).toBe(401);
  });

  it("forwardToOffice_pathOutsideTheApi_is404", async () => {
    const calls = stubOffice(Response.json({}));
    for (const path of ["/docs", "/openapi.json", "/health", "/projects/x/files/a", "/v1"]) {
      expect((await forwardToOffice(request(`/api${path}`), path)).status).toBe(404);
    }
    expect(calls).toHaveLength(0);
  });

  it("forwardToOffice_officeDown_is502", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.reject(new TypeError("fetch failed")))
    );
    const res = await forwardToOffice(request("/api/v1/projects"), "/v1/projects");
    expect(res.status).toBe(502);
  });

  it("forwardToOffice_body_isPassedOnWithItsMethod", async () => {
    const calls = stubOffice(Response.json({ id: "run_1" }, { status: 202 }));
    const res = await forwardToOffice(
      request("/api/v1/projects/p1/gate/answers", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ choice: 1 }),
      }),
      "/v1/projects/p1/gate/answers"
    );
    expect(res.status).toBe(202);
    expect(calls[0].init.method).toBe("POST");
    expect(new TextDecoder().decode(calls[0].init.body as ArrayBuffer)).toBe('{"choice":1}');
  });

  it("forwardToOffice_response_keepsSafeHeadersOnly", async () => {
    stubOffice(
      new Response("{}", {
        status: 202,
        headers: {
          "content-type": "application/json",
          location: "/v1/projects/p1/runs/run_1",
          "content-encoding": "gzip",
          server: "uvicorn",
        },
      })
    );
    const res = await forwardToOffice(
      request("/api/v1/projects/p1/runs", { method: "POST" }),
      "/v1/projects/p1/runs"
    );
    expect(res.headers.get("location")).toBe("/api/v1/projects/p1/runs/run_1");
    expect(res.headers.get("content-encoding")).toBeNull();
    expect(res.headers.get("server")).toBeNull();
  });
});

describe("a built site and the console kept apart", () => {
  const KEY = `p-${"a".repeat(32)}`;
  const html = () =>
    new Response("<html><head></head><body>hi</body></html>", {
      headers: { "content-type": "text/html; charset=utf-8" },
    });

  it("forwardToOffice_fromAnotherSitesPage_is403AndNeverCallsTheOffice", async () => {
    const calls = stubOffice(Response.json({}));
    for (const site of ["same-site", "cross-site"]) {
      const res = await forwardToOffice(
        request("/api/v1/projects/p1/runs", {
          method: "POST",
          headers: { "sec-fetch-site": site, cookie: "appSession=real" },
        }),
        "/v1/projects/p1/runs"
      );
      expect(res.status).toBe(403);
    }
    expect(calls).toHaveLength(0);
  });

  it("forwardToOffice_neverServesABuiltSite", async () => {
    const calls = stubOffice(html());
    const res = await forwardToOffice(request("/x"), "/projects/p1/preview/");
    expect(res.status).toBe(404);
    expect(calls).toHaveLength(0);
  });

  it("forwardToOffice_aFileOpenedOnItsOwn_cannotRunScripts", async () => {
    stubOffice(html());
    const res = await forwardToOffice(request("/api/x"), "/v1/projects/p1/files/evil.html");
    expect(res.headers.get("content-security-policy")).toMatch(/^sandbox;/);
    expect(res.headers.get("x-content-type-options")).toBe("nosniff");
  });

  it("forwardPreview_sendsTheKeyAndNoToken_andAddsTheInspector", async () => {
    const calls = stubOffice(html());
    const res = await forwardPreview(request("/projects/p1/preview/"), KEY);
    const sent = new Headers(calls[0].init.headers);
    expect(sent.get("x-sparrow-preview-key")).toBe(KEY);
    expect(sent.get("authorization")).toBeNull();
    expect(await res.text()).toContain("preview-inspector.js");
    expect(res.headers.get("content-security-policy")).toBe(
      "frame-ancestors http://localhost:3000"
    );
    expect((await forwardPreview(request("/api/v1/projects"), KEY)).status).toBe(404);
  });
});

describe("clientIp", () => {
  it("clientIp_behindCloudflare_prefersCfConnectingIp", () => {
    const req = request("/api/v1/projects", {
      headers: { "cf-connecting-ip": "203.0.113.9", "x-forwarded-for": "10.0.0.1" },
    });
    expect(clientIp(req)).toBe("203.0.113.9");
  });

  it("clientIp_forwardedChain_takesTheFirstHop", () => {
    const req = request("/api/v1/projects", {
      headers: { "x-forwarded-for": "198.51.100.7, 10.0.0.1" },
    });
    expect(clientIp(req)).toBe("198.51.100.7");
  });

  it("forwardToOffice_namesTheVisitorToTheOffice", async () => {
    const calls = stubOffice(Response.json({}));
    await forwardToOffice(
      request("/api/v1/projects", { headers: { "cf-connecting-ip": "203.0.113.9" } }),
      "/v1/projects"
    );
    expect(new Headers(calls[0].init.headers).get("x-sparrow-client-ip")).toBe("203.0.113.9");
  });
});

describe("office paths", () => {
  it("officePath_previewWithoutSlash_getsOne", () => {
    expect(officePath("/projects/p1/preview")).toBe("/projects/p1/preview/");
    expect(officePath("/projects/p1/preview/pricing/")).toBe("/projects/p1/preview/pricing/");
    expect(officePath("/v1/projects")).toBe("/v1/projects");
  });

  it("browserLocation_officeAddress_becomesThisOrigin", () => {
    expect(browserLocation(`${OFFICE}/projects/p1/preview/`)).toBe("/projects/p1/preview/");
    expect(browserLocation("/v1/projects/p1")).toBe("/api/v1/projects/p1");
  });
});

describe("showcaseAddress", () => {
  it("showcaseAddress_listedSite_returnsItsAddressWithoutASession", async () => {
    const calls = stubOffice(Response.json({ url: "https://p-x.sites.example/" }));
    expect(await showcaseAddress("umbra-flats")).toBe("https://p-x.sites.example/");
    expect(calls[0].url).toBe(`${OFFICE}/showcase/umbra-flats`);
    expect(calls[0].init.headers).toBeUndefined();
  });

  it("showcaseAddress_nameWithAPath_cannotReachAnotherRoute", async () => {
    const calls = stubOffice(new Response(null, { status: 404 }));
    expect(await showcaseAddress("../v1/projects")).toBeNull();
    expect(calls[0].url).toBe(`${OFFICE}/showcase/..%2Fv1%2Fprojects`);
  });

  it("showcaseAddress_officeDown_returnsNull", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("refused")));
    expect(await showcaseAddress("umbra-flats")).toBeNull();
  });
});
