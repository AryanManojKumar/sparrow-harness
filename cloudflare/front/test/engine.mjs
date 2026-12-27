/**
 * The front door in Cloudflare's own engine with a pretend Azure and a pretend
 * server behind it, to click through in a browser: `node test/engine.mjs`.
 * The server "sleeps" until it is started, then takes SLOW_START seconds.
 */
import { createHash } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { extname, join } from "node:path";
import { fileURLToPath } from "node:url";

const wrangler = createRequire(import.meta.url).resolve("wrangler");
const { Miniflare, Response } = createRequire(wrangler)("miniflare");
const root = fileURLToPath(new URL("../../", import.meta.url));
const files = join(root, "front/public");
const TYPES = { ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".webp": "image/webp",
  ".svg": "image/svg+xml", ".mp4": "video/mp4", ".jpg": "image/jpeg", ".woff2": "font/woff2" };
let up = process.env.AWAKE ? 0 : Infinity;

const mf = new Miniflare({
  port: Number(process.env.PORT ?? 0),
  modules: true,
  modulesRules: [{ type: "ESModule", include: ["**/*.js"] }],
  modulesRoot: root,
  scriptPath: join(root, "front/src/index.js"),
  compatibilityDate: "2026-06-01",
  durableObjects: { KEEPER: { className: "Keeper", useSQLite: true } },
  bindings: {
    STAMP_SECRET: createHash("sha256").update("test").digest("hex"), TURNSTILE_SECRET: "x",
    TURNSTILE_SITEKEY: "1x00000000000000000000AA", // Cloudflare's own "always passes" test key
    AZURE_CLIENT_SECRET: "x", AZURE_TENANT: "t", AZURE_CLIENT: "c", SHOWCASE: "{}",
    AZURE_VM: "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/s/providers/Microsoft.Compute/virtualMachines/s",
    HOURS_DAY: process.env.HOURS_DAY ?? "8", HOURS_MONTH: "95",
  },
  serviceBindings: {
    ASSETS(request) {
      const at = join(files, decodeURIComponent(new URL(request.url).pathname));
      if (!at.startsWith(files) || !existsSync(at) || !extname(at)) return new Response("", { status: 404 });
      return new Response(readFileSync(at), { headers: { "content-type": TYPES[extname(at)] ?? "application/octet-stream" } });
    },
  },
  async outboundService(request) {
    const url = new URL(request.url);
    if (url.host === "challenges.cloudflare.com") return Response.json({ success: true, hostname: "127.0.0.1" });
    if (url.host === "login.microsoftonline.com") return Response.json({ access_token: "t" });
    if (url.host === "management.azure.com") {
      if (url.pathname.endsWith("/start")) up = Date.now() + Number(process.env.SLOW_START ?? 6) * 1000;
      return new Response(null, { status: 202 });
    }
    if (Date.now() < up) return new Response("tunnel down", { status: 530 });
    return new Response(`<title>server</title><h1>${url.pathname}${url.search.replace(/</g, "")}</h1>`, { headers: { "content-type": "text/html" } });
  },
});
console.log(String(await mf.ready));
