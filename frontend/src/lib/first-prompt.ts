/**
 * What a visitor typed on /start, before they had an account, for the prompt box
 * to open with after sign-up. localStorage, not sessionStorage: confirming an
 * e-mail address can finish the sign-up in another tab.
 */
const KEY = "sparrow:first-prompt";
const KEEP_MS = 24 * 3600_000;
export const PROMPT_MAX = 4_000;

type Store = Pick<Storage, "getItem" | "setItem" | "removeItem">;

export function saveFirstPrompt(text: string, store: Store = localStorage, now = Date.now()): void {
  try {
    store.setItem(KEY, JSON.stringify({ text: text.slice(0, PROMPT_MAX), at: now }));
  } catch {
    // Storage switched off or full: they type it again, nothing else breaks.
  }
}

export function readFirstPrompt(store: Store = localStorage, now = Date.now()): string {
  try {
    const saved: unknown = JSON.parse(store.getItem(KEY) ?? "null");
    if (typeof saved !== "object" || saved === null) return "";
    const { text, at } = saved as { text?: unknown; at?: unknown };
    if (typeof text === "string" && typeof at === "number" && now - at < KEEP_MS) {
      return text.slice(0, PROMPT_MAX);
    }
    store.removeItem(KEY);
  } catch {
    // Unreadable or switched off: the box opens empty, as it always did.
  }
  return "";
}

export function clearFirstPrompt(store: Store = localStorage): void {
  try {
    store.removeItem(KEY);
  } catch {
    // Storage switched off: there is nothing to clear.
  }
}
