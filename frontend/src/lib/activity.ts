/**
 * Tells the office a person is really here, so the server stays on. Only moving,
 * typing, scrolling or tapping counts: a tab left open must not keep it awake.
 */
const EVERY_MS = 2 * 60_000;
const SIGNS = ["pointerdown", "pointermove", "keydown", "wheel", "touchstart"] as const;

/** Plain fetch, not `call()`: a signal must never send the page to sign in. */
function send(): void {
  fetch("/api/v1/activity", { method: "POST" }).catch(() => {
    // The next sign of life tries again.
  });
}

export function installActivity(
  win: Pick<Window, "addEventListener" | "removeEventListener">,
  deliver: () => void = send,
  now: () => number = Date.now
): () => void {
  let last = -Infinity;
  const seen = () => {
    if (now() - last < EVERY_MS) return;
    last = now();
    deliver();
  };
  for (const sign of SIGNS) win.addEventListener(sign, seen, { passive: true });
  return () => {
    for (const sign of SIGNS) win.removeEventListener(sign, seen);
  };
}
