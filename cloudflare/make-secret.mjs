/**
 * Makes the password two machines share, and gives it to both without ever
 * showing it: not on screen, not in a file here, not in the command history.
 *
 *   node cloudflare/make-secret.mjs vault azureuser@<server>
 *   node cloudflare/make-secret.mjs front azureuser@<server>
 *
 * 64 random characters from this computer's secure generator. Run it again any
 * time to change the password: the Worker accepts the old and the new one while
 * the server changes over, then only the new one.
 */
import { spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const [which, server] = process.argv.slice(2);
if (!["vault", "front"].includes(which) || !/^[\w.-]+@[\w.-]+$/.test(server ?? "") || server.startsWith("-")) {
  console.error("use: node cloudflare/make-secret.mjs vault|front user@server");
  process.exit(2);
}
const folder = join(dirname(fileURLToPath(import.meta.url)), which);
const wrangler = join(folder, "node_modules/wrangler/bin/wrangler.js");
if (!existsSync(wrangler)) {
  console.error(`first: npx -y pnpm@11.22.0 --dir cloudflare/${which} install`);
  process.exit(2);
}

/** What a tool prints is dropped unless it fails, and never holds the secret. */
function run(what, command, args, input) {
  const r = spawnSync(command, args, { cwd: folder, input, encoding: "utf8" });
  if (r.status === 0) return;
  const said = `${r.stdout ?? ""}${r.stderr ?? ""}${r.error?.message ?? ""}`.replaceAll(input || "\0", "[hidden]");
  console.error(`${what}: failed\n${said.trim().slice(-1500)}`);
  process.exit(1);
}
const worker = (name, secret) => run(`Cloudflare, ${name}`, process.execPath, [wrangler, "secret", "put", name], secret);
const onServer = (args, secret = "") => run("the server", "ssh", [server, `sudo bash /srv/sparrow/deploy/take-secret.sh ${args}`], secret);

onServer(`${which} --check`); // refuses while a site is being built
const secret = randomBytes(32).toString("hex");
worker("STAMP_SECRET_OLD", secret); // the Worker now takes both
onServer(which, secret);
worker("STAMP_SECRET", secret); // and now only the new one
console.log(`Done. The ${which} Worker and the server share a new password.`);
