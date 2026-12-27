/**
 * Getting the server ready. It sleeps when nobody is building; the front door
 * (cloudflare/front) answers meanwhile and starts it when a person asks.
 *
 * Without a front door (a laptop, a server that never sleeps) `/_sparrow/ready`
 * does not exist, which means the same as ready.
 */

const TURNSTILE = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
const POLL_MS = 3_000;
const RETRY_MS = 15_000;
const TRIES = 3;
/** A start takes about a minute. Past this, say so instead of spinning. */
const GIVE_UP_MS = 8 * 60_000;

/** What the page says. `closed`: the hours for the day or month are used up. */
export type Waking = "preparing" | "ready" | "closed-day" | "closed-month" | "failed";

export interface FrontDoor {
  ready(signal: AbortSignal): Promise<Answer>;
  /** Proves a person is here and asks for the server. */
  wake(sitekey: string | null, signal: AbortSignal): Promise<Answer>;
  pause(ms: number): Promise<void>;
  now(): number;
}

interface Answer {
  state: string;
  over?: string;
  sitekey?: string | null;
}

/** Ask, wake if needed, wait. Reports each change; ends at ready, closed or failed. */
export async function prepare(
  door: FrontDoor,
  report: (now: Waking) => void,
  signal: AbortSignal
): Promise<void> {
  const until = door.now() + GIVE_UP_MS;
  let tries = 0;
  report("preparing");
  while (!signal.aborted && door.now() < until) {
    let said = await door.ready(signal);
    if (["asleep", "failed", "slow"].includes(said.state)) {
      if (tries >= TRIES) break;
      if (tries > 0) await door.pause(RETRY_MS);
      tries += 1;
      if (signal.aborted) return;
      said = await door.wake(said.sitekey ?? null, signal);
    }
    if (signal.aborted) return;
    if (said.state === "ready") return report("ready");
    if (said.state === "closed") {
      return report(said.over === "month" ? "closed-month" : "closed-day");
    }
    await door.pause(POLL_MS);
  }
  if (!signal.aborted) report("failed");
}

/** The real one. `box` is where Cloudflare may show its "are you human" box. */
export function frontDoor(box: HTMLElement): FrontDoor {
  return {
    async ready(signal) {
      try {
        const res = await fetch("/_sparrow/ready", { cache: "no-store", signal });
        if (res.status === 404) return { state: "ready" };
        return res.ok ? ((await res.json()) as Answer) : { state: "unknown" };
      } catch {
        return { state: "unknown" }; // offline for a moment: ask again
      }
    },
    async wake(sitekey, signal) {
      try {
        const token = sitekey ? await personToken(sitekey, box, signal) : "";
        const res = await fetch("/_sparrow/wake", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ token }),
          signal,
        });
        return (await res.json()) as Answer;
      } catch {
        return { state: "failed" };
      }
    },
    pause: (ms) => new Promise((done) => setTimeout(done, ms)),
    now: () => Date.now(),
  };
}

interface Turnstile {
  render(box: HTMLElement, options: Record<string, unknown>): string;
  remove(id: string): void;
}

let script: Promise<Turnstile> | null = null;

/** The one outside script in the console: Cloudflare's check that a person is
 *  here, or a bot could keep the server on. Loaded only when it must be woken. */
function turnstile(): Promise<Turnstile> {
  script ??= new Promise<Turnstile>((done, fail) => {
    const tag = document.createElement("script");
    tag.src = TURNSTILE;
    tag.onload = () => {
      const api = (window as Window & { turnstile?: Turnstile }).turnstile;
      if (api) done(api);
      else fail(new Error("the check did not load"));
    };
    tag.onerror = () => {
      script = null;
      tag.remove();
      fail(new Error("the check did not load"));
    };
    document.head.append(tag);
  });
  return script;
}

async function personToken(
  sitekey: string,
  box: HTMLElement,
  signal: AbortSignal
): Promise<string> {
  const api = await turnstile();
  if (signal.aborted) throw new Error("left");
  let id = "";
  try {
    return await new Promise<string>((done, fail) => {
      signal.addEventListener("abort", () => fail(new Error("left")), { once: true });
      id = api.render(box, {
        sitekey,
        theme: "dark",
        appearance: "interaction-only",
        callback: done,
        "error-callback": () => fail(new Error("the check failed")),
      });
    });
  } finally {
    if (id) api.remove(id);
  }
}

/** Where to go once ready: a page of this site, never another one. */
export function nextPage(search: string, origin: string): string {
  const wanted = new URLSearchParams(search).get("next") ?? "/";
  let url: URL;
  try {
    url = new URL(wanted, origin);
  } catch {
    return "/";
  }
  if (url.origin !== origin || !wanted.startsWith("/")) return "/";
  if (/^\/(waking|api|_sparrow)(\/|$)/.test(url.pathname)) return "/";
  return `${url.pathname}${url.search}`;
}
