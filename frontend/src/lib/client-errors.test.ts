import { describe, expect, it } from "vitest";
import {
  MAX_REPORTS,
  createReporter,
  describeReason,
  type ClientErrorReport,
} from "./client-errors";

function collect() {
  const sent: ClientErrorReport[] = [];
  return {
    sent,
    report: createReporter(
      () => "/build",
      (r) => sent.push(r)
    ),
  };
}

describe("client error reporter", () => {
  it("reporter_sameMessageTwice_sendsOnce", () => {
    const { sent, report } = collect();
    report("boom", "at x");
    report("boom", "at x");
    expect(sent).toEqual([{ message: "boom", stack: "at x", url: "/build" }]);
  });

  it("reporter_renderLoop_stopsAtTheCap", () => {
    const { sent, report } = collect();
    for (let i = 0; i < 50; i++) report(`boom ${i}`);
    expect(sent).toHaveLength(MAX_REPORTS);
  });

  it("reporter_hugeStack_isClipped", () => {
    const { sent, report } = collect();
    report("x".repeat(900), "y".repeat(9000));
    expect(sent[0].message).toHaveLength(500);
    expect(sent[0].stack).toHaveLength(4000);
  });

  it("reporter_emptyMessage_sendsNothing", () => {
    const { sent, report } = collect();
    report("");
    expect(sent).toHaveLength(0);
  });

  it("describeReason_nonError_isStringified", () => {
    expect(describeReason("nope")).toEqual(["nope", ""]);
    const [message] = describeReason(new TypeError("bad"));
    expect(message).toBe("bad");
  });
});
