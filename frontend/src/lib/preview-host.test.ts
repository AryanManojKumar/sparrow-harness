import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";

import {
  fromAnotherSite,
  previewKey,
  servedOnPreviewHost,
  withInspector,
} from "@/lib/preview-host";

const KEY = `p-${"a2".repeat(16)}`;
const request = (host: string, headers: Record<string, string> = {}) =>
  new NextRequest("http://127.0.0.1:3000/x", { headers: { host, ...headers } });

describe("previewKey", () => {
  it("previewKey_onlyAKeyedHostIsAPreview", () => {
    expect(previewKey(request(`${KEY}.localhost:3000`))).toBe(KEY);
    expect(previewKey(request(`${KEY.toUpperCase()}.sites.example`))).toBe(KEY);
    for (const host of ["localhost:3000", "sparrow.example", "p-short.sites.example", KEY]) {
      expect(previewKey(request(host))).toBeNull();
    }
  });
});

describe("servedOnPreviewHost", () => {
  it("servedOnPreviewHost_builtSitesAndTheInspectorOnly", () => {
    expect(servedOnPreviewHost("/projects/a-site/preview/pricing/")).toBe(true);
    expect(servedOnPreviewHost("/preview-inspector.js")).toBe(true);
    for (const path of ["/", "/build", "/api/v1/projects", "/auth/login", "/projects/a/previews"]) {
      expect(servedOnPreviewHost(path)).toBe(false);
    }
  });
});

describe("fromAnotherSite", () => {
  it("fromAnotherSite_aPageOnAnyOtherAddress_isRefusedEvenASubdomain", () => {
    const from = (site: string) => fromAnotherSite(request("h", { "sec-fetch-site": site }));
    expect(from("same-origin")).toBe(false);
    expect(from("none")).toBe(false);
    expect(from("same-site")).toBe(true);
    expect(from("cross-site")).toBe(true);
  });

  it("fromAnotherSite_oldBrowser_comparesOriginWithHost", () => {
    expect(fromAnotherSite(request("a.example"))).toBe(false);
    expect(fromAnotherSite(request("a.example", { origin: "https://a.example" }))).toBe(false);
    expect(fromAnotherSite(request("a.example", { origin: "https://b.example" }))).toBe(true);
    expect(fromAnotherSite(request("a.example", { origin: "null" }))).toBe(true);
  });
});

describe("withInspector", () => {
  it("withInspector_addsOneScriptInsideTheHead", () => {
    expect(withInspector("<html><head><title>x</title></head><body></body></html>")).toBe(
      '<html><head><title>x</title><script async src="/preview-inspector.js"></script></head><body></body></html>'
    );
    expect(withInspector("<p>x</p>")).toContain("preview-inspector.js");
  });
});
