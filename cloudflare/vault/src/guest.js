/**
 * A door for one guest: an API for pictures, sound effects and music,
 * with a password and daily numbers of their own. The guest never holds the office's secret, cannot use up the
 * office's numbers, and sees only what the guest door made.
 */
import { Refused } from "./rules.js";

const PASSWORD_MIN = 32;
export const GUEST_JOB = /^\/guest\/image\/([A-Za-z0-9_-]{1,128})$/;
export const GUEST_SOUND = /^\/guest\/(?:sound|music)\/([A-Za-z0-9_-]{1,64})$/;
export const BANANA = "guest-banana";
export const GUEST_BODY = 100_000;

/** Off unless a real password is set, and off again at GUEST_UNTIL. No date, no door. */
export const open = (env) =>
  typeof env.GUEST_PASSWORD === "string" && env.GUEST_PASSWORD.length >= PASSWORD_MIN &&
  Date.now() < Date.parse(env.GUEST_UNTIL);

export async function isGuest(request, env) {
  const said = /^Bearer ([\x21-\x7e]{1,200})$/.exec(request.headers.get("authorization") ?? "")?.[1];
  if (!said || !open(env)) return false;
  const text = new TextEncoder();
  const [a, b] = await Promise.all([said, env.GUEST_PASSWORD].map(async (s) =>
    new Uint8Array(await crypto.subtle.digest("SHA-256", text.encode(s)))));
  // Every byte is compared, so the time taken says nothing about the password.
  return a.reduce((diff, byte, i) => diff | (byte ^ b[i]), 0) === 0;
}

/**
 * The guest chooses the words, the shape and one of two models, each with a daily
 * number of its own. What a picture costs is otherwise chosen here.
 */
export function wish(body, env) {
  const chosen = body?.model ?? "gpt-image-2";
  const picture = { prompt: body?.prompt, aspect_ratio: body?.aspect_ratio ?? "1:1", resolution: "1K" };
  if (chosen === "nano-banana-2") {
    return { count: BANANA, limit: env.DAILY_GUEST_BANANAS, body: { model_id: "gemini-3.1-flash-image", ...picture } };
  }
  if (chosen !== "gpt-image-2") throw new Refused("model: gpt-image-2 or nano-banana-2");
  const quality = body?.quality ?? "low";
  if (quality !== "low" && quality !== "medium") throw new Refused("quality: low or medium");
  return { count: "guest", limit: env.DAILY_GUEST_IMAGES, body: { model_id: chosen, ...picture, quality } };
}

const seconds = (value, least, most, usual) => {
  const n = value ?? usual;
  if (typeof n !== "number" || !(n >= least && n <= most)) {
    throw new Refused(`seconds: a number from ${least} to ${most}`);
  }
  return n;
};

/** The guest's own name for a sound, so that asking twice makes it once. */
export function soundId(body) {
  const id = body?.id ?? crypto.randomUUID();
  if (typeof id !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(id)) {
    throw new Refused("id: up to 64 letters, numbers, - or _");
  }
  return id;
}

/** Sounds are answered at once, as an MP3. */
export function sound(kind, body) {
  const prompt = body?.prompt;
  if (typeof prompt !== "string" || !prompt.trim() || prompt.length > 2000) {
    throw new Refused("prompt: missing, or over 2000 characters");
  }
  if (kind === "music") {
    return { path: "/music", body: { model_id: "music_v2_5", prompt, force_instrumental: true,
      music_length_ms: Math.round(seconds(body.seconds, 3, 60, 30) * 1000) } };
  }
  return { path: "/sound-generation", body: { model_id: "eleven_text_to_sound_v3", text: prompt,
    duration_seconds: seconds(body.seconds, 0.5, 10, 2), loop: body.loop === true } };
}

/** What a program (or the AI writing one) needs to know to use the door. */
export const help = (origin, env) => new Response(`Pictures and sound effects for a game, made from a description.

Every request needs this header:
  Authorization: Bearer <the password you were given>
Keep the password in an environment variable. Never put it in code or a repository.

SOUND EFFECTS
The answer is the MP3 file itself. Save it, and check its size against Content-Length.
Always send an "id": your own new name for this sound (letters, numbers, - and _).
If a download stops, wait at most 30 seconds, then get the same sound again, free and not counted:
  GET ${origin}/guest/sound/<id>
or send the same POST with the same id. 409 means it is still being made: wait 5 seconds and repeat.
To make a different version, use a new id. Sounds are kept for 24 hours.
  POST ${origin}/guest/sound   {"id": "coin-pickup-1", "prompt": "...", "seconds": 0.5 to 10, "loop": true | false}

PICTURES
1. Start one (JSON body)
  POST ${origin}/guest/image   {"prompt": "...", "aspect_ratio": "1:1" | "3:2" | "2:3",
       "model": "gpt-image-2" | "nano-banana-2", "quality": "low" | "medium"}
  Answer: {"id": "...", "status": "..."}

2. Ask every 5 seconds until it is ready
  GET ${origin}/guest/image/<id>
  Ready when the answer has "content_url". Stop if it has "error" or a failed status.

3. Download content_url at once, without the header. The link stops working after a while.

The model is gpt-image-2 unless you ask for nano-banana-2, which costs about 8 times as much
and has no quality setting: keep it for the pictures that matter.
With gpt-image-2, use "low" (the default) for drafts, mood boards and small icons, "medium" only for final art.
For many small items, ask for one sheet with 9 or 16 of them on a plain background and cut it up.

Limits, in any 24 hours: ${env.DAILY_GUEST_IMAGES} gpt-image-2 pictures, ${env.DAILY_GUEST_BANANAS} nano-banana-2 pictures,
${env.DAILY_GUEST_SOUNDS} sound effects.
Each start costs money and counts, so do not start the same one again while it is being made.
This door closes at ${env.GUEST_UNTIL}.
401: wrong password, or the door has closed. 429: the limit is reached, try again tomorrow. 400: the answer says what is wrong.
`, { headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store", "x-robots-tag": "noindex" } });
