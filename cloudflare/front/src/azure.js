/** What may be asked of Azure: start one machine, switch it off, and delete the
 *  containers ("rooms") it left behind. The account behind AZURE_CLIENT is
 *  allowed nothing else (deploy/azure). */
const ARM = "https://management.azure.com";
const VM = /^\/subscriptions\/[0-9a-f-]{36}\/resourceGroups\/[\w.()-]+\/providers\/Microsoft\.Compute\/virtualMachines\/[\w-]+$/i;
const GROUP = /^\/subscriptions\/[0-9a-f-]{36}\/resourceGroups\/[\w.()-]+$/i;
const AT_MOST = 20; // deletions in one go: a Worker may make 50 requests

async function token(env) {
  const res = await fetch(`https://login.microsoftonline.com/${encodeURIComponent(env.AZURE_TENANT)}/oauth2/v2.0/token`, {
    method: "POST",
    body: new URLSearchParams({
      grant_type: "client_credentials", client_id: env.AZURE_CLIENT,
      client_secret: env.AZURE_CLIENT_SECRET, scope: `${ARM}/.default`,
    }),
  });
  if (!res.ok) throw new Error(`Azure sign-in answered ${res.status}`);
  return (await res.json()).access_token;
}

async function ask(env, action, method) {
  if (!VM.test(env.AZURE_VM ?? "") || !env.AZURE_CLIENT_SECRET) throw new Error("Azure is not set up");
  const res = await fetch(`${ARM}${env.AZURE_VM}/${action}?api-version=2024-07-01`, {
    method, headers: { authorization: `Bearer ${await token(env)}` },
  });
  if (!res.ok) throw new Error(`Azure answered ${res.status} to ${action}`);
  return res;
}

export const start = (env) => ask(env, "start", "POST");
export const switchOff = (env) => ask(env, "deallocate", "POST");

const apps = (env) => `${ARM}${env.AZURE_ROOMS}/providers/Microsoft.App/containerApps`;
const APPS = "?api-version=2024-03-01";

/** The names of the containers there are now. */
export async function rooms(env) {
  if (!env.AZURE_ROOMS) return [];
  if (!GROUP.test(env.AZURE_ROOMS)) throw new Error("AZURE_ROOMS is not the name of a group");
  const res = await fetch(apps(env) + APPS, { headers: { authorization: `Bearer ${await token(env)}` } });
  if (!res.ok) throw new Error(`Azure answered ${res.status} to the list of rooms`);
  return ((await res.json()).value ?? [])
    .filter((a) => a.tags?.["sparrow-room"] && /^[a-z0-9-]{1,32}$/.test(a.name) && a.properties?.provisioningState !== "Deleting")
    .map((a) => a.name);
}

/** Only with the office off: then nobody works in a room and nobody would ever
 *  close it, and each costs money every hour. Answers how many it closed. */
export async function closeRooms(env, names) {
  const some = names.slice(0, AT_MOST);
  if (!some.length) return 0;
  const headers = { authorization: `Bearer ${await token(env)}` };
  const said = await Promise.all(some.map((n) => fetch(`${apps(env)}/${n}${APPS}`, { method: "DELETE", headers })));
  const refused = said.find((r) => !r.ok && r.status !== 404);
  if (refused) throw new Error(`Azure answered ${refused.status} to closing a room`);
  return some.length;
}

/** Whether it costs money right now. "Stopped" still does; only "deallocated" does not. */
export async function running(env) {
  const view = await (await ask(env, "instanceView", "GET")).json();
  const power = (view.statuses ?? []).map((s) => s.code).find((c) => c?.startsWith("PowerState/"));
  return power !== "PowerState/deallocated" && power !== "PowerState/deallocating";
}
