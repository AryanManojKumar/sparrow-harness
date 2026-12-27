/**
 * The vault in Cloudflare's own engine, with ElevenLabs faked, for the office's
 * real client to talk to (backend/tests/test_vault.py starts this).
 * Prints its address on one line and runs until it is stopped.
 */
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const wrangler = createRequire(import.meta.url).resolve("wrangler");
const { Miniflare, Response } = createRequire(wrangler)("miniflare");
const src = fileURLToPath(new URL("../src/", import.meta.url));

const mf = new Miniflare({
  port: 0,
  modules: true,
  modulesRules: [{ type: "ESModule", include: ["**/*.js"] }],
  modulesRoot: src,
  scriptPath: `${src}index.js`,
  compatibilityDate: "2026-06-01",
  durableObjects: { LEDGER: { className: "Ledger", useSQLite: true } },
  bindings: {
    STAMP_SECRET: process.env.TEST_SECRET, ELEVENLABS_API_KEY: "fake-eleven-key",
    BACKUP_LLM_KEY: "fake-text-key", BACKUP_LLM_URL: "https://backup.example/v1", TEXT_MODELS: "gpt-x",
    DAILY_IMAGES: "2", DAILY_VIDEOS: "1", DAILY_TEXT_CALLS: "5",
    IMAGE_MODELS: "gpt-image-2", VIDEO_MODELS: "veo-3.1-generate-001",
  },
  async outboundService(request) {
    const url = new URL(request.url);
    if (url.host === "backup.example") {
      if (request.headers.get("authorization") !== "Bearer fake-text-key") return new Response("no", { status: 401 });
      return new Response('data: {"choices":[]}\n\ndata: [DONE]\n\n', { headers: { "content-type": "text/event-stream" } });
    }
    if (request.headers.get("xi-api-key") !== "fake-eleven-key") return new Response("no", { status: 401 });
    if (request.method === "POST") return Response.json({ id: "job_1", status: "pending" });
    return Response.json({ id: "job_1", status: "completed", content_url: "https://cdn.example/loaf.png" });
  },
});
console.log(String(await mf.ready));
