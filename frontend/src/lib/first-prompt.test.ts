import { describe, expect, it } from "vitest";
import { PROMPT_MAX, clearFirstPrompt, readFirstPrompt, saveFirstPrompt } from "./first-prompt";

function memory() {
  const kept = new Map<string, string>();
  return {
    getItem: (k: string) => kept.get(k) ?? null,
    setItem: (k: string, v: string) => void kept.set(k, v),
    removeItem: (k: string) => void kept.delete(k),
  };
}

describe("first prompt", () => {
  it("firstPrompt_saved_isReadUntilCleared", () => {
    const store = memory();
    saveFirstPrompt("a bakery", store, 0);
    expect(readFirstPrompt(store, 1000)).toBe("a bakery");
    clearFirstPrompt(store);
    expect(readFirstPrompt(store, 1000)).toBe("");
  });

  it("firstPrompt_dayOld_isForgotten", () => {
    const store = memory();
    saveFirstPrompt("a bakery", store, 0);
    expect(readFirstPrompt(store, 25 * 3600_000)).toBe("");
  });

  it("firstPrompt_tooLongOrBroken_isHandled", () => {
    const store = memory();
    saveFirstPrompt("x".repeat(9000), store, 0);
    expect(readFirstPrompt(store, 1)).toHaveLength(PROMPT_MAX);
    for (const junk of ["{", "null", "3", '{"text":3,"at":0}']) {
      store.setItem("sparrow:first-prompt", junk);
      expect(readFirstPrompt(store, 1)).toBe("");
    }
  });

  it("firstPrompt_storageBlocked_doesNotThrow", () => {
    const blocked = () => {
      throw new Error("denied");
    };
    const store = { getItem: blocked, setItem: blocked, removeItem: blocked };
    saveFirstPrompt("a", store);
    clearFirstPrompt(store);
    expect(readFirstPrompt(store)).toBe("");
  });
});
