/**
 * Sparrow's front door. Its server sleeps when nobody is building; this does not.
 *
 * It answers the landing page and the prompt page itself, starts the server when
 * a person asks for it, and passes everything else through to the server. When
 * the server is asleep a page becomes "Preparing your workspace", which wakes it.
 *
 * It holds no user's data. Signing in happens on the server.
 */
import { check, readBody, secrets, WINDOW_SECONDS } from "../../vault/src/stamp.js";
import * as azure from "./azure.js";
import { prices } from "./money.js";

const PAGES = { "/welcome": "/welcome.html", "/start": "/start.html", "/waking": "/waking.html" };
// What Cloudflare answers for a tunnel whose far end is not there.
const NOBODY_HOME = new Set([502, 521, 522, 523, 530]);

const json = (body, status = 200, headers = {}) =>
  Response.json(body, { status, headers: { "cache-control": "no-store", ...headers } });

const hours = (value) => {
  const n = Number(value);
  return n > 0 && n < 1000 ? n : 0; // a typo keeps it shut
};
const limits = (env) => ({ day: hours(env.HOURS_DAY), month: hours(env.HOURS_MONTH) });
const keeper = (env) => env.KEEPER.get(env.KEEPER.idFromName("keeper"));
const seconds = () => Math.floor(Date.now() / 1000);

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname.startsWith("/_sparrow/")) return service(request, env, url);

    if (request.method === "GET" || request.method === "HEAD") {
      const signedIn = /(^|;\s*)__session(__\d+)?=/.test(request.headers.get("cookie") ?? "");
      const page = PAGES[url.pathname] ?? (url.pathname === "/" && !signedIn ? PAGES["/welcome"] : null);
      if (page) return own(env, request, page);
      const file = await stored(url);
      if (file) {
        const res = await own(env, request, file);
        if (res.status !== 404) return res;
      }
      const site = /^\/showcase\/([a-z0-9-]{1,64})$/.exec(url.pathname);
      const address = site && showcase(env, site[1]);
      if (address) return new Response(null, { status: 302, headers: { location: address, "cache-control": "no-store" } });
    }

    let res;
    try {
      res = await fetch(request);
    } catch {
      res = new Response(null, { status: 530 });
    }
    // The console reports an unreachable office itself, as JSON; that is its answer.
    if (!NOBODY_HOME.has(res.status) || /json/.test(res.headers.get("content-type") ?? "")) return res;
    await res.body?.cancel();
    if (request.method === "GET" && (request.headers.get("accept") ?? "").includes("text/html")) {
      const to = new URL("/waking", url);
      to.searchParams.set("next", url.pathname + url.search);
      return new Response(null, { status: 302, headers: { location: to.toString(), "cache-control": "no-store" } });
    }
    return json(
      { type: "about:blank", title: "Service Unavailable", status: 503, detail: "Your workspace was put away. Reload the page to open it again." },
      503, { "retry-after": "60", "content-type": "application/problem+json" });
  },

  async scheduled(_event, env) {
    const running = await azure.running(env);
    const now = seconds();
    const why = await keeper(env).look(now, running, limits(env));
    if (why) {
      await azure.switchOff(env);
      await tell(env, `The front door switched the server off: ${why}.`);
    }
    try {
      const open = await azure.rooms(env);
      await keeper(env).rooms(now, open.length);
      const closed = running ? 0 : await azure.closeRooms(env, open);
      if (closed) await tell(env, `The server is off and had left ${closed} container(s) running; they are deleted.`);
    } catch (e) {
      const hour = Math.floor(now / 3600);
      if (await keeper(env).once("rooms-refused", hour)) {
        await tell(env, `Containers may be running that nobody counts or closes, and cost money: ${e.message}`);
      }
    }
    for (const { what, value, text } of await keeper(env).report(now, prices(env))) {
      if (await tell(env, text)) await keeper(env).told(what, value);
    }
  },
};

/** A file of the landing page, under the name `collect.mjs` stored it by. */
async function stored(url) {
  const p = url.pathname;
  if (p.startsWith("/_next/static/") || p.startsWith("/welcome/") || p === "/icon.svg") return p;
  if (p !== "/_next/image") return null;
  const wanted = ["url", "w", "q"].map((k) => url.searchParams.get(k) ?? "").join("|");
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(wanted));
  return `/_img/${[...new Uint8Array(hash)].slice(0, 16).map((b) => b.toString(16).padStart(2, "0")).join("")}.webp`;
}

async function own(env, request, path) {
  let found = await env.ASSETS.fetch(new URL(path, request.url));
  if (found.status !== 200) return new Response(null, { status: 404 });
  if (path.endsWith(".mp4")) found = await part(found, request.headers.get("range"));
  const res = new Response(found.body, found);
  if (path.endsWith(".html")) {
    res.headers.set("content-security-policy", "frame-ancestors 'none'");
    res.headers.set("referrer-policy", "same-origin");
    res.headers.set("cache-control", "no-cache");
  } else if (path.startsWith("/_next/static/") || path.startsWith("/_img/")) {
    res.headers.set("cache-control", "public, max-age=31536000, immutable");
  }
  res.headers.set("x-content-type-options", "nosniff");
  return res;
}

