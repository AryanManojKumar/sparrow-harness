/** The front door, tried from outside. Azure, Turnstile and the server are fakes. */
import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import { beforeEach, test } from "node:test";

import { Book } from "../../vault/src/book.js";
import { canonical, hex, sha256 } from "../../vault/src/stamp.js";
import door from "../src/door.js";
import { Hours, LOST, SLOW } from "../src/hours.js";
import { Money } from "../src/money.js";

const SECRET = "cd".repeat(32);
const HOME = "https://sparrow.example";
const VM = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/sparrow/providers/Microsoft.Compute/virtualMachines/sparrow";
const enc = new TextEncoder();
const LIMITS = { day: 8, month: 95 };

let env, asked, server, azure, hours, discord;

const storage = () => {
  const db = new DatabaseSync(":memory:");
  return { exec: (q, ...a) => (/^SELECT/.test(q) ? db.prepare(q).all(...a) : (db.prepare(q).run(...a), [])) };
};

beforeEach(() => {
  const sql = storage();
  const book = new Book(sql);
  hours = new Hours(sql);
  const keeper = { admit: (...a) => book.admit(...a) };
  for (const name of ["askToWake", "failed", "pulse", "look", "state"]) keeper[name] = (...a) => hours[name](...a);
  const money = new Money(sql);
  for (const name of ["rooms", "once", "report", "told"]) keeper[name] = (...a) => money[name](...a);
  env = {
    STAMP_SECRET: SECRET, TURNSTILE_SECRET: "ts", TURNSTILE_SITEKEY: "site", AZURE_CLIENT_SECRET: "az-secret",
    AZURE_TENANT: "t", AZURE_CLIENT: "c", AZURE_VM: VM, HOURS_DAY: "8", HOURS_MONTH: "95",
    SHOWCASE: JSON.stringify({ core: "https://core.example/", bad: "javascript:alert(1)" }),
    KEEPER: { idFromName: (n) => n, get: () => keeper },
    ASSETS: {
      fetch: async (u) => /\/(welcome|start|waking)\.html$|\/_next\/static\/here\.js$|\/welcome\/film\.mp4$/.test(new URL(u).pathname)
        ? new Response(`file ${new URL(u).pathname}`) : new Response("", { status: 404 }),
    },
  };
  asked = [];
  discord = 204;
  server = () => new Response("asleep", { status: 530 });
  azure = { power: "deallocated", start: 202, rooms: [], close: 202 };
  globalThis.fetch = async (to, init) => {
    const url = new URL(to instanceof Request ? to.url : to);
    asked.push({ url: url.href, init });
    if (url.host === "challenges.cloudflare.com") {
      return Response.json({ success: init.body.get("response") === "person", hostname: env.shown ?? "sparrow.example" });
    }
    if (url.host === "discord.example") return new Response(null, { status: discord });
    if (url.host === "login.microsoftonline.com") return Response.json({ access_token: "tok" });
    if (url.host === "management.azure.com") {
      if (url.pathname.endsWith("/instanceView")) return Response.json({ statuses: [{ code: `PowerState/${azure.power}` }] });
      if (url.pathname.endsWith("/containerApps")) return Response.json({ value: azure.rooms });
      if (init.method === "DELETE") return new Response(null, { status: azure.close });
      return new Response(null, { status: url.pathname.endsWith("/start") ? azure.start : 202 });
    }
    assert.equal(url.host, "sparrow.example", `asked a stranger: ${url}`);
    return server(url);
  };
});

const get = (path, headers = {}) => door.fetch(new Request(HOME + path, { headers }), env);
const page = { accept: "text/html" };
const wake = (token = "person", headers = {}) => door.fetch(new Request(`${HOME}/_sparrow/wake`, {
  method: "POST", body: JSON.stringify({ token }),
  headers: { origin: HOME, "cf-connecting-ip": "1.2.3.4", ...headers },
}), env);
const started = () => asked.filter((a) => a.url.includes("/start?")).length;

async function pulse(body, { secret = SECRET, sendBody, nonce = hex(crypto.getRandomValues(new Uint8Array(16))) } = {}) {
  const raw = JSON.stringify(body);
  const p = { method: "POST", path: "/_sparrow/pulse", time: String(Math.floor(Date.now() / 1000)), nonce,
    bodyHash: await sha256(enc.encode(raw)) };
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const stamp = hex(await crypto.subtle.sign("HMAC", key, enc.encode(canonical(p))));
  return door.fetch(new Request(HOME + p.path, { method: "POST", body: sendBody ?? raw, headers: {
    "x-sparrow-time": p.time, "x-sparrow-nonce": nonce, "x-sparrow-body": p.bodyHash, "x-sparrow-stamp": stamp } }), env);
}

test("the landing and prompt pages come from here while the server sleeps", async () => {
  for (const [path, file] of [["/", "/welcome.html"], ["/start", "/start.html"], ["/waking?next=/", "/waking.html"]]) {
    const res = await get(path, page);
    assert.equal(await res.text(), `file ${file}`);
    assert.match(res.headers.get("content-security-policy"), /frame-ancestors 'none'/);
  }
  assert.equal(asked.length, 0);
});

