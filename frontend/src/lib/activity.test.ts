import { describe, expect, it } from "vitest";
import { installActivity } from "./activity";

describe("activity", () => {
  it("activity_constantMovement_sendsOncePerTwoMinutes", () => {
    const win = new EventTarget() as unknown as Window;
    let clock = 0;
    let sent = 0;
    const stop = installActivity(
      win,
      () => (sent += 1),
      () => clock
    );
    expect(sent).toBe(0);
    for (; clock < 240_000; clock += 1000) win.dispatchEvent(new Event("pointermove"));
    expect(sent).toBe(2);
    stop();
    clock += 999_999;
    win.dispatchEvent(new Event("keydown"));
    expect(sent).toBe(2);
  });
});
