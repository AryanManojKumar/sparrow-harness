/**
 * The vault: the only holder of the ElevenLabs key. It accepts a stamped request
 * for a picture, a video or a backup text answer, and nothing else. The key goes
 * out to ElevenLabs and never comes back to the caller.
 */
import { answer, media, Refused, textCall } from "./rules.js";
import { check, readBody, secrets, WINDOW_SECONDS } from "./stamp.js";

const ELEVEN = "https://api.elevenlabs.io/v1/flows";
const MEDIA_BODY = 40_000_000; // ten reference pictures, as base64
const TEXT_BODY = 4_000_000;
const JOB = /^\/(image|video)\/([A-Za-z0-9_-]{1,128})$/;

const say = (status, error) =>
  Response.json({ error }, { status, headers: { "cache-control": "no-store" } });

const limitOf = (value) => {
  const n = Number(value);
  // A typo closes the vault. It must not open it.
  return Number.isInteger(n) && n > 0 ? n : 0;
};

export default {
  async fetch(request, env) {
    try {
      return await handle(request, env);
    } catch (e) {
      if (e instanceof Refused) return say(400, e.message);
      // The name only: a message may quote what was sent, headers included.
      console.error("vault error", e?.name);
      return say(502, "the vault could not finish this request");
    }
  },
};

async function handle(request, env) {
  if (!secrets(env).length) return say(503, "the vault is not set up");
  const now = Math.floor(Date.now() / 1000);
  const stamp = await check(request, env, now);
  // One answer for every reason, so a stranger learns nothing from it.
  if (!stamp) return say(401, "refused");

  const ledger = env.LEDGER.get(env.LEDGER.idFromName("ledger"));
  const until = now + WINDOW_SECONDS * 2 + 1;
  const { pathname, search } = new URL(request.url);
  if (search) return say(404, "no such thing here");

  const job = JOB.exec(pathname);
  if (request.method === "GET" && job) {
    if ((await ledger.admit(stamp.nonce, until, now)) !== "ok") return say(401, "refused");
    if (!(await ledger.knows(job[2], job[1]))) return say(404, "no such job");
    return relay(await eleven(env, `/${job[1]}/${job[2]}`));
  }
  if (request.method !== "POST") return say(404, "no such thing here");
  if (pathname === "/image" || pathname === "/video") {
    return make(request, env, ledger, stamp, until, now, pathname.slice(1));
  }
  if (pathname === "/text/chat/completions") return text(request, env, ledger, stamp, until, now);
  return say(404, "no such thing here");
}

async function parse(request, stamp, limit) {
  const bytes = await readBody(request, stamp.bodyHash, limit);
  if (!bytes) throw new Refused("the body is too large, or is not the one that was stamped");
  try {
    return JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    throw new Refused("the body is not JSON");
  }
}

/** Null when it may go ahead. */
async function admit(ledger, stamp, until, now, kind, limit) {
  const said = await ledger.admit(stamp.nonce, until, now, kind, limitOf(limit));
  if (said === "ok") return null;
  if (said === "replay") return say(401, "refused");
  console.warn("vault limit reached", kind);
  return say(429, `the vault's daily limit for ${kind} is reached`);
}

async function make(request, env, ledger, stamp, until, now, kind) {
  const body = media(kind, await parse(request, stamp, MEDIA_BODY), env);
  const refused = await admit(ledger, stamp, until, now, kind,
    kind === "image" ? env.DAILY_IMAGES : env.DAILY_VIDEOS);
  if (refused) return refused;
  // Not refunded when this throws: the request may have arrived and been billed.
  const res = await eleven(env, `/${kind}`, body);
  if (!res.ok) {
    if (res.status < 500) await ledger.refund(stamp.nonce);
    return relay(res);
  }
  const made = answer(await res.json());
  if (made.id) await ledger.remember(made.id, kind, now);
  return Response.json(made, { headers: { "cache-control": "no-store" } });
}

function eleven(env, path, body) {
  if (!env.ELEVENLABS_API_KEY) throw new Refused("the vault holds no ElevenLabs key");
  return fetch(ELEVEN + path, {
    method: body ? "POST" : "GET",
    headers: { "xi-api-key": env.ELEVENLABS_API_KEY, "content-type": "application/json" },
    body: body && JSON.stringify(body),
    // Followed, a redirect would carry the key to wherever it points.
    redirect: "manual",
  });
}

async function relay(res) {
  let json = null;
  try {
    json = await res.json();
  } catch {
    // An error page, not an answer. Its status says enough.
  }
  const status = res.status >= 200 && res.status < 600 && !(res.status >= 300 && res.status < 400)
    ? res.status : 502;
  return Response.json(answer(json), { status, headers: { "cache-control": "no-store" } });
}

/** The backup text route has a key of its own: its host is not ElevenLabs. */
async function text(request, env, ledger, stamp, until, now) {
  const base = String(env.BACKUP_LLM_URL ?? "").replace(/\/$/, "");
  if (!base.startsWith("https://") || !env.BACKUP_LLM_KEY) return say(404, "no backup text route");
  const body = textCall(await parse(request, stamp, TEXT_BODY), env);
  const refused = await admit(ledger, stamp, until, now, "text", env.DAILY_TEXT_CALLS);
  if (refused) return refused;
  const res = await fetch(`${base}/chat/completions`, {
    method: "POST",
    headers: { authorization: `Bearer ${env.BACKUP_LLM_KEY}`, "content-type": "application/json" },
    body: JSON.stringify(body),
    redirect: "manual",
  });
  if (!res.ok) {
    await res.body?.cancel();
    return say(res.status >= 400 ? res.status : 502, "the backup text route refused");
  }
  return new Response(res.body, {
    headers: {
      "content-type": res.headers.get("content-type") ?? "application/json",
      "cache-control": "no-store",
    },
  });
}