test("looking at the site never starts the server", async () => {
  for (const p of ["/", "/start", "/waking", "/projects", "/_sparrow/ready"]) await get(p, page);
  assert.equal(started(), 0);
});

test("a signed-in visitor gets the server, or the preparing page and then their page", async () => {
  const cookie = { ...page, cookie: "a=b; __session=xyz" };
  const res = await get("/build?id=a-1", cookie);
  assert.equal(res.status, 302);
  assert.equal(res.headers.get("location"), `${HOME}/waking?next=${encodeURIComponent("/build?id=a-1")}`);
  server = () => new Response("the console");
  assert.equal(await (await get("/", cookie)).text(), "the console");
});

test("the browser's own requests get an answer they can read", async () => {
  const res = await get("/api/v1/projects");
  assert.equal(res.status, 503);
  assert.equal((await res.json()).status, 503);
});

test("the server's own 502 in JSON is passed on", async () => {
  server = () => Response.json({ detail: "office" }, { status: 502 });
  assert.equal((await get("/api/v1/projects")).status, 502);
});

test("a script that is not stored here is asked of the server", async () => {
  server = () => new Response("from the server");
  assert.equal(await (await get("/_next/static/here.js")).text(), "file /_next/static/here.js");
  assert.equal(await (await get("/_next/static/other.js")).text(), "from the server");
});

test("a film can be asked for in parts, as Safari does", async () => {
  const some = async (range) => {
    const res = await get("/welcome/film.mp4", range ? { range } : {});
    return [res.status, res.headers.get("content-range"), await res.text()];
  };
  assert.deepEqual(await some("bytes=0-1"), [206, "bytes 0-1/22", "fi"]);
  assert.deepEqual(await some("bytes=18-"), [206, "bytes 18-21/22", ".mp4"]);
  assert.deepEqual(await some("bytes=99-"), [416, "bytes */22", ""]);
  assert.deepEqual(await some(), [200, null, "file /welcome/film.mp4"]);
});

test("a showcase link goes only to a listed https address", async () => {
  assert.equal((await get("/showcase/core")).headers.get("location"), "https://core.example/");
  for (const name of ["bad", "constructor", "nothing"]) {
    assert.notEqual((await get(`/showcase/${name}`)).headers.get("location")?.startsWith("https://core"), true);
    assert.equal((await get(`/showcase/${name}`)).status, 503);
  }
});

test("a person starts the server, once", async () => {
  assert.deepEqual(await (await wake()).json(), { state: "starting" });
  assert.deepEqual(await (await wake("person", { "cf-connecting-ip": "5.6.7.8" })).json(), { state: "starting" });
  assert.equal(started(), 1);
  assert.equal((await (await get("/_sparrow/ready")).json()).state, "starting");
  server = () => new Response("ok");
  assert.equal((await (await get("/_sparrow/ready")).json()).state, "ready");
});

test("a bot, another site or a borrowed token does not", async () => {
  assert.equal((await wake("bot")).status, 403);
  assert.equal((await wake(null)).status, 403);
  assert.equal((await wake("x".repeat(3000))).status, 403);
  assert.equal((await wake("person", { origin: "https://evil.example" })).status, 403);
  env.shown = "evil.example";
  assert.equal((await wake()).status, 403);
  delete env.TURNSTILE_SECRET;
  assert.equal((await wake()).status, 503);
  assert.equal(started(), 0);
});

test("Azure refusing is said, with nothing secret, and no time is counted", async () => {
  azure.start = 409;
  const res = await wake();
  const text = await res.text();
  assert.equal(res.status, 503);
  assert.deepEqual(JSON.parse(text), { state: "failed" });
  assert.equal((await (await get("/_sparrow/ready")).json()).state, "failed");
  assert.equal(hours.state(Date.now() / 1000 + 9999, LIMITS).used.month, 0);
});

test("only something that is one virtual machine is ever started", async () => {
  env.AZURE_VM = "/subscriptions/x/resourceGroups/everything";
  assert.equal((await wake()).status, 503);
  assert.equal(asked.some((a) => a.url.includes("management.azure.com")), false);
});

test("nobody can pretend to be the server", async () => {
  assert.equal((await pulse({ busy: true, well: true }, { secret: "ef".repeat(32) })).status, 401);
  assert.equal((await pulse({ busy: true, well: true }, { sendBody: '{"busy":false}' })).status, 401);
  const nonce = "0".repeat(32);
  assert.equal((await pulse({ busy: true, well: true }, { nonce })).status, 200);
  assert.equal((await pulse({ busy: true, well: true }, { nonce })).status, 401);
  env.STAMP_SECRET = "short";
  assert.equal((await pulse({ busy: true, well: true }, { secret: "short" })).status, 503);
});

