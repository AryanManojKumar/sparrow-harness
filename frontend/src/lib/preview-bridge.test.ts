import { describe, expect, it } from "vitest";

import { previewOrigin, readPreviewMessage } from "@/lib/preview-bridge";

const frame = {} as MessageEventSource;
const ORIGIN = "https://p-abc.sites.example";
const read = (data: unknown, over: { source?: MessageEventSource; origin?: string } = {}) =>
  readPreviewMessage({ source: frame, origin: ORIGIN, data, ...over }, frame, ORIGIN);

describe("readPreviewMessage", () => {
  it("readPreviewMessage_fromAnotherWindowOrOrigin_isIgnored", () => {
    const m = { sparrow: 1, type: "cancel" };
    expect(read(m)).toEqual({ type: "cancel" });
    expect(read(m, { source: {} as MessageEventSource })).toBeNull();
    expect(read(m, { origin: "https://evil.example" })).toBeNull();
    expect(readPreviewMessage({ source: null, origin: ORIGIN, data: m }, null, ORIGIN)).toBeNull();
    expect(readPreviewMessage({ source: frame, origin: "null", data: m }, frame, null)).toBeNull();
  });

  it("readPreviewMessage_unknownShapes_areIgnored", () => {
    for (const data of [null, "x", 4, {}, { type: "cancel" }, { sparrow: 1, type: "run" }]) {
      expect(read(data)).toBeNull();
    }
  });

  it("readPreviewMessage_page_acceptsOnlyAPlainSitePath", () => {
    const page = (path: unknown) => read({ sparrow: 1, type: "page", path });
    expect(page("/pricing/")).toEqual({ type: "page", path: "/pricing/" });
    for (const bad of ["//evil.example", "https://evil.example", "/a?b", "/\\evil", "", 7]) {
      expect(page(bad)).toBeNull();
    }
  });

  it("readPreviewMessage_picked_keepsKnownFieldsAndCutsThemToSize", () => {
    const m = read({
      sparrow: 1,
      type: "picked",
      element: { tag: "h1", text: "x".repeat(9999), label: 5, page: "//evil", html: {}, extra: 1 },
    });
    expect(m).toMatchObject({
      type: "picked",
      element: { tag: "h1", label: "h1", page: "/", html: "", block: "" },
    });
    if (m?.type !== "picked") throw new Error("not picked");
    expect(m.element.text).toHaveLength(400);
    expect(m.element).not.toHaveProperty("extra");
    expect(read({ sparrow: 1, type: "picked", element: { text: "no tag" } })).toBeNull();
  });
});

describe("previewOrigin", () => {
  it("previewOrigin_address_isItsOriginOrNull", () => {
    expect(previewOrigin("http://p-a.localhost:3000/projects/x/preview/")).toBe(
      "http://p-a.localhost:3000"
    );
    expect(previewOrigin("/projects/x/preview/")).toBeNull();
    expect(previewOrigin(undefined)).toBeNull();
  });
});
