/** Trying to break in, one way at a time. No network: ElevenLabs is a fake. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { beforeEach, test } from "node:test";

import { Book } from "../src/book.js";
import { canonical, hex, sha256 } from "../src/stamp.js";
import vault from "../src/vault.js";

const SECRET = "ab".repeat(32);
const KEY = "sk_the_real_elevenlabs_key";
const TEXT_KEY = "the_backup_text_key";
const enc = new TextEncoder();

let env, sent, reply;

beforeEach(() => {
  const db = new DatabaseSync(":memory:");
  const book = new Book({
    exec: (q, ...args) => ((a) => /^SELECT/.test(q) ? db.prepare(q).all(...a) : (db.prepare(q).run(...a), []))(args.map((x) => (x instanceof ArrayBuffer ? new Uint8Array(x) : x))),
  });
  env = {
    STAMP_SECRET: SECRET, ELEVENLABS_API_KEY: KEY, BACKUP_LLM_KEY: TEXT_KEY,
    BACKUP_LLM_URL: "https://backup.example/v1", TEXT_MODELS: "gpt-x",
    DAILY_IMAGES: "3", DAILY_VIDEOS: "1", DAILY_TEXT_CALLS: "2",
    IMAGE_MODELS: "gpt-image-2", VIDEO_MODELS: "veo",
    LEDGER: { idFromName: (n) => n, get: () => book },
  };
  sent = [];
  reply = () => Response.json({ id: "job_1", status: "pending", account: "private" });
  globalThis.fetch = async (url, init) => {
    sent.push({ url, init });
    return reply(url, init);
  };
});

async function stamped(method, path, body, over = {}) {
  const raw = body === undefined ? "" : typeof body === "string" ? body : JSON.stringify(body);
  const p = {
    method, path, time: String(Math.floor(Date.now() / 1000)),
    nonce: hex(crypto.getRandomValues(new Uint8Array(16))), bodyHash: await sha256(enc.encode(raw)),
    ...over,
  };
  const key = await crypto.subtle.importKey("raw", enc.encode(over.secret ?? SECRET),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const stamp = hex(await crypto.subtle.sign("HMAC", key, enc.encode(canonical(p))));
  return () => new Request("https://vault.example" + (over.sendPath ?? path), {
    method: over.sendMethod ?? method, body: raw ? (over.sendBody ?? raw) : undefined,
    headers: { "x-sparrow-time": p.time, "x-sparrow-nonce": p.nonce,
      "x-sparrow-body": p.bodyHash, "x-sparrow-stamp": stamp },
  });
}
const go = async (...a) => vault.fetch((await stamped(...a))(), env);
const loaf = { model_id: "gpt-image-2", prompt: "a loaf", aspect_ratio: "3:2" };

test("the office and the vault agree on a stamp", async () => {
  const v = JSON.parse(readFileSync(new URL("./vectors.json", import.meta.url)));
  const key = await crypto.subtle.importKey("raw", enc.encode(v.secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const ours = await crypto.subtle.sign("HMAC", key, enc.encode(
    canonical({ ...v, bodyHash: await sha256(enc.encode(v.body)) })));
  assert.equal(hex(ours), v.stamp);
});

test("a genuine request is made with the key, and the key does not come back", async () => {
  const res = await go("POST", "/image", loaf);
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { id: "job_1", status: "pending" });
  assert.equal(sent[0].url, "https://api.elevenlabs.io/v1/flows/image");
  assert.equal(sent[0].init.headers["xi-api-key"], KEY);
  assert.equal(sent[0].init.redirect, "manual");
});

test("no stamp, or a wrong one, never reaches ElevenLabs", async () => {
  const bare = new Request("https://vault.example/image", { method: "POST", body: "{}" });
  assert.equal((await vault.fetch(bare, env)).status, 401);
  assert.equal((await go("POST", "/image", loaf, { secret: "cd".repeat(32) })).status, 401);
  assert.equal(sent.length, 0);
});

test("a stranger cannot make the vault read a body", async () => {
  let read = false;
  const body = new ReadableStream({ pull(c) { read = true; c.close(); } }, { highWaterMark: 0 });
  const r = new Request("https://vault.example/image", { method: "POST", body, duplex: "half" });
  assert.equal((await vault.fetch(r, env)).status, 401);
  assert.equal(read, false);
});

test("an old stamp and one from the future are refused", async () => {
  const now = Math.floor(Date.now() / 1000);
  assert.equal((await go("POST", "/image", loaf, { time: String(now - 130) })).status, 401);
  assert.equal((await go("POST", "/image", loaf, { time: String(now + 130) })).status, 401);
  assert.equal(sent.length, 0);
});

test("a copied request works once, together or later", async () => {
  const make = await stamped("POST", "/image", loaf);
  const both = await Promise.all([vault.fetch(make(), env), vault.fetch(make(), env)]);
  assert.deepEqual(both.map((r) => r.status).sort(), [200, 401]);
  assert.equal((await vault.fetch(make(), env)).status, 401);
  assert.equal(sent.length, 1);
});

test("nothing stamped can be changed: body, path, method or query", async () => {
  for (const over of [
    { sendBody: JSON.stringify({ ...loaf, prompt: "changed" }) },
    { sendPath: "/video" }, { sendMethod: "PUT" }, { sendPath: "/image?x=1" },
  ]) {
    const { status } = await go("POST", "/image", loaf, over);
    assert.ok(status === 401 || status === 400, JSON.stringify(over));
  }
  assert.equal(sent.length, 0);
});

test("only the listed actions exist", async () => {
  for (const [m, p] of [["GET", "/"], ["GET", "/image"], ["DELETE", "/image/job_1"], ["POST", "/voices"],
    ["POST", "/image/../../user"], ["GET", "/image/a%2F..%2F..%2Fuser"], ["POST", "/image?x=1"],
    ["GET", "/v1/user/subscription"]]) {
    const { status } = await go(m, new URL(p, "https://vault.example").pathname + (p.includes("?") ? "?x=1" : ""),
      m === "POST" ? loaf : undefined);
    assert.ok([401, 404].includes(status), `${m} ${p} answered ${status}`);
  }
  assert.equal(sent.length, 0);
});

test("a field, model or size that is not listed is refused", async () => {
  const bad = [
    { ...loaf, webhook_url: "https://evil.example" }, { ...loaf, model_id: "dearest-model" },
    { ...loaf, constructor: 1 }, { ...loaf, resolution: "8K" }, { model_id: "gpt-image-2" }, [], null,
    { ...loaf, images: [{ type: "url", url: "https://evil.example/x.png" }] },
    ...["https://evil.example/x.png", "", "A", 7, null].map((content_base64) => (
      { ...loaf, images: [{ type: "inline_base64", content_base64, mime_type: "image/png" }] })),
    { ...loaf, images: Array(11).fill({ type: "inline_base64", content_base64: "AA==", mime_type: "image/png" }) },
  ];
  for (const b of bad) assert.equal((await go("POST", "/image", b)).status, 400, JSON.stringify(b)?.slice(0, 80));
  assert.equal((await go("POST", "/image", "not json")).status, 400);
  assert.equal(sent.length, 0);
});

test("the daily limits hold when everything arrives at once", async () => {
  const all = await Promise.all(Array.from({ length: 10 }, () => go("POST", "/image", loaf)));
  assert.equal(all.filter((r) => r.status === 200).length, 3);
  assert.equal(all.filter((r) => r.status === 429).length, 7);
  const film = { model_id: "veo", prompt: "steam" };
  assert.equal((await go("POST", "/video", film)).status, 200);
  assert.equal((await go("POST", "/video", film)).status, 429);
});

test("a mistyped limit closes the vault", async () => {
  for (const v of ["", "lots", "-1", undefined, "1e999"]) {
    env.DAILY_IMAGES = v;
    assert.equal((await go("POST", "/image", loaf)).status, 429, String(v));
  }
  assert.equal(sent.length, 0);
});

test("a refused picture is given back; an unclear one is not", async () => {
  reply = () => Response.json({ detail: "bad prompt" }, { status: 422 });
  for (let i = 0; i < 5; i++) assert.equal((await go("POST", "/image", loaf)).status, 422);
  reply = () => Response.json({}, { status: 500 });
  for (let i = 0; i < 3; i++) assert.equal((await go("POST", "/image", loaf)).status, 500);
  assert.equal((await go("POST", "/image", loaf)).status, 429);
});

test("only jobs this vault started can be read", async () => {
  assert.equal((await go("GET", "/image/someone_elses")).status, 404);
  assert.equal(sent.length, 0);
  await go("POST", "/image", loaf);
  reply = () => Response.json({ id: "job_1", status: "completed", content_url: "https://cdn/x", owner: "me" });
  const res = await go("GET", "/image/job_1");
  assert.deepEqual(await res.json(), { id: "job_1", status: "completed", content_url: "https://cdn/x" });
  assert.equal((await go("GET", "/video/job_1")).status, 404);
});

test("the text route uses its own key, its own host, and a limit", async () => {
  reply = () => new Response("data: hi\n\n", { headers: { "content-type": "text/event-stream", "set-cookie": "a=b" } });
  const ask = { model: "gpt-x", messages: [], stream: true };
  const res = await go("POST", "/text/chat/completions", ask);
  assert.equal(await res.text(), "data: hi\n\n");
  assert.equal(res.headers.get("set-cookie"), null);
  assert.equal(sent[0].url, "https://backup.example/v1/chat/completions");
  assert.ok(!JSON.stringify(sent[0]).includes(KEY));
  assert.equal((await go("POST", "/text/chat/completions", { ...ask, model: "other" })).status, 400);
  await go("POST", "/text/chat/completions", ask);
  assert.equal((await go("POST", "/text/chat/completions", ask)).status, 429);
  env.BACKUP_LLM_URL = "";
  assert.equal((await go("POST", "/text/chat/completions", ask)).status, 404);
});

test("an error never carries a key or a secret", async () => {
  const logged = [];
  const { error } = console;
  console.error = (...a) => logged.push(a.join(" "));
  globalThis.fetch = async () => { throw new Error(`failed with ${KEY}`); };
  const res = await go("POST", "/image", loaf);
  console.error = error;
  const seen = (await res.text()) + JSON.stringify([...res.headers]) + logged.join();
  assert.equal(res.status, 502);
  assert.ok(!seen.includes(KEY) && !seen.includes(SECRET));
});

test("a redirect from ElevenLabs is not followed or passed on", async () => {
  reply = () => new Response(null, { status: 302, headers: { location: "https://evil.example" } });
  const res = await go("POST", "/image", loaf);
  assert.equal(res.status, 502);
  assert.equal(res.headers.get("location"), null);
});

test("changing the secret: both work, then only the new one", async () => {
  env.STAMP_SECRET = "cd".repeat(32);
  env.STAMP_SECRET_OLD = SECRET;
  assert.equal((await go("POST", "/image", loaf)).status, 200);
  assert.equal((await go("POST", "/image", loaf, { secret: "cd".repeat(32) })).status, 200);
  delete env.STAMP_SECRET_OLD;
  assert.equal((await go("POST", "/image", loaf)).status, 401);
});

test("a missing or short secret closes the vault", async () => {
  for (const s of [undefined, "", "short"]) {
    env.STAMP_SECRET = s;
    assert.equal((await go("POST", "/image", loaf, { secret: s || "x" })).status, 503);
  }
});

const GUEST = "guest-password-of-more-than-32-chars";
const visit = (method, path, body, password = GUEST) =>
  vault.fetch(new Request("https://vault.example" + path, {
    method, body: body && JSON.stringify(body),
    headers: password ? { authorization: `Bearer ${password}` } : {},
  }), env);
const openDoor = () => Object.assign(env, { GUEST_PASSWORD: GUEST, GUEST_UNTIL: "2999-01-01T00:00:00Z", DAILY_GUEST_IMAGES: "2",
  DAILY_GUEST_BANANAS: "1", DAILY_GUEST_SOUNDS: "2", DAILY_GUEST_MUSIC: "1" });

test("the guest door is shut without a real password", async () => {
  for (const p of [undefined, "", "short"]) {
    Object.assign(env, { GUEST_PASSWORD: p, GUEST_UNTIL: "2999-01-01T00:00:00Z", DAILY_GUEST_IMAGES: "2" });
    assert.equal((await visit("GET", "/guest")).status, 401);
    assert.equal((await visit("POST", "/guest/image", { prompt: "a cat" }, p)).status, 401);
  }
  assert.equal(sent.length, 0);
});

test("the guest door closes by itself at its time", async () => {
  for (const until of ["2020-01-01T00:00:00Z", "", "soon", undefined]) {
    openDoor();
    env.GUEST_UNTIL = until;
    assert.equal((await visit("GET", "/guest")).status, 401, String(until));
    assert.equal((await visit("POST", "/guest/image", { prompt: "a cat" })).status, 401, String(until));
    assert.equal((await visit("POST", "/guest/sound", { prompt: "a cat" })).status, 401, String(until));
  }
  assert.equal(sent.length, 0);
});

test("a wrong guest password makes nothing, and the right one opens only the guest's own paths", async () => {
  openDoor();
  for (const p of ["", "x", GUEST + "x", GUEST.slice(1), SECRET]) {
    assert.equal((await visit("POST", "/guest/image", { prompt: "a cat" }, p)).status, 401);
  }
  for (const [m, p] of [["POST", "/image"], ["POST", "/video"], ["POST", "/text/chat/completions"], ["GET", "/image/job_1"]]) {
    assert.equal((await visit(m, p, m === "POST" ? loaf : undefined)).status, 401, p);
  }
  for (const p of ["/guest/video", "/guest/image/job_1", "/guest/text/chat/completions", "/guest/"]) {
    assert.equal((await visit("POST", p, loaf)).status, 404, p);
  }
  assert.equal(sent.length, 0);
});

test("a guest chooses the words and the shape, not the cost", async () => {
  openDoor();
  const res = await visit("POST", "/guest/image", { prompt: "a cat", aspect_ratio: "2:3",
    resolution: "2K", model_id: "dearest", images: [1] });
  assert.equal(res.status, 200);
  assert.deepEqual(JSON.parse(sent[0].init.body), { model_id: "gpt-image-2", prompt: "a cat",
    aspect_ratio: "2:3", quality: "low", resolution: "1K" });
  assert.equal((await visit("POST", "/guest/image", { prompt: "a cat", aspect_ratio: "9:1" })).status, 400);
  assert.equal((await visit("POST", "/guest/image", {})).status, 400);
  assert.equal((await visit("POST", "/guest/image", { prompt: "a cat", quality: "high" })).status, 400);
  assert.equal((await visit("POST", "/guest/image", { prompt: "x".repeat(200_000) })).status, 400);
});

test("the guest and the office have separate numbers and separate pictures", async () => {
  openDoor();
  const all = await Promise.all(Array.from({ length: 6 }, () => visit("POST", "/guest/image", { prompt: "a cat" })));
  assert.equal(all.filter((r) => r.status === 200).length, 2);
  assert.equal(all.filter((r) => r.status === 429).length, 4);
  assert.equal((await go("GET", "/image/job_1")).status, 404);
  assert.equal((await visit("GET", "/guest/image/job_1")).status, 200);
  reply = () => Response.json({ id: "job_2", status: "pending" });
  for (let i = 0; i < 3; i++) assert.equal((await go("POST", "/image", loaf)).status, 200);
  assert.equal((await visit("GET", "/guest/image/job_2")).status, 404);
});

test("the guest's two models have separate numbers, and Sparrow's door keeps its own list", async () => {
  openDoor();
  const banana = { prompt: "a cat", model: "nano-banana-2" };
  assert.equal((await visit("POST", "/guest/image", banana)).status, 200);
  assert.deepEqual(JSON.parse(sent[0].init.body), { model_id: "gemini-3.1-flash-image", prompt: "a cat",
    aspect_ratio: "1:1", resolution: "1K" });
  assert.equal((await visit("GET", "/guest/image/job_1")).status, 200);
  assert.equal((await visit("POST", "/guest/image", banana)).status, 429);
  for (let i = 0; i < 2; i++) assert.equal((await visit("POST", "/guest/image", { prompt: "a cat" })).status, 200);
  assert.equal((await visit("POST", "/guest/image", { prompt: "a cat" })).status, 429);
  assert.equal((await visit("POST", "/guest/image", { prompt: "a cat", model: "gemini-3-pro-image" })).status, 400);
  assert.equal((await go("POST", "/image", { ...loaf, model_id: "gemini-3.1-flash-image" })).status, 400);
});

test("a guest gets a sound as a file, short and counted", async () => {
  openDoor();
  reply = () => new Response("mp3 bytes", { headers: { "content-type": "audio/mpeg", "request-id": "private" } });
  const res = await visit("POST", "/guest/sound", { prompt: "coin pickup", seconds: 1, loop: "yes", model_id: "x" });
  assert.equal(await res.text(), "mp3 bytes");
  assert.equal(res.headers.get("content-type"), "audio/mpeg");
  assert.equal(res.headers.get("request-id"), null);
  assert.equal(sent[0].url, "https://api.elevenlabs.io/v1/sound-generation");
  assert.deepEqual(JSON.parse(sent[0].init.body), { model_id: "eleven_text_to_sound_v3", text: "coin pickup",
    duration_seconds: 1, loop: false });
  assert.equal((await visit("POST", "/guest/music", { prompt: "calm cave", seconds: 20 })).status, 200);
  assert.equal(sent[1].url, "https://api.elevenlabs.io/v1/music");
  assert.equal(JSON.parse(sent[1].init.body).music_length_ms, 20000);
  assert.equal((await visit("POST", "/guest/music", { prompt: "calm cave" })).status, 429);
  for (const bad of [{ prompt: "x", seconds: 11 }, { prompt: "x", seconds: "5" }, { prompt: "x", seconds: 0 },
    { prompt: " " }, {}, null, { prompt: "x".repeat(2001) }]) {
    assert.equal((await visit("POST", "/guest/sound", bad ?? [])).status, 400, JSON.stringify(bad)?.slice(0, 40));
  }
  assert.equal((await visit("POST", "/guest/sound", { prompt: "x" }, "wrong")).status, 401);
  reply = () => Response.json({ detail: "missing permission" }, { status: 401 });
  for (let i = 0; i < 3; i++) assert.equal((await visit("POST", "/guest/sound", { prompt: "x" })).status, 502);
  reply = () => new Response("mp3");
  assert.equal((await visit("POST", "/guest/sound", { prompt: "x" })).status, 200);
  assert.equal((await visit("POST", "/guest/sound", { prompt: "x" })).status, 429);
});

test("a sound that was lost on the way is sent again, not made again", async () => {
  openDoor();
  let done;
  reply = () => new Promise((r) => { done = () => r(new Response("mp3 one")); });
  const ask = { id: "coin-1", prompt: "coin", seconds: 1 };
  const kept = [];
  const first = vault.fetch(new Request("https://vault.example/guest/sound", { method: "POST",
    body: JSON.stringify(ask), headers: { authorization: `Bearer ${GUEST}` } }), env, { waitUntil: (p) => kept.push(p) });
  while (!done) await new Promise((r) => setTimeout(r, 1));
  assert.equal((await visit("POST", "/guest/sound", ask)).status, 409);
  assert.equal((await visit("GET", "/guest/sound/coin-1")).status, 404);
  done();
  const res = await first;
  assert.equal(res.headers.get("x-sound-id"), "coin-1");
  assert.equal(kept.length, 1);
  for (let i = 0; i < 5; i++) {
    assert.equal(await (await visit("POST", "/guest/sound", ask)).text(), "mp3 one");
    assert.equal(await (await visit("GET", "/guest/sound/coin-1")).text(), "mp3 one");
  }
  assert.equal(sent.length, 1);
  assert.equal((await visit("GET", "/guest/sound/coin-1", undefined, "wrong")).status, 401);
  assert.equal((await visit("POST", "/guest/sound", { ...ask, id: "../x" })).status, 400);
  reply = () => new Response("mp3 two");
  assert.equal((await visit("POST", "/guest/sound", { ...ask, id: "coin-2" })).status, 200);
  assert.equal((await visit("POST", "/guest/sound", { ...ask, id: "coin-3" })).status, 429);
  assert.equal(await (await visit("GET", "/guest/sound/coin-1")).text(), "mp3 one");
});

test("a sound that failed may be asked for again with the same id", async () => {
  openDoor();
  reply = () => Response.json({}, { status: 422 });
  assert.equal((await visit("POST", "/guest/sound", { id: "a", prompt: "x" })).status, 422);
  reply = () => new Response("mp3");
  assert.equal((await visit("POST", "/guest/sound", { id: "a", prompt: "x" })).status, 200);
});

test("half a sound is an error, not a sound", async () => {
  openDoor();
  let n = 0;
  reply = () => new Response(new ReadableStream({
    pull(c) { n++ ? c.error(new Error("connection lost")) : c.enqueue(enc.encode("half")); },
  }));
  assert.equal((await visit("POST", "/guest/sound", { prompt: "x" })).status, 502);
});

test("the guest's instructions hold no secret", async () => {
  openDoor();
  const res = await visit("GET", "/guest", undefined, "");
  const said = await res.text();
  assert.equal(res.status, 200);
  assert.ok(said.includes("https://vault.example/guest/image") && said.includes("2 gpt-image-2 pictures, 1 nano-banana-2 pictures"));
  for (const s of [KEY, SECRET, GUEST]) assert.ok(!said.includes(s));
});

test("taking away the office's secret shuts the guest door too", async () => {
  openDoor();
  delete env.STAMP_SECRET;
  assert.equal((await visit("POST", "/guest/image", { prompt: "a cat" })).status, 503);
});