test("the hours run out for the day, then the month, and a typo is no hours", () => {
  let now = 1_800_000_000;
  assert.equal(hours.askToWake("a", now, LIMITS), "start");
  for (let i = 0; i < 8 * 60 - 1; i++) assert.equal(hours.pulse((now += 60), { busy: true, well: true }, LIMITS), false);
  assert.equal(hours.pulse((now += 60), { busy: true, well: true }, LIMITS), true);
  assert.equal(hours.look((now += 60), true, LIMITS), "", "a build must be left to finish");
  hours.look((now += 60), false, LIMITS);
  assert.equal(hours.askToWake("a", now, LIMITS), "day");
  assert.equal(hours.askToWake("a", now + 86_400, LIMITS), "start");
  assert.equal(new Hours(storage()).askToWake("a", now, { day: 0, month: 95 }), "day");
  assert.equal(new Hours(storage()).askToWake("a", now, { day: 8, month: 0 }), "month");
});

test("a server gone silent is switched off, and a well one is not", async () => {
  let now = 1_800_000_000;
  hours.askToWake("a", now, LIMITS);
  hours.pulse(now + 60, { busy: true, well: true }, LIMITS);
  assert.equal(hours.look(now + 600, true, LIMITS), "");
  assert.match(hours.look(now + 60 + LOST + 1, true, LIMITS), /silent/);
});

test("one visitor cannot start it all day", () => {
  let now = 1_800_000_000;
  for (let i = 0; i < 20; i++) {
    assert.equal(hours.askToWake("a", now, LIMITS), "start");
    hours.look((now += 60), false, LIMITS);
  }
  assert.equal(hours.askToWake("a", now, LIMITS), "visitor");
  assert.equal(hours.askToWake("b", now, LIMITS), "start");
});

test("a start that hangs may be tried again", () => {
  const now = 1_800_000_000;
  assert.equal(hours.askToWake("a", now, LIMITS), "start");
  assert.equal(hours.askToWake("a", now + SLOW - 1, LIMITS), "starting");
  assert.equal(hours.state(now + SLOW + 1, LIMITS).state, "slow");
  assert.equal(hours.askToWake("a", now + SLOW + 1, LIMITS), "start");
});

test("the regular check switches off a machine left on", async () => {
  const past = Math.floor(Date.now() / 1000) - LOST - 100;
  hours.askToWake("a", past, LIMITS);
  azure.power = "stopped"; // shut down from inside: still charged for
  await door.scheduled({}, env);
  assert.equal(asked.filter((a) => a.url.includes("/deallocate?")).length, 1);
});

const ROOMS = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/sparrow-rooms";
const deleted = () => asked.filter((a) => a.init?.method === "DELETE").map((a) => new URL(a.url).pathname.split("/").pop());
const room = (name, tags = { "sparrow-room": "1" }, state = "Succeeded") => ({ name, tags, properties: { provisioningState: state } });

test("rooms left behind are deleted once the server is off, and nothing else is", async () => {
  env.AZURE_ROOMS = ROOMS;
  azure.rooms = [room("room-a"), room("room-b"), room("mine", {}), room("../x"), room("room-c", undefined, "Deleting")];
  await door.scheduled({}, env);
  assert.deepEqual(deleted(), ["room-a", "room-b"]);
});

test("rooms are left alone while the server is on, also while it starts", async () => {
  env.AZURE_ROOMS = ROOMS;
  azure.rooms = [room("room-a")];
  for (azure.power of ["running", "starting"]) await door.scheduled({}, env);
  assert.deepEqual(deleted(), []);
});

test("a room that will not go is told to the operator", async () => {
  env.AZURE_ROOMS = ROOMS;
  azure.rooms = [room("room-a")];
  azure.close = 403;
  const warned = [];
  const before = console.warn;
  console.warn = (m) => warned.push(m);
  try {
    await door.scheduled({}, env);
    assert.match(warned.join(), /cost money: Azure answered 403/);
    warned.length = 0;
    await door.scheduled({}, env);
    assert.equal(warned.length, 0, "said once an hour, not every five minutes");
    asked = [];
    env.AZURE_ROOMS = "/subscriptions/x/../y"; // refused before Azure is asked
    await door.scheduled({}, env);
  } finally {
    console.warn = before;
  }
  assert.equal(asked.filter((a) => a.url.includes("containerApps")).length, 0);
});

test("spending is told on Discord, again until it arrives, then not again", async () => {
  Object.assign(env, { ALERT_WEBHOOK: "https://discord.example/hook", CREDIT: "100", CREDIT_USED: "90" });
  const told = () => asked.filter((a) => a.url.includes("discord")).map((a) => JSON.parse(a.init.body).content);
  discord = 500;
  await door.scheduled({}, env);
  discord = 204;
  await door.scheduled({}, env);
  await door.scheduled({}, env);
  assert.equal(told().length, 2);
  assert.match(told()[1], /of the \$100 credit is left/);
});

test("a list of rooms that Azure refuses does not keep a lost server on", async () => {
  env.AZURE_ROOMS = "/nonsense";
  hours.askToWake("a", Math.floor(Date.now() / 1000) - LOST - 100, LIMITS);
  azure.power = "running";
  await door.scheduled({}, env);
  assert.equal(asked.filter((a) => a.url.includes("/deallocate?")).length, 1);
});
