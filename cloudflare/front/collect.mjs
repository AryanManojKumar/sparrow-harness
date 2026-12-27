/**
 * Saves the pages the front door serves itself into `public/`, out of a real
 * production build of the console:
 *
 *   pnpm --dir ../../frontend build && node collect.mjs
 *
 * `--check` only says whether what is saved matches the code (deploy runs it).
 */
import { execFileSync, spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const CONSOLE = join(HERE, "../../frontend");
const OUT = join(HERE, "public");
const MARK = join(HERE, ".collected");
const PORT = 3177;
const BASE = `http://127.0.0.1:${PORT}`;
const PAGES = ["welcome", "start", "waking"];

const git = (...args) => execFileSync("git", ["-C", CONSOLE, ...args], { encoding: "utf8" }).trim();
/** The console's code as it is now, committed or not. */
function version() {
  const files = git("ls-files", "-co", "--exclude-standard", "src", "public", "package.json", "next.config.ts");
  const all = createHash("sha256");
  for (const f of files.split("\n").sort()) {
    const at = join(CONSOLE, f);
    if (existsSync(at)) all.update(f).update(readFileSync(at));
  }
  return all.digest("hex");
}

if (process.argv.includes("--check")) {
  if (existsSync(MARK) && readFileSync(MARK, "utf8") === version()) process.exit(0);
  console.error("The console changed since its pages were saved. Build it, then: node collect.mjs");
  process.exit(1);
}

if (!existsSync(join(CONSOLE, ".next/BUILD_ID"))) throw new Error("build the console first");
const server = spawn(process.execPath, [join(CONSOLE, "node_modules/next/dist/bin/next"), "start", "-H", "127.0.0.1", "-p", String(PORT)], {
  cwd: CONSOLE, stdio: "ignore",
  // Sign-in off on this machine, for this minute: these pages are public anyway.
  env: { ...process.env, SPARROW_AUTH: "off" },
});

try {
  for (let i = 0; ; i++) {
    if (await fetch(`${BASE}/welcome`).then((r) => r.ok, () => false)) break;
    if (i > 60) throw new Error("the console did not start");
    await new Promise((done) => setTimeout(done, 500));
  }
  rmSync(OUT, { recursive: true, force: true });
  mkdirSync(join(OUT, "_img"), { recursive: true });
  const pictures = new Set();
  for (const page of PAGES) {
    const res = await fetch(`${BASE}/${page}`);
    const html = await res.text();
    if (!res.ok || !html.includes("</html>")) throw new Error(`/${page} answered ${res.status}`);
    writeFileSync(join(OUT, `${page}.html`), html);
    for (const [found] of html.matchAll(/\/_next\/image\?url=[^"'\s,\\]+/g)) pictures.add(found.replaceAll("&amp;", "&"));
  }
  for (const picture of pictures) {
    const res = await fetch(BASE + picture, { headers: { accept: "image/webp" } });
    const type = res.headers.get("content-type");
    if (!res.ok || type !== "image/webp") throw new Error(`${picture} answered ${res.status} ${type}`);
    // The name src/door.js looks for.
    const q = new URL(BASE + picture).searchParams;
    const name = createHash("sha256").update(["url", "w", "q"].map((k) => q.get(k) ?? "").join("|")).digest("hex");
    writeFileSync(join(OUT, "_img", `${name.slice(0, 32)}.webp`), Buffer.from(await res.arrayBuffer()));
  }
  cpSync(join(CONSOLE, ".next/static"), join(OUT, "_next/static"), { recursive: true });
  cpSync(join(CONSOLE, "public/welcome"), join(OUT, "welcome"), { recursive: true });
  cpSync(join(CONSOLE, "src/app/icon.svg"), join(OUT, "icon.svg"));
  writeFileSync(MARK, version());
  console.log(`saved ${PAGES.length} pages and ${pictures.size} pictures`);
} finally {
  server.kill();
}