/** Safari plays a film only from a server that can send a part of it. */
async function part(found, range) {
  const type = found.headers.get("content-type") ?? "video/mp4";
  const wanted = /^bytes=(\d+)-(\d*)$/.exec(range ?? "");
  if (!wanted) {
    const whole = new Response(found.body, found);
    whole.headers.set("accept-ranges", "bytes");
    return whole;
  }
  const all = await found.arrayBuffer(); // the films are under 5 MB
  const from = Number(wanted[1]);
  const to = Math.min(wanted[2] ? Number(wanted[2]) : Infinity, all.byteLength - 1);
  if (from > to) {
    return new Response(null, { status: 416, headers: { "content-range": `bytes */${all.byteLength}` } });
  }
  return new Response(all.slice(from, to + 1), {
    status: 206,
    headers: { "content-type": type, "accept-ranges": "bytes", "content-range": `bytes ${from}-${to}/${all.byteLength}` },
  });
}

function showcase(env, name) {
  try {
    const all = JSON.parse(env.SHOWCASE || "{}");
    const to = Object.hasOwn(all, name) ? all[name] : null;
    return typeof to === "string" && to.startsWith("https://") ? to : null;
  } catch {
    return null;
  }
}

async function service(request, env, url) {
  if (request.method === "GET" && url.pathname === "/_sparrow/ready") return ready(env, url);
  if (request.method === "POST" && url.pathname === "/_sparrow/wake") return wake(request, env, url);
  if (request.method === "POST" && url.pathname === "/_sparrow/pulse") return pulse(request, env);
  return json({ error: "no such thing here" }, 404);
}

async function ready(env, url) {
  const sitekey = env.TURNSTILE_SITEKEY || null;
  try {
    // A door of the server's own, so this cannot be answered by this Worker.
    const res = await fetch(new URL("/ready", url), { signal: AbortSignal.timeout(4000) });
    await res.body?.cancel();
    if (res.status === 200) return json({ state: "ready", sitekey });
  } catch {
    // Asleep, or still starting: the keeper knows which.
  }
  const { state, over } = await keeper(env).state(seconds(), limits(env));
  return json({ state, over, sitekey });
}

async function wake(request, env, url) {
  if (request.headers.get("origin") !== url.origin) return json({ error: "refused" }, 403);
  if (!env.TURNSTILE_SECRET) return json({ error: "the door is not set up" }, 503);
  const ip = request.headers.get("cf-connecting-ip") ?? "";
  if (!(await person(request, env, ip, url.hostname))) return json({ error: "please try again" }, 403);

  const now = seconds();
  const said = await keeper(env).askToWake(visitor(ip), now, limits(env));
  if (said === "starting") return json({ state: "starting" });
  if (said === "visitor") return json({ state: "failed" }, 429);
  if (said !== "start") return json({ state: "closed", over: said });
  try {
    await azure.start(env);
  } catch (e) {
    await keeper(env).failed(now);
    await tell(env, `The server would not start: ${e.message}`);
    return json({ state: "failed" }, 503);
  }
  return json({ state: "starting" });
}

/** An IPv6 visitor has billions of addresses and one network. */
function visitor(ip) {
  return ip.includes(":") ? ip.split(":").slice(0, 4).join(":") : ip;
}

/** Cloudflare's check that this is a person, made for this site and used once. */
async function person(request, env, ip, host) {
  let given;
  try {
    given = (await request.json())?.token;
  } catch {
    return false;
  }
  if (typeof given !== "string" || !given || given.length > 2048) return false;
  const res = await fetch("https://challenges.cloudflare.com/turnstile/v0/siteverify", {
    method: "POST",
    body: new URLSearchParams({ secret: env.TURNSTILE_SECRET, response: given, remoteip: ip }),
  });
  if (!res.ok) return false;
  const said = await res.json();
  return said.success === true && said.hostname === host;
}

async function pulse(request, env) {
  if (!secrets(env).length) return json({ error: "the door is not set up" }, 503);
  const now = seconds();
  const stamp = await check(request, env, now);
  const body = stamp && (await readBody(request, stamp.bodyHash, 1000));
  if (!body || (await keeper(env).admit(stamp.nonce, now + WINDOW_SECONDS * 2 + 1, now)) !== "ok") {
    return json({ error: "refused" }, 401);
  }
  let said;
  try {
    said = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return json({ error: "not JSON" }, 400);
  }
  const close = await keeper(env).pulse(now, { busy: said?.busy === true, well: said?.well === true }, limits(env));
  return json({ close });
}

/** On Discord. Answers whether it got there (or there is nowhere to send it). */
async function tell(env, content) {
  console.warn(content);
  if (!env.ALERT_WEBHOOK) return true;
  try {
    const res = await fetch(env.ALERT_WEBHOOK, {
      method: "POST", headers: { "content-type": "application/json", "user-agent": "sparrow/1.0" },
      body: JSON.stringify({ content: content.slice(0, 1500), allowed_mentions: { parse: [] } }),
    });
    return res.ok;
  } catch {
    return false; // telling someone is not worth failing for
  }
}
