import { describe, expect, it } from "vitest";
import { nextPage, prepare, type FrontDoor, type Waking } from "./waking";

/** A front door that gives these answers in order, then the last one again. */
function door(ready: string[], wake: string[] = ["starting"]) {
  let clock = 0;
  const calls = { wake: 0 };
  const take = (list: string[]) => (list.length > 1 ? list.shift()! : list[0]);
  const fake: FrontDoor = {
    ready: async () => ({ state: take(ready), over: "month" }),
    wake: async () => {
      calls.wake += 1;
      return { state: take(wake), over: "day" };
    },
    pause: async (ms) => {
      clock += ms;
    },
    now: () => clock,
  };
  return { fake, calls };
}

async function run(d: FrontDoor, signal = new AbortController().signal) {
  const said: Waking[] = [];
  await prepare(d, (s) => said.push(s), signal);
  return said;
}

describe("prepare", () => {
  it("prepare_alreadyReady_neverWakes", async () => {
    const { fake, calls } = door(["ready"]);
    expect(await run(fake)).toEqual(["preparing", "ready"]);
    expect(calls.wake).toBe(0);
  });

  it("prepare_asleep_wakesOnceThenWaits", async () => {
    const { fake, calls } = door(["asleep", "starting", "unknown", "ready"]);
    expect(await run(fake)).toEqual(["preparing", "ready"]);
    expect(calls.wake).toBe(1);
  });

  it("prepare_hoursUsedUp_saysWhichHours", async () => {
    expect(await run(door(["closed"]).fake)).toEqual(["preparing", "closed-month"]);
    expect(await run(door(["asleep"], ["closed"]).fake)).toEqual(["preparing", "closed-day"]);
  });

  it("prepare_keepsFailing_triesThreeTimesThenSaysSo", async () => {
    const { fake, calls } = door(["asleep"], ["failed"]);
    expect(await run(fake)).toEqual(["preparing", "failed"]);
    expect(calls.wake).toBe(3);
  });

  it("prepare_neverComesUp_givesUp", async () => {
    expect(await run(door(["starting"]).fake)).toEqual(["preparing", "failed"]);
  });

  it("prepare_pageLeft_saysNothingMore", async () => {
    const gone = new AbortController();
    gone.abort();
    expect(await run(door(["ready"]).fake, gone.signal)).toEqual(["preparing"]);
  });
});

describe("nextPage", () => {
  const at = (next: string) =>
    nextPage(`?next=${encodeURIComponent(next)}`, "https://sparrow.example");

  it("nextPage_ownPage_isKept", () => {
    expect(at("/build?id=a-1")).toBe("/build?id=a-1");
    expect(at("/auth/login?returnTo=/")).toBe("/auth/login?returnTo=/");
    expect(nextPage("", "https://sparrow.example")).toBe("/");
  });

  it("nextPage_anotherSite_goesHome", () => {
    for (const bad of [
      "//evil.example",
      "/\\evil.example",
      "https://evil.example/",
      "javascript:alert(1)",
      "/\t/evil.example",
      "/waking?next=/waking",
      "/api/v1/projects",
    ]) {
      expect(at(bad)).toBe("/");
    }
  });
});
