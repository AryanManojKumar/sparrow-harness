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
    exec: (q, ...a) => (/^SELECT/.test(q) ? db.prepare(q).all(...a) : (db.prepare(q).run(...a), [])),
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
