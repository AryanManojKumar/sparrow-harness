import { afterEach, describe, expect, it, vi } from "vitest";

import {
  advance,
  interview,
  listProjects,
  projectStatus,
  slugify,
  studioRoom,
  studioTurn,
  studioUndo,
} from "@/lib/api";

const API = "/api";

/** Replaces fetch with a list of canned responses, served in order, and
 *  records every call so a test can check what was asked for. */
function stubFetch(...responses: Response[]) {
  const calls: { url: string; method: string; body?: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      calls.push({ url, method: init?.method ?? "GET", body: init?.body });
      const next = responses.shift();
      if (!next) throw new Error(`unexpected fetch: ${url}`);
      return Promise.resolve(next);
    })
  );
  return calls;
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("listProjects", () => {
  it("listProjects_twoPages_followsCursorAndKeepsOrder", async () => {
    const calls = stubFetch(
      json({ items: [{ project_id: "c" }, { project_id: "b" }], next_cursor: "abc=" }),
      json({ items: [{ project_id: "a" }], next_cursor: null })
    );
    const rows = await listProjects();
    expect(rows.map((r) => r.project_id)).toEqual(["c", "b", "a"]);
    expect(calls.map((c) => c.url)).toEqual([
      `${API}/v1/projects?limit=200`,
      `${API}/v1/projects?limit=200&cursor=abc%3D`,
    ]);
  });

  it("listProjects_serverError_throws", async () => {
    stubFetch(json({ detail: "boom" }, 500));
    await expect(listProjects()).rejects.toThrow(/list projects failed \(500\)/);
  });
});

describe("advance", () => {
  it("advance_startsRunThenReadsThatRunsEvents", async () => {
    const calls = stubFetch(
      json({ id: "run_1", links: { events: "/v1/projects/p1/runs/run_1/events" } }, 202),
      new Response('data: {"stage":"build","kind":"done"}\n\nevent: end\ndata: {}\n\n')
    );
    const seen: string[] = [];
    await advance("p1", (e) => seen.push(e.kind));
    expect(calls).toEqual([
      { url: `${API}/v1/projects/p1/runs`, method: "POST", body: undefined },
      { url: `${API}/v1/projects/p1/runs/run_1/events`, method: "GET", body: undefined },
    ]);
    expect(seen).toEqual(["done"]);
  });

  it("advance_startRefused_throwsWithoutReadingEvents", async () => {
    const calls = stubFetch(json({ detail: "in the studio" }, 409));
    await expect(advance("p1", () => {})).rejects.toThrow(/advance failed \(409\)/);
    expect(calls).toHaveLength(1);
  });
});

describe("studio", () => {
  it("studioUndo_isARestoreOfPrevious", async () => {
    const calls = stubFetch(json({ checkpoint: "new" }, 201));
    await studioUndo("p1");
    expect(calls[0]).toMatchObject({
      url: `${API}/v1/projects/p1/studio/restores`,
      method: "POST",
      body: JSON.stringify({ checkpoint_id: "previous" }),
    });
  });

  it("studioRoom_refusedOrOffline_staysQuiet", async () => {
    const calls = stubFetch(json({ detail: "too many" }, 429));
    await studioRoom("p1");
    expect(calls[0]).toMatchObject({
      url: `${API}/v1/projects/p1/studio/room`,
      method: "POST",
    });
  });

  it("interview_atALimit_saysOnlyTheReason", async () => {
    stubFetch(json({ status: 429, detail: "Today's AI limit is reached." }, 429));
    await expect(interview("a bakery")).rejects.toThrow(/^Today's AI limit is reached\.$/);
  });

  it("studioTurn_problemDetail_surfacesTheDetailString", async () => {
    stubFetch(
      json({ type: "about:blank", title: "Conflict", status: 409, detail: "still generating" }, 409)
    );
    await expect(studioTurn("p1", "add pricing", () => {})).rejects.toThrow(/^still generating$/);
  });

  it("studioTurn_nonJsonError_surfacesTheRawBody", async () => {
    stubFetch(new Response("<html>bad gateway</html>", { status: 502 }));
    await expect(studioTurn("p1", "x", () => {})).rejects.toThrow("<html>bad gateway</html>");
  });
});

// A project id becomes a directory on the backend, which validates it against
// ^[a-z0-9][a-z0-9_-]{0,63}$ (workshop/store.py) — every id slugify makes must pass.
const BACKEND_PID = /^[a-z0-9][a-z0-9_-]{0,63}$/;

describe("slugify", () => {
  it("slugify_prompt_lowercaseHyphenatedWithSuffix", () => {
    const id = slugify("Website for Tabby Hours, a cat café in Pune");
    expect(id).toMatch(/^website-for-tabby-hours-a-cat-caf-in-pun-[a-z0-9]{1,5}$/);
  });

  it("slugify_anyInput_passesBackendIdRule", () => {
    for (const text of ["Tabby Hours", "!!!", "", "   ", "日本語のサイト", "a".repeat(200)]) {
      expect(slugify(text)).toMatch(BACKEND_PID);
    }
  });

  it("slugify_onlySymbols_fallsBackToProject", () => {
    expect(slugify("!!!")).toMatch(/^project-/);
  });
});

describe("projectStatus", () => {
  it("projectStatus_inTheStudio_isDoneWhateverStageWasRecorded", () => {
    expect(projectStatus({ in_studio: true, stage: "verify" })).toBe("done");
    expect(projectStatus({ in_studio: true, stage: "gate:preview" })).toBe("done");
  });

  it("projectStatus_notInTheStudio_followsTheRunAndTheStage", () => {
    expect(projectStatus({ running: true, stage: "verify" })).toBe("running");
    expect(projectStatus({ stage: "gate:design" })).toBe("waiting");
    expect(projectStatus({ stage: "verify" })).toBe("stopped");
    expect(projectStatus({ stage: "done" })).toBe("done");
  });
});
