/**
 * The vault: the only holder of the ElevenLabs key. It accepts a stamped request
 * for a picture, a video or a backup text answer, and nothing else. The key goes
 * out to ElevenLabs and never comes back to the caller.
 */
import { BANANA, GUEST_BODY, GUEST_JOB, GUEST_SOUND, help, isGuest, open, sound, soundId, wish } from "./guest.js";
import { answer, media, Refused, textCall } from "./rules.js";
import { check, readBody, readUpTo, secrets, WINDOW_SECONDS } from "./stamp.js";

const ELEVEN = "https://api.elevenlabs.io/v1";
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
  async fetch(request, env, ctx) {
    try {
      return await handle(request, env, ctx);
    } catch (e) {
      if (e instanceof Refused) return say(400, e.message);
      // The name only: a message may quote what was sent, headers included.
      console.error("vault error", e?.name);
      return say(502, "the vault could not finish this request");
    }
  },
};

async function handle(request, env, ctx) {
  if (!secrets(env).length) return say(503, "the vault is not set up");
  const now = Math.floor(Date.now() / 1000);
  const at = new URL(request.url).pathname;
  if (at === "/guest" || at.startsWith("/guest/")) return guest(request, env, ctx, at, now);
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
    const kind = pathname.slice(1);
    const body = media(kind, await parse(request, stamp, MEDIA_BODY), env);
    return make(env, ledger, stamp, until, now, kind, body, kind,
      kind === "image" ? env.DAILY_IMAGES : env.DAILY_VIDEOS);
  }
  if (pathname === "/text/chat/completions") return text(request, env, ledger, stamp, until, now);
  return say(404, "no such thing here");
}

/** A guest: their own password, their own daily numbers, their own jobs. */
async function guest(request, env, ctx, at, now) {
  if (!open(env)) return say(401, "refused");
  if (request.method === "GET" && at === "/guest") return help(new URL(request.url).origin, env);
  if (!(await isGuest(request, env))) return say(401, "refused");
  if (request.method === "POST" && (at === "/guest/sound" || at === "/guest/music")) {
    return hear(request, env, ctx, at.slice(7), now);
  }
  const ledger = env.LEDGER.get(env.LEDGER.idFromName("ledger"));
  const heard = GUEST_SOUND.exec(at);
  if (request.method === "GET" && heard) {
    const file = await ledger.file(heard[1]);
    return file ? mp3(file, heard[1]) : say(404, "no such sound, or it is not ready");
  }
  const job = GUEST_JOB.exec(at);
  if (request.method === "GET" && job) {
    const theirs = (await ledger.knows(job[1], "guest")) || (await ledger.knows(job[1], BANANA));
    if (!theirs) return say(404, "no such job");
    return relay(await eleven(env, `/image/${job[1]}`));
  }
  if (request.method !== "POST" || at !== "/guest/image") return say(404, "no such thing here");
  const { count, limit, body } = wish(json(await readUpTo(request, GUEST_BODY)), env);
  const asked = media("image", body, { IMAGE_MODELS: body.model_id });
  return make(env, ledger, { nonce: crypto.randomUUID() }, now, now, "image", asked, count, limit);
}

const mp3 = (file, id) => new Response(file, {
  headers: { "content-type": "audio/mpeg", "cache-control": "no-store", "x-sound-id": id },
});

async function hear(request, env, ctx, kind, now) {
  const wanted = json(await readUpTo(request, GUEST_BODY));
  const ask = sound(kind, wanted);
  const id = soundId(wanted);
  const ledger = env.LEDGER.get(env.LEDGER.idFromName("ledger"));
  const was = await ledger.begin(id, now);
  if (was === "ready") return mp3(await ledger.file(id), id);
  if (was === "making") return say(409, "still being made; ask again in 5 seconds");
  const made = record(env, ledger, ask, id, kind, now);
  // Finished and kept even if the guest's connection is lost meanwhile.
  ctx?.waitUntil(made.catch(() => {}));
  return made;
}

async function record(env, ledger, ask, id, kind, now) {
  let kept = false;
  try {
    const claim = { nonce: crypto.randomUUID() };
    const refused = await admit(ledger, claim, now, now, `guest-${kind}`,
      kind === "sound" ? env.DAILY_GUEST_SOUNDS : env.DAILY_GUEST_MUSIC);
    if (refused) return refused;
    const res = await eleven(env, ask.path, ask.body, "");
    if (!res.ok) {
      if (res.status >= 400 && res.status < 500) await ledger.refund(claim.nonce);
      // Our key was refused. As a 401 it would read as the guest's wrong password.
      return res.status === 401 ? say(502, "ElevenLabs refused the vault's key for this") : relay(res);
    }
    // The whole file before any answer: passed on in pieces, one that stopped on
    // the way was a 200 with half a sound in it.
    let file;
    try {
      file = await res.arrayBuffer();
    } catch {
      return say(502, "the sound stopped arriving from ElevenLabs; ask for it again");
    }
    await ledger.keep(id, file);
    kept = true;
    return mp3(file, id);
  } finally {
    if (!kept) await ledger.drop(id);
  }
}

async function parse(request, stamp, limit) {
  return json(await readBody(request, stamp.bodyHash, limit));
}

function json(bytes) {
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

/** `count` is whose daily number it comes out of, and who may read the job. */
async function make(env, ledger, stamp, until, now, kind, body, count, limit) {
  const refused = await admit(ledger, stamp, until, now, count, limit);
  if (refused) return refused;
  // Not refunded when this throws: the request may have arrived and been billed.
  const res = await eleven(env, `/${kind}`, body);
  if (!res.ok) {
    if (res.status < 500) await ledger.refund(stamp.nonce);
    return relay(res);
  }
  const made = answer(await res.json());
  if (made.id) await ledger.remember(made.id, count, now);
  return Response.json(made, { headers: { "cache-control": "no-store" } });
}

function eleven(env, path, body, under = "/flows") {
  if (!env.ELEVENLABS_API_KEY) throw new Refused("the vault holds no ElevenLabs key");
  return fetch(ELEVEN + under + path, {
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
